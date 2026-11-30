"""SQLAlchemy 2.0 ORM data objects (`*DO`) representing the SQLite database schema.

| Module | ORM Models | Primary Service Consumer |
| :--- | :--- | :--- |
| `supernote.server.db.models.user` | `UserDO` (`users`) | `supernote.server.services.user.UserService` |
| `supernote.server.db.models.api_key` | `ApiKeyDO` (`api_keys`) | `supernote.server.services.user.UserService` |
| `supernote.server.db.models.oauth_grant` | `OAuthGrantDO` (`oauth_grants`) | `supernote.server.services.user.UserService` |
| `supernote.server.db.models.device` | `DeviceDO` (`devices`) | `supernote.server.services.user.UserService` |
| `supernote.server.db.models.login_record` | `LoginRecordDO` (`login_records`) | `supernote.server.services.user.UserService` |
| `supernote.server.db.models.file` | `UserFileDO` (`f_user_file`), `RecycleFileDO` (`f_recycle_file`) | `supernote.server.services.vfs.VirtualFileSystem` |
| `supernote.server.db.models.note_processing` | `NotePageContentDO` (`f_note_page_content`), `SystemTaskDO` (`f_system_task`) | `supernote.server.services.processor.ProcessorService` |
| `supernote.server.db.models.summary` | `SummaryDO` (`f_summary`), `SummaryTagDO` (`f_summary_tag`), `SummaryTranscriptDO` (`f_summary_transcript`) | `supernote.server.components.summary.service.SummaryService`, `supernote.server.components.transcript.service.TranscriptService` |
| `supernote.server.db.models.schedule` | `ScheduleTaskGroupDO` (`t_schedule_task_group`), `ScheduleTaskDO` (`t_schedule_task`) | `supernote.server.components.schedule.service.ScheduleService` |
| `supernote.server.db.models.event_log` | `UserEventDO` (`f_user_event`) | `supernote.server.components.events.service.EventLogService` |
| `supernote.server.db.models.rapid_log` | `RapidLogDiffDO` (`f_rapid_log_diff`) | `supernote.server.components.rapid_log.service.RapidLogService` |
| `supernote.server.db.models.kv` | `KeyValueDO` (`key_values`) | `supernote.server.services.coordination.SqliteCoordinationService` |
| `supernote.server.db.models.wiki` | `WikiPageDO` (`f_wiki_page`), `WikiRevisionDO` (`f_wiki_revision`), `WikiAliasDO` (`f_wiki_alias`), `WikiLinkDO` (`f_wiki_link`), `WikiSourceRefDO` (`f_wiki_source_ref`), `WikiCheckpointDO` (`f_wiki_checkpoint`), `WikiLintIssueDO` (`f_wiki_lint_issue`) | `supernote.server.components.wiki.service.WikiService` |

See `supernote.guides.schema_migration_guide` for Alembic migration conventions.
"""

from . import (
    api_key,
    device,
    event_log,
    file,
    kv,
    login_record,
    note_processing,
    oauth_grant,
    rapid_log,
    schedule,
    summary,
    user,
    wiki,
)

__all__ = [
    "api_key",
    "device",
    "event_log",
    "file",
    "kv",
    "login_record",
    "note_processing",
    "oauth_grant",
    "rapid_log",
    "schedule",
    "summary",
    "user",
    "wiki",
]
