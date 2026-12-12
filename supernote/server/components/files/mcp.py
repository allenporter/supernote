"""MCP tools for browsing cloud folders, uploading documents, and managing files on a Supernote device.

AI clients use these tools to inspect folders like `/INBOX` or `/DOCUMENT`,
create new folders, deliver reading material (Markdown, text, or binary PDFs
up to 10 MiB), and soft-delete files or folders to the recycle bin so connected
tablets stay in sync automatically.

Three upload tools are provided:

- `upload_document`: single-call upload for UTF-8 text/Markdown, either verbatim
  (`format="raw"`) or rendered into an e-ink `.epub`, A5 `.pdf`, or editable
  Supernote `.note` notebook (`format="epub"` / `"pdf"` / `"note"`).
- `upload_from_url`: server-side fetch of a public `https://` document URL
  (such as an arXiv PDF) directly into `/INBOX` or another cloud folder.
- `create_upload_url`: mints a short-lived, single-use `UrlSigner`-signed HTTP
  `PUT` URL for streaming binary files (such as PDFs or EPUBs) without passing
  file bytes through LLM tool-call arguments.

All mutations delegate to `FileService`, enforcing user isolation, storage
quotas, system-directory protection, and publishing domain events for
real-time device sync.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any, Literal

from mcp.server.mcpserver import Context

from supernote.models.base import ErrorCode, create_error_response
from supernote.server.components.mcp import (
    McpRegistrar,
    get_authenticated_actor,
    get_authenticated_user_id,
)
from supernote.server.core import ServerCore
from supernote.server.events import bind_event_provenance
from supernote.server.exceptions import (
    AccessDenied,
    FileAlreadyExists,
    FileConflict,
    FileNotFound,
    InvalidPath,
    QuotaExceeded,
    SupernoteError,
)
from supernote.server.keys import URL_SIGNER_KEY
from supernote.server.utils.url_signer import UrlSigner

from .fetch import (
    InvalidFetchUrlError,
    RemoteFetchError,
    RemoteResourceTooLargeError,
    fetch_public_url,
    infer_file_name,
    validate_fetch_url,
)
from .publish import (
    DEFAULT_PUBLISH_DIRECTORY,
    append_note_pages,
    upload_text_document,
)
from .upload import (
    MAX_UPLOAD_BYTES,
    UPLOAD_TICKET_PREFIX,
    UPLOAD_TOKEN_TTL_SECONDS,
    PresignedUploadTicket,
    commit_bytes_upload,
    serialize_file,
    validate_file_name,
    validate_md5_hex,
    validate_upload_target,
)

__all__ = ["MAX_INLINE_UPLOAD_BYTES", "async_setup_mcp"]

_AUTH_ERROR_MSG = "Authentication failed. Please set a valid token in meta."
MAX_INLINE_UPLOAD_BYTES = MAX_UPLOAD_BYTES


def _supernote_error_response(err: SupernoteError) -> dict[str, Any]:
    """Map a domain `SupernoteError` to a standardized MCP error response dictionary."""
    if isinstance(err, FileNotFound):
        code = ErrorCode.NOT_FOUND
    elif isinstance(err, InvalidPath):
        code = ErrorCode.BAD_REQUEST
    elif isinstance(err, (FileAlreadyExists, FileConflict)):
        code = ErrorCode.CONFLICT
    elif isinstance(err, QuotaExceeded):
        code = ErrorCode.QUOTA_EXCEEDED
    elif isinstance(err, AccessDenied):
        code = ErrorCode.FORBIDDEN
    else:
        code = ErrorCode.INTERNAL_ERROR
    return create_error_response(str(err), code).to_dict()


def _validate_folder_path(path: str) -> str | None:
    """Validate a VFS folder path, returning an error message if invalid."""
    if not path or not path.strip():
        return "path must be non-empty."
    if "\\" in path or "\x00" in path:
        return f"Invalid folder path {path!r}."
    stripped = path.strip("/")
    if not stripped:
        return "Cannot create root directory."
    for seg in stripped.split("/"):
        if not seg or seg != seg.strip() or seg in (".", ".."):
            return f"Invalid path segment in folder path {path!r}."
    return None


async def async_setup_mcp(core: ServerCore, registrar: McpRegistrar) -> None:
    """Register VFS browsing, management, and document upload tools onto `registrar`."""
    file_service = core.file_service
    user_service = core.user_service
    blob_storage = core.blob_storage
    coordination = core.coordination

    async def _resolve_authenticated_user() -> tuple[int, str] | None:
        if (user_id := get_authenticated_user_id()) is None:
            return None
        user_do = await user_service.get_user_by_id(user_id)
        if user_do is None or not user_do.is_active:
            return None
        return user_id, user_do.email

    async def list_files(
        ctx: Context,
        path: str = "/",
        recursive: bool = False,
    ) -> dict[str, Any]:
        """List files and folders in the authenticated user's Supernote cloud storage.

        Args:
            path: VFS folder path to list (default: `"/"`, e.g. `"/INBOX"`, `"/DOCUMENT"`).
            recursive: Include all nested descendants when True (default: False).
        """
        _ = ctx
        if (auth := await _resolve_authenticated_user()) is None:
            return create_error_response(
                _AUTH_ERROR_MSG, ErrorCode.UNAUTHORIZED
            ).to_dict()
        _, email = auth

        try:
            entities = await file_service.list_folder(email, path, recursive=recursive)
        except FileNotFound as err:
            return create_error_response(str(err), ErrorCode.NOT_FOUND).to_dict()
        except InvalidPath as err:
            return create_error_response(str(err), ErrorCode.BAD_REQUEST).to_dict()
        except SupernoteError as err:
            return create_error_response(str(err), ErrorCode.INTERNAL_ERROR).to_dict()

        return {
            "success": True,
            "path": path,
            "items": [serialize_file(e) for e in entities],
        }

    async def upload_document(
        ctx: Context,
        content: str,
        directory_path: str = DEFAULT_PUBLISH_DIRECTORY,
        file_name: str | None = None,
        format: str = "raw",
        title: str | None = None,
        author: str | None = None,
        overwrite: bool = False,
        cause_seq: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Upload text or Markdown to Supernote cloud storage (verbatim or rendered to EPUB/PDF/note).

        For binary files already on disk, use `create_upload_url`; for public
        PDF/EPUB URLs (such as arXiv), use `upload_from_url`.

        Args:
            content: UTF-8 text or Markdown content (up to 10 MiB raw, 2 MiB for EPUB/PDF,
                256 KiB for `.note`). Place `<!-- pagebreak -->` on its own line to insert
                an explicit page break in `epub`, `pdf`, or `note` (`---` renders as a
                horizontal rule in `epub`/`pdf` and as a page break in `note`).
            directory_path: Target folder path (default: `"/INBOX"`, e.g. `"/DOCUMENT"`, `"/NOTE"`).
            file_name: Target filename without path separators. Required for `format="raw"`;
                optional for `format="epub"` / `"pdf"` / `"note"` (derived from `title` when omitted).
            format: `"raw"` (default, saves UTF-8 verbatim), `"epub"` (reflowable e-ink EPUB),
                `"pdf"` (A5 e-ink PDF), or `"note"` (editable Supernote `.note` notebook with
                template on `BGLAYER` so you can handwrite on `MAINLAYER`).
            title: Document title for `epub`/`pdf`/`note` heading, metadata, and default filename.
            author: Optional author metadata embedded in rendered `epub`/`pdf` documents.
            overwrite: Replace an existing file with the same name when True (default: False).
            cause_seq: Optional causal domain event sequence ID for provenance tracking.
            reason: Optional human-readable reason for uploading the file.
        """
        _ = ctx
        if (auth := await _resolve_authenticated_user()) is None:
            return create_error_response(
                _AUTH_ERROR_MSG, ErrorCode.UNAUTHORIZED
            ).to_dict()
        _, email = auth

        try:
            result = await upload_text_document(
                file_service,
                blob_storage,
                email=email,
                content=content,
                directory_path=directory_path,
                file_name=file_name,
                format=format,
                title=title,
                author=author,
                overwrite=overwrite,
                cause_seq=cause_seq,
                reason=reason,
                max_raw_bytes=MAX_INLINE_UPLOAD_BYTES,
            )
        except ValueError as err:
            return create_error_response(str(err), ErrorCode.BAD_REQUEST).to_dict()
        except SupernoteError as err:
            return _supernote_error_response(err)

        payload: dict[str, Any] = {
            "success": True,
            "file": serialize_file(result.entity),
        }
        if result.format != "raw":
            payload["format"] = result.format
        if result.media_type is not None:
            payload["media_type"] = result.media_type
        return payload

    async def create_upload_url(
        ctx: Context,
        directory_path: str,
        file_name: str,
        expected_md5: str | None = None,
        expected_size: int | None = None,
        overwrite: bool = False,
        cause_seq: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Mint a single-use presigned HTTP `PUT` URL for raw binary document uploads.

        Send the raw file bytes directly with HTTP `PUT` (e.g.
        `curl -X PUT --data-binary @paper.pdf "<upload_url>"`) without any extra
        auth headers. On success, the HTTP `PUT` commits the file directly to VFS,
        triggers device sync, and returns `{"success": true, "file": {...}}`.

        Args:
            directory_path: Existing target folder path (e.g. `"/INBOX"`, `"/DOCUMENT"`).
            file_name: Target filename without path separators (e.g. `"paper.pdf"`).
            expected_md5: Optional 32-char hex MD5 digest verified before committing.
            expected_size: Optional exact byte length (`0..10485760`) verified before committing.
            overwrite: Replace an existing file with the same name when True (default: False).
            cause_seq: Optional causal domain event sequence ID for provenance tracking.
            reason: Optional human-readable reason for uploading the file.
        """
        _ = ctx
        if (auth := await _resolve_authenticated_user()) is None:
            return create_error_response(
                _AUTH_ERROR_MSG, ErrorCode.UNAUTHORIZED
            ).to_dict()
        user_id, email = auth

        if err_msg := validate_file_name(file_name):
            return create_error_response(err_msg, ErrorCode.BAD_REQUEST).to_dict()

        normalized_md5, md5_err = validate_md5_hex(expected_md5)
        if md5_err is not None:
            return create_error_response(md5_err, ErrorCode.BAD_REQUEST).to_dict()

        if expected_size is not None:
            if isinstance(expected_size, bool) or expected_size < 0:
                return create_error_response(
                    "expected_size must be a non-negative integer.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict()
            if expected_size > MAX_UPLOAD_BYTES:
                return create_error_response(
                    f"expected_size exceeds {MAX_UPLOAD_BYTES} bytes limit.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict()

        try:
            dir_entity = await validate_upload_target(
                file_service, email, directory_path, file_name, overwrite=overwrite
            )
            if expected_size is not None and expected_size > 0:
                await file_service.check_upload_apply_web(
                    email, dir_entity.id, file_name, expected_size
                )
        except SupernoteError as err:
            return _supernote_error_response(err)

        upload_id = uuid.uuid4().hex
        expires_at = (
            datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(seconds=UPLOAD_TOKEN_TTL_SECONDS)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        ticket = PresignedUploadTicket(
            user_id=user_id,
            email=email,
            directory_id=dir_entity.id,
            file_name=file_name,
            actor=get_authenticated_actor(),
            expected_md5=normalized_md5,
            expected_size=expected_size,
            overwrite=overwrite,
            cause_seq=cause_seq,
            reason=reason,
        )
        await coordination.set_value(
            f"{UPLOAD_TICKET_PREFIX}{upload_id}",
            str(ticket.to_json()),
            ttl=UPLOAD_TOKEN_TTL_SECONDS,
        )

        url_signer: UrlSigner = core.app[URL_SIGNER_KEY]
        signed_path = await url_signer.sign(
            f"/api/extended/uploads/{upload_id}",
            user=email,
            expiration=datetime.timedelta(seconds=UPLOAD_TOKEN_TTL_SECONDS),
            single_use=True,
        )
        return {
            "success": True,
            "upload_url": f"{core.config.base_url}{signed_path}",
            "method": "PUT",
            "expires_at": expires_at,
            "max_bytes": MAX_UPLOAD_BYTES,
        }

    async def upload_from_url(
        ctx: Context,
        url: str,
        directory_path: str = "/INBOX",
        file_name: str | None = None,
        overwrite: bool = False,
        cause_seq: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Download a public HTTPS document URL directly into Supernote cloud storage and trigger device sync.

        Ideal for sending research papers (such as arXiv PDFs) or public EPUBs
        straight to `/INBOX` in a single tool call without passing file bytes
        through the model.

        Args:
            url: Public `https://` URL to download (up to 25 MiB, max 5 redirects).
            directory_path: Existing target folder path (default: `"/INBOX"`).
            file_name: Optional target filename without path separators. When omitted,
                inferred from `Content-Disposition`, the final URL path, and `Content-Type`.
            overwrite: Replace an existing file with the same name when True (default: False).
            cause_seq: Optional causal domain event sequence ID for provenance tracking.
            reason: Optional human-readable reason for uploading the file.
        """
        _ = ctx
        if (auth := await _resolve_authenticated_user()) is None:
            return create_error_response(
                _AUTH_ERROR_MSG, ErrorCode.UNAUTHORIZED
            ).to_dict()
        _, email = auth

        try:
            validate_fetch_url(url)
        except InvalidFetchUrlError as err:
            return create_error_response(str(err), ErrorCode.BAD_REQUEST).to_dict()

        if file_name is not None and (err_msg := validate_file_name(file_name)):
            return create_error_response(err_msg, ErrorCode.BAD_REQUEST).to_dict()

        try:
            dir_entity = await validate_upload_target(
                file_service, email, directory_path, file_name, overwrite=overwrite
            )
        except SupernoteError as err:
            return _supernote_error_response(err)

        try:
            fetched = await fetch_public_url(url)
        except (InvalidFetchUrlError, RemoteResourceTooLargeError) as err:
            return create_error_response(str(err), ErrorCode.BAD_REQUEST).to_dict()
        except RemoteFetchError as err:
            return create_error_response(str(err), ErrorCode.INTERNAL_ERROR).to_dict()

        resolved_name = file_name if file_name is not None else infer_file_name(fetched)
        if err_msg := validate_file_name(resolved_name):
            return create_error_response(err_msg, ErrorCode.BAD_REQUEST).to_dict()

        try:
            if file_name is None:
                dir_entity = await validate_upload_target(
                    file_service,
                    email,
                    directory_path,
                    resolved_name,
                    overwrite=overwrite,
                )
            entity = await commit_bytes_upload(
                file_service,
                blob_storage,
                email=email,
                directory_id=dir_entity.id,
                file_name=resolved_name,
                raw_bytes=fetched.data,
                overwrite=overwrite,
                cause_seq=cause_seq,
                reason=reason,
            )
        except SupernoteError as err:
            return _supernote_error_response(err)

        return {
            "success": True,
            "file": serialize_file(entity),
            "source_url": fetched.final_url,
            "content_type": fetched.content_type,
        }

    async def create_folder(
        ctx: Context,
        path: str,
        cause_seq: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Create a directory path in Supernote cloud storage (creating missing parent folders).

        Args:
            path: Target VFS directory path (e.g. `"/DOCUMENT/Research"`).
            cause_seq: Optional causal domain event sequence ID for provenance tracking.
            reason: Optional human-readable reason for creating the folder.
        """
        _ = ctx
        if (auth := await _resolve_authenticated_user()) is None:
            return create_error_response(
                _AUTH_ERROR_MSG, ErrorCode.UNAUTHORIZED
            ).to_dict()
        _, email = auth

        if err_msg := _validate_folder_path(path):
            return create_error_response(err_msg, ErrorCode.BAD_REQUEST).to_dict()

        try:
            with bind_event_provenance(cause_seq=cause_seq, reason=reason):
                entity = await file_service.create_directory(email, path)
        except InvalidPath as err:
            return create_error_response(str(err), ErrorCode.BAD_REQUEST).to_dict()
        except SupernoteError as err:
            return create_error_response(str(err), ErrorCode.INTERNAL_ERROR).to_dict()

        return {
            "success": True,
            "folder": serialize_file(entity),
        }

    async def delete_item(
        ctx: Context,
        file_id: str,
        cause_seq: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Move a file or folder to the recycle bin (soft delete) and trigger device sync.

        Protected Supernote system folders (such as `/INBOX`, `/DOCUMENT`, `/Note`)
        cannot be deleted.

        Args:
            file_id: Numeric VFS file or folder ID string (as returned by `list_files`).
            cause_seq: Optional causal domain event sequence ID for provenance tracking.
            reason: Optional human-readable reason for deleting the item.
        """
        _ = ctx
        if (auth := await _resolve_authenticated_user()) is None:
            return create_error_response(
                _AUTH_ERROR_MSG, ErrorCode.UNAUTHORIZED
            ).to_dict()
        _, email = auth

        try:
            parsed_id = int(file_id)
        except ValueError:
            return create_error_response(
                f"Invalid file_id {file_id!r}: must be a numeric ID string.",
                ErrorCode.BAD_REQUEST,
            ).to_dict()
        if parsed_id <= 0:
            return create_error_response(
                f"Invalid file_id {file_id!r}: must be a positive integer.",
                ErrorCode.BAD_REQUEST,
            ).to_dict()

        try:
            with bind_event_provenance(cause_seq=cause_seq, reason=reason):
                entity = await file_service.delete_item(email, parsed_id)
        except FileNotFound as err:
            return create_error_response(str(err), ErrorCode.NOT_FOUND).to_dict()
        except AccessDenied as err:
            return create_error_response(str(err), ErrorCode.FORBIDDEN).to_dict()
        except SupernoteError as err:
            return create_error_response(str(err), ErrorCode.INTERNAL_ERROR).to_dict()

        return {
            "success": True,
            "deleted": serialize_file(entity),
        }

    async def append_notebook_pages(
        ctx: Context,
        content: str,
        path: str | None = None,
        file_id: str | None = None,
        cause_seq: str | None = None,
        reason: str | None = None,
        background: Literal["white", "dots", "ruled", "grid", "match"] | None = None,
        style: Literal["stylized", "handwriting", "architect"] | None = None,
    ) -> dict[str, Any]:
        """Append Markdown-rendered page(s) to an existing cloud `.note` notebook.

        Preserves all existing pages, handwriting strokes (`TOTALPATH`), `PAGEID`s,
        real-time recognition data, titles, keywords, and links. Stylized pages
        leave `MAINLAYER` blank for stylus notes.
        Aborts with `CONFLICT` if the notebook is modified concurrently (e.g. by a
        tablet sync).

        Args:
            content: Markdown content to append (up to 256 KiB, max 50 pages). Place
                `<!-- pagebreak -->` (or `---` / `===`) on its own line for explicit
                page breaks.
            path: Full VFS path to an existing `.note` file (e.g. `"/NOTE/Daily.note"`).
                Provide exactly one of `path` or `file_id`.
            file_id: Numeric VFS file ID string (as returned by `list_notebooks` or
                `list_files`). Provide exactly one of `path` or `file_id`.
            cause_seq: Optional causal domain event sequence ID for provenance tracking.
            reason: Optional human-readable reason for appending pages.
            background: Paper for new pages. Defaults to white. Use `match` to
                reuse the last page's built-in template, with white as a fallback.
            style: Text rendering preset. Defaults to stylized.
        """
        _ = ctx
        if (auth := await _resolve_authenticated_user()) is None:
            return create_error_response(
                _AUTH_ERROR_MSG, ErrorCode.UNAUTHORIZED
            ).to_dict()
        _, email = auth

        parsed_id: int | None = None
        if file_id is not None:
            try:
                parsed_id = int(file_id)
            except ValueError:
                return create_error_response(
                    f"Invalid file_id {file_id!r}: must be a numeric ID string.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict()
            if parsed_id <= 0:
                return create_error_response(
                    f"Invalid file_id {file_id!r}: must be a positive integer.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict()

        try:
            result = await append_note_pages(
                file_service,
                blob_storage,
                email=email,
                content=content,
                file_id=parsed_id,
                path=path,
                background=background,
                style=style,
                cause_seq=cause_seq,
                reason=reason,
            )
        except ValueError as err:
            return create_error_response(str(err), ErrorCode.BAD_REQUEST).to_dict()
        except SupernoteError as err:
            return _supernote_error_response(err)

        return {
            "success": True,
            "file": serialize_file(result.entity),
            "pages_added": result.pages_added,
            "total_pages": result.total_pages,
        }

    registrar.add_tool(list_files)
    registrar.add_tool(upload_document)
    registrar.add_tool(append_notebook_pages)
    registrar.add_tool(upload_from_url)
    registrar.add_tool(create_upload_url)
    registrar.add_tool(create_folder)
    registrar.add_tool(delete_item)
