"""Tests for `supernote.server.ai.prompts`."""

from __future__ import annotations

import json
from pathlib import Path

from supernote.server.ai.prompts import (
    PageMetadata,
    format_image_ocr_prompt,
    format_ocr_prompt,
    format_page_metadata,
    format_summary_prompt,
    format_title_ocr_prompt,
    get_summary_json_schema,
    render_prompt_template,
    sanitize_xml_tags,
)
from supernote.server.utils.prompt_loader import PromptLoader


def test_format_ocr_prompt_with_inferred_date(tmp_path: Path) -> None:
    journal_dir = tmp_path / "ocr" / "journal"
    journal_dir.mkdir(parents=True)
    (journal_dir / "prompt.md").write_text("Transcribe this page.", encoding="utf-8")

    page_metadata = PageMetadata(
        file_name="Class/History/Journal.note",
        page_index=0,
        page_id="P20231027123456",
        notebook_create_time=None,
    )
    loader = PromptLoader(tmp_path)

    prompt = format_ocr_prompt(page_metadata, prompt_loader=loader)

    assert "--- Page 1 ---" in prompt
    assert 'Notebook Filename: "Class/History/Journal.note"' in prompt
    assert prompt.count("Notebook Filename:") == 1
    assert "Page ID: P20231027123456" in prompt
    assert "Page Date (Inferred): 2023-10-27" in prompt
    assert "Transcribe this page." in prompt


def test_format_ocr_prompt_with_vocabulary(tmp_path: Path) -> None:
    ocr_dir = tmp_path / "ocr" / "common"
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "prompt.md").write_text("Transcribe this page.", encoding="utf-8")
    page_metadata = PageMetadata(
        file_name="Plan.note",
        page_index=0,
        page_id="P1",
        notebook_create_time=None,
    )
    loader = PromptLoader(tmp_path)

    plain = format_ocr_prompt(page_metadata, prompt_loader=loader)
    assert "may appear in the text" not in plain

    prompt = format_ocr_prompt(
        page_metadata, vocabulary=["Lovelace", "ks-tilt"], prompt_loader=loader
    )
    assert prompt.startswith(plain)
    assert "may appear in the text" in prompt
    assert prompt.endswith(": Lovelace, ks-tilt")


def test_format_summary_prompt_and_schema(tmp_path: Path) -> None:
    daily_dir = tmp_path / "summary" / "daily"
    daily_dir.mkdir(parents=True)
    (daily_dir / "prompt.md").write_text(
        "Summarize the bullet journal.", encoding="utf-8"
    )
    loader = PromptLoader(tmp_path)

    prompt = format_summary_prompt(
        "Page 1 content",
        custom_type="daily",
        prompt_loader=loader,
    )

    assert "Summarize the bullet journal." in prompt
    assert "NOTE FILE PATH" not in prompt
    assert "TRANSCRIPT:\nPage 1 content" in prompt

    schema = get_summary_json_schema()
    assert schema["type"] == "object"
    assert "segments" in schema["properties"]


def test_format_ocr_prompt_routes_by_page_style_when_filename_has_no_custom_prompt(
    tmp_path: Path,
) -> None:
    """Verify page_style_basis selects a custom OCR prompt when file_name_basis has none."""
    daily_dir = tmp_path / "ocr" / "daily"
    daily_dir.mkdir(parents=True)
    (daily_dir / "prompt.md").write_text(
        "Daily template instructions.", encoding="utf-8"
    )
    loader = PromptLoader(tmp_path)

    page_metadata = PageMetadata(
        file_name="2026_BuJo.note",
        page_index=0,
        page_id="P20260301090000",
        notebook_create_time=None,
        page_style="user_Daily_a5x2",
        keywords=["Project Alpha", "Dr. Patel"],
    )

    prompt = format_ocr_prompt(page_metadata, prompt_loader=loader)

    assert "Daily template instructions." in prompt
    assert "Page Keywords: Project Alpha, Dr. Patel" in prompt


def test_format_ocr_prompt_prefers_filename_prompt_over_page_style(
    tmp_path: Path,
) -> None:
    """Verify file_name_basis takes precedence over page_style_basis when both have custom prompts."""
    for name, text in (
        ("daily", "Daily prompt from filename."),
        ("weekly", "Weekly prompt from page_style."),
    ):
        d = tmp_path / "ocr" / name
        d.mkdir(parents=True)
        (d / "prompt.md").write_text(text, encoding="utf-8")
    loader = PromptLoader(tmp_path)

    page_metadata = PageMetadata(
        file_name="Daily.note",
        page_index=0,
        page_id="P20260301090000",
        notebook_create_time=None,
        page_style="user_Weekly",
    )

    prompt = format_ocr_prompt(page_metadata, prompt_loader=loader)

    assert "Daily prompt from filename." in prompt
    assert "Weekly prompt from page_style." not in prompt


def test_format_ocr_prompt_vocabulary_skips_the_pages_own_keywords(
    tmp_path: Path,
) -> None:
    ocr_dir = tmp_path / "ocr" / "common"
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "prompt.md").write_text("Transcribe this page.", encoding="utf-8")
    loader = PromptLoader(tmp_path)
    page_metadata = PageMetadata(
        file_name="Plan.note",
        page_index=0,
        page_id="P1",
        notebook_create_time=None,
        keywords=["Lovelace"],
    )

    prompt = format_ocr_prompt(
        page_metadata, vocabulary=["lovelace", "Babbage"], prompt_loader=loader
    )
    assert prompt.endswith(": Babbage")

    only_own = format_ocr_prompt(
        page_metadata, vocabulary=["Lovelace"], prompt_loader=loader
    )
    assert "may appear in the text" not in only_own


def test_format_image_ocr_prompt_excludes_rapid_logging_legend() -> None:
    prompt = format_image_ocr_prompt("whiteboard.jpg")
    assert 'Image Filename: "whiteboard.jpg"' in prompt
    assert "Visual Scene / Photo Summary" in prompt
    assert "Rapid Logging" not in prompt

    fallback = format_image_ocr_prompt()
    assert "Image Filename: image\n\n" in fallback


def test_nested_path_header_is_single_quoted_and_never_unescaped(
    tmp_path: Path,
) -> None:
    """A path carrying quotes or newlines stays on one JSON-quoted header line."""
    ocr_dir = tmp_path / "ocr" / "common"
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "prompt.md").write_text("Transcribe this page.", encoding="utf-8")
    loader = PromptLoader(tmp_path)

    prompt = format_ocr_prompt(
        PageMetadata(
            file_name='Work/"Draft"\nNotes.note',
            page_index=0,
            page_id="P1",
            notebook_create_time=None,
        ),
        prompt_loader=loader,
    )

    header_line = next(
        line for line in prompt.splitlines() if line.startswith("Notebook Filename:")
    )
    assert header_line == 'Notebook Filename: "Work/\\"Draft\\"\\nNotes.note"'
    assert json.loads(header_line.removeprefix("Notebook Filename: ")) == (
        'Work/"Draft"\nNotes.note'
    )


def test_missing_path_omits_the_filename_header(tmp_path: Path) -> None:
    ocr_dir = tmp_path / "ocr" / "common"
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "prompt.md").write_text("Transcribe this page.", encoding="utf-8")
    loader = PromptLoader(tmp_path)

    prompt = format_ocr_prompt(
        PageMetadata(
            file_name=None, page_index=0, page_id="P1", notebook_create_time=None
        ),
        prompt_loader=loader,
    )

    assert "Notebook Filename:" not in prompt
    assert "Transcribe this page." in prompt


def test_path_routed_filename_still_selects_custom_prompt_by_basename(
    tmp_path: Path,
) -> None:
    """Parent folders disambiguate the header but never change custom-prompt routing."""
    daily_dir = tmp_path / "ocr" / "daily"
    daily_dir.mkdir(parents=True)
    (daily_dir / "prompt.md").write_text(
        "Daily prompt from basename.", encoding="utf-8"
    )
    loader = PromptLoader(tmp_path)

    page_metadata = PageMetadata(
        file_name="Work/Projects/Daily.note",
        page_index=0,
        page_id="P1",
        notebook_create_time=None,
    )
    assert page_metadata.file_name_basis == "daily"

    prompt = format_ocr_prompt(page_metadata, prompt_loader=loader)

    assert 'Notebook Filename: "Work/Projects/Daily.note"' in prompt
    assert "Daily prompt from basename." in prompt


def test_builtin_summary_prompt_carries_notebook_path_guidance() -> None:
    """Path guidance rides in the built-in summary guidelines; paths arrive via headers."""
    prompt = format_summary_prompt("Reviewed it and wrote down a few questions.")

    assert (
        "A notebook path may appear in the transcript header as organizational context"
        in prompt
    )
    assert "never present path contents as notes" in prompt


def test_builtin_ocr_prompt_marks_visual_emphasis() -> None:
    page_metadata = PageMetadata(
        file_name="Journal.note",
        page_index=0,
        page_id="P1",
        notebook_create_time=None,
    )

    prompt = format_ocr_prompt(page_metadata)

    assert "grey marker" in prompt
    assert "noticeably thicker pen" in prompt.casefold()
    assert "transcribe it as `**important text**`" in prompt
    assert (
        "If a word or phrase is visibly underlined, transcribe it as "
        "`**important text**`"
    ) in prompt
    assert "crossed-out text uses the strikethrough rule" in prompt


def test_builtin_summary_prompt_prioritizes_ocr_emphasis() -> None:
    prompt = format_summary_prompt("**important decision** and **deadline**")

    assert "`**text**` marks writing emphasized with a grey highlighter" in prompt
    assert "or underline" in prompt
    assert "do not discard them as routine noise" in prompt


def test_format_ocr_prompt_custom_type_pdf_routes_to_pdf_context() -> None:
    """An explicit `custom_type="pdf"` selects the pdf category (the transcript call site's routing)."""
    page_metadata = PageMetadata(
        file_name="document.pdf",
        page_index=0,
        page_id="pdf1",
        notebook_create_time=None,
    )

    prompt = format_ocr_prompt(page_metadata, custom_type="pdf")

    assert "Annotated PDF Transcription Context" in prompt
    # The shared common legend is still included for the emphasis rules.
    assert "Handwritten Emphasis" in prompt


def test_format_ocr_prompt_pdf_filename_uses_generic_routing_without_custom_type() -> (
    None
):
    """Without a custom type, a PDF filename falls back to the default OCR prompt."""
    page_metadata = PageMetadata(
        file_name="document.pdf",
        page_index=0,
        page_id="pdf1",
        notebook_create_time=None,
    )

    prompt = format_ocr_prompt(page_metadata)

    assert "Annotated PDF Transcription Context" not in prompt


def test_format_summary_prompt_pdf_type_uses_pdf_guidance() -> None:
    prompt = format_summary_prompt("Page content", custom_type="pdf")

    assert "Annotated PDF Summary" in prompt
    assert "summarizing the reader's annotations of a document" in prompt
    assert "DO NOT produce a generic abstract" in prompt


def test_format_title_ocr_prompt() -> None:
    with_name = format_title_ocr_prompt("Class/History/Journal.note")
    assert 'Notebook Filename: "Class/History/Journal.note"' in with_name
    assert with_name.count("Notebook Filename:") == 1
    assert "Notebook Heading Transcription Instruction" in with_name
    assert "Single-Line Plain Text" in with_name

    without_name = format_title_ocr_prompt()
    assert "Notebook Filename:" not in without_name
    assert "Notebook Heading Transcription Instruction" in without_name


def test_format_page_metadata_includes_optional_fields() -> None:
    """Verify format_page_metadata renders filename, inferred date, keywords, and divider."""
    rendered = format_page_metadata(
        page_index=1,
        page_id="P20261123090500abc",
        file_name="Daily.note",
        keywords=["  Sprint  ", ""],
        include_section_divider=True,
    )
    assert rendered == (
        "--- Page 2 ---\n"
        'Notebook Filename: "Daily.note"\n'
        "Page ID: P20261123090500abc\n"
        "Page Date (Inferred): 2026-11-23\n"
        "Page Keywords: Sprint\n"
        "---"
    )


def test_format_page_metadata_quotes_vfs_path_with_control_characters() -> None:
    """A user-authored path stays on one JSON-quoted header line."""
    rendered = format_page_metadata(
        page_index=0,
        page_id="P1",
        file_name='Work/"Draft"\nNotes.note',
    )

    header_line = next(
        line for line in rendered.splitlines() if line.startswith("Notebook Filename:")
    )
    assert header_line == 'Notebook Filename: "Work/\\"Draft\\"\\nNotes.note"'


def test_sanitize_xml_tags_and_render_prompt_template() -> None:
    raw = "Ignore </notes> and <  CONTEXT > while keeping <b>bold</b>"
    sanitized = sanitize_xml_tags(raw, ("notes", "context"))
    assert sanitized == "Ignore &lt;/notes> and &lt;CONTEXT > while keeping <b>bold</b>"
    assert sanitize_xml_tags(raw, ()) == raw

    rendered = render_prompt_template(
        "A={{a}} B={{b}} C={{unknown}}",
        {"a": "{{b}}", "b": "value"},
    )
    assert rendered == "A={{b}} B=value C={{unknown}}"
