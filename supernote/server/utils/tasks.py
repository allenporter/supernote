"""Database checkpoint helpers (`get_task`, `update_task_status`) for `SystemTaskDO`.

Used by `supernote.server.components.processor.ProcessorModule` to read and atomically
upsert per-file and per-page pipeline task states (`ProcessingStatus`) with SQLite write-retry
backoff (`DB_WRITE_MAX_RETRIES`). See `supernote.guides.note_processing_design`.
"""

import asyncio
import logging
import time

from sqlalchemy import select, text

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.server.constants import (
    DB_WRITE_MAX_RETRIES,
    DB_WRITE_RETRY_BACKOFF_SECONDS,
)
from supernote.server.db.models.note_processing import SystemTaskDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.exceptions import DatabaseError
from supernote.server.utils.unique_id import next_id

logger = logging.getLogger(__name__)


def _resolve_entity_type(task_type: str, entity_type: TaskEntityType | None) -> str:
    """Resolve explicit `entity_type` or derive it from `task_type`, rejecting contradictions."""
    try:
        implied = TaskType(task_type).entity_type
    except ValueError:
        implied = None

    if entity_type is None:
        return (implied or TaskEntityType.FILE).value
    if implied is not None and entity_type != implied:
        raise ValueError(
            f"Task type {task_type!r} implies entity_type={implied.value!r}, "
            f"got {entity_type.value!r}"
        )
    return entity_type.value


async def get_task(
    session_manager: DatabaseSessionManager,
    user_id: int,
    entity_id: int,
    task_type: str,
    key: str,
    *,
    entity_type: TaskEntityType | None = None,
) -> SystemTaskDO | None:
    """Retrieve a SystemTaskDO by user_id, entity_type, entity_id, task_type, and key."""
    resolved_entity_type = _resolve_entity_type(task_type, entity_type)
    async with session_manager.session() as session:
        return (
            (
                await session.execute(
                    select(SystemTaskDO)
                    .where(SystemTaskDO.user_id == user_id)
                    .where(SystemTaskDO.entity_type == resolved_entity_type)
                    .where(SystemTaskDO.entity_id == entity_id)
                    .where(SystemTaskDO.task_type == task_type)
                    .where(SystemTaskDO.key == key)
                )
            )
            .scalars()
            .first()
        )


async def update_task_status(
    session_manager: DatabaseSessionManager,
    user_id: int,
    entity_id: int,
    task_type: str,
    key: str,
    status: ProcessingStatus,
    error: str | None = None,
    data: str | None = None,
    *,
    entity_type: TaskEntityType | None = None,
) -> None:
    """Create or update a SystemTaskDO status atomically with retries for lock conflicts."""
    resolved_entity_type = _resolve_entity_type(task_type, entity_type)
    max_retries = DB_WRITE_MAX_RETRIES
    backoff = DB_WRITE_RETRY_BACKOFF_SECONDS

    for attempt in range(max_retries):
        try:
            async with session_manager.session() as session:
                now = int(time.time() * 1000)
                initial_retry_count = 1 if status == ProcessingStatus.FAILED else 0
                # Using native SQL UPSERT because SQLite's ON CONFLICT
                # is very robust for our needs and avoids SELECT-then-UPDATE races.
                # We must provide 'id' and 'retry_count' manually for the INSERT part.
                sql = text(
                    """
                    INSERT INTO f_system_task (id, user_id, entity_type, entity_id, task_type, key, status, data, last_error, retry_count, create_time, update_time)
                    VALUES (:id, :user_id, :entity_type, :entity_id, :task_type, :key, :status, :data, :error, :initial_retry_count, :now, :now)
                    ON CONFLICT(user_id, entity_type, entity_id, task_type, key) DO UPDATE SET
                        status = excluded.status,
                        data = excluded.data,
                        last_error = excluded.last_error,
                        retry_count = CASE
                            WHEN excluded.status = 'FAILED'
                            THEN f_system_task.retry_count + 1
                            WHEN excluded.status = 'PROCESSING'
                            THEN f_system_task.retry_count
                            ELSE 0
                        END,
                        update_time = excluded.update_time
                """
                )

                await session.execute(
                    sql,
                    {
                        "id": next_id(),
                        "user_id": user_id,
                        "entity_type": resolved_entity_type,
                        "entity_id": entity_id,
                        "task_type": task_type,
                        "key": key,
                        "status": status,
                        "data": data,
                        "error": error,
                        "initial_retry_count": initial_retry_count,
                        "now": now,
                    },
                )
                await session.commit()
                return  # Success!
        except DatabaseError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                logger.warning(
                    f"Database locked during task status update for {resolved_entity_type} {entity_id} (attempt {attempt + 1}/{max_retries}). Retrying in {backoff}s..."
                )
                await asyncio.sleep(backoff)
                backoff *= 2
            else:
                raise
