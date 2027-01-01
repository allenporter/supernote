# Searching Handwritten Journals for AI Context: Keyword, Vector, and Hybrid Benchmarks

One of the best uses for digitizing a handwritten Bullet Journal is reflection: looking back across months of daily logs, health trackers, reading notes, and project spreads to see patterns or pull up prior context before a decision. Increasingly, that also means giving an AI assistant a search tool over your notebooks so you can ask questions like *"what did I notice about my sleep during hot weeks?"* or *"pull everything I tagged `#follow-up` this month."*

In my [earlier handwriting OCR benchmark](./handwriting_ocr_benchmarks.md), `gemini-3.5-flash-lite` handled messy Bullet Journal signifiers, strikethroughs, and diagrams well enough to turn raw Supernote pages into clean Markdown transcripts. Getting clean text out of the pages is only half the problem, though. A Bullet Journal is chronological rapid logging, not a tidy wiki. Related thoughts end up scattered across dozens of pages in shorthand, mixed with occasional OCR typos. An AI assistant querying that journal doesn't remember the exact wording you used three months ago, and it usually operates on a tight `top_n=5` tool budget so it doesn't flood its context window. Exact keyword search misses paraphrased reflection queries completely; pure vector search misses native Supernote `#keywords`, ticket IDs, and serial numbers; and sending years of personal journal entries to a cloud embedding API is a privacy tradeoff many people want to avoid.

To measure how different retrieval setups handle real journal queries, I ran a benchmark (`supernote-search-suite-v1`) over 100 pages across 26 notebooks and 60 ground-truth queries. The suite compares a lexical-only baseline against three cloud embedding models (`gemini:gemini-embedding-2`, `gemini:gemini-embedding-001`, `openai:text-embedding-3-small`) and three local Ollama models (`ollama:embeddinggemma`, `ollama:qwen3-embedding:0.6b`, `ollama:qwen3-embedding:4b`) in both pure-vector and hybrid modes.

Keyword-only search scored 54.8% nDCG@5 (top-5 ranking quality) because it returned zero hits on semantic paraphrases. Pure vector search handled paraphrases (84.4%–99.5% nDCG@5) while dropping to 21.9%–66.7% on tag lookups and missing exact references like `PR #514`, `PLAT-904`, or `SHX78B75UC`. Combining lexical matching with embeddings pushed every model above 91% nDCG@5, with Google's models coming out ahead in both brackets: `gemini:gemini-embedding-2` led cloud embeddings at 97.1% nDCG@5 and 100.0% MRR@5 (putting a relevant page at rank 1 on every answerable query), and locally the 308M-parameter `ollama:embeddinggemma` (593 MB on disk, 768-dim vectors) reached 93.7% nDCG@5 and 97.0% MRR@5, virtually matching `openai:text-embedding-3-small` (94.0%) and beating the much larger `ollama:qwen3-embedding:4b` (92.2%). I tend to reach for Google's models first, so I tried to keep the evaluation impartial. The corpus and relevance labels were written blind before running any model, and the full dataset and per-query traces are checked into the repo if you want to test other models against the same suite.

## The 100-page test suite

The corpus combines 25 real Gemini OCR transcripts from Supernote pages (Nomad Bullet Journal dailies and monthlies, diagrams, English prose, and French, Spanish, and Turkish study sheets) with 75 synthetic pages modeling a year of personal and work journaling: Q3/Q4 Bullet Journal logs, health and sleep logs, reading notes, engineering postmortems, household logs, travel notebooks, native Supernote `#keywords`, undated pages, and realistic OCR typos.

To keep retrieval assumptions out of the ground truth, the corpus, queries, and graded relevance labels (2 for primary match, 1 for secondary match) were written in three separate passes without inspecting the search code. The 60 queries cover six patterns an assistant or human hits during review and context retrieval:

- 10 tag-lookup queries matching native Supernote page keywords (`#follow-up`, `#rehab`, `#postmortem`, `#京都`).
- 10 exact-reference queries covering PR numbers, ticket IDs, appliance serials, multilingual phrases, and an OCR typo.
- 12 semantic-paraphrase queries phrased in an assistant's own words with no shared content words against the target page.
- 10 mixed-intent queries combining a `#tag` or domain term with natural-language context (`#follow-up teeth grinding mouthguard`, `#q4-planning disaster recovery standby cost`).
- 8 scoped-filter queries restricted to a specific notebook or date range (such as `deadlift` between October 15 and November 20).
- 10 unanswerable queries on topics absent from the journal (`#patent-filing`, sourdough starter, Vulkan shaders, ham radio).

Every mode is evaluated at `top_n=5`, matching a typical AI search-tool result budget (full `top_n=10` tables are in the benchmark report):

- **nDCG@5:** Graded ranking quality across the 50 answerable queries, rewarding primary context pages placed at rank 1.
- **MRR@5:** Mean Reciprocal Rank of the first relevant page (100% means every answerable query puts a relevant page at rank 1).
- **Recall@5:** Share of all ground-truth relevant pages pulled into the top 5 results (important when an assistant needs every page of a multi-spread thread).
- **Abstention Rate:** Share of the 10 unanswerable queries where search returns an empty list instead of injecting unrelated journal pages into context.

## Overall results (top 5)

| Model / Baseline | Vector-Only nDCG@5 | Hybrid / Baseline nDCG@5 | Hybrid MRR@5 | Hybrid Recall@5 | Abstention | Latency (Live / Cached) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Random baseline | — | 16.0% | 16.1% | 20.9% | 0.0% | 1.7 ms |
| Keyword-only (no AI) | — | 54.8% | 59.0% | 49.3% | 90.0% | 4.0 ms |
| `gemini:gemini-embedding-2` | 86.4% | 97.1% | 100.0% | 93.7% | 0.0% | 184.4 ms / 68.8 ms |
| `gemini:gemini-embedding-001` | 87.9% | 95.5% | 98.0% | 93.2% | 0.0% | 173.7 ms / 69.4 ms |
| `openai:text-embedding-3-small` | 77.6% | 94.0% | 98.0% | 89.5% | 0.0% | 148.3 ms / 50.9 ms |
| `ollama:embeddinggemma` | 76.6% | 93.7% | 97.0% | 90.2% | 0.0% | 38.9 ms / 23.5 ms |
| `ollama:qwen3-embedding:4b` | 72.5% | 92.2% | 95.7% | 89.7% | 0.0% | 83.9 ms / 58.9 ms |
| `ollama:qwen3-embedding:0.6b` | 72.9% | 91.3% | 95.7% | 89.8% | 0.0% | 42.9 ms / 28.9 ms |

MRR@5, Recall@5, and Abstention reflect the Hybrid / Baseline mode. Vector-Only scores above use a 0.25 cosine similarity floor; dropping that floor lifts `openai:text-embedding-3-small` to 82.7% and `ollama:embeddinggemma` to 77.4%, and leaves the other four models unchanged.

The two latency columns measure different stages of a tool call. In the benchmark runner, unfloored vector search runs first with a cold query cache, so its median latency (38.9 ms for local `embeddinggemma`, 184.4 ms for `gemini-embedding-2`) includes the live embedding call plus the SQLite cosine scan. Floored and hybrid runs reuse the cached query vector, so their timings (23.5 ms vs. 68.8 ms) isolate local scan and lexical merge time, which scales with vector dimensionality (768 dims for `embeddinggemma` vs. larger cloud and 4B vectors). Full `top_n=5` and `top_n=10` tables are in [Search & Embedding Benchmarks](../../evals/search/README.md).

## Where each approach breaks for journal context

Splitting nDCG@5 by query category shows why an assistant needs both signals:

| Category (queries) | Keyword-Only | `embeddinggemma` (Pure Vector) | `embeddinggemma` (Hybrid) | `gemini-embedding-2` (Hybrid) |
| :--- | ---: | ---: | ---: | ---: |
| Tag lookups (10) | 89.0% | 47.8% | 91.5% | 94.2% |
| Exact references (10) | 88.3% | 54.6% | 94.6% | 99.6% |
| Semantic paraphrases (12) | 0.0% | 96.4% | 96.4% | 99.5% |
| Mixed intent (10) | 32.5% | 89.7% | 87.4% | 92.3% |
| Scoped filters (8) | 80.5% | 94.2% | 99.0% | 100.0% |

### Reflection paraphrases, shorthand, and OCR typos

On semantic paraphrases, keyword search scored 0.0% across all 12 queries. One page in `Health_Training_Log.note` reads:

```text
2026-08-19 - Sleep Hygiene & HRV Recovery Experiment (3-Week Log)
Noticed resting HR creeping 49 -> 55 bpm and waking at 3:15 AM wired during hot weeks.
Protocol changes tested Aug 1-19:
1) Hard caffeine cutoff at 11:30 AM (switched afternoon espresso to decaf Swiss Water bean)
2) Bedroom mini-split set to 66F + blackout side channels on window shade
```

When an assistant searches `"middle of the night insomnia and elevated pulse in warm weather"`, zero content words match (`insomnia` vs. `waking at 3:15 AM wired`, `elevated pulse` vs. `resting HR creeping 49 -> 55 bpm`, `warm weather` vs. `hot weeks`). Keyword search returns nothing. `ollama:embeddinggemma` puts that log at rank 1 and reaches 96.4% nDCG@5 (100.0% Recall@5) across all 12 paraphrase queries, ahead of `qwen3-embedding:0.6b` (84.4%) and `qwen3-embedding:4b` (89.7%).

The same problem happens when combining a tag with natural wording. A dental visit page tagged `follow-up` logs `"Heavy bruxism wear facets on acrylic nightguard from spring work stress"`, never using the words "teeth grinding" or "mouthguard." Searching `"#follow-up teeth grinding mouthguard"` scored 0.00 with keyword-only search and 1.00 with `embeddinggemma`.

Embeddings also absorb minor OCR mistakes. A product review page has a single transposed letter in its title (`Self-Serve onboaridng Funnel Drop-off Review`). Querying `"onboarding funnel"` missed completely with keyword-only search (0.00), while every embedding model still retrieved the page.

### Native Bullet Journal tags and exact references

Pure vector search flips those failure modes around. During a weekly review, asking an assistant to pull every page tagged `#follow-up` needs to surface 5 pages spread across daily Bullet Journal logs, engineering notes, product notes, and health logs. Because Supernote stores native page keywords in metadata separately from the handwritten body text, pure vector search over transcripts scored 0.00 on `#follow-up` and `#postmortem` across `embeddinggemma`, `qwen3-embedding:4b`, and `openai:text-embedding-3-small`. Hybrid search recovered all 5 `#follow-up` pages (1.00 nDCG@5) and lifted tag lookups on `embeddinggemma` from 47.8% to 91.5% (and on `qwen3-embedding:0.6b` from 21.9% to 91.0%).

Exact references behave the same way. Searching for a Bullet Journal entry mentioning `PR #514`, a ticket ID (`PLAT-904`), an error string (`ENHANCE_YOUR_CALM`), or a Bosch dishwasher model logged in household notes (`SHX78B75UC`) returned 0.00 nDCG@5 with pure `ollama:embeddinggemma`; none of the four reached the top 5. Subword tokenizers fragment opaque codes into pieces with little semantic neighborhood. Adding lexical search restored all four to rank 1 (1.00).

### When a descriptive assistant query triggers a tag collision

On mixed-intent queries, every model dipped slightly in hybrid mode compared to pure embeddings (`embeddinggemma` moved from 89.7% to 87.4%; `gemini-embedding-001` moved from 91.4% to 86.8%).

One query shows why: `"monthly Ally savings buckets for car maintenance, home repairs, and 2027 travel fund"`. Pure `embeddinggemma` ranked the household sinking-funds page #1 (1.00 nDCG@5). In hybrid mode, the word `maintenance` inside `"car maintenance"` matched a native `maintenance` keyword tag on a garage dust-collection page, pushing the woodworking note above the budget page and dropping the query to 0.63. When an assistant writes a verbose natural-language query, treating an incidental word as a high-weight tag match can displace the right semantic hit.

### Context pollution on unanswerable queries

For a human skimming a search box, irrelevant results are a minor annoyance. For an AI assistant using search as personal memory, they pollute the prompt with unrelated journal entries.

- Keyword-only search abstained on 9 of 10 unanswerable queries (90.0%), returning an empty list for `#patent-filing`, `"sourdough starter levain feeding and boule scoring"`, and `"Vulkan SPIR-V tessellation shader"`. Its one false positive was `"PADI open water scuba diving regulator maintenance"`, tripped by that same `maintenance` keyword tag.
- Every vector and hybrid configuration posted 0.0% abstention, returning 5 unrelated pages even with a 0.25 cosine similarity floor.

A single fixed cosine threshold also behaves unevenly across models. On `gemini-embedding-2`, `gemini-embedding-001`, and both `qwen3-embedding` models, a 0.25 floor changed nDCG@5 by 0.0% because nearly every page cleared 0.25. On `openai:text-embedding-3-small`, that same 0.25 floor dropped scoped-filter nDCG@5 from 99.0% to 75.4% and overall Recall@5 from 82.7% to 73.7%, while raising Precision@5 from 28.4% to 43.0%. Because cosine score distributions are model-specific, letting an assistant reliably hear "nothing in your journal matches" requires per-model threshold calibration or a second-stage reranker.

## Caveats

- A 100-page archive is small enough that brute-force cosine scans in SQLite finish in 20–65 ms. Multi-year archives with tens of thousands of pages will need an approximate vector index (such as `sqlite-vec` or HNSW) or date/notebook pre-filtering.
- Only 25 of the 100 pages come from real OCR'd Supernote files; the other 75 are synthetic notebooks authored to cover tags, date windows, multilingual text, and OCR typos.
- Prepending native page keywords into the embedded text (for example, `Keywords: postmortem, kafka`) would raise pure-vector scores on tag lookups, though it would not fix exact alphanumeric lookups like `PR #514`, `PLAT-904`, or `SHX78B75UC`.
- Local Ollama timings depend on hardware and whether the model stays loaded in memory; cold-loading a 4B embedding model adds startup overhead that steady-state medians hide.

If you want an AI assistant to pull context from a handwritten Bullet Journal without sending your transcripts to a hosted embedding API, pairing lexical/tag search with local `ollama:embeddinggemma` gets close to cloud quality (93.7% vs. 97.1% nDCG@5; 90.2% vs. 93.7% Recall@5) in a 593 MB model at ~40 ms live query latency. Cloud `gemini-embedding-2` still leads on pure paraphrases and rank-1 consistency (100.0% vs. 97.0% MRR@5), and neither setup avoids feeding irrelevant pages on unanswerable queries without model-specific thresholding or reranking.

---

*Dataset manifest, raw per-model JSON traces, and scripts to benchmark other local or cloud embedding models against the same 100-page corpus are in [`evals/search/`](../../evals/search/README.md).*
