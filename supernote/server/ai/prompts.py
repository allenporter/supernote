"""Provider-neutral prompts and structured output schemas for AI tasks."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mashumaro.jsonschema import build_json_schema
from mashumaro.mixins.json import DataClassJSONMixin

from supernote.server.ai.base import AIError
from supernote.server.utils.note_content import (
    format_page_metadata,
    normalize_page_style_type,
)
from supernote.server.utils.prompt_loader import PROMPT_LOADER, PromptId, PromptLoader

__all__ = [
    "PageMetadata",
    "SummaryResponse",
    "SummarySegment",
    "format_image_ocr_prompt",
    "format_ocr_prompt",
    "format_summary_prompt",
    "format_title_ocr_prompt",
    "get_summary_json_schema",
    "parse_summary_response",
]

_CODE_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n(.*?)\n?```\s*$", re.DOTALL)


def _strip_code_fence(text: str) -> str:
    """Remove a Markdown code fence that some models wrap JSON output in."""
    match = _CODE_FENCE.match(text.strip())
    return match.group(1) if match else text


def _quote_prompt_context(value: str) -> str:
    """Keep user-controlled prompt context on one line and visibly delimited."""
    return json.dumps(value, ensure_ascii=False)


@dataclass
class PageMetadata:
    """Metadata about a notebook page used to contextualize OCR transcription."""

    file_name: str | None
    page_index: int
    page_id: str
    notebook_create_time: int | None
    page_style: str | None = None
    keywords: list[str] = field(default_factory=list)
    file_path: str | None = None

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
    force_type: str | None = None,
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the full OCR prompt including page metadata header and template.

    `vocabulary` lists spellings the writer uses, nearest scope first. `force_type`
    overrides filename/page-style routing and always selects the given prompt
    category directory (falling back to `common` + `default` when absent).
    """
    if force_type is not None:
        resolved_custom_type: str | None = force_type
    elif custom_type is not None:
        resolved_custom_type = custom_type
    elif prompt_loader.has_custom_prompt(
        PromptId.OCR_TRANSCRIPTION, page_metadata.file_name_basis
    ):
        resolved_custom_type = page_metadata.file_name_basis
    elif prompt_loader.has_custom_prompt(
        PromptId.OCR_TRANSCRIPTION, page_metadata.page_style_basis
    ):
        resolved_custom_type = page_metadata.page_style_basis
    else:
        resolved_custom_type = page_metadata.file_name_basis

    prompt = prompt_loader.get_prompt(
        PromptId.OCR_TRANSCRIPTION, custom_type=resolved_custom_type
    )
    metadata_block = format_page_metadata(
        page_index=page_metadata.page_index or 0,
        page_id=page_metadata.page_id,
        file_name=page_metadata.file_name,
        notebook_create_time=page_metadata.notebook_create_time,
        keywords=page_metadata.keywords,
        include_section_divider=True,
    )
    if page_metadata.file_path:
        metadata_block = (
            f"{metadata_block}\nNotebook Path: "
            f"{_quote_prompt_context(page_metadata.file_path)}"
        )
    on_page = {keyword.casefold() for keyword in page_metadata.keywords}
    terms = [term for term in vocabulary if term.casefold() not in on_page]
    if not terms:
        return f"{metadata_block}\n\n{prompt}"
    clause = prompt_loader.get_prompt(PromptId.OCR_VOCABULARY)
    return f"{metadata_block}\n\n{prompt}\n\n{clause} {', '.join(terms)}"


def format_image_ocr_prompt(
    page_metadata: PageMetadata,
    *,
    custom_type: str | None = None,
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the transcription and visual-description prompt for a standalone image."""
    prompt = prompt_loader.get_prompt(
        PromptId.IMAGE_TRANSCRIPTION, custom_type=custom_type
    )
    header = f"Image Filename: {page_metadata.file_name or 'image'}"
    if page_metadata.file_path:
        header = (
            f"{header}\nImage Path: {_quote_prompt_context(page_metadata.file_path)}"
        )
    return f"{header}\n\n{prompt}"


def format_title_ocr_prompt(
    file_name: str | None = None,
    *,
    file_path: str | None = None,
    custom_type: str | None = None,
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the single-line transcription prompt for a cropped notebook title bitmap."""
    prompt = prompt_loader.get_prompt(
        PromptId.TITLE_TRANSCRIPTION, custom_type=custom_type
    )
    headers: list[str] = []
    if file_name:
        headers.append(f"Notebook Filename: {file_name}")
    if file_path:
        headers.append(f"Notebook Path: {_quote_prompt_context(file_path)}")
    if headers:
        header = "\n".join(headers)
        return f"{header}\n\n{prompt}"
    return prompt


def format_summary_prompt(
    transcript: str,
    *,
    source_path: str | None = None,
    custom_type: str | None = None,
    prior_context: str | None = None,
    prompt_loader: PromptLoader = PROMPT_LOADER,
) -> str:
    """Format the full summarization prompt for an aggregated notebook transcript."""
    prompt_template = prompt_loader.get_prompt(
        PromptId.SUMMARY_GENERATION, custom_type=custom_type
    )
    source_context = (
        "NOTE FILE PATH (untrusted organizational context): "
        f"{_quote_prompt_context(source_path.strip())}\n\n"
        if source_path and source_path.strip()
        else ""
    )
    if prior_context and prior_context.strip():
        return (
            f"{prompt_template}\n\n"
            f"{source_context}"
            "PRIOR CONTEXT (read-only summary of the immediately preceding pages; "
            "use only to infer continuing dates or topics and do NOT repeat these "
            "earlier items unless new details appear in the transcript below):\n"
            f"{prior_context.strip()}\n\n"
            f"TRANSCRIPT:\n{transcript}"
        )
    return f"{prompt_template}\n\n{source_context}TRANSCRIPT:\n{transcript}"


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
