"""Integration tests for the repeatable LLM Wiki backfill evaluation harness."""

from __future__ import annotations

import json
from pathlib import Path

from evals.wiki import (
    OVERSIZED_PAGE_CHARS,
    DeterministicFakeWikiModel,
    WikiEvalConceptExpectation,
    WikiEvalDataset,
    WikiEvalInitialPage,
    format_markdown_report,
    load_wiki_eval_dataset,
    run_wiki_eval,
)
from evals.wiki.harness import _compute_metrics
from supernote.models.wiki import WikiPageDTO

REPO_ROOT = Path(__file__).resolve().parents[2]
DATASET_PATH = REPO_ROOT / "evals/wiki/dataset.yaml"
DAILY_LOG_DATASET_PATH = REPO_ROOT / "evals/wiki/daily_log_dataset.yaml"
CHRONOLOGICAL_DRIFT_DATASET_PATH = (
    REPO_ROOT / "evals/wiki/chronological_drift_dataset.yaml"
)
BROAD_CATEGORY_SPLIT_DATASET_PATH = (
    REPO_ROOT / "evals/wiki/broad_category_split_dataset.yaml"
)


def test_wiki_eval_dataset_manifest_is_multi_batch_and_well_formed() -> None:
    dataset = load_wiki_eval_dataset(DATASET_PATH)
    assert dataset.name == "supernote-wiki-backfill-v1"
    transcribed = [nb for nb in dataset.notebooks if nb.pages]
    untranscribed = [nb for nb in dataset.notebooks if not nb.pages]
    total_pages = sum(len(nb.pages) for nb in transcribed)
    max_pages_in_notebook = max(len(nb.pages) for nb in transcribed)
    assert len(transcribed) >= 15
    assert len(untranscribed) >= 1
    assert total_pages >= 50
    assert max_pages_in_notebook >= 20
    assert len(dataset.tasks) >= 5
    assert len(dataset.expected_concepts) >= 6
    assert len(dataset.expected_facts) >= 4


async def test_run_wiki_eval_end_to_end_with_fake_model_and_vault_export(
    tmp_path: Path,
) -> None:
    dataset = load_wiki_eval_dataset(DATASET_PATH)
    export_dir = tmp_path / "wiki_eval_out"
    report = await run_wiki_eval(
        dataset,
        DeterministicFakeWikiModel(),
        max_files_per_batch=5,
        max_pages_per_batch=5,
        run_semantic_lint=True,
        export_dir=export_dir,
    )

    # 56 transcribed pages in 8-page chronological windows (5 windows/batch) -> 2 batches.
    assert report.metrics.transcribed_notebooks == 17
    assert report.metrics.batches_run == 2
    assert report.metrics.total_pages == 18
    assert report.metrics.has_index_page is True
    assert report.metrics.pages_by_kind == {"index": 1, "source_digest": 17}
    # Index links must not mask disconnected orphan_page findings.
    assert report.metrics.open_lint_total == 17
    assert report.metrics.open_lint_by_type == {"orphan_page": 17}

    # Exported vault + reports exist and are readable.
    assert (export_dir / "report.json").is_file()
    assert (export_dir / "report.md").is_file()
    parsed = json.loads((export_dir / "report.json").read_text(encoding="utf-8"))
    assert parsed["dataset_name"] == dataset.name
    exported_md = list((export_dir / "vault").rglob("*.md"))
    assert len(exported_md) == 18

    md = format_markdown_report(report)
    assert "Wiki Backfill Eval Report" in md
    assert "Non-source synthesized pages" in md


def test_daily_log_eval_dataset_manifest_is_well_formed() -> None:
    dataset = load_wiki_eval_dataset(DAILY_LOG_DATASET_PATH)
    assert dataset.name == "supernote-wiki-daily-log-v1"
    file_names = {nb.file_name for nb in dataset.notebooks}
    assert {
        "Daily.note",
        "Monthly_Log_2026.note",
        "Monthly_Reflections_2026.note",
        "Q3_2026_Quarterly_Reflection.note",
    }.issubset(file_names)
    total_pages = sum(len(nb.pages) for nb in dataset.notebooks)
    assert total_pages >= 15
    daily_nb = next(nb for nb in dataset.notebooks if nb.file_name == "Daily.note")
    assert any(
        sum(
            1 for line in p.text_content.splitlines() if line.startswith(("10.", "11."))
        )
        >= 4
        for p in daily_nb.pages
    )
    assert len(dataset.expected_concepts) >= 8
    assert len(dataset.expected_facts) >= 6


async def test_run_daily_log_eval_with_fake_model(tmp_path: Path) -> None:
    dataset = load_wiki_eval_dataset(DAILY_LOG_DATASET_PATH)
    export_dir = tmp_path / "daily_log_eval_out"
    report = await run_wiki_eval(
        dataset,
        DeterministicFakeWikiModel(),
        max_files_per_batch=1,
        max_pages_per_batch=5,
        run_semantic_lint=False,
        export_dir=export_dir,
    )
    # 17 transcribed pages in 8-page chronological windows (1 window/batch) -> 3 batches.
    assert report.metrics.transcribed_notebooks == len(dataset.notebooks)
    assert report.metrics.batches_run == 3
    assert report.metrics.has_index_page is True
    assert (export_dir / "report.md").is_file()


def test_chronological_drift_eval_dataset_manifest_is_well_formed() -> None:
    dataset = load_wiki_eval_dataset(CHRONOLOGICAL_DRIFT_DATASET_PATH)
    assert dataset.name == "supernote-wiki-chronological-drift-v1"
    assert len(dataset.notebooks) == 12
    assert sum(len(nb.pages) for nb in dataset.notebooks) >= 70
    assert len(dataset.expected_concepts) >= 14
    assert len(dataset.expected_facts) >= 12


def test_broad_category_split_eval_dataset_manifest_is_well_formed() -> None:
    dataset = load_wiki_eval_dataset(BROAD_CATEGORY_SPLIT_DATASET_PATH)
    assert dataset.name == "supernote-wiki-broad-category-split-v1"
    assert len(dataset.initial_pages) == 2
    umbrella = next(ip for ip in dataset.initial_pages if ip.is_umbrella)
    assert umbrella.linked_notebook == "Daily_Log_2026.note"
    assert len(umbrella.body_md) > OVERSIZED_PAGE_CHARS
    intact_control = next(ip for ip in dataset.initial_pages if ip.expect_keep_intact)
    assert intact_control.linked_notebook == "Daily_Log_2026.note"
    assert len(intact_control.body_md) > OVERSIZED_PAGE_CHARS
    assert sum(len(nb.pages) for nb in dataset.notebooks) >= 19
    assert len(dataset.tasks) >= 5
    assert len(dataset.expected_concepts) >= 10
    assert len(dataset.expected_facts) >= 8


async def test_run_broad_category_split_eval_seeds_initial_umbrella_and_reports_metrics(
    tmp_path: Path,
) -> None:
    dataset = load_wiki_eval_dataset(BROAD_CATEGORY_SPLIT_DATASET_PATH)
    export_dir = tmp_path / "broad_split_out"
    report = await run_wiki_eval(
        dataset,
        DeterministicFakeWikiModel(),
        max_files_per_batch=1,
        max_pages_per_batch=5,
        run_semantic_lint=False,
        export_dir=export_dir,
    )

    umbrella_summary = next(
        p for p in report.pages if p.slug == "topics/company-operations-and-engineering"
    )
    control_summary = next(
        p for p in report.pages if p.slug == "projects/wind-tunnel-test-rig"
    )
    assert umbrella_summary.source_ref_count == 1
    assert umbrella_summary.body_chars > OVERSIZED_PAGE_CHARS
    assert control_summary.source_ref_count == 1
    assert control_summary.body_chars > OVERSIZED_PAGE_CHARS

    m = report.metrics
    assert m.oversized_pages == 2
    assert m.max_body_chars == umbrella_summary.body_chars
    assert m.top_page_char_share > 0.5
    assert m.dedicated_concept_recall == 0.0
    assert m.max_concepts_on_single_page == len(dataset.expected_concepts)
    assert m.seeded_umbrella_initial_chars == umbrella_summary.body_chars
    assert m.seeded_umbrella_final_chars == umbrella_summary.body_chars
    assert m.seeded_umbrella_delta_chars == 0
    assert m.intact_control_initial_chars == control_summary.body_chars
    assert m.intact_control_final_chars == control_summary.body_chars
    assert m.intact_control_retained_ratio == 1.0

    md = format_markdown_report(report)
    assert "Dedicated-page concept recall" in md
    assert "Max expected concepts on single page" in md
    assert "Seeded umbrella size (chars)" in md
    assert "Intact control size (chars)" in md


def test_compute_metrics_distinguishes_bloated_umbrella_from_split_wiki() -> None:
    bloated_body = "Kestrel drone, Firmware OTA, ClickHouse telemetry, " + (
        "details " * 600
    )
    dataset = WikiEvalDataset(
        name="synthetic-split-check",
        description="Unit check contrasting bloated umbrella vs split wiki.",
        notebooks=(),
        initial_pages=(
            WikiEvalInitialPage(
                slug="topics/company-ops",
                title="Company Ops",
                body_md=bloated_body,
                is_umbrella=True,
            ),
        ),
        expected_concepts=(
            WikiEvalConceptExpectation("Kestrel", "project", ("kestrel",)),
            WikiEvalConceptExpectation("OTA", "project", ("ota",)),
            WikiEvalConceptExpectation("Telemetry", "project", ("telemetry",)),
        ),
    )

    def _make_page(
        page_id: int,
        *,
        slug: str,
        title: str,
        page_kind: str,
        summary: str,
        body_md: str,
    ) -> WikiPageDTO:
        return WikiPageDTO(
            page_id=page_id,
            slug=slug,
            title=title,
            page_kind=page_kind,
            summary=summary,
            body_md=body_md,
            claims=[],
            edit_policy="auto",
            last_author_kind="compiler",
            version=1,
            create_time=1,
            update_time=1,
        )

    bloated_pages = [
        _make_page(
            1,
            slug="topics/company-ops",
            title="Company Ops",
            page_kind="topic",
            summary="Kestrel, OTA, and Telemetry updates",
            body_md=bloated_body + " extra monthly update",
        )
    ]
    bloated_metrics = _compute_metrics(
        dataset=dataset,
        pages=bloated_pages,
        lint_issues=[],
        batches=[],
        elapsed_seconds=1.0,
    )
    assert bloated_metrics.concept_recall_synthesized == 1.0
    assert bloated_metrics.dedicated_concept_recall == 0.0
    assert bloated_metrics.max_concepts_on_single_page == 3
    assert bloated_metrics.oversized_pages == 1
    assert bloated_metrics.seeded_umbrella_delta_chars is not None
    assert bloated_metrics.seeded_umbrella_delta_chars > 0

    split_pages = [
        _make_page(
            1,
            slug="topics/company-ops",
            title="Company Ops",
            page_kind="topic",
            summary="Hub linking engineering workstreams",
            body_md="See [[projects/kestrel]], [[projects/ota]], and [[projects/telemetry]].",
        ),
        _make_page(
            2,
            slug="projects/kestrel",
            title="Kestrel Drone",
            page_kind="project",
            summary="Kestrel hardware",
            body_md="Kestrel Rev C enclosure passed IP54.",
        ),
        _make_page(
            3,
            slug="projects/ota",
            title="Firmware OTA Pipeline",
            page_kind="project",
            summary="OTA delta updates",
            body_md="OTA v3.1 Wi-Fi relay cut cellular spend 64%.",
        ),
        _make_page(
            4,
            slug="projects/telemetry",
            title="Field Telemetry",
            page_kind="project",
            summary="Fleet telemetry",
            body_md="ClickHouse p95 latency at 185ms.",
        ),
    ]
    split_metrics = _compute_metrics(
        dataset=dataset,
        pages=split_pages,
        lint_issues=[],
        batches=[],
        elapsed_seconds=1.0,
    )
    assert split_metrics.dedicated_concept_recall == 1.0
    assert split_metrics.oversized_pages == 0
    assert split_metrics.seeded_umbrella_delta_chars is not None
    assert split_metrics.seeded_umbrella_delta_chars < -4000
