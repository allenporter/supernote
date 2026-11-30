"""Unit tests for FileRecycleManager recycle bin and blob garbage collection."""

from sqlalchemy.ext.asyncio import AsyncSession

from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.blob import BlobStorage
from supernote.server.services.file_recycle import FileRecycleManager, RecycleEntity
from supernote.server.services.user import UserService


def test_recycle_entity_sort_time_returns_delete_time() -> None:
    """RecycleEntity.sort_time returns delete_time for recycle bin sorting."""
    entity = RecycleEntity(
        id=1, name="old.note", is_folder=False, size=128, delete_time=1700000000
    )
    assert entity.sort_time == 1700000000


async def test_blob_reference_provider_protects_and_unregisters_idempotently(
    blob_storage: BlobStorage,
    user_service: UserService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Registered providers protect referenced blobs during GC until unregistered."""
    manager = FileRecycleManager(
        blob_storage=blob_storage,
        user_service=user_service,
        session_manager=session_manager,
    )
    await blob_storage.put(USER_DATA_BUCKET, "protected_blob", b"keep")
    await blob_storage.put(USER_DATA_BUCKET, "orphan_blob", b"drop")

    async def _provider(session: AsyncSession, candidates: set[str]) -> set[str]:
        return candidates & {"protected_blob"}

    unregister = manager.register_blob_reference_provider(_provider)
    # Duplicate registration is ignored
    manager.register_blob_reference_provider(_provider)

    await manager.cleanup_unreferenced_blobs({"protected_blob", "orphan_blob", ""})
    assert await blob_storage.exists(USER_DATA_BUCKET, "protected_blob") is True
    assert await blob_storage.exists(USER_DATA_BUCKET, "orphan_blob") is False

    # Unregister is idempotent; subsequent GC deletes the formerly protected blob
    unregister()
    unregister()
    await manager.cleanup_unreferenced_blobs({"protected_blob"})
    assert await blob_storage.exists(USER_DATA_BUCKET, "protected_blob") is False


async def test_cleanup_unreferenced_blobs_ignores_missing_blob(
    blob_storage: BlobStorage,
    user_service: UserService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Deleting an already-missing candidate blob logs a warning without raising."""
    manager = FileRecycleManager(
        blob_storage=blob_storage,
        user_service=user_service,
        session_manager=session_manager,
    )
    await manager.cleanup_unreferenced_blobs({"nonexistent_blob_key"})
