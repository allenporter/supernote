"""Processor platform stage for idempotent Rapid Logging backfill (`TaskType.RAPID_LOG`).

`RapidLogModule` runs per page after `TaskType.OCR_EXTRACTION`. When `rapid_log`
is enabled on a server with already-OCR'd notebooks, `ProcessorService`
automatically discovers pages missing a `TaskType.RAPID_LOG` checkpoint and runs
`RapidLogService.backfill_page` to populate `f_rapid_log_diff` once without
emitting `rapid_log.diffs_recorded` domain events. Live page revisions continue
to be diffed and published inline via `NotePageTranscribedEvent`.
"""

from __future__ import annotations

import logging

from sqlalchemy import select

from supernote.models.base import TaskType
from supernote.server.components.processor import (
    ProcessorModule,
    ProcessorRegistrar,
    TaskScope,
)
from supernote.server.core import ServerCore
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.utils.note_content import get_page_content_by_id

from .service import RAPID_LOG_SERVICE_KEY, RapidLogService

logger = logging.getLogger(__name__)


class RapidLogModule(ProcessorModule):
    """Per-page processor module that silently backfills `f_rapid_log_diff` once per page."""

    def __init__(self, rapid_log_service: RapidLogService) -> None:
        self._rapid_log_service = rapid_log_service

    @property
    def name(self) -> str:
        return "RapidLogModule"

    @property
    def task_type(self) -> TaskType:
        return TaskType.RAPID_LOG

    @property
    def scope(self) -> TaskScope:
        return TaskScope.PAGE

    @property
    def depends_on(self) -> tuple[TaskType, ...]:
        return (TaskType.OCR_EXTRACTION,)

    async def run_if_needed(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        *,
        user_id: int,
    ) -> bool:
        if not page_id:
            return False

        if not await super().run_if_needed(
            file_id, session_manager, page_index, page_id, user_id=user_id
        ):
            return False

        async with session_manager.session() as session:
            content = await get_page_content_by_id(session, file_id, page_id)
            if not content or content.text_content is None:
                return False

        return True

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        if not page_id:
            return

        raw_user_id = kwargs.get("user_id")
        user_id = int(raw_user_id) if isinstance(raw_user_id, int) else None

        async with session_manager.session() as session:
            content = await get_page_content_by_id(session, file_id, page_id)
            if not content or content.is_blank:
                return
            if user_id is None:
                owner_id = await session.scalar(
                    select(UserFileDO.user_id).where(UserFileDO.id == file_id)
                )
                if owner_id is None:
                    return
                user_id = int(owner_id)
            saved_page_index = int(content.page_index)
            text_content = content.text_content

        rows = await self._rapid_log_service.backfill_page(
            user_id=user_id,
            file_id=file_id,
            page_id=page_id,
            page_index=saved_page_index,
            text_content=text_content,
        )
        if rows:
            logger.info(
                "Backfilled %d Rapid Log diff(s) for file %s page %s",
                len(rows),
                file_id,
                page_id,
            )


async def async_setup_processor(
    core: ServerCore,
    registrar: ProcessorRegistrar,
) -> None:
    """Register `RapidLogModule` with the `"processor"` platform."""
    registrar.register_module(
        RapidLogModule(rapid_log_service=core.app[RAPID_LOG_SERVICE_KEY])
    )
