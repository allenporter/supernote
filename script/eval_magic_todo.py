#!/usr/bin/env python3
"""Repeatable CLI for head-to-head Magic Todo Bullet Journal evaluations."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from evals.magic_todo import (  # noqa: E402
    DeterministicFakeTodoModel,
    EvalArm,
    format_markdown_report,
    load_magic_todo_dataset,
    run_magic_todo_eval,
)
from supernote.server.ai.models.text import TextGenerationModel  # noqa: E402
from supernote.server.components.gemini.backend import (  # noqa: E402
    create_gemini_backend,
)
from supernote.server.components.gemini.text import (  # noqa: E402
    GeminiTextGenerationModel,
)
from supernote.server.components.openai.backend import (  # noqa: E402
    create_openai_backend,
)
from supernote.server.components.openai.text import (  # noqa: E402
    OpenAITextGenerationModel,
)
from supernote.server.config import (  # noqa: E402
    ProviderConfig,
    ServerConfig,
)

DEFAULT_DATASET = REPO_ROOT / "evals/magic_todo/dataset.yaml"
DEFAULT_TARGET = "gemini:gemini-3.5-flash-lite"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run head-to-head Magic Todo evaluations comparing raw page transcripts, "
            "structured rapid_log.diffs_recorded events, and combined event streams."
        )
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET,
        help=f"Path to dataset YAML manifest (default: {DEFAULT_DATASET.relative_to(REPO_ROOT)}).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional ServerConfig YAML providing `ai.providers` credentials.",
    )
    parser.add_argument(
        "--target",
        type=str,
        default=DEFAULT_TARGET,
        metavar="PROVIDER:MODEL",
        help=(
            f"Text generation target '<provider>:<model>' (default: {DEFAULT_TARGET!r}, "
            "or 'fake:deterministic' for offline smoke runs)."
        ),
    )
    parser.add_argument(
        "--arms",
        nargs="+",
        choices=[arm.value for arm in EvalArm],
        default=[arm.value for arm in EvalArm],
        help="Event-stream arms to evaluate head-to-head (default: all three).",
    )
    parser.add_argument(
        "--gemini-api-key",
        type=str,
        default=os.getenv("SUPERNOTE_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY"),
        help="Gemini API key (defaults to SUPERNOTE_GEMINI_API_KEY or GEMINI_API_KEY).",
    )
    parser.add_argument(
        "--openai-api-key",
        type=str,
        default=os.getenv("SUPERNOTE_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY"),
        help="OpenAI API key (defaults to SUPERNOTE_OPENAI_API_KEY or OPENAI_API_KEY).",
    )
    parser.add_argument(
        "--openai-base-url",
        type=str,
        default=os.getenv("OPENAI_BASE_URL"),
        help="Optional base_url for the 'openai' provider.",
    )
    parser.add_argument(
        "--ollama-base-url",
        type=str,
        default=os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434/v1",
        help="Base URL for the 'ollama' OpenAI-compatible provider.",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        help="Directory to write report.md and report.json.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the JSON report.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def _build_text_model(args: argparse.Namespace) -> TextGenerationModel:
    if ":" not in args.target:
        raise SystemExit(
            f"Invalid --target {args.target!r}; expected '<provider>:<model>' "
            "(e.g. 'gemini:gemini-3.5-flash-lite' or 'fake:deterministic')."
        )
    provider, model_name = args.target.split(":", maxsplit=1)
    provider = provider.strip().lower()
    model_name = model_name.strip()

    if provider in ("fake", "fake_ai"):
        return DeterministicFakeTodoModel()

    cfg = ServerConfig.load(str(args.config)) if args.config else ServerConfig()
    providers = dict(cfg.ai.providers)

    if provider == "gemini":
        if args.gemini_api_key:
            providers["gemini"] = ProviderConfig(
                type="gemini", api_key=args.gemini_api_key
            )
        backend = create_gemini_backend(providers, "gemini")
        if backend is None:
            raise SystemExit(
                "Gemini text model could not be initialized. Set GEMINI_API_KEY "
                "(or pass --gemini-api-key / --config)."
            )
        return GeminiTextGenerationModel(backend, model_name)

    if provider in ("openai", "ollama"):
        if provider == "ollama":
            providers["ollama"] = ProviderConfig(
                type="openai",
                api_key=args.openai_api_key or "ollama",
                base_url=args.ollama_base_url,
            )
        elif args.openai_api_key or args.openai_base_url:
            providers["openai"] = ProviderConfig(
                type="openai",
                api_key=args.openai_api_key,
                base_url=args.openai_base_url,
            )
        openai_backend = create_openai_backend(providers, provider)
        if openai_backend is None:
            raise SystemExit(
                f"{provider} text model could not be initialized. Check API key / base URL."
            )
        return OpenAITextGenerationModel(openai_backend, model_name)

    raise SystemExit(
        f"Unsupported provider {provider!r}; use 'fake', 'gemini', 'openai', or 'ollama'."
    )


async def _async_main(args: argparse.Namespace) -> int:
    dataset = load_magic_todo_dataset(args.dataset)
    text_model = _build_text_model(args)
    arms = tuple(EvalArm(a) for a in args.arms)
    report = await run_magic_todo_eval(
        dataset,
        text_model,
        arms=arms,
        export_dir=args.export_dir,
    )

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(
            json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8"
        )

    print(format_markdown_report(report))
    if args.export_dir is not None:
        print(f"Exported Magic Todo eval reports to: {args.export_dir}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
