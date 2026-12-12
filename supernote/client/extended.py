"""Self-hosted server intelligence extension client (`ExtendedClient`).

This module provides `supernote.client.extended.ExtendedClient` for querying custom `/api/extended/*`
endpoints exposed by the self-hosted Supernote server, including hybrid semantic search (`search`),
OCR page transcripts (`get_transcript`), AI synthesis summaries (`list_summaries`), per-file
processing status (`get_processing_status`), and global task state (`list_system_tasks`). See
`supernote.models.extended`, `supernote.client`, and `supernote.guides.note_processing_design`.
"""

from typing import Any

from supernote.models.base import BaseResponse
from supernote.models.extended import (
    ApiKeyListResponseVO,
    AppendNotePagesRequestDTO,
    AppendNotePagesResponseVO,
    CreateApiKeyDTO,
    CreateApiKeyResponseVO,
    DigestListVO,
    FileProcessingStatusDTO,
    FileProcessingStatusVO,
    OAuthGrantListResponseVO,
    SystemTaskListVO,
    UploadDocumentRequestDTO,
    UploadDocumentResponseVO,
    WebAiModelsResponseVO,
    WebAiStatusVO,
    WebEpubMetadataRequestDTO,
    WebEpubMetadataVO,
    WebNoteCoverRequestDTO,
    WebNoteCoverVO,
    WebNoteMetadataRequestDTO,
    WebNoteMetadataVO,
    WebSearchRequestDTO,
    WebSearchResponseVO,
    WebSummaryListRequestDTO,
    WebSummaryListVO,
    WebTranscriptRequestDTO,
    WebTranscriptResponseVO,
)

from .client import Client


class ExtendedClient:
    """Client for Server Extension APIs."""

    def __init__(self, client: Client):
        """Initialize the extended client."""
        self._client = client

    async def list_summaries(self, file_id: int) -> WebSummaryListVO:
        """List summaries for a file (Extension).

        TODO: Deprecate once CLI and Web UI callers migrate to ``list_digests``.
        """
        dto = WebSummaryListRequestDTO(file_id=file_id)
        return await self._client.post_json(
            "/api/extended/file/summary/list", WebSummaryListVO, json=dto.to_dict()
        )

    async def list_digests(
        self,
        *,
        file_id: int | None = None,
        category_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> DigestListVO:
        """List self-contained Digests with inline handwriting OCR transcripts."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if file_id is not None:
            params["fileId"] = str(file_id)
        if category_id is not None:
            params["categoryId"] = category_id
        return await self._client.get_json(
            "/api/extended/digests", DigestListVO, params=params
        )

    async def search(
        self,
        query: str,
        top_n: int = 5,
        name_filter: str | None = None,
        date_after: str | None = None,
        date_before: str | None = None,
    ) -> WebSearchResponseVO:
        """Perform a semantic search across notebooks (Extension)."""
        dto = WebSearchRequestDTO(
            query=query,
            top_n=top_n,
            name_filter=name_filter,
            date_after=date_after,
            date_before=date_before,
        )
        return await self._client.post_json(
            "/api/extended/search", WebSearchResponseVO, json=dto.to_dict()
        )

    async def get_transcript(
        self,
        file_id: int,
        start_index: int | None = None,
        end_index: int | None = None,
    ) -> WebTranscriptResponseVO:
        """Retrieve a notebook transcript (Extension)."""
        dto = WebTranscriptRequestDTO(
            file_id=file_id,
            start_index=start_index,
            end_index=end_index,
        )
        return await self._client.post_json(
            "/api/extended/transcript", WebTranscriptResponseVO, json=dto.to_dict()
        )

    async def get_processing_status(
        self, file_ids: list[int]
    ) -> FileProcessingStatusVO:
        """Query processing status of files (Extension)."""
        dto = FileProcessingStatusDTO(file_ids=file_ids)
        return await self._client.post_json(
            "/api/extended/file/processing/status",
            FileProcessingStatusVO,
            json=dto.to_dict(),
        )

    async def list_system_tasks(self) -> SystemTaskListVO:
        """List recent system tasks (Extension)."""
        return await self._client.get_json(
            "/api/extended/system/tasks", SystemTaskListVO
        )

    async def list_api_keys(self) -> ApiKeyListResponseVO:
        """List active static Bearer API keys for the current user (Extension)."""
        return await self._client.get_json("/api/extended/keys", ApiKeyListResponseVO)

    async def create_api_key(
        self, name: str, expires_in_days: int | None = None
    ) -> CreateApiKeyResponseVO:
        """Create a new static Bearer API key (Extension)."""
        dto = CreateApiKeyDTO(name=name, expires_in_days=expires_in_days)
        return await self._client.post_json(
            "/api/extended/keys", CreateApiKeyResponseVO, json=dto.to_dict()
        )

    async def delete_api_key(self, key_id: str) -> BaseResponse:
        """Revoke an existing static Bearer API key (Extension)."""
        return await self._client.delete_json(
            f"/api/extended/keys/{key_id}", BaseResponse
        )

    async def list_oauth_grants(self) -> OAuthGrantListResponseVO:
        """List MCP OAuth clients the current user has authorized (Extension)."""
        return await self._client.get_json(
            "/api/extended/oauth/grants", OAuthGrantListResponseVO
        )

    async def revoke_oauth_grant(self, grant_id: str) -> BaseResponse:
        """Disconnect an authorized MCP OAuth client (Extension)."""
        return await self._client.delete_json(
            f"/api/extended/oauth/grants/{grant_id}", BaseResponse
        )

    async def get_ai_status(self) -> WebAiStatusVO:
        """Query server AI processing configuration and status (Extension)."""
        return await self._client.get_json("/api/extended/ai/status", WebAiStatusVO)

    async def get_ai_models(self) -> WebAiModelsResponseVO:
        """Discover available models across configured AI providers (Admin Extension)."""
        return await self._client.get_json(
            "/api/extended/ai/models", WebAiModelsResponseVO
        )

    async def get_note_cover(self, file_id: int) -> WebNoteCoverVO:
        """Retrieve a single-page cover preview URL for a notebook (Extension)."""
        dto = WebNoteCoverRequestDTO(file_id=file_id)
        return await self._client.post_json(
            "/api/extended/file/note/cover", WebNoteCoverVO, json=dto.to_dict()
        )

    async def get_epub_metadata(self, file_id: int) -> WebEpubMetadataVO:
        """Retrieve an EPUB's package metadata, spine and navigation (Extension)."""
        dto = WebEpubMetadataRequestDTO(file_id=file_id)
        return await self._client.post_json(
            "/api/extended/file/epub/metadata", WebEpubMetadataVO, json=dto.to_dict()
        )

    async def get_note_metadata(self, file_id: int) -> WebNoteMetadataVO:
        """Retrieve structured notebook and per-page metadata (Extension)."""
        dto = WebNoteMetadataRequestDTO(file_id=file_id)
        return await self._client.post_json(
            "/api/extended/file/note/metadata", WebNoteMetadataVO, json=dto.to_dict()
        )

    async def upload_document(
        self,
        content: str,
        *,
        directory_path: str = "/INBOX",
        file_name: str | None = None,
        format: str = "raw",
        title: str | None = None,
        author: str | None = None,
        overwrite: bool = False,
        cause_seq: str | None = None,
        reason: str | None = None,
        background: str | None = None,
        style: str | None = None,
    ) -> UploadDocumentResponseVO:
        """Upload UTF-8 text or Markdown (verbatim or rendered to EPUB, PDF, or `.note`)."""
        dto = UploadDocumentRequestDTO(
            content=content,
            directory_path=directory_path,
            file_name=file_name,
            format=format,
            title=title,
            author=author,
            overwrite=overwrite,
            cause_seq=cause_seq,
            reason=reason,
            background=background,
            style=style,
        )
        return await self._client.post_json(
            "/api/extended/files/upload",
            UploadDocumentResponseVO,
            json=dto.to_dict(),
        )

    async def append_notebook_pages(
        self,
        file_id: int,
        content: str,
        *,
        expected_md5: str | None = None,
        cause_seq: str | None = None,
        reason: str | None = None,
        background: str | None = None,
        style: str | None = None,
    ) -> AppendNotePagesResponseVO:
        """Append Markdown page(s) to an existing cloud `.note` notebook."""
        dto = AppendNotePagesRequestDTO(
            content=content,
            expected_md5=expected_md5,
            cause_seq=cause_seq,
            reason=reason,
            background=background,
            style=style,
        )
        return await self._client.post_json(
            f"/api/extended/files/{file_id}/pages",
            AppendNotePagesResponseVO,
            json=dto.to_dict(),
        )
