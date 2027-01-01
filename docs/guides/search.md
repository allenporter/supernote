# Search & Retrieval

You can search across all of your synced `.note` notebooks, annotated PDFs (`.pdf` + `.pdf.mark` pairs), and standalone images from the Web UI (`Cmd/Ctrl+K`), the CLI (`supernote cloud search`), or an AI assistant connected over MCP.

With no AI configured, search matches the native page keywords you tag on your Supernote tablet (plus any existing OCR transcripts). When you add an OCR provider and an embedding model, it automatically upgrades to hybrid search across your full handwritten text, combining exact keyword matching with semantic similarity.

## Keyword search vs. hybrid search

| Mode | Requires AI? | Best for | Typical speed |
| :--- | :---: | :--- | :--- |
| Keyword search (default) | No | Native Supernote page keywords, exact words in transcripts, `#tags`, filenames, and date filters | ~4 ms |
| Hybrid search (keyword + embeddings) | Optional (cloud or local) | Concept queries using different wording (*"backyard drainage sketch"*), paraphrases, and multilingual notes | ~24–69 ms |

In hybrid mode, the server runs both keyword matching and semantic (embedding) search and merges the results. Exact `#tags` and names still rank at the top, while natural-language questions can still find pages that never used your exact search terms.

## Picking an embedding model

We benchmarked cloud and local embedding models across 100 notebook pages and 60 queries in [Searching Handwritten Journals for AI Context](../articles/local_hybrid_search.md) (full tables in [evals/search/RESULTS.md](../../evals/search/RESULTS.md)).

- Google Gemini (`gemini-embedding-2`) is the recommended cloud default. It scored highest across exact, paraphrase, and multilingual queries (~69 ms median latency) and turns on automatically when you set `SUPERNOTE_GEMINI_API_KEY`.
- Ollama (`embeddinggemma`) is the recommended local option. Everything stays on your own machine, latency is ~24 ms, and hybrid accuracy stays close to cloud models.
- Leaving embeddings unconfigured is also fine if you want zero AI dependencies. You still get fast keyword search over native Supernote page keywords and any existing transcripts.

To use local embeddings with Ollama, add this to `config/config.yaml`:

```yaml
ai:
  providers:
    ollama:
      type: openai
      base_url: "http://localhost:11434/v1"
  embedding:
    provider: ollama
    model: embeddinggemma
```

See [Choosing an AI Provider](./ai_providers.md) for provider tradeoffs and local setup, or the [Configuration Reference](../reference/configuration.md) for all provider options.

## Searching in practice

In the Web UI, press `Cmd+K` (macOS) or `Ctrl+K` (Windows/Linux) from any tab to search across notebooks and standalone images, filter by notebook name or date range, and jump directly to the matching page.

<p align="center">
  <img src="../static-assets/guides/web-hybrid-search.png" alt="Global Cmd/Ctrl+K search modal showing ranked notebook content and file matches" width="840">
</p>

From the terminal:

```bash
# Search across all notebooks
supernote cloud search "backyard drainage plan"

# Narrow by notebook name and date range
supernote cloud search "Q2 budget" --name-filter "Work" --after 2026-04-01 --before 2026-06-30
```

See the [CLI Reference](../reference/cli_reference.md) for all search flags, or the [MCP Guide](./mcp.md) to see how AI assistants use `search_notebook_chunks`.
