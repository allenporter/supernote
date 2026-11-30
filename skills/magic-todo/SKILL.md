---
name: magic-todo
description: Reconcile handwritten Bullet Journal Rapid Logging diffs from Supernote notebooks (Monthly, Weekly, Daily logs) into Supernote To-Do tasks with page deep-links via MCP. Use when syncing notebook tasks, running a scheduled Magic Todo pass, or handling rapid_log.diffs_recorded webhook notifications.
---

# Magic Todo (Supernote Rapid Log → To-Do Reconciler)

Keep the user's Supernote To-Do list in sync with handwritten Bullet Journal Rapid Logging across Monthly, Weekly, and Daily notebooks using the Supernote MCP server (`list_events`, `list_tasks`, `create_task`, `update_task`, `delete_task`).

## Prerequisites

- Supernote Open Private Cloud with `SUPERNOTE_RAPID_LOG_ENABLED=true` (or `rapid_log: { enabled: true }` in `config/config.yaml`).
- Supernote MCP server connected (OAuth 2.1 or `sn_...` API key).
- A persistent local cursor file or memory slot storing the last `nextSyncToken` (e.g., `~/.supernote/magic_todo_cursor.txt`).

## Sync Workflow

1. **Fetch incremental events**:
   Call `list_events` with:
   - `sync_token`: your saved `nextSyncToken` (omit on the very first run).
   - `event_types`: `["rapid_log.*", "schedule.*"]`
   - `exclude_actors`: `["self"]` (echo suppression so your own writes are ignored).
   - Repeat while `hasMore` is `true`, accumulating events in chronological order.
   - If `list_events` returns error code `410` (cursor expired), discard the saved token and re-bootstrap from retained history (`sync_token=None`).
   - If no `rapid_log.diffs_recorded` events arrived, save `nextSyncToken` and stop.

2. **Snapshot current To-Do state**:
   Call `list_tasks(include_completed=True)` so you can match existing tasks (including recently completed ones) before creating, updating, or deleting anything.

3. **Reconcile events against existing tasks** using the rules below, calling `create_task`, `update_task`, or `delete_task` only for actual changes.
   - Always pass `cause_seq` (the triggering event's `seq`) and a short `reason` for provenance.
   - Always populate deep-links from the event payload (`file_id`, `file_path`, `page_id`, and 1-based `linked_page_number = page_index + 1`).

4. **Advance cursor**:
   Save the final `nextSyncToken` only after all task mutations succeed.

## Reconciliation Rules

### 1. Only Rapid Log `TASK` items map to To-Do tasks
- Only `kind == "TASK"` diffs (`•`, `- [ ]`, `X`, `- [x]`, `>`, `<`) map to To-Do tasks.
- **Never** create tasks from `EVENT` (`o`), `NOTE` (`-`), headings, dates, or prose.
- Nested tasks (`parent_text` set, e.g., a task indented under an `o` meeting event) **are** real tasks; put the parent context in `detail` when helpful.

### 2. Cross-notebook migration (Monthly → Weekly → Daily)
- When a task is marked `MIGRATED_FORWARD` (`>`) or `MIGRATED_SCHEDULED` (`<`) in one notebook and appears as `INCOMPLETE` (`•`) in another notebook or on a later page, treat it as the **same task**: call `update_task` to move its deep-link (`linked_file_id`, `linked_file_path`, `linked_page_id`, `linked_page_number`) to the latest page instead of creating a duplicate.
- **Reworded / refined migrations**: Users often refine a broader Monthly/Weekly task into a concrete next-action when migrating it (`>`), e.g., `"Renew passport"` → `"Submit passport renewal form"` → `"Mail passport renewal + photos"`. When an open or migrated higher-level task clearly matches a newly added concrete downstream next-action for the same goal, update the existing task's `title` and deep-link in place.
- **Do not over-merge** distinct tasks that merely share a topic keyword (e.g., `"Review Q4 budget"` vs. `"Review Q4 security audit"`, `"Call dentist"` vs. `"Call pediatrician"`, or same-title tasks under different parent events).
- Tolerate minor OCR typos, shorthand, or casing differences when matching (e.g., `"dishes b4 Mel returns"` matches `"dishes before Mel returns"`).

### 3. Task states, priority, and cancellations
- `INCOMPLETE` (`•`): `status="needsAction"`.
- `COMPLETED` (`X`): `status="completed"`. If no existing task matches yet, create it with `status="completed"`.
- Starred (`after_starred == true`): `importance="high"`; unstarred (`after_starred == false`): `importance="normal"`.
- `CANCELLED` (`~~...~~`) or `REMOVED` (e.g., deleted page): call `delete_task` on the matching existing task **unless** it was already completed or migrated elsewhere in the same batch. Never create a new task for a newly added `CANCELLED` line.

### 4. Respect device-side To-Do edits
- If `schedule.task_updated` shows the user already completed or edited a task on their tablet/Web UI, **do not revert it** when an unrelated note edit later re-OCRs the same page (only change status if an explicit `STATE_CHANGED` diff reopens it, e.g., `COMPLETED` → `INCOMPLETE`).

### 5. Safety & reporting
- For `update_task` and `delete_task`, always use an exact `task_id` returned by `list_tasks`.
- If a batch contains an ambiguous migration or bulk deletion (e.g., >5 deletes at once) and you are running interactively, confirm with the user before deleting.
- At the end of a run, print a brief summary: created, updated/migrated, completed, deleted, and the new `nextSyncToken` status.
