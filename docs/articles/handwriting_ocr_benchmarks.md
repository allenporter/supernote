# Benchmarking Handwriting OCR on Supernote Pages

I wanted to know whether Supernote's built-in offline handwriting recognition was good enough for my notebooks, or whether running local desktop OCR or a vision LLM over exported pages made a real difference.

My notebooks aren't neat paragraphs of cursive. They mix prose with Bullet Journal symbols, indented sub-items, horizontal strikethroughs, two-column diagrams, bilingual vocabulary lists, and blank templates. To see how different engines behave on that mix, I put together 30 Supernote pages (`supernote-ocr-suite-v1`) and ran three classes of recognizers over them:

- Supernote on-device recognition (`myscript-iink-4.1.0` on Chauvet 3.30.45), running offline on the tablet from vector pen strokes.
- Apple Vision (`vision-accurate` and `vision-fast`), running locally on macOS over rendered page PNGs.
- Multimodal LLMs (`gemini-3.5-flash-lite`, `gemini-3.6-flash`, and `gemini-3.8-flash`), running with a structured Markdown prompt over rendered page PNGs.

The short version: on plain English prose and multilingual notes, Supernote's offline recognizer (1.2% mean CER on English, 4.4% on French, Spanish, and Turkish) and local Apple Vision (3.0% mean CER on English) already work well. Where traditional OCR falls apart is Bullet Journal signifiers, strikethroughs, and two-column layouts, where symbol recall drops to 0%–27% on handwritten Bullet Journal pages. The surprise on the LLM side was that the smallest model (`gemini-3.5-flash-lite`) beat both larger Flash models on character error rate (2.3% vs. 4.2% and 5.6%) while running 5–8× faster.

## The 30-page test suite

The suite contains 25 real vector-stroke `.note` pages (Nomad dot-grid Bullet Journals, guitar fretboard and tuning diagrams, French, Spanish, and Turkish study notes, English prose, an empty template, and a few deliberate edge cases) plus 5 synthetic Bullet Journal pages rendered as raster bitmaps.

A single accuracy score hides how engines fail on structured notes, so the harness tracks three metrics:

- **Mean / Median CER (Character Error Rate):** Normalized Levenshtein edit distance against ground truth. Sensitive to reading order, punctuation, and symbols.
- **Word F1:** Order- and case-insensitive word multiset F1. Useful for judging searchability without penalizing column-vs-row reading order on 2D layouts.
- **BuJo Symbol Recall, Indent, and Strike:** Fraction of Bullet Journal items whose signifier (`•`, `X`, `>`, `<`, `o`, `-`, `*`), 2-space nesting, and `~~strikethrough~~` survive transcription.

## Overall results

| Engine | Model | Pages | Mean CER | Median CER | Word F1 | BuJo Symbol Recall | Median Latency |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Supernote on-device | `myscript-iink-4.1.0` | 25 | 17.2% | 3.3% | 75.5% | 18.6% | 909 ms |
| Apple Vision (accurate) | `vision-accurate` | 30 | 21.7% | 9.8% | 73.7% | 49.7% | 411 ms |
| Apple Vision (fast) | `vision-fast` | 30 | 72.8% | 84.3% | 17.8% | 8.7% | 126 ms |
| Gemini Flash-Lite | `gemini-3.5-flash-lite` | 30 | 2.3% | 0.0% | 99.0% | 95.8% | 1,179 ms |
| Gemini Flash | `gemini-3.6-flash` | 30 | 4.2% | 0.4% | 99.7% | 97.3% | 6,626 ms |
| Gemini Flash (reasoning) | `gemini-3.8-flash` | 30 | 5.6% | 0.0% | 96.5% | 97.3% | 9,932 ms |

Supernote on-device ran on the 25 vector-stroke `.note` pages (the 5 synthetic Bullet Journal fixtures are raster bitmaps without a stroke layer). Apple Vision's 49.7% overall BuJo symbol recall is lifted by those 5 synthetic raster pages (67.7%), compared to 0%–9.1% on handwritten Bullet Journal pages. `gemini-3.8-flash` hit one timeout at the 90-second per-page limit on a dense guitar tablature page. Full per-category tables and raw JSON transcripts are in [OCR Provider Benchmarks](../../evals/ocr/README.md).

<p align="center">
  <img src="../../evals/ocr/pareto_frontier.svg" alt="OCR Quality vs. Latency Pareto Frontier comparing Word F1 and handwritten BuJo symbol recall across local and Gemini models" width="840">
</p>

## Category breakdown

Aggregate averages hide huge swings across page types:

| Category | Supernote On-Device (CER / Word F1) | Apple Vision Accurate (CER / Word F1) | Gemini 3.5 Flash-Lite (CER / Word F1) |
| :--- | :---: | :---: | :---: |
| English prose (5 pages) | 1.2% / 97.8% | 3.0% / 93.0% | 0.0% / 100.0% |
| Multilingual FR/ES/TR (6 pages) | 4.4% / 93.9% | 24.6% / 64.5% | 5.0% / 97.1% |
| Handwritten BuJo daily (1 page) | 7.4% / 92.5% | 19.5% / 74.4% | 1.9% / 92.7% |
| Handwritten BuJo monthly (2 pages) | 13.2% / 71.4% | 49.7% / 56.4% | 0.5% / 100.0% |
| Diagrams & 2D layouts (6 pages) | 24.6% / 55.2% | 30.2% / 64.1% | 4.5% / 99.0% |
| Edge cases (4 pages) | 54.0% / 42.5% | 43.6% / 53.4% | 2.2% / 100.0% |

The six categories above cover 24 real pages; the 1 empty template page (0.0% CER across all engines) and 5 synthetic Bullet Journal raster pages are in the full report.

### Straight prose and bilingual notes

On English prose, Supernote's offline MyScript engine sits at 1.2% mean CER (97.8% Word F1) in 509 ms with no network calls or setup. With matching language dictionaries selected, it stays at 4.4% mean CER across French, Spanish, and Turkish study notes.

Apple Vision's `vision-accurate` model is also solid for local macOS batch runs on exported PNGs or PDFs: 3.0% CER on English prose at 292 ms per page, and 5.2%–7.5% CER on bilingual Spanish/English pages with automatic language detection. Skip `vision-fast` for handwriting (72.8% mean CER); it uses Vision's older contour detector meant for printed text.

### Bullet Journal signifiers and strikethroughs

Here is a single handwritten Nomad page (`bujo_monthly_november_backlog`) mixing nested project lists, Bullet Journal signifiers (`-`, `X`, `<`, `•`), and a crossed-out item.

<p align="center">
  <img src="../static-assets/articles/bujo_monthly_november_backlog.png" alt="Handwritten Supernote Nomad dot-grid Bullet Journal page showing November Backlog and A13 project lists with nested signifiers and a crossed-out task" width="440">
</p>

Ground truth:

```markdown
NOVEMBER
- Backlog
  X salad
  • ~~revamp plan for network~~
  < cat carrier options
  • call mom
  • return faucet
  • take out 3 bags ...

- A13
  • rewrite entire sync engine
  • reduce latency by 50%
  • profile encoder
```

Supernote on-device (9.8% CER, 86.7% Word F1, 27.3% BuJo Symbol Recall, 1.03 s):

```text
NOVEMBER
- Backlog
  ✗ salad
      revamp plan for network
  .
  4 cat carrier options
  - call mom
  • return faucet
  • take out 3 bags ...
- A 13
- rewrite entire sync engine
- reduce latman by 58 %- profile encoder
```

Apple Vision accurate (33.3% CER, 66.7% Word F1, 9.1% BuJo Symbol Recall, 0.67 s):

```text
NOVEMBER
=. Backlog
x Salad
- revamp plan for network
< Cat carrier options
Call mom
retuin faucet
take
out 3 bags
一A13
rewrite entire spy 38%
... (remaining two lines garbled)
```

Gemini 3.5 Flash-Lite (1.0% CER, 100.0% Word F1, 90.9% BuJo Symbol Recall, 1.22 s):

```markdown
NOVEMBER
- Backlog
  X salad
  ~~revamp plan for network~~
  < cat carrier options
  • call mom
  • return faucet
  • take out 3 bags ...

- A13
  • rewrite entire sync engine
  • reduce latency by 50%
  • profile encoder
```

If you only need full-text search for "faucet" or "cat carrier", Supernote's offline transcript already gets you there. If a downstream script parses open tasks into Obsidian or a task list, turning `<` into `4` and dropping the strikethrough on `revamp plan for network` turns cancelled work back into open tasks.

### Multi-column layouts and reasoning overhead

On multi-column spreads (a 1–30 monthly calendar or two-column guitar CAGED chord shapes), line-oriented OCR scrambles reading order. Apple Vision frequently reads column-first instead of row-first, which inflates sequence CER (30.2%) even when it catches most of the words (64.1% Word F1).

With the Gemini models, more reasoning got in the way on diagrams. `gemini-3.6-flash` and `gemini-3.8-flash` posted 14.5% and 22.9% diagram CER compared to 4.5% for `gemini-3.5-flash-lite`, even though their Word F1 stayed high. They burned extra thinking tokens trying to align optional ASCII pipe (`|`) columns in guitar tablature grids, driving P95 latency to 17.5 s and 40.3 s (and triggering one 90-second timeout). For page transcription, the smaller non-reasoning model was both faster and more accurate.

## Caveats

A few limits to keep in mind before reading too much into these numbers:

- With only 30 pages, this suite surfaces structural failure modes (strikethroughs, columns, signifiers, timeouts), while small percentage gaps between close models are mostly noise.
- Most of the handwritten Bullet Journal and guitar pages come from a small set of real Supernote notebooks, so handwriting diversity is narrow, and 5 Bullet Journal pages are synthetic fixtures.
- Vision LLMs have slight run-to-run variation on ambiguous strokes (for instance, reading `1108 SAT` as `11.08 SAT` or `>` as `•`).
- Supernote's on-device recognizer ignores Marker and Highlighter strokes by design, which accounts for most of its errors on the 4 edge-case fixtures (giant marker digits and highlighter overlays).
- Local open-weight vision models (such as Ollama `gemma3:27b` or `qwen2.5-vl`) aren't in this checked-in run yet, even though they sit right between Apple Vision and cloud APIs for privacy-focused setups.

If your notebooks are mostly prose or language notes, Supernote's built-in offline recognition (or Apple Vision on macOS for batch exports) already handles search well without an API key. A lightweight vision LLM only starts paying off once you rely on Bullet Journal signifiers, strikethroughs, nested outlines, or 2D diagrams that downstream tools have to parse.

---

*Dataset fixtures, raw per-page JSON transcripts, and scripts to run local or cloud models against the same suite are in [`evals/ocr/`](../../evals/ocr/README.md).*
