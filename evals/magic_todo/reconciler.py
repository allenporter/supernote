"""LLM-backed `TaskReconciler` and offline deterministic fake model for Magic Todo evals."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from supernote.models.events import DomainEventVO
from supernote.models.schedule import ScheduleTaskInfo, ScheduleTaskLinkDTO
from supernote.server.ai.models.text import TextGenerationModel
from supernote.server.components.rapid_log.diff import diff_rapid_log_text
from supernote.server.metrics import AIStage

from .agent import (
    CreateTaskAction,
    DeleteTaskAction,
    TaskAction,
    UpdateTaskAction,
)

__all__ = [
    "DeterministicFakeTodoModel",
    "LlmTaskReconciler",
    "RECONCILE_RESPONSE_SCHEMA",
]

RECONCILE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": ["create", "update", "delete"],
                    },
                    "task_id": {"type": ["string", "null"]},
                    "title": {"type": ["string", "null"]},
                    "detail": {"type": ["string", "null"]},
                    "status": {
                        "type": ["string", "null"],
                        "enum": ["needsAction", "completed", None],
                    },
                    "importance": {
                        "type": ["string", "null"],
                        "enum": ["normal", "important", None],
                    },
                    "link": {
                        "type": ["object", "null"],
                        "properties": {
                            "path": {"type": "string"},
                            "page": {"type": "integer"},
                            "file_id": {"type": "string"},
                            "page_id": {"type": "string"},
                        },
                        "required": ["path", "page", "file_id", "page_id"],
                    },
                },
                "required": ["op"],
            },
        },
    },
    "required": ["actions"],
}

_SYSTEM_INSTRUCTIONS = """You are the Magic Todo reconciler for a Bullet Journal user on a Supernote tablet.
Given a chronological batch of new domain events from the user's notebooks (Monthly, Weekly, Daily logs) and the user's current Supernote To-Do list, output ONLY the minimal JSON `actions` needed to keep the To-Do list accurate.

Bullet Journal Rapid Logging rules:
1. Only TASK bullets (`•`, `- [ ]`, `X`, `- [x]`, `>`, `<`, or `kind == "TASK"`) map to To-Do tasks.
   - NEVER create To-Do tasks for events (`o` / `EVENT`), notes (`-` / `NOTE`), section headers, dates, or reflections.
   - Nested tasks under an event or note (e.g., `• Follow up on latency numbers` indented under `o Roadmap review`) ARE tasks; include the parent context in `detail` when helpful.
2. Cross-notebook migration (Monthly → Weekly → Daily):
   - When a task is marked migrated (`>` / `MIGRATED_FORWARD` or `<` / `MIGRATED_SCHEDULED`) in one notebook and appears as active (`•` / `INCOMPLETE`) in another notebook or on a later day, treat it as the SAME task: **update** the existing task's `link` to the latest notebook/page instead of creating a duplicate.
   - Reworded / refined migrations: Bullet Journal users frequently refine a broader Monthly or Weekly task into a more specific next-action when migrating it (`>`) to Weekly or Daily (e.g., `"Plan garage cleanup"` → `"Donate old boxes from garage"`). When a task is marked `MIGRATED_FORWARD` / `MIGRATED_SCHEDULED` (or is an open task linked to a higher-level log) and a newly added downstream task is clearly a concrete next-action for the same goal, **update** the existing task's `title` and `link` in place instead of creating a duplicate.
   - Do NOT over-merge genuinely distinct tasks that merely share a topic keyword (e.g., `"Review Q4 budget"` vs. `"Review Q4 security audit"`, `"Call dentist"` vs. `"Call pediatrician"`, or same-title tasks nested under different parent events).
   - Tolerate minor OCR typos, shorthand, or casing differences when matching existing tasks (e.g., "dishes b4 Mel returns" matches "dishes before Mel returns").
3. Task states & signifiers:
   - `•` / `INCOMPLETE`: `status = "needsAction"`.
   - `X` / `COMPLETED`: `status = "completed"`. If no existing task matches yet, create it with `status = "completed"`.
   - `* ` / `after_starred = true`: `importance = "important"` (otherwise `"normal"`).
   - `~~...~~` / `CANCELLED` or `REMOVED` (e.g., deleted page): emit `delete` for the matching existing task (unless it was already completed or migrated elsewhere in this batch). Do NOT create a new task for a newly-added struck-through (`CANCELLED`) line.
4. Deep-links:
   - Populate `link` (`path`, `page` as 1-based `page_index + 1`, `file_id`, `page_id`) using the event's `file_path`, `page_index`, `file_id`, and `page_id` whenever available.
   - For `update` and `delete`, always set `task_id` to an exact ID from `existing_tasks`.
   - Return `{"actions": []}` if no task changes are needed."""


def _serialize_existing_tasks(
    existing_tasks: Sequence[ScheduleTaskInfo],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for task in existing_tasks:
        link_dict: dict[str, Any] | None = None
        if task.links:
            try:
                decoded = ScheduleTaskLinkDTO.from_b64(task.links)
                link_dict = {
                    "path": decoded.path,
                    "page": decoded.page,
                    "file_id": decoded.file_id,
                    "page_id": decoded.page_id,
                }
            except Exception:
                link_dict = None
        rows.append(
            {
                "task_id": task.task_id,
                "title": task.title,
                "detail": task.detail,
                "status": task.status,
                "importance": task.importance,
                "link": link_dict,
            }
        )
    return rows


def _serialize_events(events: Sequence[DomainEventVO]) -> list[dict[str, Any]]:
    return [
        {
            "seq": ev.seq,
            "event_type": ev.event_type,
            "entity_id": ev.entity_id,
            "payload": ev.payload,
        }
        for ev in events
    ]


def _parse_link(raw_link: Any) -> ScheduleTaskLinkDTO | None:
    if not isinstance(raw_link, Mapping):
        return None
    path = raw_link.get("path")
    file_id = raw_link.get("file_id")
    page_id = raw_link.get("page_id")
    page = raw_link.get("page")
    if not (
        isinstance(path, str)
        and path
        and isinstance(file_id, str)
        and file_id
        and isinstance(page_id, str)
        and page_id
        and isinstance(page, int)
        and page >= 1
    ):
        return None
    return ScheduleTaskLinkDTO(
        app_name="Note",
        path=path,
        page=page,
        file_id=file_id,
        page_id=page_id,
    )


class LlmTaskReconciler:
    """`TaskReconciler` that delegates event-to-task reconciliation to a `TextGenerationModel`."""

    def __init__(self, model: TextGenerationModel) -> None:
        self._model = model
        self.calls: int = 0
        self.total_prompt_chars: int = 0

    async def reconcile(
        self,
        events: Sequence[DomainEventVO],
        existing_tasks: Sequence[ScheduleTaskInfo],
    ) -> Sequence[TaskAction]:
        """Prompt the configured `TextGenerationModel` and parse structured `TaskAction`s."""
        prompt_payload = {
            "existing_tasks": _serialize_existing_tasks(existing_tasks),
            "events": _serialize_events(events),
        }
        prompt = (
            f"{_SYSTEM_INSTRUCTIONS}\n\n"
            f"Input JSON:\n```json\n{json.dumps(prompt_payload, indent=2)}\n```\n"
        )
        self.calls += 1
        self.total_prompt_chars += len(prompt)

        result = await self._model.generate_json(
            prompt,
            response_schema=RECONCILE_RESPONSE_SCHEMA,
            schema_name="magic_todo_reconcile_actions",
            stage=AIStage.TEXT,
        )
        raw_actions = result.get("actions")
        if not isinstance(raw_actions, list):
            return []

        valid_task_ids = {t.task_id for t in existing_tasks if t.task_id}
        parsed: list[TaskAction] = []
        for item in raw_actions:
            if not isinstance(item, Mapping):
                continue
            op = item.get("op")
            if op == "create":
                title = item.get("title")
                if not isinstance(title, str) or not title.strip():
                    continue
                status = item.get("status")
                parsed.append(
                    CreateTaskAction(
                        title=title.strip(),
                        detail=str(item.get("detail") or ""),
                        status=status
                        if status in ("needsAction", "completed")
                        else "needsAction",
                        importance=item.get("importance")
                        if item.get("importance") in ("normal", "important")
                        else None,
                        link=_parse_link(item.get("link")),
                    )
                )
            elif op == "update":
                task_id = item.get("task_id")
                if not isinstance(task_id, str) or task_id not in valid_task_ids:
                    continue
                status = item.get("status")
                importance = item.get("importance")
                parsed.append(
                    UpdateTaskAction(
                        task_id=task_id,
                        title=item["title"].strip()
                        if isinstance(item.get("title"), str) and item["title"].strip()
                        else None,
                        detail=item["detail"]
                        if isinstance(item.get("detail"), str)
                        else None,
                        status=status
                        if status in ("needsAction", "completed")
                        else None,
                        importance=importance
                        if importance in ("normal", "important")
                        else None,
                        link=_parse_link(item.get("link")),
                    )
                )
            elif op == "delete":
                task_id = item.get("task_id")
                if not isinstance(task_id, str) or task_id not in valid_task_ids:
                    continue
                parsed.append(DeleteTaskAction(task_id=task_id))
        return parsed


_INPUT_JSON_RE = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


class DeterministicFakeTodoModel(TextGenerationModel):
    """Offline rule-based `TextGenerationModel` for testing the Magic Todo eval harness."""

    @property
    def provider(self) -> str:
        return "fake"

    @property
    def model_id(self) -> str:
        return "deterministic"

    async def generate_json(
        self,
        prompt: str,
        *,
        response_schema: Mapping[str, Any],
        schema_name: str = "structured_response",
        stage: AIStage = AIStage.TEXT,
    ) -> dict[str, Any]:
        del response_schema, schema_name, stage
        match = _INPUT_JSON_RE.search(prompt)
        if not match:
            return {"actions": []}
        data = json.loads(match.group(1))
        existing_by_norm: dict[str, str] = {
            _norm(t["title"]): t["task_id"]
            for t in data.get("existing_tasks", [])
            if t.get("task_id") and t.get("title")
        }
        planned: dict[str, dict[str, Any]] = {}
        created_norms: set[str] = set()

        def _handle_task(
            *,
            text: str,
            state: str | None,
            starred: bool,
            cancelled: bool,
            removed: bool,
            link: dict[str, Any] | None,
            detail: str = "",
        ) -> None:
            key = _norm(text)
            if not key:
                return
            existing_id = existing_by_norm.get(key)
            if cancelled or removed or state == "CANCELLED":
                if existing_id:
                    planned[existing_id] = {"op": "delete", "task_id": existing_id}
                return
            if state in ("MIGRATED_FORWARD", "MIGRATED_SCHEDULED"):
                return
            status = "completed" if state == "COMPLETED" else "needsAction"
            importance = "important" if starred else "normal"
            if existing_id:
                planned[existing_id] = {
                    "op": "update",
                    "task_id": existing_id,
                    "status": status,
                    "importance": importance,
                    "link": link,
                }
            elif key not in created_norms:
                created_norms.add(key)
                planned[f"new:{key}"] = {
                    "op": "create",
                    "title": text,
                    "detail": detail,
                    "status": status,
                    "importance": importance,
                    "link": link,
                }

        for ev in data.get("events", []):
            ev_type = ev.get("event_type")
            payload = ev.get("payload") or {}
            file_id = str(payload.get("file_id") or "")
            file_path = str(payload.get("file_path") or "")
            page_id = str(payload.get("page_id") or "")
            page_index = payload.get("page_index")
            link = (
                {
                    "path": file_path,
                    "page": int(page_index) + 1,
                    "file_id": file_id,
                    "page_id": page_id,
                }
                if file_path and file_id and page_id and isinstance(page_index, int)
                else None
            )

            if ev_type == "rapid_log.diffs_recorded":
                for d in payload.get("diffs", []):
                    if d.get("kind") != "TASK":
                        continue
                    _handle_task(
                        text=str(d.get("text") or ""),
                        state=d.get("after_state"),
                        starred=bool(d.get("after_starred")),
                        cancelled=bool(d.get("after_cancelled")),
                        removed=d.get("change_type") == "REMOVED",
                        link=link,
                        detail=str(d.get("parent_text") or ""),
                    )
            elif ev_type == "note.page_transcribed":
                diffs = diff_rapid_log_text(
                    payload.get("previous_text"), payload.get("text_content")
                )
                for diff in diffs:
                    primary = diff.after if diff.after is not None else diff.before
                    if primary is None or primary.kind.value != "TASK":
                        continue
                    _handle_task(
                        text=primary.text,
                        state=diff.after.task_state.value
                        if diff.after and diff.after.task_state
                        else None,
                        starred=bool(diff.after.is_starred) if diff.after else False,
                        cancelled=bool(diff.after.is_cancelled)
                        if diff.after
                        else False,
                        removed=diff.change_type.value == "REMOVED",
                        link=link,
                        detail=diff.parent_text or "",
                    )

        return {"actions": list(planned.values())}
