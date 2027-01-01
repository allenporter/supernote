"""Provider-neutral prompt primitives, formatters, and structured output schemas.

Owns shared prompt-escaping and template utilities (`quote_prompt_context`,
`sanitize_xml_tags`, `render_prompt_template`, `format_page_metadata`) alongside
the OCR, image, title, and summary prompt builders.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from mashumaro.jsonschema import build_json_schema
from mashumaro.mixins.json import DataClassJSONMixin

from supernote.server.ai.base import AIError
from supernote.server.utils.note_content import (
    infer_page_date,
    normalize_page_style_type,
)
from supernote.server.utils.prompt_loader import PROMPT_LOADER, PromptId, PromptLoader

__all__ = [
    "PageMetadata",
    "SummaryResponse",
    "SummarySegment",
    "format_image_ocr_prompt",
    "format_ocr_prompt",
    "format_page_metadata",
    "format_summary_prompt",
    "format_title_ocr_prompt",
    "get_summary_json_schema",
    "parse_summary_response",
    "quote_prompt_context",
    "render_prompt_template",
    "sanitize_xml_tags",
]

_CODE_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n(.*?)\n?```\s*$", re.DOTALL)
# Lightweight `{{name}}` placeholder syntax substituted in a single regex pass
# so untrusted user payloads containing `{{...}}` can never trigger chained expansion.
_PLACEHOLDER_RE = re.compile(r"\{\{([a-z0-9_]+)\}\}")
_OCR_VOCABULARY_CLAUSE = (
    "These names and terms may appear in the text. If a handwritten word closely "
    "matches one of them, prefer that spelling. Never insert one of these terms "
    "where the handwriting does not support it:"
)


def _strip_code_fence(text: str) -> str:
    """Remove a Markdown code fence that some models wrap JSON output in."""
    match = _CODE_FENCE.match(text.strip())
    return match.group(1) if match else text


def quote_prompt_context(value: str) -> str:
    """Keep user-controlled prompt context on one line and visibly delimited."""
    return json.dumps(value, ensure_ascii=False)


@lru_cache(maxsize=16)
def _boundary_tag_regex(tags: tuple[str, ...]) -> re.Pattern[str]:
    alternation = "|".join(re.escape(tag) for tag in tags)
    return re.compile(rf"<\s*(/?)\s*({alternation})\b", re.IGNORECASE)


def sanitize_xml_tags(text: str, tags: Sequence[str]) -> str:
    """Neutralize XML boundary tags (any case or whitespace) inside untrusted text."""
    tag_tuple = tuple(tags)
    if not tag_tuple:
        return text
    pattern = _boundary_tag_regex(tag_tuple)
    return pattern.sub(lambda m: f"&lt;{m.group(1)}{m.group(2)}", text)


def render_prompt_template(template: str, values: Mapping[str, str]) -> str:
    """Single-pass `{{name}}` substitution preventing chained injection across fields."""
    return _PLACEHOLDER_RE.sub(
        lambda m: values[m.group(1)] if m.group(1) in values else m.group(0),
        template,
    )


def format_page_metadata(
    page_index: int,
    page_id: str,
    file_name: str | None = None,
    notebook_create_time: int | None = None,
    keywords: Sequence[str] | None = None,
    include_section_divider: bool = False,
) -> str:
    """Format a consistent metadata block for a notebook page.

    Used in OCR prompts, summaries, and MCP/API transcripts. User-authored
    filenames (and flattened VFS paths) are JSON-quoted to keep them on one line
    and visibly delimited against surrounding prompt instructions.
    """
    lines = [f"--- Page {page_index + 1} ---"]
    if file_name:
        lines.append(f"Notebook Filename: {quote_prompt_context(file_name)}")

    if notebook_create_time:
        nb_dt = datetime.fromtimestamp(notebook_create_time / 1000)
        lines.append(f"Notebook Created: {nb_dt.strftime('%Y-%m-%d %H:%M:%S')}")

    lines.append(f"Page ID: {page_id}")

    inferred_date = infer_page_date(page_id)
    if inferred_date:
        lines.append(f"Page Date (Inferred): {inferred_date.strftime('%Y-%m-%d')}")

    if keywords:
        cleaned_keywords = [kw.strip() for kw in keywords if kw and kw.strip()]
        if cleaned_keywords:
            lines.append(f"Page Keywords: {', '.join(cleaned_keywords)}")

    if include_section_divider:
        lines.append("---")

    return "\n".join(lines)


@dataclass
class PageMetadata:
    """Metadata about a notebook page used to contextualize OCR transcription."""

    file_name: str | None
    """Notebook filename, optionally carrying its flattened VFS path.

    `file_name_basis` derives from the basename, so parent folders never affect
    custom-prompt routing while still disambiguating generic titles in prompts.
    """

    page_index: int
    page_id: str
    notebook_create_time: int | None
    page_style: str | None = None
    keywords: list[str] = field(default_factory=list)

    @property
    def file_name_basis(self) -> str | None:
        if self.file_name:
            return Path(self.file_name).stem.lower()
        return None

    @property
    def page_style_basis(self) -> str | None:
        return normalize_page_style_type(self.page_style)


@dataclass
class SummarySegment(DataClassJSONMixin):
    """A single time-based summary segment extracted from a notebook transcript."""

    date_range: str = field(
        metadata={
            "description": "The date range covered by this segment (e.g., '2023-10-27', 'Week of Oct 27')."
        }
    )
    summary: str = field(
        metadata={
            "description": "A concise summary of the events, tasks, and notes for this period."
        }
    )
    extracted_dates: list[str] = field(
        metadata={
            "description": "List of specific dates derived from the content in ISO 8601 format (YYYY-MM-DD)."
        }
    )
    page_refs: list[int] = field(
        metadata={
            "description": "List of 1-indexed page numbers typically found in the text as '--- Page X ---'."
        }
    )


@dataclass
class SummaryResponse(DataClassJSONMixin):
    """Structured output schema for notebook summarization."""

    segments: list[SummarySegment] = field(
        metadata={
            "description": "List of summary segments extracted from the transcript."
        }
    )


def format_ocr_prompt(
    page_metadata: PageMetadata,
    *,
    custom_type: str | None = None,
    vocabulary: Sequence[str] = (),
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the full OCR prompt including page metadata header and template.

    `vocabulary` lists spellings the writer uses, nearest scope first.
    """
    candidates: str | tuple[str | None, ...] = (
        custom_type
        if custom_type is not None
        else (page_metadata.file_name_basis, page_metadata.page_style_basis)
    )
    prompt = prompt_loader.get_prompt(
        PromptId.OCR_TRANSCRIPTION, custom_type=candidates
    )
    metadata_block = format_page_metadata(
        page_index=page_metadata.page_index or 0,
        page_id=page_metadata.page_id,
        file_name=page_metadata.file_name,
        notebook_create_time=page_metadata.notebook_create_time,
        keywords=page_metadata.keywords,
        include_section_divider=True,
    )
    on_page = {keyword.casefold() for keyword in page_metadata.keywords}
    terms = [term for term in vocabulary if term.casefold() not in on_page]
    if not terms:
        return f"{metadata_block}\n\n{prompt}"
    return (
        f"{metadata_block}\n\n{prompt}\n\n{_OCR_VOCABULARY_CLAUSE} {', '.join(terms)}"
    )


def format_image_ocr_prompt(
    file_name: str | None = None,
    *,
    custom_type: str | None = None,
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the transcription and visual-description prompt for a standalone image."""
    prompt = prompt_loader.get_prompt(
        PromptId.IMAGE_TRANSCRIPTION, custom_type=custom_type
    )
    header = (
        f"Image Filename: {quote_prompt_context(file_name)}"
        if file_name
        else "Image Filename: image"
    )
    return f"{header}\n\n{prompt}"


def format_title_ocr_prompt(
    file_name: str | None = None,
    *,
    custom_type: str | None = None,
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the single-line transcription prompt for a cropped notebook title bitmap."""
    prompt = prompt_loader.get_prompt(
        PromptId.TITLE_TRANSCRIPTION, custom_type=custom_type
    )
    if file_name:
        return f"Notebook Filename: {quote_prompt_context(file_name)}\n\n{prompt}"
    return prompt


def format_summary_prompt(
    transcript: str,
    *,
    custom_type: str | None = None,
    prior_context: str | None = None,
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the full summarization prompt for an aggregated notebook transcript.

    Notebook paths reach this prompt through each chunk's `formatted_text`, whose
    `Notebook Filename` header already carries them, so no separate source context
    is threaded here.
    """
    prompt_template = prompt_loader.get_prompt(
        PromptId.SUMMARY_GENERATION, custom_type=custom_type
    )
    if prior_context and prior_context.strip():
        return (
            f"{prompt_template}\n\n"
            "PRIOR CONTEXT (read-only summary of the immediately preceding pages; "
            "use only to infer continuing dates or topics and do NOT repeat these "
            "earlier items unless new details appear in the transcript below):\n"
            f"{prior_context.strip()}\n\n"
            f"TRANSCRIPT:\n{transcript}"
        )
    return f"{prompt_template}\n\nTRANSCRIPT:\n{transcript}"


def get_summary_json_schema() -> dict[str, Any]:
    """Return the JSON schema dictionary for `SummaryResponse`."""
    return build_json_schema(SummaryResponse).to_dict()


def parse_summary_response(text: str | None) -> SummaryResponse:
    """Parse raw model JSON text into a `SummaryResponse`, raising `AIError` on invalid output."""
    if not text or not text.strip():
        return SummaryResponse(segments=[])
    try:
        data = json.loads(_strip_code_fence(text))
        return SummaryResponse.from_dict(data)
    except (ValueError, TypeError, LookupError) as err:
        raise AIError(f"Failed to parse summary JSON response: {err}") from err
