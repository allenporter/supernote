"""Integration tests for the Magic Todo head-to-head Bullet Journal evaluation harness."""

from __future__ import annotations

import json
from pathlib import Path

from evals.magic_todo import (
    DeterministicFakeTodoModel,
    EvalArm,
    format_markdown_report,
    load_magic_todo_dataset,
    run_magic_todo_eval,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DATASET_PATH = REPO_ROOT / "evals/magic_todo/dataset.yaml"
HARD_DATASET_PATH = REPO_ROOT / "evals/magic_todo/hard_dataset.yaml"


def test_magic_todo_dataset_manifest_is_well_formed() -> None:
    dataset = load_magic_todo_dataset(DATASET_PATH)
    assert dataset.name == "supernote-magic-todo-bujo-v1"
    assert len(dataset.turns) == 4
    assert len(dataset.expected_tasks) == 7
    assert len(dataset.forbidden_keywords) >= 8
    paths = {upd.file_path for turn in dataset.turns for upd in turn.page_updates}
    assert {
        "/Note/Monthly_2026_11.note",
        "/Note/Weekly_2026_W45.note",
        "/Note/Daily_2026_11.note",
    }.issubset(paths)


async def test_run_magic_todo_eval_all_arms_with_fake_model(
    tmp_path: Path,
) -> None:
    dataset = load_magic_todo_dataset(DATASET_PATH)
    export_dir = tmp_path / "magic_todo_out"
    report = await run_magic_todo_eval(
        dataset,
        DeterministicFakeTodoModel(),
        arms=(EvalArm.RAW_TRANSCRIPTS, EvalArm.RAPID_LOG_DIFFS, EvalArm.COMBINED),
        export_dir=export_dir,
    )

    assert report.dataset_name == dataset.name
    assert [a.arm for a in report.arms] == [
        "raw_transcripts",
        "rapid_log_diffs",
        "combined",
    ]

    by_arm = {a.arm: a for a in report.arms}
    # rapid_log_diffs arm exercises RapidLogService end-to-end and processes all 4 turns
    rl = by_arm["rapid_log_diffs"]
    assert rl.metrics.llm_calls == 4
    assert rl.metrics.expected_matched == 7
    assert rl.metrics.false_positive_count == 0
    assert rl.metrics.link_path_matches == 7
    # Verify deleted scratch page was removed via rapid_log.diffs_recorded
    assert not any("scratch" in t.title.lower() for t in rl.final_tasks)

    # raw_transcripts arm also runs all 4 turns cleanly
    raw = by_arm["raw_transcripts"]
    assert raw.metrics.llm_calls == 4
    assert raw.metrics.expected_matched == 7

    # Exported report.json and report.md exist and are valid
    assert (export_dir / "report.json").is_file()
    assert (export_dir / "report.md").is_file()
    parsed = json.loads((export_dir / "report.json").read_text(encoding="utf-8"))
    assert parsed["dataset_name"] == dataset.name
    assert len(parsed["arms"]) == 3

    md = format_markdown_report(report)
    assert "Magic Todo Eval Report" in md
    assert "`rapid_log_diffs`" in md
    assert "`raw_transcripts`" in md


async def test_magic_todo_hard_dataset_manifest_and_fake_run() -> None:
    dataset = load_magic_todo_dataset(HARD_DATASET_PATH)
    assert dataset.name == "supernote-magic-todo-hard-v1"
    assert len(dataset.initial_tasks) == 20
    assert len(dataset.turns) == 8
    assert len(dataset.expected_tasks) == 10
    assert any(t.schedule_actions for t in dataset.turns)

    report = await run_magic_todo_eval(
        dataset,
        DeterministicFakeTodoModel(),
        arms=(EvalArm.RAPID_LOG_DIFFS,),
    )
    rl = report.arms[0]
    assert rl.metrics.llm_calls == 8
    assert rl.metrics.expected_matched >= 9
    assert rl.metrics.false_positive_count == 0
