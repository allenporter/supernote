"""Shared text/Markdown upload and e-ink publishing pipeline for `FilesComponent`.

Supports uploading UTF-8 text verbatim (`format="raw"`) or rendering Markdown
into an e-ink `.epub`, A5 `.pdf`, or editable `.note` notebook via
`builder.build_document` on a worker thread (keeping the async event loop
responsive during PDF/PNG rendering), then committing the result into `/INBOX`
(or another target folder) via `commit_bytes_upload` so connected Supernote
tablets sync automatically.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from supernote.server.services.blob import BlobStorage
from supernote.server.services.file import FileEntity, FileService

from .builder import BuiltDocument, DocumentFormat, build_document, sanitize_filename
from .upload import (
    MAX_UPLOAD_BYTES,
    commit_bytes_upload,
    validate_file_name,
    validate_upload_target,
)

__all__ = [
    "DEFAULT_PUBLISH_DIRECTORY",
    "MAX_MARKDOWN_BYTES",
    "MAX_NOTE_MARKDOWN_BYTES",
    "UploadedDocumentResult",
    "parse_document_format",
    "publish_markdown_document",
    "upload_text_document",
]

DEFAULT_PUBLISH_DIRECTORY = "/INBOX"
MAX_MARKDOWN_BYTES = 2 * 1024 * 1024  # 2 MiB of Markdown text (EPUB/PDF)
MAX_NOTE_MARKDOWN_BYTES = 256 * 1024  # 256 KiB of Markdown text (.note raster pages)


@dataclass(frozen=True)
class UploadedDocumentResult:
    """Committed VFS file entity paired with output format metadata."""

    entity: FileEntity
    """Committed `FileEntity` in the user's VFS."""

    format: str
    """Effective output format (`"raw"`, `"epub"`, `"pdf"`, or `"note"`)."""

    media_type: str | None = None
    """MIME media type for rendered formats (`application/epub+zip`, `application/pdf`, or `application/octet-stream`)."""


def parse_document_format(fmt: str) -> DocumentFormat:
    """Parse and validate a requested rendered output format (`epub`, `pdf`, or `note`)."""
    cleaned = fmt.strip().lower()
    try:
        return DocumentFormat(cleaned)
    except ValueError as err:
        supported = ", ".join(f.value for f in DocumentFormat)
        raise ValueError(
            f"Unsupported format {fmt!r}: expected 'raw' or one of {supported}."
        ) from err


async def publish_markdown_document(
    file_service: FileService,
    blob_storage: BlobStorage,
    *,
    email: str,
    title: str,
    markdown: str,
    fmt: DocumentFormat = DocumentFormat.EPUB,
    author: str | None = None,
    directory_path: str = DEFAULT_PUBLISH_DIRECTORY,
    file_name: str | None = None,
    overwrite: bool = False,
    cause_seq: str | None = None,
    reason: str | None = None,
) -> tuple[FileEntity, BuiltDocument]:
    """Render Markdown into an e-ink `.epub`, `.pdf`, or `.note` and commit it to Supernote cloud storage."""
    cleaned_title = title.strip()
    if not cleaned_title:
        raise ValueError("title must be non-empty.")
    if not markdown or not markdown.strip():
        raise ValueError("content must be non-empty.")
    max_bytes = (
        MAX_NOTE_MARKDOWN_BYTES if fmt == DocumentFormat.NOTE else MAX_MARKDOWN_BYTES
    )
    if len(markdown.encode("utf-8")) > max_bytes:
        raise ValueError(f"content exceeds {max_bytes} bytes limit.")

    if file_name is not None:
        if err_msg := validate_file_name(file_name):
            raise ValueError(err_msg)
        resolved_name = file_name
        expected_ext = f".{fmt.value}"
        if not resolved_name.lower().endswith(expected_ext):
            resolved_name = f"{resolved_name}{expected_ext}"
    else:
        resolved_name = sanitize_filename(cleaned_title, fmt.value)

    if (
        directory_path.strip("/") == "INBOX"
        and await file_service.get_file_info(email, DEFAULT_PUBLISH_DIRECTORY) is None
    ):
        await file_service.create_directory(email, DEFAULT_PUBLISH_DIRECTORY)

    dir_entity = await validate_upload_target(
        file_service,
        email,
        directory_path,
        resolved_name,
        overwrite=overwrite,
    )

    doc = await asyncio.to_thread(
        build_document,
        cleaned_title,
        markdown,
        fmt=fmt,
        author=author,
    )
    entity = await commit_bytes_upload(
        file_service,
        blob_storage,
        email=email,
        directory_id=dir_entity.id,
        file_name=resolved_name,
        raw_bytes=doc.content,
        overwrite=overwrite,
        cause_seq=cause_seq,
        reason=reason,
    )
    return entity, doc


async def upload_text_document(
    file_service: FileService,
    blob_storage: BlobStorage,
    *,
    email: str,
    content: str,
    directory_path: str = DEFAULT_PUBLISH_DIRECTORY,
    file_name: str | None = None,
    format: str = "raw",
    title: str | None = None,
    author: str | None = None,
    overwrite: bool = False,
    cause_seq: str | None = None,
    reason: str | None = None,
    max_raw_bytes: int = MAX_UPLOAD_BYTES,
) -> UploadedDocumentResult:
    """Upload UTF-8 text verbatim (`format='raw'`) or rendered to e-ink EPUB/PDF/note."""
    cleaned_format = format.strip().lower()
    if cleaned_format != "raw":
        fmt = parse_document_format(cleaned_format)
        resolved_title = (
            title.strip()
            if title is not None and title.strip()
            else (file_name.rsplit(".", 1)[0].strip() if file_name else "")
        )
        entity, doc = await publish_markdown_document(
            file_service,
            blob_storage,
            email=email,
            title=resolved_title,
            markdown=content,
            fmt=fmt,
            author=author,
            directory_path=directory_path,
            file_name=file_name,
            overwrite=overwrite,
            cause_seq=cause_seq,
            reason=reason,
        )
        return UploadedDocumentResult(
            entity=entity,
            format=fmt.value,
            media_type=doc.media_type,
        )

    if file_name is None:
        raise ValueError("file_name is required when format='raw'.")
    if err_msg := validate_file_name(file_name):
        raise ValueError(err_msg)
    if len(content) > max_raw_bytes:
        raise ValueError(f"Upload exceeds {max_raw_bytes} bytes limit.")
    raw_bytes = content.encode("utf-8")
    if len(raw_bytes) > max_raw_bytes:
        raise ValueError(f"Upload exceeds {max_raw_bytes} bytes limit.")

    dir_entity = await validate_upload_target(
        file_service, email, directory_path, file_name, overwrite=overwrite
    )
    entity = await commit_bytes_upload(
        file_service,
        blob_storage,
        email=email,
        directory_id=dir_entity.id,
        file_name=file_name,
        raw_bytes=raw_bytes,
        overwrite=overwrite,
        cause_seq=cause_seq,
        reason=reason,
    )
    return UploadedDocumentResult(entity=entity, format="raw")
