"""Externalized Markdown prompt loader (`PromptLoader`) and notebook-stem prompt routing.

Loads built-in or user-overridden (`ServerConfig.prompts_dir` / `SUPERNOTE_PROMPTS_DIR`)
prompts for `ocr`, `summary`, `image`, and `title`. Custom directories overlay built-in
prompts per variant, so adding `ocr/cornell/prompt.md` inherits built-in `ocr/common/`
and `ocr/default/`. When a notebook is processed, `PromptLoader.get_prompt` combines
`common/*.md` with either a matching `<variant>/*.md` directory (e.g. `daily/` for
`Daily.note`) or `default/*.md`. Used by `supernote.server.ai.prompts`.
"""

import enum
import importlib.resources
import logging
from collections.abc import Sequence
from importlib.resources.abc import Traversable
from pathlib import Path

logger = logging.getLogger(__name__)

RESOURCES_DIR = importlib.resources.files("supernote.server") / "resources" / "prompts"


class PromptId(enum.StrEnum):
    """User-customizable prompt categories; each value is its directory name."""

    OCR_TRANSCRIPTION = "ocr"
    IMAGE_TRANSCRIPTION = "image"
    TITLE_TRANSCRIPTION = "title"
    SUMMARY_GENERATION = "summary"


COMMON = "common"
DEFAULT = "default"


class PromptLoader:
    """Service to load and manage externalized user-overridable prompts."""

    def __init__(self, resources_dir: Path | Traversable | None = None) -> None:
        self._resources_dir = resources_dir
        # Map: prompt_id -> (variant -> prompt_text)
        # variant can be "common", "default", or a custom type like "daily"
        self._prompts: dict[PromptId, dict[str, str]] | None = None

    def configure(self, resources_dir: Path | Traversable) -> None:
        """Configure the custom prompts directory.

        Clears loaded prompts to trigger reload on next get_prompt call.
        """
        self._resources_dir = resources_dir
        self._prompts = None

    @property
    def resources_dir(self) -> Path | Traversable:
        return self._resources_dir or RESOURCES_DIR

    def _load_prompts(self) -> None:
        """Load built-in prompts, then overlay any variants present in `resources_dir`."""
        self._prompts = {pid: {} for pid in PromptId}
        self._load_directory(RESOURCES_DIR)
        if self._resources_dir is not None and self._resources_dir != RESOURCES_DIR:
            self._load_directory(self._resources_dir)

    def _load_directory(self, directory: Path | Traversable) -> None:
        """Merge prompt variants from `directory` over any previously loaded variants."""
        assert self._prompts is not None
        if not directory.is_dir():
            logger.warning(f"Prompts directory not found at {directory}")
            return

        try:
            for prompt_id in PromptId:
                category_dir = directory / prompt_id.value
                if not category_dir.is_dir():
                    continue

                variants = self._prompts[prompt_id]
                for item in category_dir.iterdir():
                    if not item.is_dir():
                        continue
                    variant = item.name.lower()
                    text = self._read_prompts_from_dir(item)
                    if text:
                        variants[variant] = text
                    elif variant == COMMON:
                        # An empty `common/` directory explicitly clears built-in common instructions.
                        variants.pop(COMMON, None)

            logger.info(f"Loaded prompts from {directory}")

        except (OSError, UnicodeDecodeError) as e:
            logger.error(f"Failed to load prompts from {directory}: {e}")

    def _read_prompts_from_dir(self, directory: Path | Traversable) -> str:
        """Read and concatenate all .md files in a directory."""
        prompts = []
        # Use iterdir instead of glob for Traversable compatibility
        files = sorted(
            [f for f in directory.iterdir() if f.name.endswith(".md")],
            key=lambda x: x.name,
        )
        for file_path in files:
            if file_path.is_file():
                prompts.append(file_path.read_text(encoding="utf-8").strip())
        return "\n\n".join(prompts)

    def has_custom_prompt(self, prompt_id: PromptId, custom_type: str | None) -> bool:
        """Return True if a specific custom prompt directory exists for custom_type."""
        if not custom_type:
            return False
        normalized = custom_type.lower()
        if normalized in (COMMON, DEFAULT):
            return False
        if self._prompts is None:
            self._load_prompts()
        assert self._prompts is not None
        type_map = self._prompts.get(prompt_id, {})
        return normalized in type_map

    def get_prompt(
        self,
        prompt_id: PromptId,
        custom_type: str | Sequence[str | None] | None = None,
    ) -> str:
        """Retrieve a prompt by its ID, optionally overridden by a custom type.

        `custom_type` may be a single variant name or a priority-ordered sequence of
        candidates (for example, notebook stem followed by page style); the first
        matching custom variant is used, otherwise `default`.
        """
        if self._prompts is None:
            self._load_prompts()

        assert self._prompts is not None

        if prompt_id not in self._prompts:
            raise ValueError(f"Prompt ID '{prompt_id}' not found.")

        type_map = self._prompts[prompt_id]
        parts = []

        if COMMON in type_map:
            parts.append(type_map[COMMON])

        candidates: Sequence[str | None] = (
            (custom_type,)
            if custom_type is None or isinstance(custom_type, str)
            else custom_type
        )
        specific_prompt = None
        for candidate in candidates:
            if not candidate:
                continue
            normalized = candidate.lower()
            if normalized not in (COMMON, DEFAULT) and normalized in type_map:
                logger.info(f"Using custom prompt '{normalized}' for {prompt_id}")
                specific_prompt = type_map[normalized]
                break
        if specific_prompt is None and DEFAULT in type_map:
            specific_prompt = type_map[DEFAULT]

        if specific_prompt:
            parts.append(specific_prompt)
        elif not parts:
            raise ValueError(
                f"No prompt content found for '{prompt_id}' (Custom: {custom_type})"
            )

        return "\n\n".join(parts)


PROMPT_LOADER = PromptLoader()
