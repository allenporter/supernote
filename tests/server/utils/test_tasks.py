"""Tests for system task persistence utilities."""

import pytest

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.utils.tasks import get_task, update_task_status


async def test_get_and_update_task_status(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify update_task_status inserts and updates status, data, and last_error."""
    user_id = 42
    entity_id = 500
    task_type = "EMBEDDING_GENERATION"
    key = "page_p0"

    assert await get_task(session_manager, user_id, entity_id, task_type, key) is None

    await update_task_status(
        session_manager,
        user_id=user_id,
        entity_id=entity_id,
        task_type=task_type,
        key=key,
        status=ProcessingStatus.COMPLETED,
        data="model-v1",
    )

    task = await get_task(session_manager, user_id, entity_id, task_type, key)
    assert task is not None
    assert task.user_id == user_id
    assert task.entity_type == TaskEntityType.FILE.value
    assert task.entity_id == entity_id
    assert task.task_type == task_type
    assert task.key == key
    assert task.status == ProcessingStatus.COMPLETED
    assert task.data == "model-v1"
    assert task.last_error is None
    assert (
        await get_task(session_manager, user_id + 1, entity_id, task_type, key) is None
    )

    await update_task_status(
        session_manager,
        user_id=user_id,
        entity_id=entity_id,
        task_type=task_type,
        key=key,
        status=ProcessingStatus.COMPLETED,
        data="model-v2",
    )

    updated = await get_task(session_manager, user_id, entity_id, task_type, key)
    assert updated is not None
    assert updated.id == task.id
    assert updated.status == ProcessingStatus.COMPLETED
    assert updated.data == "model-v2"
    assert updated.last_error is None

    await update_task_status(
        session_manager,
        user_id=user_id,
        entity_id=entity_id,
        task_type=task_type,
        key=key,
        status=ProcessingStatus.FAILED,
        error="boom",
    )

    failed = await get_task(session_manager, user_id, entity_id, task_type, key)
    assert failed is not None
    assert failed.id == task.id
    assert failed.status == ProcessingStatus.FAILED
    assert failed.data is None
    assert failed.last_error == "boom"
    assert failed.retry_count == 1

    await update_task_status(
        session_manager,
        user_id=user_id,
        entity_id=entity_id,
        task_type=task_type,
        key=key,
        status=ProcessingStatus.FAILED,
        error="boom again",
    )
    retried = await get_task(session_manager, user_id, entity_id, task_type, key)
    assert retried is not None
    assert retried.retry_count == 2
    assert retried.last_error == "boom again"

    await update_task_status(
        session_manager,
        user_id=user_id,
        entity_id=entity_id,
        task_type=task_type,
        key=key,
        status=ProcessingStatus.COMPLETED,
        data="model-v2",
    )
    recovered = await get_task(session_manager, user_id, entity_id, task_type, key)
    assert recovered is not None
    assert recovered.retry_count == 0
    assert recovered.last_error is None


async def test_task_status_isolates_entity_types_with_same_id(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify tasks with identical (user_id, entity_id, task_type, key) are isolated by entity_type."""
    user_id = 42
    shared_id = 9001
    task_type = "CUSTOM_TASK"
    key = "global"

    assert TaskType.entity_type_for(TaskType.OCR_EXTRACTION) == TaskEntityType.FILE
    assert TaskType.entity_type_for("UNKNOWN_PLUGIN_TASK") == TaskEntityType.FILE

    await update_task_status(
        session_manager,
        user_id,
        shared_id,
        task_type,
        key,
        ProcessingStatus.COMPLETED,
        data="file-v1",
        entity_type=TaskEntityType.FILE,
    )
    await update_task_status(
        session_manager,
        user_id,
        shared_id,
        task_type,
        key,
        ProcessingStatus.FAILED,
        error="summary-err",
        entity_type=TaskEntityType.SUMMARY,
    )

    file_task = await get_task(
        session_manager,
        user_id,
        shared_id,
        task_type,
        key,
        entity_type=TaskEntityType.FILE,
    )
    summary_task = await get_task(
        session_manager,
        user_id,
        shared_id,
        task_type,
        key,
        entity_type=TaskEntityType.SUMMARY,
    )
    assert file_task is not None
    assert summary_task is not None
    assert file_task.id != summary_task.id
    assert file_task.entity_type == TaskEntityType.FILE.value
    assert file_task.status == ProcessingStatus.COMPLETED
    assert summary_task.entity_type == TaskEntityType.SUMMARY.value
    assert summary_task.status == ProcessingStatus.FAILED
    assert summary_task.last_error == "summary-err"


async def test_task_status_rejects_contradictory_entity_type(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify passing an entity_type that contradicts a known TaskType raises ValueError."""
    with pytest.raises(ValueError, match="implies entity_type='file'"):
        await get_task(
            session_manager,
            42,
            100,
            TaskType.OCR_EXTRACTION,
            "page_p1",
            entity_type=TaskEntityType.SUMMARY,
        )

    with pytest.raises(ValueError, match="implies entity_type='file'"):
        await update_task_status(
            session_manager,
            42,
            100,
            TaskType.OCR_EXTRACTION,
            "page_p1",
            ProcessingStatus.PENDING,
            entity_type=TaskEntityType.SUMMARY,
        )


async def test_update_task_status_retry_count_transitions(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify retry_count increments on FAILED, persists across PROCESSING, and resets otherwise."""
    user_id = 42
    task_type = TaskType.OCR_EXTRACTION

    # Direct INSERT with FAILED starts retry_count at 1.
    await update_task_status(
        session_manager,
        user_id,
        601,
        task_type,
        "page_p1",
        ProcessingStatus.FAILED,
        error="initial fail",
    )
    inserted_failed = await get_task(
        session_manager, user_id, 601, task_type, "page_p1"
    )
    assert inserted_failed is not None
    assert inserted_failed.retry_count == 1

    # PROCESSING -> FAILED -> PROCESSING -> FAILED preserves and increments retry_count.
    await update_task_status(
        session_manager, user_id, 602, task_type, "page_p1", ProcessingStatus.PROCESSING
    )
    processing_1 = await get_task(session_manager, user_id, 602, task_type, "page_p1")
    assert processing_1 is not None
    assert processing_1.retry_count == 0

    await update_task_status(
        session_manager,
        user_id,
        602,
        task_type,
        "page_p1",
        ProcessingStatus.FAILED,
        error="fail 1",
    )
    failed_1 = await get_task(session_manager, user_id, 602, task_type, "page_p1")
    assert failed_1 is not None
    assert failed_1.retry_count == 1

    await update_task_status(
        session_manager, user_id, 602, task_type, "page_p1", ProcessingStatus.PROCESSING
    )
    processing_2 = await get_task(session_manager, user_id, 602, task_type, "page_p1")
    assert processing_2 is not None
    assert processing_2.status == ProcessingStatus.PROCESSING
    assert processing_2.retry_count == 1

    await update_task_status(
        session_manager,
        user_id,
        602,
        task_type,
        "page_p1",
        ProcessingStatus.FAILED,
        error="fail 2",
    )
    failed_2 = await get_task(session_manager, user_id, 602, task_type, "page_p1")
    assert failed_2 is not None
    assert failed_2.retry_count == 2

    # Transitioning to PENDING resets retry_count to 0.
    await update_task_status(
        session_manager, user_id, 602, task_type, "page_p1", ProcessingStatus.PENDING
    )
    pending = await get_task(session_manager, user_id, 602, task_type, "page_p1")
    assert pending is not None
    assert pending.retry_count == 0
