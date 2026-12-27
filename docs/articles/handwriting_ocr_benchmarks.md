# Benchmarking Handwriting OCR on Real Supernote Pages

If you write on a Supernote (or any e-ink tablet) and want searchable text, Markdown notes, or extracted tasks, you quickly run into a practical question: is built-in offline handwriting recognition good enough, or do you need a local desktop recognizer or a multimodal LLM?

Most comparisons online test a single tidy paragraph of cursive. Real notebooks are messier. They mix plain prose with Bullet Journal symbols, nested indentation, horizontal strikethroughs, two-column diagrams, bilingual vocabulary lists, and blank templates.

To answer this with real data rather than guesswork, we built a 30-page Supernote benchmark (`supernote-ocr-suite-v1`) and ran three very different classes of engines head-to-head:

- Supernote on-device recognition (`myscript-iink-4.1.0` on Chauvet 3.30.45), running offline on the tablet using vector pen strokes.
- Apple Vision (`vision-accurate` and `vision-fast`), running locally on macOS over rendered page PNGs with zero API cost.
- Multimodal LLMs (`gemini-3.5-flash-lite`, `gemini-3.6-flash`, and `gemini-3.8-flash`), running with a structured prompt over rendered page PNGs.

## The short version

There is no single winner for every notebook. The right choice depends on what you actually write:

1. **Plain prose and bilingual text:** Supernote's offline on-device recognizer (`1.2%` Mean CER, `97.8%` Word F1 on English prose; `4.4%` Mean CER on French/Spanish) and local Apple Vision (`3.0%` Mean CER, `93.0%` Word F1 on English prose) are already strong. You do not need a cloud LLM to make standard written pages searchable.
2. **Bullet Journal Rapid Logging and strikethroughs:** Traditional OCR engines capture most of the words, but they drop or mangle hand-drawn signifiers (`•`, `X`, `>`, `<`, `o`, `*`) and horizontal strikethroughs (`0%–27%` symbol recall, `0%` strikethrough recall). A prompt-guided vision LLM jumps symbol recall to `90%–96%` and preserves nesting and strikethroughs reliably.
3. **Bigger reasoning LLMs are not automatically better for OCR:** On this suite, `gemini-3.5-flash-lite` beat both `gemini-3.6-flash` and `gemini-3.8-flash` on overall character error rate (`2.3%` vs. `4.2%` and `5.6%`) while running `5.6×` to `8.4×` faster (`1.18 s` median latency). Heavier reasoning models spent extra tokens over-formatting ASCII alignment on diagrams, and the heaviest model timed out past 90 seconds on a 12-fret guitar tablature grid.

## The 30-page test suite

The suite covers 25 real vector-stroke `.note` pages (Nomad dot-grid Bullet Journals, guitar fretboard and tuning diagrams, bilingual French/English and Spanish/English study notes, English prose, an empty template, and intentional edge cases) plus 5 deterministic synthetic Bullet Journal pages rendered as raster bitmaps.

We measure four complementary dimensions because a single accuracy number hides how engines fail:

- **Mean / Median CER (Character Error Rate):** Strict Levenshtein edit distance normalized by reference length. Sensitive to reading order, punctuation, and symbols.
- **Content CER:** Case-insensitive CER after stripping Bullet Journal signifiers and strikethrough markers, isolating raw word accuracy from formatting.
- **Word F1:** Order- and case-insensitive word multiset F1. Useful for judging searchability without penalizing 2D column-vs-row reading order.
- **BuJo Symbol Recall, Indent, and Strike:** Fraction of Bullet Journal items whose exact signifier (`•`, `X`, `>`, `<`, `o`, `-`, `*`), 2-space nesting, and `~~strikethrough~~` survive transcription.

## Overall results

| Engine | Model | Pages | Mean CER | Median CER | Word F1 | BuJo Symbol Recall | Median Latency |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Supernote on-device | `myscript-iink-4.1.0` | 25 | 17.2% | 3.3% | 75.5% | 18.6% | 909 ms |
| Apple Vision (accurate) | `vision-accurate` | 30 | 21.7% | 9.8% | 73.7% | 49.7% | 411 ms |
| Apple Vision (fast) | `vision-fast` | 30 | 72.8% | 84.3% | 17.8% | 8.7% | 126 ms |
| Gemini Flash-Lite | `gemini-3.5-flash-lite` | 30 | 2.3% | 0.0% | 99.0% | 95.8% | 1,179 ms |
| Gemini Flash | `gemini-3.6-flash` | 30 | 4.2% | 0.4% | 99.7% | 97.3% | 6,626 ms |
| Gemini Flash (reasoning) | `gemini-3.8-flash` | 30 | 5.6% | 0.0% | 96.5% | 97.3% | 9,932 ms |

*(Note: Supernote on-device ran on the 25 vector-stroke `.note` pages; the 5 synthetic Bullet Journal fixtures are raster-only bitmaps without a stroke layer. `gemini-3.8-flash` hit 1 timeout error at the 90-second per-page limit on a dense guitar tablature page. Full category breakdowns and raw JSON transcripts live in [OCR Provider Benchmarks](../../evals/ocr/README.md).)*

## Where each engine shines (and breaks)

Breaking results down by page category explains why aggregate averages can mislead:

| Category | Supernote On-Device (CER / Word F1) | Apple Vision Accurate (CER / Word F1) | Gemini 3.5 Flash-Lite (CER / Word F1) |
| :--- | :---: | :---: | :---: |
| English prose (5 pages) | 1.2% / 97.8% | 3.0% / 93.0% | 0.0% / 100.0% |
| Multilingual FR/ES/TR (6 pages) | 4.4% / 93.9% | 24.6% / 64.5% | 5.0% / 97.1% |
| Handwritten BuJo daily (1 page) | 7.4% / 92.5% | 19.5% / 74.4% | 1.9% / 92.7% |
| Handwritten BuJo monthly (2 pages) | 13.2% / 71.4% | 49.7% / 56.4% | 0.5% / 100.0% |
| Diagrams & 2D layouts (6 pages) | 24.6% / 55.2% | 30.2% / 64.1% | 4.5% / 99.0% |
| Edge cases (4 pages) | 54.0% / 42.5% | 43.6% / 53.4% | 2.2% / 100.0% |

Three patterns jump out immediately.

### 1. Offline recognition is genuinely good on straight text

On clean English prose, Supernote's built-in MyScript engine misses barely 1 character in 100 (`1.2%` Mean CER, `509 ms` median) with zero external dependencies. With matching language dictionaries selected, it also holds `4.4%` Mean CER on bilingual French and Spanish notes.

Apple Vision's `vision-accurate` model is a pleasant surprise for macOS users who want local batch processing on exported PNGs or PDFs: `3.0%` CER on English prose at `292 ms` per page, and strong bilingual Spanish/English handling (`5.2%–7.5%` CER) with automatic language detection. Avoid `vision-fast` for handwriting (`72.8%` Mean CER); it uses Vision's legacy contour detector built for printed text.

### 2. Bullet Journal symbols and strikethroughs separate OCR from VLMs

Look at what actually happens on a real handwritten Nomad page (`bujo_monthly_november_backlog`), which mixes nested project lists, Bullet Journal signifiers (`-`, `X`, `<`, `•`), and a crossed-out task:

**Ground truth:**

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

**Supernote on-device (`9.8%` CER, `86.7%` Word F1, `27.3%` BuJo Symbol Recall, `1.03 s`):**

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

**Apple Vision accurate (`33.3%` CER, `66.7%` Word F1, `9.1%` BuJo Symbol Recall, `0.67 s`):**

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

**Gemini 3.5 Flash-Lite (`1.0%` CER, `100.0%` Word F1, `90.9%` BuJo Symbol Recall, `1.22 s`):**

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

Notice the nuance. If you only need to search for `"faucet"` or `"cat carrier"`, Supernote's offline transcript already finds them. If you want downstream automation (importing open tasks into Obsidian or a task manager while ignoring crossed-out items), losing `<` (`4 cat carrier options`) and dropping the strikethrough on `revamp plan for network` silently turns cancelled notes into active tasks.

### 3. 2D layouts and reasoning-token traps

On multi-column layouts (a 1–30 monthly calendar spread or two-column guitar CAGED chord shapes), line-based recognizers scramble reading order. Apple Vision often reads column-first instead of row-first, which hurts sequence CER (`30.2%`) even when word capture is decent (`64.1%` Word F1).

On the LLM side, heavier reasoning models (`gemini-3.6-flash` and `gemini-3.8-flash`) actually scored *worse* on diagram CER (`14.5%` and `22.9%` vs. `4.5%` for `gemini-3.5-flash-lite`) despite near-perfect Word F1. They spent extra reasoning tokens trying to align optional ASCII pipe (`|`) columns in guitar fretboard tables, pushing P95 latency to `17.5 s` and `40.3 s` (plus one 90-second timeout). For handwriting transcription, a fast non-reasoning vision model sits cleanly on the Pareto frontier.

## Limits of this benchmark

Take these numbers with a few honest caveats:

- At 30 pages, the corpus is large enough to expose structural failure modes (strikethroughs, columns, signifiers, timeouts), not large enough to rank closely matched models to the decimal point.
- The real Bullet Journal and guitar pages come from a small set of real Supernote notebooks rather than dozens of distinct writers, and 5 Bullet Journal pages are synthetic fixtures.
- Vision LLMs show slight run-to-run variation on ambiguous strokes (for example, turning `1108 SAT` into `11.08 SAT` or `>` into `•`).
- Supernote's on-device recognizer intentionally ignores Marker and Highlighter strokes, which accounts for most of its error rate on the 4 `edge_cases` fixtures (such as giant marker digits and highlighter overlays).
- Local open-weight VLMs such as Ollama `gemma3:27b` or `qwen2.5-vl` are strong local middle-ground candidates between Apple Vision and cloud APIs, and are not yet included in this checked-in table.

## Practical takeaway

Match the recognizer to the job instead of defaulting to the heaviest model:

- Use **Supernote's built-in offline recognition** if you write mostly prose or bilingual notes and want zero setup and full offline privacy.
- Use **Apple Vision (`vision-accurate`)** on macOS if you batch-process exported PNGs or PDFs of clean notes locally and want sub-second speed without an API key.
- Use a **fast, lightweight vision LLM** (cloud or local Ollama/vLLM) when your notebooks rely on Bullet Journal signifiers, strikethroughs, indented outlines, tables, or diagrams that downstream tools need to parse accurately.

---

*Methodology, dataset fixtures, raw per-page JSON transcripts, and scripts to run your own local or cloud models against the same suite live in [`evals/ocr/`](../../evals/ocr/README.md).*
