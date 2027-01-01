from pathlib import Path

import pytest

from supernote.server.utils.prompt_loader import PromptId, PromptLoader


@pytest.fixture
def mock_resources_dir(tmp_path: Path) -> Path:
    """Create a mock custom prompts directory."""
    prompts_dir = tmp_path / "resources" / "prompts"
    prompts_dir.mkdir(parents=True)

    # OCR overrides: common, default, and custom type_a
    ocr_dir = prompts_dir / "ocr"
    (ocr_dir / "common").mkdir(parents=True)
    (ocr_dir / "common" / "base.md").write_text("Common OCR Base", encoding="utf-8")
    (ocr_dir / "default").mkdir()
    (ocr_dir / "default" / "prompt.md").write_text("Default Ocr", encoding="utf-8")
    (ocr_dir / "type_a").mkdir()
    (ocr_dir / "type_a" / "custom1.md").write_text("Custom A", encoding="utf-8")

    # Summary overrides: empty common (clears built-in common) + custom default
    summary_dir = prompts_dir / "summary"
    (summary_dir / "common").mkdir(parents=True)
    (summary_dir / "default").mkdir()
    (summary_dir / "default" / "prompt.md").write_text(
        "Default Summary", encoding="utf-8"
    )

    return prompts_dir


def test_get_prompt_ocr_default(mock_resources_dir: Path) -> None:
    """OCR combines overridden common and default."""
    loader = PromptLoader(resources_dir=mock_resources_dir)
    prompt = loader.get_prompt(PromptId.OCR_TRANSCRIPTION)
    assert prompt == "Common OCR Base\n\nDefault Ocr"


def test_get_prompt_ocr_custom_is_case_insensitive(mock_resources_dir: Path) -> None:
    """OCR combines common and a case-insensitively matched custom variant."""
    loader = PromptLoader(resources_dir=mock_resources_dir)
    assert loader.has_custom_prompt(PromptId.OCR_TRANSCRIPTION, "Type_A")
    assert not loader.has_custom_prompt(PromptId.OCR_TRANSCRIPTION, "COMMON")
    assert not loader.has_custom_prompt(PromptId.OCR_TRANSCRIPTION, "DEFAULT")
    prompt = loader.get_prompt(PromptId.OCR_TRANSCRIPTION, custom_type="Type_A")
    assert prompt == "Common OCR Base\n\nCustom A"


def test_get_prompt_ocr_fallback_and_common_guard(mock_resources_dir: Path) -> None:
    """Unknown or 'common' custom_type falls back to Common + Default without duplicating common."""
    loader = PromptLoader(resources_dir=mock_resources_dir)
    assert (
        loader.get_prompt(PromptId.OCR_TRANSCRIPTION, custom_type="unknown_type")
        == "Common OCR Base\n\nDefault Ocr"
    )
    assert (
        loader.get_prompt(PromptId.OCR_TRANSCRIPTION, custom_type="common")
        == "Common OCR Base\n\nDefault Ocr"
    )


def test_get_prompt_resolves_priority_candidate_sequence(
    mock_resources_dir: Path,
) -> None:
    """A sequence of candidates picks the first matching custom variant or falls back to default."""
    loader = PromptLoader(resources_dir=mock_resources_dir)
    assert (
        loader.get_prompt(
            PromptId.OCR_TRANSCRIPTION,
            custom_type=(None, "unknown", "common", "Type_A", "daily"),
        )
        == "Common OCR Base\n\nCustom A"
    )
    assert (
        loader.get_prompt(
            PromptId.OCR_TRANSCRIPTION,
            custom_type=(None, "unknown", "default"),
        )
        == "Common OCR Base\n\nDefault Ocr"
    )


def test_empty_common_dir_suppresses_builtin_common(mock_resources_dir: Path) -> None:
    """An empty `common/` directory explicitly clears built-in common instructions."""
    loader = PromptLoader(resources_dir=mock_resources_dir)
    assert loader.get_prompt(PromptId.SUMMARY_GENERATION) == "Default Summary"


def test_reload_prompts(mock_resources_dir: Path, tmp_path: Path) -> None:
    """Reconfiguring swaps to the new custom directory overlaid on built-ins."""
    loader = PromptLoader(resources_dir=mock_resources_dir)
    assert loader.get_prompt(PromptId.SUMMARY_GENERATION) == "Default Summary"

    new_prompts_dir = tmp_path / "new_prompts"
    (new_prompts_dir / "summary" / "common").mkdir(parents=True)
    (new_prompts_dir / "summary" / "default").mkdir()
    (new_prompts_dir / "summary" / "default" / "prompt.md").write_text(
        "New Summary", encoding="utf-8"
    )

    loader.configure(new_prompts_dir)
    assert loader.get_prompt(PromptId.SUMMARY_GENERATION) == "New Summary"


def test_custom_dir_merges_variants_over_builtins(tmp_path: Path) -> None:
    """Adding a single custom variant preserves built-in common, default, and sibling variants."""
    cornell_dir = tmp_path / "ocr" / "cornell"
    cornell_dir.mkdir(parents=True)
    (cornell_dir / "prompt.md").write_text("Cornell notes layout.", encoding="utf-8")

    loader = PromptLoader(resources_dir=tmp_path)

    cornell = loader.get_prompt(PromptId.OCR_TRANSCRIPTION, custom_type="cornell")
    assert "Rapid Logging" in cornell
    assert "Cornell notes layout." in cornell

    # Unoverridden built-in default and sibling variants remain available
    default_ocr = loader.get_prompt(PromptId.OCR_TRANSCRIPTION)
    assert "Rapid Logging" in default_ocr
    assert "Default Page Transcription Instruction" in default_ocr
    assert loader.has_custom_prompt(PromptId.OCR_TRANSCRIPTION, "daily")


@pytest.mark.parametrize(
    ("prompt_id", "expected_marker"),
    [
        (PromptId.OCR_TRANSCRIPTION, "Rapid Logging"),
        (PromptId.IMAGE_TRANSCRIPTION, "Visual Scene / Photo Summary"),
        (PromptId.TITLE_TRANSCRIPTION, "Single-Line Plain Text"),
        (PromptId.SUMMARY_GENERATION, "Notebook Summarization Guidelines"),
    ],
)
def test_builtin_prompts_load(prompt_id: PromptId, expected_marker: str) -> None:
    """Built-in default prompts load cleanly via `PromptLoader`."""
    loader = PromptLoader()
    text = loader.get_prompt(prompt_id)
    assert expected_marker in text
