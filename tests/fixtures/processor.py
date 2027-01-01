"""Shared stub `ProcessorModule` implementations for processor tests."""

from supernote.models.base import TaskEntityType
from supernote.server.components.processor.base import ProcessorModule, TaskScope
from supernote.server.db.session import DatabaseSessionManager


class StubProcessorModule(ProcessorModule):
    """Configurable no-op/recording `ProcessorModule` for graph, recovery, query, and runner tests."""

    def __init__(
        self,
        task_type: str,
        *,
        name: str | None = None,
        scope: TaskScope = TaskScope.FILE,
        entity_type: TaskEntityType = TaskEntityType.FILE,
        depends_on: tuple[str, ...] = (),
        enabled: bool = True,
        supports_standalone_images: bool = True,
        supports_pdfs: bool = True,
        should_fail: bool = False,
        version: str | None = None,
    ) -> None:
        self._task_type = task_type
        self._name = name or f"Stub_{task_type}"
        self._scope = scope
        self._entity_type = entity_type
        self._depends_on = depends_on
        self._enabled = enabled
        self._supports_standalone_images = supports_standalone_images
        self._supports_pdfs = supports_pdfs
        self._should_fail = should_fail
        self._version = version
        self.calls: list[tuple[int, int | None, str | None]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def task_type(self) -> str:
        return self._task_type

    @property
    def scope(self) -> TaskScope:
        return self._scope

    @property
    def entity_type(self) -> TaskEntityType:
        return self._entity_type

    @property
    def depends_on(self) -> tuple[str, ...]:
        return self._depends_on

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def supports_standalone_images(self) -> bool:
        return self._supports_standalone_images

    @property
    def supports_pdfs(self) -> bool:
        return self._supports_pdfs

    @property
    def version(self) -> str | None:
        return self._version

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        self.calls.append((file_id, page_index, page_id))
        if self._should_fail:
            raise RuntimeError(f"{self.name} boom")
