"""Cloud file management over HTTP and MCP (`FilesComponent`).

Owns Web UI file browser, upload/download, and recycle bin routes
(`/api/file/*`, `/api/file/recycle/*`), hardware device sync routes
(`/api/file/2/*`, `/api/file/3/*`), signed local OSS transfer routes
(`/api/oss/*`), the `UrlSigner`-verified single-use binary upload endpoint
(`PUT /api/extended/uploads/{upload_id}`), text/Markdown document upload and
EPUB/PDF/note rendering (`POST /api/extended/files/upload`), and MCP tools
(`list_files`, `upload_document`, `upload_from_url`, `create_upload_url`,
`create_folder`, and `delete_item`).

Core file storage and VFS state live directly on `ServerCore.file_service`
(`FileService`) and `ServerCore.blob_storage` (`BlobStorage`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from supernote.server.core import ServerCore

__all__ = ["FilesComponent"]


class FilesComponent:
    """Vertical component exposing VFS browsing, management, and upload surfaces."""

    domain = "files"
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ("http", "mcp")

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """No-op setup; tools and routes delegate directly to core services."""

    async def async_start(self, core: ServerCore) -> None:
        """No-op start."""

    async def async_stop(self, core: ServerCore) -> None:
        """No-op stop."""
