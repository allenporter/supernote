"""Unit tests for shared wire models in `supernote.models.wiki`."""

from __future__ import annotations

import pytest

from supernote.models.wiki import (
    WikiCompileMode,
    WikiCompileResponseVO,
    WikiIndexEntryVO,
    WikiIndexResponseVO,
    WikiLintIssueDTO,
    WikiPageDTO,
    WikiRevisionDTO,
    WikiSourceRefDTO,
    WikiSourceType,
)


def test_wiki_source_ref_validation() -> None:
    ref = WikiSourceRefDTO.from_dict(
        {"source_type": "note_page", "source_key": "42:p1", "file_id": 42}
    )
    assert ref.source_type == "note_page"
    assert ref.source_key == "42:p1"
    assert ref.file_id == 42
    assert ref.is_source_deleted is False

    for bad in (
        {"source_type": "", "source_key": "1:p1"},
        {"source_type": "note_page", "source_key": "   "},
    ):
        with pytest.raises(ValueError):
            WikiSourceRefDTO.from_dict(bad)


def test_wiki_index_entry_projection_and_compile_vo_roundtrip() -> None:
    page = WikiPageDTO(
        page_id=1,
        slug="projects/alpha",
        title="Alpha",
        page_kind="project",
        summary="Summary",
        body_md="Long markdown body",
        claims=[],
        edit_policy="auto",
        last_author_kind="compiler",
        version=2,
        create_time=100,
        update_time=200,
    )
    index_vo = WikiIndexResponseVO(entries=[WikiIndexEntryVO.from_page(page)])
    d = index_vo.to_dict()
    assert d["success"] is True
    assert d["entries"] == [
        {
            "slug": "projects/alpha",
            "title": "Alpha",
            "page_kind": "project",
            "summary": "Summary",
            "version": 2,
            "update_time": 200,
        }
    ]

    compile_vo = WikiCompileResponseVO(
        mode=WikiCompileMode.INCREMENTAL,
        events_processed=0,
        pages_updated=0,
        skipped_policy_pages=0,
        lint_issues_open=0,
        status="idle",
    )
    roundtripped = WikiCompileResponseVO.from_dict(compile_vo.to_dict())
    assert roundtripped.mode is WikiCompileMode.INCREMENTAL
    assert roundtripped.events_processed == 0
    assert roundtripped.issues is None


def test_wiki_snowflake_ids_serialize_as_strings() -> None:
    """64-bit Snowflake IDs (> 2^53) serialize as strings and round-trip cleanly."""
    big_issue_id = 782333922527674381
    big_page_id = 782333922527674382
    big_target_page_id = 782333922527674383
    big_revision_id = 782333922527674384
    big_file_id = 782333922527674385
    assert big_issue_id > 2**53

    ref = WikiSourceRefDTO(
        source_type=WikiSourceType.NOTE_PAGE,
        source_key=f"{big_file_id}:p1",
        file_id=big_file_id,
    )
    ref_dict = ref.to_dict()
    assert ref_dict["file_id"] == str(big_file_id)
    assert WikiSourceRefDTO.from_dict(ref_dict).file_id == big_file_id

    ref_no_file = WikiSourceRefDTO(
        source_type=WikiSourceType.SCHEDULE_TASK,
        source_key="task-1",
    )
    assert ref_no_file.to_dict()["file_id"] is None

    page = WikiPageDTO(
        page_id=big_page_id,
        slug="projects/alpha",
        title="Alpha",
        page_kind="project",
        summary="Summary",
        body_md="Body",
        claims=[],
        edit_policy="auto",
        last_author_kind="compiler",
        version=1,
        create_time=100,
        update_time=200,
        source_refs=[ref],
    )
    page_dict = page.to_dict()
    assert page_dict["page_id"] == str(big_page_id)
    assert page_dict["source_refs"][0]["file_id"] == str(big_file_id)
    assert WikiPageDTO.from_dict(page_dict).page_id == big_page_id

    rev = WikiRevisionDTO(
        revision_id=big_revision_id,
        page_id=big_page_id,
        revision_no=1,
        title="Alpha",
        body_md="Body",
        claims=[],
        author_kind="compiler",
        author_ref=None,
        change_summary="Initial",
        source_event_seq=None,
        create_time=100,
    )
    rev_dict = rev.to_dict()
    assert rev_dict["revision_id"] == str(big_revision_id)
    assert rev_dict["page_id"] == str(big_page_id)
    rev_rt = WikiRevisionDTO.from_dict(rev_dict)
    assert rev_rt.revision_id == big_revision_id
    assert rev_rt.page_id == big_page_id

    issue = WikiLintIssueDTO(
        issue_id=big_issue_id,
        dedup_key="broken_link:projects/alpha:entities/missing",
        issue_type="broken_link",
        severity="warn",
        page_id=big_page_id,
        target_page_id=big_target_page_id,
        description="Broken link",
        proposal=None,
        status="open",
        create_time=100,
        update_time=200,
    )
    issue_dict = issue.to_dict()
    assert issue_dict["issue_id"] == str(big_issue_id)
    assert issue_dict["page_id"] == str(big_page_id)
    assert issue_dict["target_page_id"] == str(big_target_page_id)
    issue_rt = WikiLintIssueDTO.from_dict(issue_dict)
    assert issue_rt.issue_id == big_issue_id
    assert issue_rt.page_id == big_page_id
    assert issue_rt.target_page_id == big_target_page_id

    issue_nullable = WikiLintIssueDTO(
        issue_id=big_issue_id,
        dedup_key="orphan:projects/alpha",
        issue_type="orphan_page",
        severity="info",
        page_id=None,
        target_page_id=None,
        description="Orphan",
        proposal=None,
        status="open",
        create_time=100,
        update_time=200,
    )
    nullable_dict = issue_nullable.to_dict()
    assert nullable_dict["page_id"] is None
    assert nullable_dict["target_page_id"] is None
