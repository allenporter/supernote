"""Tests for server-specific extension data models."""

from supernote.models.base import ProcessingStatus
from supernote.models.extended import (
    ApiKeyListResponseVO,
    ApiKeyVO,
    CreateApiKeyDTO,
    CreateApiKeyResponseVO,
    DigestHandwritingVO,
    DigestListRequestDTO,
    DigestListVO,
    DigestVO,
    EpubCreatorVO,
    EpubIdentifierVO,
    EpubNavItemVO,
    EpubSpineItemVO,
    FileProcessingStatusDTO,
    FileProcessingStatusVO,
    NoteLinkVO,
    NotePageMetadataVO,
    NoteTitleVO,
    OAuthGrantListResponseVO,
    OAuthGrantVO,
    PageTranscriptVO,
    RetrySystemTasksDTO,
    RetrySystemTasksVO,
    SearchResultVO,
    SystemTaskListVO,
    SystemTaskVO,
    WebAiModelsResponseVO,
    WebAiProviderModelsVO,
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
from supernote.models.summary import SummaryItem


def test_web_summary_list_models() -> None:
    req = WebSummaryListRequestDTO(file_id=772252421643567298)
    assert req.to_dict() == {"fileId": "772252421643567298"}
    assert WebSummaryListRequestDTO.from_dict({"fileId": "772252421643567298"}) == req
    assert WebSummaryListRequestDTO.from_dict(
        {"fileId": 42}
    ) == WebSummaryListRequestDTO(file_id=42)

    item = SummaryItem(id=1, file_id=42, content="Summary")
    vo = WebSummaryListVO(summary_do_list=[item], total_records=1)
    assert vo.to_dict() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "summaryDOList": [item.to_dict()],
        "totalRecords": 1,
    }


def test_digest_models() -> None:
    req = DigestListRequestDTO(
        file_id=772252421643567298, category_id="cat-uuid-1", limit=25, offset=5
    )
    assert req.to_dict() == {
        "fileId": "772252421643567298",
        "categoryId": "cat-uuid-1",
        "limit": 25,
        "offset": 5,
    }
    assert DigestListRequestDTO.from_dict(req.to_dict()) == req

    digest = DigestVO(
        id=42,
        unique_identifier="digest-uuid-1",
        category_id="cat-uuid-1",
        file_id=772252421643567298,
        name="Chapter 1",
        source_path="/Document/Book.pdf",
        author="Author",
        tags=["reading", "notes"],
        data_source="DEVICE",
        content="Highlighted passage",
        comment="Typed note",
        handwriting=DigestHandwritingVO(
            md5="abc123",
            transcript="Handwritten margin note",
            model_id="ocr-v1",
            update_time=1700000000000,
        ),
        creation_time=1699999000000,
        update_time=1700000000000,
    )
    vo = DigestListVO(digests=[digest], total=1, limit=25, offset=5)
    data = vo.to_dict()
    assert data["digests"] == [
        {
            "id": "42",
            "uniqueIdentifier": "digest-uuid-1",
            "categoryId": "cat-uuid-1",
            "fileId": "772252421643567298",
            "name": "Chapter 1",
            "sourcePath": "/Document/Book.pdf",
            "author": "Author",
            "tags": ["reading", "notes"],
            "dataSource": "DEVICE",
            "content": "Highlighted passage",
            "comment": "Typed note",
            "handwriting": {
                "md5": "abc123",
                "transcript": "Handwritten margin note",
                "modelId": "ocr-v1",
                "updateTime": 1700000000000,
            },
            "creationTime": 1699999000000,
            "updateTime": 1700000000000,
        }
    ]
    assert DigestListVO.from_dict(data) == vo


def test_system_task_models() -> None:
    task = SystemTaskVO(
        id=772252421643567001,
        file_id=772252421643567298,
        task_type="OCR",
        key="page_0",
        status=ProcessingStatus.COMPLETED,
        retry_count=0,
        update_time=123456,
        last_error=None,
        file_name="Weekly Review.note",
        page_index=2,
    )
    list_vo = SystemTaskListVO(
        tasks=[task],
        paused=False,
        queue_size=1,
        processing_file_ids=[772252421643567298],
    )
    data = list_vo.to_dict()
    assert data == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "tasks": [
            {
                "id": "772252421643567001",
                "fileId": "772252421643567298",
                "taskType": "OCR",
                "key": "page_0",
                "status": "COMPLETED",
                "retryCount": 0,
                "updateTime": 123456,
                "lastError": None,
                "fileName": "Weekly Review.note",
                "pageIndex": 2,
                "entityType": None,
                "entityId": None,
            }
        ],
        "paused": False,
        "queueSize": 1,
        "processingFileIds": ["772252421643567298"],
    }
    assert SystemTaskListVO.from_dict(data) == list_vo

    retry_dto = RetrySystemTasksDTO(file_id=772252421643567298)
    assert retry_dto.to_dict() == {"fileId": "772252421643567298"}
    assert RetrySystemTasksDTO.from_dict(retry_dto.to_dict()) == retry_dto

    retry_vo = RetrySystemTasksVO(retried_file_ids=[772252421643567298])
    assert retry_vo.to_dict() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "retriedFileIds": ["772252421643567298"],
    }
    assert RetrySystemTasksVO.from_dict(retry_vo.to_dict()) == retry_vo


def test_file_processing_status_models() -> None:
    req = FileProcessingStatusDTO(file_ids=[1, 772252421643567298])
    assert req.to_dict() == {"fileIds": ["1", "772252421643567298"]}
    assert FileProcessingStatusDTO.from_dict(req.to_dict()) == req

    vo = FileProcessingStatusVO(status_map={"1": ProcessingStatus.COMPLETED})
    assert vo.to_dict() == {
        "success": True,
        "statusMap": {"1": "COMPLETED"},
    }


def test_web_search_models() -> None:
    req = WebSearchRequestDTO(
        query="notes",
        top_n=3,
        name_filter="Daily",
        date_after="2023-10-01",
        date_before="2023-10-31",
    )
    assert req.to_dict() == {
        "query": "notes",
        "topN": 3,
        "nameFilter": "Daily",
        "dateAfter": "2023-10-01",
        "dateBefore": "2023-10-31",
    }

    res = SearchResultVO(
        file_id=772252421643567298,
        file_name="Daily.note",
        page_index=0,
        page_id="P20231027120000abc",
        score=0.95,
        text_preview="Hello world",
        date="2023-10-27",
    )
    vo = WebSearchResponseVO(results=[res])
    data = vo.to_dict()
    assert data == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "results": [
            {
                "fileId": "772252421643567298",
                "fileName": "Daily.note",
                "pageIndex": 0,
                "pageId": "P20231027120000abc",
                "score": 0.95,
                "textPreview": "Hello world",
                "date": "2023-10-27",
            }
        ],
    }
    assert WebSearchResponseVO.from_dict(data) == vo


def test_web_transcript_models() -> None:
    req = WebTranscriptRequestDTO(file_id=101, start_index=0, end_index=2)
    assert req.to_dict() == {
        "fileId": "101",
        "startIndex": 0,
        "endIndex": 2,
    }
    assert WebTranscriptRequestDTO.from_dict(req.to_dict()) == req

    page = PageTranscriptVO(
        page_index=0,
        page_id="P20231027120000abc",
        text="Page 1 text",
        date="2023-10-27",
    )
    assert page.to_dict() == {
        "pageIndex": 0,
        "pageId": "P20231027120000abc",
        "text": "Page 1 text",
        "date": "2023-10-27",
    }

    vo = WebTranscriptResponseVO(
        pages=[page],
        titles={"b094a9f71c442cf2a0544d737603b0dc": "Sprint goals"},
    )
    data = vo.to_dict()
    assert data == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "pages": [
            {
                "pageIndex": 0,
                "pageId": "P20231027120000abc",
                "text": "Page 1 text",
                "date": "2023-10-27",
            }
        ],
        "titles": {"b094a9f71c442cf2a0544d737603b0dc": "Sprint goals"},
    }
    parsed = WebTranscriptResponseVO.from_dict(data)
    assert parsed == vo


def test_api_key_models() -> None:
    dto = CreateApiKeyDTO(name="Obsidian Companion")
    assert dto.to_dict() == {"name": "Obsidian Companion", "expiresInDays": None}
    assert CreateApiKeyDTO.from_dict({"name": "Default Key"}).name == "Default Key"
    expiring_dto = CreateApiKeyDTO.from_dict(
        {"name": "Expiring Key", "expiresInDays": 30}
    )
    assert expiring_dto.expires_in_days == 30

    created_vo = CreateApiKeyResponseVO(
        id="abcdef1234567890",
        name="Obsidian Companion",
        key="sn_0123456789abcdef0123456789abcdef",
        created_at=1700000000,
        expires_at=1702592000,
    )
    assert created_vo.to_dict() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "id": "abcdef1234567890",
        "name": "Obsidian Companion",
        "key": "sn_0123456789abcdef0123456789abcdef",
        "createdAt": 1700000000,
        "expiresAt": 1702592000,
    }
    assert CreateApiKeyResponseVO.from_dict(created_vo.to_dict()) == created_vo

    key_vo = ApiKeyVO(
        id="abcdef1234567890",
        name="Obsidian Companion",
        key_prefix="sn_01234567...",
        created_at=1700000000,
        last_used_at=1700000500,
        expires_at=1702592000,
    )
    list_vo = ApiKeyListResponseVO(keys=[key_vo])
    assert list_vo.to_dict() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "keys": [
            {
                "id": "abcdef1234567890",
                "name": "Obsidian Companion",
                "keyPrefix": "sn_01234567...",
                "createdAt": 1700000000,
                "lastUsedAt": 1700000500,
                "expiresAt": 1702592000,
            }
        ],
    }
    assert ApiKeyListResponseVO.from_dict(list_vo.to_dict()) == list_vo


def test_oauth_grant_models() -> None:
    grant_vo = OAuthGrantVO(
        id="0a1b2c3d4e5f6a7b",
        client_id="https://client.example.com/",
        scopes=["supernote:all"],
        created_at=1700000000,
        expires_at=1702592000,
        last_used_at=1700000500,
    )
    list_vo = OAuthGrantListResponseVO(grants=[grant_vo])
    assert list_vo.to_dict() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "grants": [
            {
                "id": "0a1b2c3d4e5f6a7b",
                "clientId": "https://client.example.com/",
                "scopes": ["supernote:all"],
                "createdAt": 1700000000,
                "expiresAt": 1702592000,
                "lastUsedAt": 1700000500,
            }
        ],
    }
    assert OAuthGrantListResponseVO.from_dict(list_vo.to_dict()) == list_vo


def test_web_note_cover_models() -> None:
    req = WebNoteCoverRequestDTO(file_id=9101)
    assert req.to_dict() == {"fileId": "9101"}
    assert WebNoteCoverRequestDTO.from_dict({"fileId": "9101"}) == req
    assert WebNoteCoverRequestDTO.from_dict({"fileId": 9101}) == req

    vo = WebNoteCoverVO(url="https://example.com/api/oss/png/9101/0")
    data = vo.to_dict()
    assert data == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "url": "https://example.com/api/oss/png/9101/0",
    }
    assert WebNoteCoverVO.from_dict(data) == vo


def test_web_ai_status_model() -> None:
    default_vo = WebAiStatusVO()
    assert default_vo.to_dict() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "hasApiKey": False,
        "ocrEnabled": False,
        "ocrModel": None,
        "summaryEnabled": False,
        "summaryModel": None,
        "vectorSearchEnabled": False,
        "embeddingModel": None,
        "textEnabled": False,
        "textModel": None,
        "model": None,
    }
    assert WebAiStatusVO.from_dict(default_vo.to_dict()) == default_vo

    vo = WebAiStatusVO(
        has_api_key=True,
        ocr_enabled=True,
        ocr_model="apple-vision",
        summary_enabled=True,
        summary_model="gemini-2.5-flash",
        vector_search_enabled=False,
        embedding_model=None,
        text_enabled=True,
        text_model="gemini-2.5-pro",
        model="apple-vision",
    )
    data = vo.to_dict()
    assert data == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "hasApiKey": True,
        "ocrEnabled": True,
        "ocrModel": "apple-vision",
        "summaryEnabled": True,
        "summaryModel": "gemini-2.5-flash",
        "vectorSearchEnabled": False,
        "embeddingModel": None,
        "textEnabled": True,
        "textModel": "gemini-2.5-pro",
        "model": "apple-vision",
    }
    assert WebAiStatusVO.from_dict(data) == vo


def test_web_note_metadata_models() -> None:
    snowflake_id = 772252421643567298
    target_snowflake_id = 772252421643567999
    req = WebNoteMetadataRequestDTO(file_id=snowflake_id)
    assert req.to_dict() == {"fileId": str(snowflake_id)}
    assert WebNoteMetadataRequestDTO.from_dict({"fileId": str(snowflake_id)}) == req
    assert WebNoteMetadataRequestDTO.from_dict({"fileId": snowflake_id}) == req

    vo = WebNoteMetadataVO(
        file_id=snowflake_id,
        equipment="N5",
        total_pages=2,
        keywords={"Sprint": [0, 1]},
        titles=[
            NoteTitleVO(
                page_index=0,
                level=2,
                style="1157254",
                rect=[480, 691, 582, 178],
                bitmap_md5="b094a9f71c442cf2a0544d737603b0dc",
                image_url="https://host/api/oss/title/1/abc?signature=x",
            )
        ],
        links=[
            NoteLinkVO(
                page_index=1,
                link_type="page",
                target="/Note/Target.note",
                target_file_id=target_snowflake_id,
                target_page_index=2,
            )
        ],
        pages=[
            NotePageMetadataVO(
                page_index=0,
                page_id="P20261101120000abc",
                date="2026-11-01",
                style="5mm_dots",
                is_blank=False,
                has_five_star=True,
                keywords=["Sprint"],
            )
        ],
    )
    data = vo.to_dict()
    assert data == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "fileId": str(snowflake_id),
        "equipment": "N5",
        "totalPages": 2,
        "keywords": {"Sprint": [0, 1]},
        "titles": [
            {
                "pageIndex": 0,
                "level": 2,
                "style": "1157254",
                "rect": [480, 691, 582, 178],
                "bitmapMd5": "b094a9f71c442cf2a0544d737603b0dc",
                "imageUrl": "https://host/api/oss/title/1/abc?signature=x",
            }
        ],
        "links": [
            {
                "pageIndex": 1,
                "linkType": "page",
                "target": "/Note/Target.note",
                "targetFileId": str(target_snowflake_id),
                "targetPageIndex": 2,
            }
        ],
        "pages": [
            {
                "pageIndex": 0,
                "pageId": "P20261101120000abc",
                "date": "2026-11-01",
                "style": "5mm_dots",
                "isBlank": False,
                "hasFiveStar": True,
                "keywords": ["Sprint"],
                "documentPage": None,
            }
        ],
    }
    assert WebNoteMetadataVO.from_dict(data) == vo


def test_web_epub_metadata_models() -> None:
    req = WebEpubMetadataRequestDTO(file_id=9301)
    assert req.to_dict() == {"fileId": "9301"}
    assert WebEpubMetadataRequestDTO.from_dict({"fileId": 9301}) == req

    vo = WebEpubMetadataVO(
        file_id=9301,
        title="Book",
        creators=[EpubCreatorVO(name="Ann Author", role="aut", file_as="Author, Ann")],
        identifiers=[EpubIdentifierVO(value="9780000000000", scheme="ISBN")],
        unique_identifier="9780000000000",
        series="Saga",
        series_index=2.0,
        cover_href="images/cover.jpg",
        page_progression_direction="ltr",
        spine=[EpubSpineItemVO(spine_index=0, href="a.html", text_length=4)],
        page_list=[EpubNavItemVO(title="1", href="a.html#p1", spine_index=0)],
        landmarks=[EpubNavItemVO(title="Start", href="a.html", type="bodymatter")],
    )
    data = vo.to_dict()
    assert data["fileId"] == "9301"
    assert data["creators"] == [
        {"name": "Ann Author", "role": "aut", "fileAs": "Author, Ann"}
    ]
    assert data["pageList"] == [
        {"title": "1", "href": "a.html#p1", "spineIndex": 0, "level": 0, "type": None}
    ]
    assert {"uniqueIdentifier", "seriesIndex", "coverHref"} <= data.keys()
    assert data["pageProgressionDirection"] == "ltr"
    assert WebEpubMetadataVO.from_dict(data) == vo


def test_web_ai_models_response_vo() -> None:
    vo = WebAiModelsResponseVO(
        providers=[
            WebAiProviderModelsVO(
                name="local",
                provider_type="openai",
                capabilities=["ocr", "summary", "embedding", "text"],
                models=["llama3", "qwen2.5-vl"],
            ),
            WebAiProviderModelsVO(
                name="gemini",
                provider_type="gemini",
                capabilities=["ocr", "summary", "embedding", "text"],
                models=[],
                default_models={"ocr": "gemini-3.5-flash-lite"},
                error="Timed out after 10s listing models",
            ),
        ]
    )
    data = vo.to_dict()
    assert data == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "providers": [
            {
                "name": "local",
                "providerType": "openai",
                "capabilities": ["ocr", "summary", "embedding", "text"],
                "models": ["llama3", "qwen2.5-vl"],
                "defaultModels": {},
                "error": None,
            },
            {
                "name": "gemini",
                "providerType": "gemini",
                "capabilities": ["ocr", "summary", "embedding", "text"],
                "models": [],
                "defaultModels": {"ocr": "gemini-3.5-flash-lite"},
                "error": "Timed out after 10s listing models",
            },
        ],
    }
    assert WebAiModelsResponseVO.from_dict(data) == vo
