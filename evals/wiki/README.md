# LLM Wiki Backfill Evaluation Suite

Repeatable multi-notebook corpus and evaluation harness for measuring LLM Wiki backfill quality against real LLMs (Gemini, OpenAI, Ollama) or an offline deterministic stub.

## Dataset (`dataset.yaml`)

`dataset.yaml` seeds an isolated ephemeral SQLite database with:

- **19 notebooks** (17 OCR'd notebooks totaling **56 transcribed pages**—including a 24-page daily bullet journal and 3–4 page project/reading notebooks spanning 4 backfill batches of 5—plus 2 un-OCR'd scratchpads).
- **8 Schedule tasks** tied to the same projects.
- **Recurring cross-notebook themes & evolving decisions**:
  - **Aurora Home Server** (32GB non-ECC + Unraid -> 64GB ECC + TrueNAS Scale, 28W idle).
  - **Q4 Cloud Release (v0.28)** (Nov 15 -> Nov 22 deadline, 118ms hybrid search p95, `Alice` / `Al1ce` OCR alias hygiene).
  - **Kyoto Autumn Trip** (Gion Ryokan -> Higashiyama Machiya, `Maya` & `Leo`).
  - **Recurring topics**: Strength Training, Reading Notes (DDIA & Design of Everyday Things), Garden & Composting.

## Daily / Monthly / Quarterly Planner Dataset (`daily_log_dataset.yaml`)

`daily_log_dataset.yaml` is a standalone chronological planner corpus with **no dedicated topic notebooks**:

- **`Daily.note`** (30 days of running bullet-journal logs, Oct 25 – Nov 23, packed across 11 pages with 1 to 4 days per page) mixing fleeting errands with recurring project updates.
- **`Monthly_Log_2026.note`** (October & November monthly calendar highlights, migrated tasks, and habit trackers).
- **`Monthly_Reflections_2026.note`** (September & October monthly reflections covering wins, energy drains, and adjustments).
- **`Q3_2026_Quarterly_Reflection.note`** (Q3 quarterly review and Q4 goals/themes).

Use it to evaluate whether the wiki compiler extracts durable projects, people, habits, reflection themes, and evolved decisions from chronological daily/monthly/quarterly logs alone:

```bash
uv run --no-sync python script/eval_wiki.py \
  --dataset evals/wiki/daily_log_dataset.yaml \
  --target gemini:gemini-3.5-flash-lite \
  --max-files-per-batch 1 \
  --export-dir /tmp/wiki_eval_daily_log
```

## Chronological Drift Dataset (`chronological_drift_dataset.yaml`)

Large-scale 12-notebook, **70-page** multi-quarter corpus spanning Feb–Nov 2026: 6 undated deep project notebooks whose later specs supersede earlier ones (`FieldNote_Initial_Spec.note` -> `FieldNote_Midyear_Pivot.note` -> `FieldNote_Launch_Notes.note`, `Home_Energy_Upgrade.note`, `Backyard_Workshop.note`, `Trail_Ultra_Prep.note`), 3 weekly/monthly/quarterly reflection notebooks, 2 recurring topic notebooks (`Reading_Log_2026.note`, `Robotics_Club_2026.note`), and a 32-page running `Daily_Log.note` (4 sequential 8-page windows). Evaluates backfill ordering, chunking, and cross-notebook decision evolution under realistic vault pressure.

## Broad-Category Split Dataset (`broad_category_split_dataset.yaml`)

Stress-tests recovery from an over-broad "black-hole" umbrella page:

- **Pre-seeded pages (`initial_pages`)**:
  - Bloated umbrella (`is_umbrella: true`): `topics/company-operations-and-engineering` (~5.3k chars of blended Nov 2025–Jun 2026 chronological updates and 30 names, linked to `Daily_Log_2026.note`).
  - Cohesive negative control (`expect_keep_intact: true`): `projects/wind-tunnel-test-rig` (~4.3k chars, also `oversized: true`, documenting one deep single-subject engineering fixture) to verify the compiler does not over-fragment legitimately long single-subject pages.
- **Incoming corpus**: 16 pages of July–October daily bullet logs (`Daily_Log_2026.note`, 2 sequential 8-page windows) + `Q3_Ops_Review.note` (3 pages) + 5 Schedule tasks spanning 6 distinct recurring initiatives, recurring collaborators, 2 updates to the intact control rig, and noisy one-off errands.
- **Granularity & concentration metrics**: In addition to concept/fact recall, `report.md` and `report.json` track `max_body_chars`, `top_page_char_share`, `oversized_pages` (> 4,000 chars), `dedicated_concept_recall` (concepts owning a distinct page slug/title rather than buried inside a shared umbrella), `max_concepts_on_single_page`, `seeded_umbrella_delta_chars` (whether the seeded umbrella shrank into a slim hub or kept growing), and `intact_control_retained_ratio` (whether the cohesive oversized negative control stayed intact).

```bash
uv run --no-sync python script/eval_wiki.py \
  --dataset evals/wiki/broad_category_split_dataset.yaml \
  --target gemini:gemini-3.5-flash-lite \
  --max-files-per-batch 1 \
  --export-dir /tmp/wiki_eval_broad_split
```

## Running the Eval

```bash
# Offline smoke run with deterministic fake model:
uv run --no-sync python script/eval_wiki.py --target fake:deterministic --export-dir /tmp/wiki_eval_fake

# Real Gemini run (requires GEMINI_API_KEY or SUPERNOTE_GEMINI_API_KEY):
uv run --no-sync python script/eval_wiki.py \
  --target gemini:gemini-3.5-flash-lite \
  --export-dir /tmp/wiki_eval_gemini

# Real OpenAI or local Ollama run:
uv run --no-sync python script/eval_wiki.py \
  --target openai:gpt-4o-mini \
  --export-dir /tmp/wiki_eval_openai
```

When `--export-dir` is provided, the runner writes:
- `<export-dir>/vault/**/*.md` — Obsidian-compatible Markdown files for every compiled wiki page.
- `<export-dir>/report.md` — Human-readable quality summary (non-source page ratio, `index` presence, wikilink density, open lint counts, concept & evolved-fact recall).
- `<export-dir>/report.json` — Machine-readable metrics and batch traces for before/after comparisons.
