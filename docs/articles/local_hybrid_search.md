# Searching Handwritten Notes Locally: Keyword, Vector, and Hybrid Benchmarks

Once a notebook archive grows past a few dozen files, plain text search over OCR transcripts starts missing things you know you wrote down. You remember jotting notes about water chemistry for pour-over coffee, not the exact phrases "General Hardness" or "bicarbonate buffer." Switching to pure vector search fixes paraphrases, then immediately breaks when you look up a dishwasher model number, a Jira ticket, or a native Supernote page keyword. Sending years of personal notebooks to a cloud embedding API is another tradeoff many people want to avoid.

To measure where keyword search, pure vector search, and hybrid search actually succeed and break on e-ink notes, I ran a benchmark (`supernote-search-suite-v1`) over 100 pages across 26 notebooks and 60 ground-truth queries. The suite tests three cloud embedding models (`gemini:gemini-embedding-2`, `gemini:gemini-embedding-001`, `openai:text-embedding-3-small`) and three local Ollama models (`ollama:embeddinggemma`, `ollama:qwen3-embedding:0.6b`, `ollama:qwen3-embedding:4b`) against the same lexical baseline.

Keyword-only search scored 54.8% nDCG@5 because it returned zero hits on semantic paraphrases. Pure vector search solved paraphrases (84.4%–99.5% nDCG@5) while dropping to 21.9%–66.7% on native tag lookups and missing exact alphanumeric identifiers like `SHX78B75UC` or `PLAT-904`. Combining lexical matching with embeddings pushed every model above 91% nDCG@5. Locally, the 308M-parameter `ollama:embeddinggemma` (593 MB on disk, 768-dim vectors) reached 93.7% nDCG@5 and 97.0% MRR@5 in hybrid mode, virtually tying `openai:text-embedding-3-small` (94.0%) and beating the much larger `ollama:qwen3-embedding:4b` (92.2%), while trailing `gemini:gemini-embedding-2` (97.1%) by 3.4 points.

## The 100-page test suite

The corpus combines 25 real OCR'd Supernote pages (Bullet Journals, diagrams, English prose, and French, Spanish, and Turkish study sheets) with 75 synthetic pages covering engineering postmortems, household logs, woodworking projects, book notes, bilingual Japanese travel pages, native Supernote `#keywords`, legacy undated pages, and realistic OCR typos.

To keep ranking assumptions out of the ground truth, the corpus, queries, and graded relevance labels (2 for primary match, 1 for secondary match) were authored in three separate passes without looking at the retrieval code. The 60 queries split into six categories:

- 10 `tag_lookup` queries matching native Supernote page keywords (`#postmortem`, `#follow-up`, `#京都`).
- 10 `exact_lexical` queries covering appliance serials, ticket IDs, PR numbers, multilingual phrases, and one OCR typo.
- 12 `semantic_paraphrase` queries with no shared content words against the target page.
- 10 `hybrid_intent` queries mixing a `#tag` or technical term with natural-language intent.
- 8 `scoped_filters` queries restricted by notebook filename or page date range.
- 10 `unanswerable_negative` queries on topics absent from the archive (`#patent-filing`, sourdough starter, Vulkan shaders, ham radio).

Every retrieval mode is scored at `top_n=5` (matching a compact search modal or AI tool cutoff; `top_n=10` tables are in the full report):

- **nDCG@5:** Graded ranking quality across the 50 answerable queries, rewarding primary matches placed at rank 1.
- **MRR@5:** Mean Reciprocal Rank of the first relevant page (100% means every answerable query puts a relevant page at rank 1).
- **Recall@5:** Share of all ground-truth relevant pages found within the top 5 hits.
- **Abstention Rate:** Share of the 10 unanswerable queries where search returns an empty list instead of unrelated filler.

## Overall results (top 5)

| Model / Baseline | Vector-Only nDCG@5 | Hybrid / Baseline nDCG@5 | MRR@5 | Recall@5 | Abstention | Latency (Live / Cached) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `random` baseline | — | 16.0% | 16.1% | 20.9% | 0.0% | 1.7 ms |
| `keyword_only` (no AI) | — | 54.8% | 59.0% | 49.3% | 90.0% | 4.0 ms |
| `gemini:gemini-embedding-2` | 86.4% | 97.1% | 100.0% | 93.7% | 0.0% | 184.4 ms / 68.8 ms |
| `gemini:gemini-embedding-001` | 87.9% | 95.5% | 98.0% | 93.2% | 0.0% | 173.7 ms / 69.4 ms |
| `openai:text-embedding-3-small` | 77.6% | 94.0% | 98.0% | 89.5% | 0.0% | 148.3 ms / 50.9 ms |
| `ollama:embeddinggemma` | 76.6% | 93.7% | 97.0% | 90.2% | 0.0% | 38.9 ms / 23.5 ms |
| `ollama:qwen3-embedding:4b` | 72.5% | 92.2% | 95.7% | 89.7% | 0.0% | 83.9 ms / 58.9 ms |
| `ollama:qwen3-embedding:0.6b` | 72.9% | 91.3% | 95.7% | 89.8% | 0.0% | 42.9 ms / 28.9 ms |

Pure Vector scores above use a 0.25 cosine similarity floor (`embedding_floored`). Removing that floor changes `openai:text-embedding-3-small` to 82.7% and `ollama:embeddinggemma` to 77.4%, and leaves the other four models unchanged.

The two latency numbers measure different parts of a query. In the benchmark runner, unfloored vector search executes first on a cold query cache, so its median latency (38.9 ms for local `embeddinggemma`, 184.4 ms for `gemini-embedding-2`) includes the live embedding call plus the SQLite cosine scan. Floored and hybrid runs reuse the cached query vector, so their timings (23.5 ms vs. 68.8 ms) isolate local scan and lexical merge time, which scales with vector size (768 dimensions for `embeddinggemma` vs. larger cloud and 4B vectors). Full `top_n=5` and `top_n=10` tables are in [Search & Embedding Benchmarks](../../evals/search/README.md).

## Where each approach fails

Splitting nDCG@5 by query category shows why neither lexical nor vector search holds up alone:

| Category (queries) | `keyword_only` | `embeddinggemma` (Pure Vector) | `embeddinggemma` (Hybrid) | `gemini-embedding-2` (Hybrid) |
| :--- | ---: | ---: | ---: | ---: |
| `tag_lookup` (10) | 89.0% | 47.8% | 91.5% | 94.2% |
| `exact_lexical` (10) | 88.3% | 54.6% | 94.6% | 99.6% |
| `semantic_paraphrase` (12) | 0.0% | 96.4% | 96.4% | 99.5% |
| `hybrid_intent` (10) | 32.5% | 89.7% | 87.4% | 92.3% |
| `scoped_filters` (8) | 80.5% | 94.2% | 99.0% | 100.0% |

### Paraphrases and OCR typos

On `semantic_paraphrase`, keyword search scored 0.0% across all 12 queries. One target page (`Book_And_History_Notes.note`) contains reading notes on Jonathan Gagné's *The Physics of Filter Coffee*:

```text
2026-06-11 - Jonathan Gagné, "The Physics of Filter Coffee" + Espresso Water Chemistry
- General Hardness (GH: Mg2+ & Ca2+) pulls flavor compounds; Alkalinity (KH: HCO3-
  bicarbonate buffer) neutralizes organic fruit acids!
- High KH (>70 ppm as CaCO3) makes washed Ethiopian/Colombian roasts taste flat, chalky, muted
```

Searching `"mineral balance for morning pour-over so beans aren't dull or overly sharp"` shares no content words with that page, so lexical matching returns nothing. `ollama:embeddinggemma` puts the page at rank 1 and achieves 96.4% nDCG@5 (100.0% Recall@5) across the full paraphrase slice, ahead of both `qwen3-embedding:0.6b` (84.4%) and `qwen3-embedding:4b` (89.7%).

Embeddings also absorb minor handwriting OCR mistakes. One product note has a transposed letter in its heading (`Self-Serve onboaridng Funnel Drop-off Review`). Querying `"onboarding funnel"` returned nothing in `keyword_only` (0.00), while every embedding model retrieved the page.

### Serial numbers, ticket IDs, and native tags

Pure vector search flips those failure modes around. A household maintenance page logs appliance details:

```text
2026-09-03 - Kitchen & Laundry Appliance Serials / Filter Log
- Bosch 800 Dishwasher: Model SHX78B75UC | S/N FD040201984 (installed Mar 2024)
```

Searching `SHX78B75UC` with pure `ollama:embeddinggemma` returned 0.00 nDCG@5 (the page did not make the top 5). The same thing happened on `ENHANCE_YOUR_CALM`, `PLAT-904`, and `PR #514`. Subword tokenizers split opaque codes and identifiers into arbitrary fragments that carry little semantic signal. Pairing vector scores with lexical matching restored all four queries to rank 1 (1.00).

Native Supernote page keywords create a similar gap. A user can tag a page with `postmortem` or `follow-up` on the tablet without writing those exact words in the body ink. In the suite, an incident page titled `2026-01-14 - Billing Consumer Lag Spike (SEV-2)` carries native keywords `postmortem` and `kafka` without the word "postmortem" in the transcript. Because embeddings index page transcripts, pure vector search scored 0.00 on `#postmortem` and `#follow-up` across `embeddinggemma`, `qwen3-embedding:4b`, and `openai:text-embedding-3-small`. Hybrid search lifted `tag_lookup` nDCG@5 from 47.8% to 91.5% on `embeddinggemma` and from 21.9% to 91.0% on `qwen3-embedding:0.6b`.

### Why hybrid fusion occasionally drops a rank

On `hybrid_intent`, every model dipped slightly in hybrid mode compared to pure embeddings (`embeddinggemma` moved from 89.7% to 87.4%; `gemini-embedding-001` moved from 91.4% to 86.8%).

One query shows why: `"monthly Ally savings buckets for car maintenance, home repairs, and 2027 travel fund"`. Pure `embeddinggemma` ranked the household budget page #1 (1.00 nDCG@5). In hybrid mode, the word `maintenance` in `"car maintenance"` triggered a native keyword tag hit on a garage dust-collection page tagged `maintenance`, pushing the woodworking page ahead of the budget page and dropping the query to 0.63. Treating an incidental word inside a long natural-language query as a high-weight tag match can outrank the right semantic hit.

### Unanswerable queries and uncalibrated cosine floors

None of the vector or hybrid modes know when to return zero results:

- `keyword_only` abstained on 9 of 10 unanswerable queries (90.0%), returning an empty list for `#patent-filing`, `"sourdough starter levain feeding and boule scoring"`, and `"Vulkan SPIR-V tessellation shader"`. Its lone false positive was `"PADI open water scuba diving regulator maintenance"`, tripped by that same `maintenance` keyword tag.
- Every vector and hybrid configuration posted 0.0% abstention, returning 5 unrelated pages even with a 0.25 cosine similarity floor.

A single hard-coded cosine threshold also behaves very differently across models. On `gemini-embedding-2`, `gemini-embedding-001`, and both `qwen3-embedding` models, a 0.25 floor changed nDCG@5 by 0.0% because almost every page in the corpus cleared 0.25. On `openai:text-embedding-3-small`, that identical 0.25 floor dropped `scoped_filters` nDCG@5 from 99.0% to 75.4% and overall Recall@5 from 82.7% to 73.7%, while lifting Precision@5 from 28.4% to 43.0%. Cosine score geometry varies by model, so reliable "no results" behavior requires per-model calibration or a second-stage reranker.

## Caveats

- A 100-page archive is small enough that brute-force cosine scans in SQLite finish in 20–65 ms. Vaults with tens of thousands of pages will need an approximate vector index (such as `sqlite-vec` or HNSW) or narrower pre-filtering.
- Only 25 of the 100 pages come from real OCR'd Supernote files; the other 75 are synthetic notebooks authored to cover tags, date bounds, multilingual text, and OCR typos.
- Prepending native page keywords into the embedded text (for example, `Keywords: postmortem, kafka`) would raise pure-vector scores on `tag_lookup`, though it would not solve exact alphanumeric lookups like `SHX78B75UC` or `PLAT-904`.
- Local Ollama timings depend on hardware and whether the model is warm in memory; cold-loading a 4B embedding model adds startup latency that steady-state medians hide.

If you want local search over handwritten notes without sending transcripts to a cloud API, pairing lexical search with `ollama:embeddinggemma` gets close to hosted embeddings (93.7% vs. 97.1% nDCG@5) in a 593 MB model at ~40 ms live query latency. Cloud `gemini-embedding-2` still leads on pure paraphrases and rank-1 consistency (100.0% vs. 97.0% MRR@5), and neither option avoids low-relevance filler on unanswerable queries without model-specific thresholding or reranking.

---

*Dataset manifest, raw per-model JSON traces, and scripts to benchmark other local or cloud embedding models against the same 100-page corpus are in [`evals/search/`](../../evals/search/README.md).*
