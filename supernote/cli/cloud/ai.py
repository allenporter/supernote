"""CLI subcommands (`insights`, `search`, `wiki`, `ai`) for AI insights, search, and wiki tools."""

import argparse
import json
import sys
import traceback
from datetime import datetime
from typing import Any

from supernote.client import extended
from supernote.client.exceptions import SupernoteException
from supernote.client.wiki import WikiClient
from supernote.models.extended import WebSummaryListVO

from .session import create_session, run_cloud, setup_logging

__all__ = [
    "async_cloud_ai_models",
    "async_cloud_ai_status",
    "async_cloud_insights",
    "async_cloud_search",
    "async_cloud_wiki_diagnostics",
    "async_cloud_wiki_dry_run",
    "register_parsers",
    "subcommand_cloud_ai_models",
    "subcommand_cloud_ai_status",
    "subcommand_cloud_insights",
    "subcommand_cloud_search",
    "subcommand_cloud_wiki_diagnostics",
    "subcommand_cloud_wiki_dry_run",
]


async def async_cloud_insights(path: str, verbose: bool = False) -> None:
    """Show AI insights for a file in Supernote Cloud."""
    setup_logging(verbose)

    try:
        async with create_session() as sn:
            print(f"Resolving path: {path}...")
            info = await sn.device.query_by_path(path, equipment_no="CLI")
            if not info.entries_vo:
                print(f"Error: File not found: {path}")
                sys.exit(1)

            file_id = int(info.entries_vo.id)
            print(f"Fetching insights for {info.entries_vo.name} (ID: {file_id})...")

            extended_client = extended.ExtendedClient(sn.client)
            summaries_vo: WebSummaryListVO = await extended_client.list_summaries(
                file_id
            )
            summaries = summaries_vo.summary_do_list

            if not summaries:
                print(
                    "No insights found. The note might still be processing or Gemini is not configured."
                )
                return

            print("\n" + "=" * 40)
            print(" AI INSIGHTS & SYNCHRONIZED SYNTHESIS")
            print("=" * 40 + "\n")

            sorted_summaries = sorted(
                summaries, key=lambda x: x.creation_time or 0, reverse=True
            )

            for item in sorted_summaries:
                source = item.data_source or "AI Synthesis"
                date_str = ""
                if item.creation_time:
                    date_str = f" ({datetime.fromtimestamp(item.creation_time / 1000).strftime('%Y-%m-%d %H:%M')})"

                header = f"[{source.upper()}]{date_str}"
                if sys.stdout.isatty():
                    print(f"\033[1;34m{header}\033[0m")
                else:
                    print(header)

                print("-" * len(header))
                print(item.content)
                print("\n")

    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)
    except Exception as err:
        print(f"Unexpected error: {err}")
        if verbose:
            traceback.print_exc()
        sys.exit(1)


def subcommand_cloud_insights(args: argparse.Namespace) -> None:
    """Handler for cloud-insights subcommand."""
    run_cloud(args, async_cloud_insights(args.path, args.verbose))


async def async_cloud_search(
    query: str,
    top_n: int = 5,
    name_filter: str | None = None,
    after: str | None = None,
    before: str | None = None,
    verbose: bool = False,
) -> None:
    """Perform semantic search."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            extended_client = extended.ExtendedClient(sn.client)
            resp = await extended_client.search(
                query=query,
                top_n=top_n,
                name_filter=name_filter,
                date_after=after,
                date_before=before,
            )
            if not resp.results:
                print("No results found.")
                return

            print(f"\nSemantic Search Results for: '{query}'")
            print("=" * 60)
            for i, res in enumerate(resp.results, 1):
                score_pct = f"{res.score * 100:.1f}%"
                date_str = f" [{res.date}]" if res.date else ""
                print(
                    f"\n{i}. \033[1;36m{res.file_name}\033[0m (Page {res.page_index + 1}){date_str}"
                )
                print(f"   Relevance: \033[1;32m{score_pct}\033[0m")
                print("   ---")
                preview = res.text_preview.replace("\n", "\n   ")
                print(f"   {preview}")
            print("\n" + "=" * 60)
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)
    except Exception as err:
        print(f"Unexpected error: {err}")
        if verbose:
            traceback.print_exc()
        sys.exit(1)


def subcommand_cloud_search(args: argparse.Namespace) -> None:
    """Handler for cloud-search subcommand."""
    run_cloud(
        args,
        async_cloud_search(
            args.query,
            args.top_n,
            args.name_filter,
            args.after,
            args.before,
            args.verbose,
        ),
    )


async def async_cloud_wiki_diagnostics(
    as_json: bool = False, verbose: bool = False
) -> None:
    """Show per-notebook OCR vs. wiki citation coverage."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            notebooks = await WikiClient(sn.client).get_diagnostics()
            if as_json:
                print(json.dumps([nb.to_dict() for nb in notebooks], indent=2))
                return
            if not notebooks:
                print("No transcribed notebooks found.")
                return
            print(
                f"{'File ID':<10}  {'Cited/OCR':>9}  {'Pct':>4}  {'Avg Chars':>9}  {'Notebook':<30}  Cited Wiki Pages"
            )
            print("-" * 92)
            for nb in notebooks:
                pct = round((nb.cited_pages / max(1, nb.ocr_pages)) * 100)
                ratio = f"{nb.cited_pages}/{nb.ocr_pages}"
                slugs = ", ".join(nb.cited_slugs[:5])
                if len(nb.cited_slugs) > 5:
                    slugs += f" (+{len(nb.cited_slugs) - 5} more)"
                print(
                    f"{nb.file_id:<10}  {ratio:>9}  {pct:>3}%  {nb.avg_chars_per_page:>9}  {nb.file_name:<30}  {slugs or '-'}"
                )
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


async def async_cloud_wiki_dry_run(
    file_id: int | None = None,
    start_date: str | None = None,
    offset_pages: int = 0,
    max_pages: int = 8,
    as_json: bool = False,
    verbose: bool = False,
) -> None:
    """Run the production wiki compile pipeline read-only on a page slice."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            report = await WikiClient(sn.client).dry_run_compile(
                file_id=file_id,
                start_date=start_date,
                offset_pages=offset_pages,
                max_pages=max_pages,
            )
            if as_json:
                print(json.dumps(report.to_dict(), indent=2))
                return
            print(
                f"Dry-run compile: {len(report.pages_sent)} page(s) sent, "
                f"{len(report.candidate_slugs)} candidate wiki page(s), "
                f"{len(report.ops)} op(s), "
                f"{report.lint_proposals_count} lint proposal(s) "
                f"({report.elapsed_ms} ms)"
            )
            if report.pages_sent:
                print("\nPages sent:")
                for page in report.pages_sent:
                    snippet = " ".join(page.snippet.split())
                    print(
                        f"  [{page.source_id or '?'}] {page.page_date or 'undated':<10} "
                        f"{page.file_path} p.{page.page_index} ({page.chars} chars) — {snippet}"
                    )
            else:
                print("\nNo matching OCR pages found for the selected slice.")
            if report.candidate_slugs:
                print(f"\nCandidate wiki pages: {', '.join(report.candidate_slugs)}")
            if report.ops:
                print("\nPlanned ops:")
                for op in report.ops:
                    status = f"DROP:{op.drop_reason}" if op.drop_reason else "KEEP"
                    print(
                        f"  [{status}] {op.slug} ({op.page_kind}) — {op.title} ({op.body_chars} chars)"
                    )
                    if op.summary:
                        print(f"      summary: {op.summary}")
                    if op.resolved_source_keys:
                        print(
                            f"      resolved refs: {', '.join(op.resolved_source_keys)}"
                        )
                    if op.dropped_source_keys:
                        print(
                            f"      dropped refs:  {', '.join(op.dropped_source_keys)}"
                        )
            elif report.pages_sent:
                print("\nPlanned ops: (none — LLM returned 0 page_ops)")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_wiki_diagnostics(args: argparse.Namespace) -> None:
    """Handler for cloud wiki diagnostics subcommand."""
    run_cloud(
        args,
        async_cloud_wiki_diagnostics(as_json=args.json, verbose=args.verbose),
    )


def subcommand_cloud_wiki_dry_run(args: argparse.Namespace) -> None:
    """Handler for cloud wiki dry-run subcommand."""
    run_cloud(
        args,
        async_cloud_wiki_dry_run(
            file_id=args.file_id,
            start_date=args.start_date,
            offset_pages=args.offset,
            max_pages=args.max_pages,
            as_json=args.json,
            verbose=args.verbose,
        ),
    )


async def async_cloud_ai_status(
    as_json: bool = False,
    verbose: bool = False,
) -> None:
    """Show active AI role models configured on the server."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            status = await sn.extended.get_ai_status()
            if as_json:
                print(json.dumps(status.to_dict(), indent=2))
                return
            for label, enabled, model in (
                ("OCR", status.ocr_enabled, status.ocr_model),
                ("Summary", status.summary_enabled, status.summary_model),
                ("Embedding", status.vector_search_enabled, status.embedding_model),
                ("Text", status.text_enabled, status.text_model),
            ):
                state = model if enabled and model else "(disabled)"
                print(f"{label:<10} {state}")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


async def async_cloud_ai_models(
    as_json: bool = False,
    verbose: bool = False,
) -> None:
    """Discover available AI models across configured providers (admin-only)."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            resp = await sn.extended.get_ai_models()
            if as_json:
                print(json.dumps(resp.to_dict(), indent=2))
                return
            if not resp.providers:
                print("No configured AI providers found.")
                return
            for provider in resp.providers:
                caps = ", ".join(provider.capabilities) or "none"
                print(f"{provider.name} ({provider.provider_type}) [{caps}]")
                if provider.error:
                    print(f"  error: {provider.error}")
                elif not provider.models:
                    print("  (no models returned)")
                else:
                    for model_id in provider.models:
                        print(f"  - {model_id}")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_ai_status(args: argparse.Namespace) -> None:
    """Handler for cloud ai status subcommand."""
    run_cloud(
        args,
        async_cloud_ai_status(as_json=args.json, verbose=args.verbose),
    )


def subcommand_cloud_ai_models(args: argparse.Namespace) -> None:
    """Handler for cloud ai models subcommand."""
    run_cloud(
        args,
        async_cloud_ai_models(as_json=args.json, verbose=args.verbose),
    )


def register_parsers(
    cloud_subparsers: Any,
    *,
    url_subparser: argparse.ArgumentParser,
    auth_subparser: argparse.ArgumentParser,
) -> None:
    """Register the `cloud insights`, `cloud search`, `cloud wiki`, and `cloud ai` subparsers."""
    parser_insights = cloud_subparsers.add_parser(
        "insights",
        help="Show AI insights and synthesis for a notebook",
        parents=[auth_subparser],
    )
    parser_insights.add_argument("path", type=str, help="Cloud file path (.note)")
    parser_insights.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_insights.set_defaults(func=subcommand_cloud_insights)

    parser_search = cloud_subparsers.add_parser(
        "search",
        help="Perform semantic search across all your notebooks",
        parents=[auth_subparser],
    )
    parser_search.add_argument("query", type=str, help="Search query")
    parser_search.add_argument(
        "--top-n", type=int, default=5, help="Number of results to return"
    )
    parser_search.add_argument(
        "--name-filter", type=str, help="Filter by notebook name"
    )
    parser_search.add_argument(
        "--after", type=str, help="Filter by date after (YYYY-MM-DD)"
    )
    parser_search.add_argument(
        "--before", type=str, help="Filter by date before (YYYY-MM-DD)"
    )
    parser_search.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_search.set_defaults(func=subcommand_cloud_search)

    parser_wiki = cloud_subparsers.add_parser(
        "wiki",
        help="Inspect LLM wiki coverage and dry-run compile slices",
        parents=[auth_subparser],
    )
    wiki_subparsers = parser_wiki.add_subparsers(dest="wiki_command", required=True)

    parser_wiki_diag = wiki_subparsers.add_parser(
        "diagnostics",
        help="Show per-notebook OCR vs. wiki citation coverage",
        parents=[auth_subparser],
    )
    parser_wiki_diag.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_wiki_diag.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_wiki_diag.set_defaults(func=subcommand_cloud_wiki_diagnostics)

    parser_wiki_dry_run = wiki_subparsers.add_parser(
        "dry-run",
        help="Run the production wiki compile pipeline read-only on a page slice",
        parents=[url_subparser],
    )
    parser_wiki_dry_run.add_argument(
        "--file-id",
        type=int,
        default=None,
        help="Filter to a single notebook file ID (from 'wiki diagnostics')",
    )
    parser_wiki_dry_run.add_argument(
        "--start-date",
        type=str,
        default=None,
        help="Start from pages on or after YYYY-MM-DD",
    )
    parser_wiki_dry_run.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Number of matching pages to skip (default: 0)",
    )
    parser_wiki_dry_run.add_argument(
        "--max-pages",
        type=int,
        default=8,
        help="Maximum pages to include in the slice (1-20, default: 8)",
    )
    parser_wiki_dry_run.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_wiki_dry_run.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_wiki_dry_run.set_defaults(func=subcommand_cloud_wiki_dry_run)

    parser_ai = cloud_subparsers.add_parser(
        "ai",
        help="Inspect AI role status and discover available provider models",
        parents=[auth_subparser],
    )
    ai_subparsers = parser_ai.add_subparsers(dest="ai_command", required=True)

    parser_ai_status = ai_subparsers.add_parser(
        "status",
        help="Show active AI models assigned to each pipeline role",
        parents=[auth_subparser],
    )
    parser_ai_status.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_ai_status.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_ai_status.set_defaults(func=subcommand_cloud_ai_status)

    parser_ai_models = ai_subparsers.add_parser(
        "models",
        help="Discover available models across configured AI providers (admin-only)",
        parents=[url_subparser],
    )
    parser_ai_models.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_ai_models.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_ai_models.set_defaults(func=subcommand_cloud_ai_models)
