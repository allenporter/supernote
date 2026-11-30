"""Head-to-head evaluation harness for Magic Todo event streams (`raw_transcripts` vs `rapid_log_diffs` vs `combined`)."""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

import yaml

import supernote.server.db.models  # noqa: F401
from supernote.client.events import EventsClient
from supernote.client.schedule import ScheduleClient
from supernote.models.events import (
    DomainEntityType,
    DomainEventType,
    DomainEventVO,
    EventFeedListVO,
)
from supernote.models.schedule import ScheduleTaskInfo, ScheduleTaskLinkDTO
from supernote.server.ai.models.text import TextGenerationModel
from supernote.server.components.events.service import EventLogService
from supernote.server.components.rapid_log.events import (
    RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE,
)
from supernote.server.components.rapid_log.service import RapidLogService
from supernote.server.components.schedule.service import ScheduleService
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    LocalEventBus,
    NotePagesDeltaEvent,
    NotePageTranscribedEvent,
    bind_event_actor,
)
from supernote.server.services.coordination import SqliteCoordinationService

from .agent import MagicTodoAgent, MemoryCursorStore
from .reconciler import LlmTaskReconciler

__all__ = [
    "EvalArm",
    "MagicTodoArmMetrics",
    "MagicTodoArmReport",
    "MagicTodoEvalDataset",
    "MagicTodoEvalReport",
    "MagicTodoExpectedTask",
    "MagicTodoInitialTask",
    "MagicTodoPageDeletion",
    "MagicTodoPageUpdate",
    "MagicTodoScheduleAction",
    "MagicTodoTaskSnapshot",
    "MagicTodoTurn",
    "format_markdown_report",
    "load_magic_todo_dataset",
    "run_magic_todo_eval",
]

_AGENT_ACTOR = "agent:magic_todo"
_EVAL_USER_ID = 1


class EvalArm(StrEnum):
    """Event-stream configuration evaluated head-to-head in the same harness."""

    RAW_TRANSCRIPTS = "raw_transcripts"
    RAPID_LOG_DIFFS = "rapid_log_diffs"
    COMBINED = "combined"

    def event_types(self) -> tuple[str, ...]:
        """Return the domain event filter list for this arm."""
        if self is EvalArm.RAW_TRANSCRIPTS:
            return (
                DomainEventType.NOTE_PAGE_TRANSCRIBED,
                DomainEventType.NOTE_PAGES_DELTA,
                DomainEventType.FILE_DELETED,
                "schedule.*",
            )
        if self is EvalArm.RAPID_LOG_DIFFS:
            return (
                RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE,
                DomainEventType.FILE_DELETED,
                "schedule.*",
            )
        return (
            RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE,
            DomainEventType.NOTE_PAGE_TRANSCRIBED,
            DomainEventType.NOTE_PAGES_DELTA,
            DomainEventType.FILE_DELETED,
            "schedule.*",
        )


@dataclass(frozen=True)
class MagicTodoPageUpdate:
    """One OCR'd page revision emitted during a turn."""

    file_id: int
    file_path: str
    page_id: str
    page_index: int
    text_content: str


@dataclass(frozen=True)
class MagicTodoPageDeletion:
    """One deleted page emitted via `NotePagesDeltaEvent` during a turn."""

    file_id: int
    file_path: str
    page_id: str


@dataclass(frozen=True)
class MagicTodoInitialTask:
    """Pre-existing Supernote To-Do task seeded before turn 1 (clutter or protected task)."""

    title: str
    detail: str = ""
    status: str = "needsAction"
    importance: str = "normal"


@dataclass(frozen=True)
class MagicTodoScheduleAction:
    """User-side To-Do mutation executed directly on the device (`actor='user:device'`)."""

    match_substring: str
    status: str | None = None
    importance: str | None = None


@dataclass(frozen=True)
class MagicTodoTurn:
    """One chronological batch of notebook/task changes followed by a `MagicTodoAgent.sync_once()` cycle."""

    name: str
    page_updates: tuple[MagicTodoPageUpdate, ...] = ()
    deleted_pages: tuple[MagicTodoPageDeletion, ...] = ()
    schedule_actions: tuple[MagicTodoScheduleAction, ...] = ()


@dataclass(frozen=True)
class MagicTodoExpectedTask:
    """Expected final Supernote To-Do task after all turns complete."""

    name: str
    keywords: tuple[str, ...]
    status: str = "needsAction"
    importance: str = "normal"
    expected_link_path: str | None = None


@dataclass(frozen=True)
class MagicTodoEvalDataset:
    """Declarative multi-turn Bullet Journal Magic Todo evaluation dataset."""

    name: str
    description: str
    turns: tuple[MagicTodoTurn, ...]
    expected_tasks: tuple[MagicTodoExpectedTask, ...]
    initial_tasks: tuple[MagicTodoInitialTask, ...] = ()
    forbidden_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class MagicTodoTaskSnapshot:
    """Inspectable summary of one final To-Do task produced by an eval arm."""

    task_id: str
    title: str
    detail: str
    status: str
    importance: str
    link_path: str | None
    link_page: int | None


@dataclass(frozen=True)
class MagicTodoArmMetrics:
    """Aggregate accuracy and cost metrics for one eval arm."""

    expected_total: int
    expected_matched: int
    status_matches: int
    importance_matches: int
    link_path_matches: int
    duplicate_count: int
    false_positive_count: int
    final_task_count: int
    llm_calls: int
    total_prompt_chars: int
    elapsed_seconds: float


@dataclass
class MagicTodoArmReport:
    """Full result for one head-to-head arm, including concrete tasks and misses."""

    arm: str
    metrics: MagicTodoArmMetrics
    final_tasks: list[MagicTodoTaskSnapshot] = field(default_factory=list)
    misses: list[str] = field(default_factory=list)
    false_positives: list[str] = field(default_factory=list)


@dataclass
class MagicTodoEvalReport:
    """Top-level report comparing one or more arms on the same dataset and model."""

    dataset_name: str
    provider: str
    model_id: str
    arms: list[MagicTodoArmReport] = field(default_factory=list)


def load_magic_todo_dataset(path: Path) -> MagicTodoEvalDataset:
    """Load a `MagicTodoEvalDataset` from a YAML manifest."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    turns = tuple(
        MagicTodoTurn(
            name=str(t["name"]),
            page_updates=tuple(
                MagicTodoPageUpdate(
                    file_id=int(u["file_id"]),
                    file_path=str(u["file_path"]),
                    page_id=str(u["page_id"]),
                    page_index=int(u["page_index"]),
                    text_content=str(u["text_content"]),
                )
                for u in t.get("page_updates", [])
            ),
            deleted_pages=tuple(
                MagicTodoPageDeletion(
                    file_id=int(d["file_id"]),
                    file_path=str(d["file_path"]),
                    page_id=str(d["page_id"]),
                )
                for d in t.get("deleted_pages", [])
            ),
            schedule_actions=tuple(
                MagicTodoScheduleAction(
                    match_substring=str(s["match_substring"]),
                    status=str(s["status"]) if s.get("status") else None,
                    importance=str(s["importance"]) if s.get("importance") else None,
                )
                for s in t.get("schedule_actions", [])
            ),
        )
        for t in raw.get("turns", [])
    )
    initial = tuple(
        MagicTodoInitialTask(
            title=str(it["title"]),
            detail=str(it.get("detail", "")),
            status=str(it.get("status", "needsAction")),
            importance=str(it.get("importance", "normal")),
        )
        for it in raw.get("initial_tasks", [])
    )
    expected = tuple(
        MagicTodoExpectedTask(
            name=str(e["name"]),
            keywords=tuple(str(k).lower() for k in e.get("keywords", [])),
            status=str(e.get("status", "needsAction")),
            importance=str(e.get("importance", "normal")),
            expected_link_path=str(e["expected_link_path"])
            if e.get("expected_link_path")
            else None,
        )
        for e in raw.get("expected_tasks", [])
    )
    forbidden = tuple(str(k).lower() for k in raw.get("forbidden_keywords", []))
    return MagicTodoEvalDataset(
        name=str(raw["name"]),
        description=str(raw.get("description", "")),
        turns=turns,
        expected_tasks=expected,
        initial_tasks=initial,
        forbidden_keywords=forbidden,
    )


class _InProcessEventsClient:
    """In-process adapter exposing `EventsClient.list_events` over `EventLogService`."""

    def __init__(self, event_log: EventLogService, user_id: int) -> None:
        self._event_log = event_log
        self._user_id = user_id

    async def list_events(
        self,
        *,
        sync_token: str | None = None,
        event_types: list[str] | None = None,
        exclude_actors: list[str] | None = None,
    ) -> EventFeedListVO:
        resolved_exclude = (
            [_AGENT_ACTOR if a == "self" else a for a in exclude_actors]
            if exclude_actors is not None
            else None
        )
        page = await self._event_log.list_events(
            user_id=self._user_id,
            sync_token=sync_token,
            event_types=event_types,
            exclude_actors=resolved_exclude,
        )
        return EventFeedListVO(
            events=[
                DomainEventVO(
                    seq=str(row.seq),
                    timestamp=row.timestamp_ms,
                    event_type=row.event_type,
                    actor=row.actor,
                    entity_type=DomainEntityType(row.entity_type),
                    entity_id=row.entity_id,
                    related_file_id=row.related_file_id,
                    payload=row.payload,
                )
                for row in page.events
            ],
            next_sync_token=page.next_sync_token,
            has_more=page.has_more,
        )


class _InProcessScheduleClient:
    """In-process adapter exposing `ScheduleClient` methods over `ScheduleService`."""

    def __init__(self, schedule_service: ScheduleService, user_id: int) -> None:
        self._schedule = schedule_service
        self._user_id = user_id

    async def list_tasks(self) -> AsyncIterator[ScheduleTaskInfo]:
        rows = await self._schedule.list_tasks(self._user_id)
        for row in rows:
            yield ScheduleTaskInfo(
                task_id=row.task_id,
                task_list_id=row.task_list_id,
                title=row.title,
                detail=row.detail,
                status=row.status,
                importance=row.importance,
                due_time=row.due_time,
                completed_time=row.completed_time,
                links=row.links,
            )

    async def create_task(self, **kwargs: Any) -> Any:
        with bind_event_actor(_AGENT_ACTOR):
            return await self._schedule.create_task(self._user_id, **kwargs)

    async def update_task(self, task_id: str, **kwargs: Any) -> Any:
        with bind_event_actor(_AGENT_ACTOR):
            return await self._schedule.update_task(self._user_id, task_id, **kwargs)

    async def delete_task(self, task_id: str) -> Any:
        with bind_event_actor(_AGENT_ACTOR):
            return await self._schedule.delete_task(self._user_id, task_id)


def _snapshot_task(task: ScheduleTaskInfo) -> MagicTodoTaskSnapshot:
    link_path: str | None = None
    link_page: int | None = None
    if task.links:
        try:
            decoded = ScheduleTaskLinkDTO.from_b64(task.links)
            link_path = decoded.path
            link_page = decoded.page
        except Exception:
            pass
    return MagicTodoTaskSnapshot(
        task_id=task.task_id or "",
        title=task.title or "",
        detail=task.detail or "",
        status=task.status or "needsAction",
        importance=task.importance or "normal",
        link_path=link_path,
        link_page=link_page,
    )


def _score_arm(
    arm: EvalArm,
    dataset: MagicTodoEvalDataset,
    snapshots: list[MagicTodoTaskSnapshot],
    *,
    llm_calls: int,
    total_prompt_chars: int,
    elapsed_seconds: float,
) -> MagicTodoArmReport:
    expected_matched = 0
    status_matches = 0
    importance_matches = 0
    link_path_matches = 0
    duplicate_count = 0
    misses: list[str] = []

    for exp in dataset.expected_tasks:
        matches = [
            s
            for s in snapshots
            if all(kw in f"{s.title} {s.detail}".lower() for kw in exp.keywords)
        ]
        if not matches:
            misses.append(f"MISSING: {exp.name}")
            continue
        expected_matched += 1
        if len(matches) > 1:
            duplicate_count += len(matches) - 1
            misses.append(
                f"DUPLICATE ({len(matches)}x): {exp.name} -> {[m.title for m in matches]}"
            )
        primary = matches[0]
        if primary.status == exp.status:
            status_matches += 1
        else:
            misses.append(
                f"STATUS MISMATCH ({exp.name}): expected={exp.status}, got={primary.status}"
            )
        if primary.importance == exp.importance:
            importance_matches += 1
        else:
            misses.append(
                f"IMPORTANCE MISMATCH ({exp.name}): expected={exp.importance}, got={primary.importance}"
            )
        if (
            exp.expected_link_path is None
            or primary.link_path == exp.expected_link_path
        ):
            link_path_matches += 1
        else:
            misses.append(
                f"LINK MISMATCH ({exp.name}): expected={exp.expected_link_path}, got={primary.link_path}"
            )

    false_positives: list[str] = []
    for s in snapshots:
        title_lower = s.title.lower()
        for forbidden in dataset.forbidden_keywords:
            if forbidden in title_lower:
                false_positives.append(
                    f"FORBIDDEN ({forbidden!r}): {s.title!r} [status={s.status}]"
                )
                break

    metrics = MagicTodoArmMetrics(
        expected_total=len(dataset.expected_tasks),
        expected_matched=expected_matched,
        status_matches=status_matches,
        importance_matches=importance_matches,
        link_path_matches=link_path_matches,
        duplicate_count=duplicate_count,
        false_positive_count=len(false_positives),
        final_task_count=len(snapshots),
        llm_calls=llm_calls,
        total_prompt_chars=total_prompt_chars,
        elapsed_seconds=round(elapsed_seconds, 3),
    )
    return MagicTodoArmReport(
        arm=arm.value,
        metrics=metrics,
        final_tasks=snapshots,
        misses=misses,
        false_positives=false_positives,
    )


async def _run_single_arm(
    dataset: MagicTodoEvalDataset,
    model: TextGenerationModel,
    arm: EvalArm,
) -> MagicTodoArmReport:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"magic_todo_eval_{arm.value}_") as tmp:
        db_url = f"sqlite+aiosqlite:///{Path(tmp) / 'eval.db'}"
        session_manager = DatabaseSessionManager(db_url)
        await session_manager.create_all_tables()
        try:
            bus = LocalEventBus()
            coordination = SqliteCoordinationService(session_manager)
            event_log = EventLogService(
                session_manager=session_manager,
                coordination_service=coordination,
                event_bus=bus,
            )
            RapidLogService(session_manager=session_manager, event_bus=bus)
            schedule_service = ScheduleService(
                session_manager=session_manager, event_bus=bus
            )

            events_client = cast(
                EventsClient, _InProcessEventsClient(event_log, _EVAL_USER_ID)
            )
            schedule_client = cast(
                ScheduleClient,
                _InProcessScheduleClient(schedule_service, _EVAL_USER_ID),
            )
            reconciler = LlmTaskReconciler(model)
            agent = MagicTodoAgent(
                events_client=events_client,
                schedule_client=schedule_client,
                reconciler=reconciler,
                cursor_store=MemoryCursorStore(),
                event_types=arm.event_types(),
            )

            # Seed pre-existing tasks without emitting events into the agent's window
            if dataset.initial_tasks:
                seed_schedule = ScheduleService(
                    session_manager=session_manager, event_bus=None
                )
                for it in dataset.initial_tasks:
                    await seed_schedule.create_task(
                        _EVAL_USER_ID,
                        title=it.title,
                        detail=it.detail,
                        status=it.status,
                        importance=it.importance,
                    )

            last_text_by_page: dict[tuple[int, str], str] = {}
            for turn in dataset.turns:
                for sched in turn.schedule_actions:
                    rows = await schedule_service.list_tasks(_EVAL_USER_ID)
                    needle = sched.match_substring.lower()
                    for row in rows:
                        if row.task_id and needle in (row.title or "").lower():
                            upd_kwargs: dict[str, Any] = {}
                            if sched.status is not None:
                                upd_kwargs["status"] = sched.status
                                upd_kwargs["completed_time_ms"] = (
                                    int(time.time() * 1000)
                                    if sched.status == "completed"
                                    else 0
                                )
                            if sched.importance is not None:
                                upd_kwargs["importance"] = sched.importance
                            if upd_kwargs:
                                with bind_event_actor("user:device"):
                                    await schedule_service.update_task(
                                        _EVAL_USER_ID, row.task_id, **upd_kwargs
                                    )
                            break

                for upd in turn.page_updates:
                    key = (upd.file_id, upd.page_id)
                    previous_text = last_text_by_page.get(key)
                    last_text_by_page[key] = upd.text_content
                    await bus.publish(
                        NotePageTranscribedEvent(
                            user_id=_EVAL_USER_ID,
                            file_id=upd.file_id,
                            file_path=upd.file_path,
                            page_id=upd.page_id,
                            page_index=upd.page_index,
                            previous_text=previous_text,
                            text_content=upd.text_content,
                        )
                    )

                by_file: dict[tuple[int, str], list[str]] = {}
                for deleted in turn.deleted_pages:
                    by_file.setdefault((deleted.file_id, deleted.file_path), []).append(
                        deleted.page_id
                    )
                for (file_id, file_path), page_ids in by_file.items():
                    deleted_texts = {
                        pid: last_text_by_page.pop((file_id, pid), "")
                        for pid in page_ids
                    }
                    await bus.publish(
                        NotePagesDeltaEvent(
                            user_id=_EVAL_USER_ID,
                            file_id=file_id,
                            file_path=file_path,
                            deleted_pages=page_ids,
                            deleted_page_texts=deleted_texts,
                        )
                    )

                await agent.sync_once()

            final_rows = [t async for t in schedule_client.list_tasks()]
            snapshots = [_snapshot_task(t) for t in final_rows]
        finally:
            await session_manager.close()

    return _score_arm(
        arm,
        dataset,
        snapshots,
        llm_calls=reconciler.calls,
        total_prompt_chars=reconciler.total_prompt_chars,
        elapsed_seconds=time.monotonic() - started,
    )


async def run_magic_todo_eval(
    dataset: MagicTodoEvalDataset,
    model: TextGenerationModel,
    *,
    arms: Sequence[EvalArm] = (
        EvalArm.RAW_TRANSCRIPTS,
        EvalArm.RAPID_LOG_DIFFS,
        EvalArm.COMBINED,
    ),
    export_dir: Path | None = None,
) -> MagicTodoEvalReport:
    """Run one or more head-to-head Magic Todo eval arms and optionally export reports."""
    arm_reports: list[MagicTodoArmReport] = []
    for arm in arms:
        arm_reports.append(await _run_single_arm(dataset, model, arm))

    report = MagicTodoEvalReport(
        dataset_name=dataset.name,
        provider=model.provider,
        model_id=model.model_id,
        arms=arm_reports,
    )
    if export_dir is not None:
        export_dir.mkdir(parents=True, exist_ok=True)
        (export_dir / "report.json").write_text(
            json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8"
        )
        (export_dir / "report.md").write_text(
            format_markdown_report(report), encoding="utf-8"
        )
    return report


def format_markdown_report(report: MagicTodoEvalReport) -> str:
    """Format a `MagicTodoEvalReport` as a GitHub-flavored Markdown comparison table."""
    lines: list[str] = [
        f"# Magic Todo Eval Report (`{report.dataset_name}`)",
        "",
        f"- **Model**: `{report.provider}:{report.model_id}`",
        "",
        "| Arm | Recall | Status | Importance | Link Path | Duplicates | False Positives | Prompt Chars | Calls | Time (s) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for ar in report.arms:
        m = ar.metrics
        lines.append(
            f"| `{ar.arm}` | {m.expected_matched}/{m.expected_total} "
            f"| {m.status_matches}/{m.expected_total} "
            f"| {m.importance_matches}/{m.expected_total} "
            f"| {m.link_path_matches}/{m.expected_total} "
            f"| {m.duplicate_count} | {m.false_positive_count} "
            f"| {m.total_prompt_chars} | {m.llm_calls} | {m.elapsed_seconds:.2f} |"
        )

    for ar in report.arms:
        lines.extend(["", f"## Arm: `{ar.arm}`", "", "### Final Tasks"])
        if not ar.final_tasks:
            lines.append("- *(none)*")
        for t in ar.final_tasks:
            link_str = (
                f"{t.link_path}#p{t.link_page}" if t.link_path else "*(unlinked)*"
            )
            lines.append(
                f"- `{t.status}` ({t.importance}) **{t.title}** — {link_str}"
                + (f" — _{t.detail}_" if t.detail else "")
            )
        if ar.misses or ar.false_positives:
            lines.extend(["", "### Findings / Misses"])
            for item in [*ar.misses, *ar.false_positives]:
                lines.append(f"- {item}")

    lines.append("")
    return "\n".join(lines)
