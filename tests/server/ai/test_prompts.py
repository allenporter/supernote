"""Tests for `supernote.server.ai.prompts`."""

from __future__ import annotations

from pathlib import Path

from supernote.server.ai.prompts import (
    PageMetadata,
    format_image_ocr_prompt,
    format_ocr_prompt,
    format_summary_prompt,
    format_title_ocr_prompt,
    get_summary_json_schema,
)
from supernote.server.utils.prompt_loader import PromptLoader


def test_format_ocr_prompt_with_inferred_date(tmp_path: Path) -> None:
    journal_dir = tmp_path / "ocr" / "journal"
    journal_dir.mkdir(parents=True)
    (journal_dir / "prompt.md").write_text("Transcribe this page.", encoding="utf-8")

    page_metadata = PageMetadata(
        file_name="Journal.note",
        page_index=0,
        page_id="P20231027123456",
        notebook_create_time=None,
        file_path="Class/History/Journal.note",
    )
    loader = PromptLoader(tmp_path)

    prompt = format_ocr_prompt(page_metadata, prompt_loader=loader)

    assert "--- Page 1 ---" in prompt
    assert "Notebook Filename: Journal.note" in prompt
    assert 'Notebook Path: "Class/History/Journal.note"' in prompt
    assert "Page ID: P20231027123456" in prompt
    assert "Page Date (Inferred): 2023-10-27" in prompt
    assert "Transcribe this page." in prompt


def test_format_ocr_prompt_with_vocabulary(tmp_path: Path) -> None:
    ocr_dir = tmp_path / "ocr" / "common"
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "prompt.md").write_text("Transcribe this page.", encoding="utf-8")
    vocab_dir = tmp_path / "ocr_vocabulary" / "default"
    vocab_dir.mkdir(parents=True)
    (vocab_dir / "prompt.md").write_text(
        "Prefer these spellings when supported:", encoding="utf-8"
    )
    page_metadata = PageMetadata(
        file_name="Plan.note",
        page_index=0,
        page_id="P1",
        notebook_create_time=None,
    )
    loader = PromptLoader(tmp_path)

    plain = format_ocr_prompt(page_metadata, prompt_loader=loader)
    assert "Prefer these spellings" not in plain

    prompt = format_ocr_prompt(
        page_metadata, vocabulary=["Lovelace", "ks-tilt"], prompt_loader=loader
    )
    assert prompt.startswith(plain)
    assert prompt.endswith("Prefer these spellings when supported: Lovelace, ks-tilt")


def test_format_ocr_prompt_with_vocabulary_uses_builtin_fallback_for_partial_override(
    tmp_path: Path,
) -> None:
    ocr_dir = tmp_path / "ocr" / "common"
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "prompt.md").write_text("Custom OCR prompt.", encoding="utf-8")
    loader = PromptLoader(tmp_path)
    page_metadata = PageMetadata(
        file_name="Plan.note",
        page_index=0,
        page_id="P1",
        notebook_create_time=None,
    )

    prompt = format_ocr_prompt(
        page_metadata, vocabulary=["Lovelace"], prompt_loader=loader
    )
    assert "Custom OCR prompt." in prompt
    assert "may appear in the text" in prompt
    assert prompt.endswith(": Lovelace")


def test_format_summary_prompt_and_schema(tmp_path: Path) -> None:
    daily_dir = tmp_path / "summary" / "daily"
    daily_dir.mkdir(parents=True)
    (daily_dir / "prompt.md").write_text(
        "Summarize the bullet journal.", encoding="utf-8"
    )
    loader = PromptLoader(tmp_path)

    prompt = format_summary_prompt(
        "Page 1 content",
        source_path="Class/History/Journal.note",
        custom_type="daily",
        prompt_loader=loader,
    )

    assert "Summarize the bullet journal." in prompt
    assert (
        'NOTE FILE PATH (untrusted organizational context): "Class/History/Journal.note"'
        in prompt
    )
    assert "TRANSCRIPT:\nPage 1 content" in prompt

    schema = get_summary_json_schema()
    assert schema["type"] == "object"
    assert "segments" in schema["properties"]


def test_builtin_summary_prompt_uses_full_path_to_resolve_vague_subjects() -> None:
    prompt = format_summary_prompt(
        "Reviewed it and wrote down a few questions.",
        source_path="Astronomy/Mercury.note",
    )

    assert "Read the full path, including parent folders and the filename" in prompt
    assert "`Astronomy/Mercury.note` refers to the planet" in prompt
    assert "`Chemistry/Mercury.note` refers to the element" in prompt
    assert "use the path to identify that subject in the summary" in prompt
    assert "make the summary's topic label domain-specific" in prompt
    assert "even when the transcript itself is vague" in prompt
    assert "do not present path contents as notes" in prompt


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


def test_format_ocr_prompt_force_type_routes_to_pdf_context() -> None:
    """A forced prompt type selects the pdf category even when a same-named one exists."""
    page_metadata = PageMetadata(
        file_name="document.pdf",
        page_index=0,
        page_id="pdf1",
        notebook_create_time=None,
    )

    prompt = format_ocr_prompt(page_metadata, force_type="pdf")

    assert "Annotated PDF Transcription Context" in prompt
    # The shared common legend is still included for the emphasis rules.
    assert "Handwritten Emphasis" in prompt


def test_format_ocr_prompt_pdf_filename_uses_generic_routing_without_force() -> None:
    """Without force_type, a PDF filename falls back to the default OCR prompt."""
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
    vocab_dir = tmp_path / "ocr_vocabulary" / "default"
    vocab_dir.mkdir(parents=True)
    (vocab_dir / "prompt.md").write_text("Vocabulary:", encoding="utf-8")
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
    assert prompt.endswith("Vocabulary: Babbage")

    only_own = format_ocr_prompt(
        page_metadata, vocabulary=["Lovelace"], prompt_loader=loader
    )
    assert "Vocabulary:" not in only_own


def test_format_image_ocr_prompt_excludes_rapid_logging_legend() -> None:
    page_metadata = PageMetadata(
        file_name="whiteboard.jpg",
        page_index=0,
        page_id="img",
        notebook_create_time=None,
    )
    prompt = format_image_ocr_prompt(page_metadata)
    assert "Image Filename: whiteboard.jpg" in prompt
    assert "Visual Scene / Photo Summary" in prompt
    assert "Rapid Logging" not in prompt


def test_format_title_ocr_prompt() -> None:
    with_name = format_title_ocr_prompt(
        "Journal.note", file_path="Class/History/Journal.note"
    )
    assert "Notebook Filename: Journal.note" in with_name
    assert 'Notebook Path: "Class/History/Journal.note"' in with_name
    assert "Notebook Heading Transcription Instruction" in with_name
    assert "Single-Line Plain Text" in with_name

    without_name = format_title_ocr_prompt()
    assert "Notebook Filename:" not in without_name
    assert "Notebook Heading Transcription Instruction" in without_name
