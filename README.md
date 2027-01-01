# Open Private Cloud for Supernote

A lightweight, self-hosted Python private cloud server, offline `.note` toolkit, and optional AI knowledge hub for your Ratta Supernote (Nomad, A5 X2 Manta, A5 X, A6 X).

<p align="center">
  <img src="docs/static-assets/web-files-explorer.png" alt="Open Private Cloud for Supernote Web UI showing synced folders and handwritten .note thumbnails" width="840">
</p>

[![GitHub Repository](https://img.shields.io/badge/GitHub-allenporter%2Fsupernote-181717.svg?logo=github)](https://github.com/allenporter/supernote)
[![Documentation](https://img.shields.io/badge/docs-manual-blue.svg)](https://allenporter.github.io/supernote/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://github.com/allenporter/supernote/blob/main/LICENSE)

> **Unofficial Community Project:** We love [Ratta](https://supernote.com/)'s hardware and built this project for the Supernote community. It is an independent open-source project and is not affiliated with, endorsed by, or sponsored by Shanghai Ratta Smart Technology Co., Ltd. *Supernote* and *Ratta* are trademarks of Shanghai Ratta Smart Technology Co., Ltd.

---

## Start Small—Everything Is Optional

Unlike the official multi-container Java, MariaDB, and Redis Private Cloud stack (~2 GB+ RAM), Open Private Cloud runs in a single Python process backed by SQLite. Every major feature is an optional component that isn't even imported when turned off, so you only pay for what you use:

| Tier | Memory Footprint | What's Included | AI Required? |
| :--- | :--- | :--- | :---: |
| **1. Bare Sync Server** | ~135 MB RAM | Drop-in Private Cloud sync for Raspberry Pi / NAS, storage quotas (disables Web UI and MCP) | No |
| **2. Web Workspace & Integrations** | ~160 MB idle (~310 MB peak) | 4-tab Web UI (Files with cross-notebook Timeline & Jump to Day calendar, Digests, Tasks, Wiki), one-click `.note` PDF export, `.ics` calendar feeds, webhooks, built-in Supernote keyword search | No |
| **3. Optional AI & Knowledge Hub** | ~160 MB idle + chosen model | Handwriting & diagram OCR, annotated PDF (`.pdf` + `.pdf.mark`) pairing with merged render, OCR, and annotation-first summaries, searchable PDF export with TOC bookmarks, standalone image OCR, hybrid semantic search, opt-in LLM Wiki + Obsidian export, MCP server for Claude/Cursor | Optional (Gemini or local Ollama/vLLM) |
| **4. Offline `.note` Toolkit** | CLI / library only | Parse `.note` files, convert to PDF/PNG/SVG, or author Bullet Journal `.note` files from Markdown—no server needed | No |

---

## Compatibility

| Area | Support Status | Notes |
| :--- | :--- | :--- |
| **Supernote Tablets** | Nomad (A6 X2), Manta (A5 X2), A5 X, A6 X | Native Private Cloud sync (`Note`, `Document`, `EXPORT`, `INBOX`, `SCREENSHOT`), live Socket.IO updates, To-Dos, and Digests. |
| **Chauvet Firmware & `.note` Files** | Chauvet 3.28+ (Nomad/Manta), 2.28+ (A5 X/A6 X), and older versions | Parses current and legacy `.note` formats (including headings, keywords, links, and layers). Coverage for third-party Chauvet 3.31+ plugin elements is expanding. |
| **Supernote Partner Apps** | macOS, Windows, iOS, Android | Account login, device activation, file sync, To-Do schedule sync, and Digest sync endpoints are supported. |
| **Server Platforms** | Docker (`linux/amd64`, `linux/arm64`) & Python 3.13+ | Runs on Raspberry Pi, Synology, Unraid, Linux servers, and macOS. See [Self-Hosting & Quickstart](docs/guides/bootstrap_guide.md) for Tailscale and NAS setups. |

---

## What Do You Want to Do?

| If you want to… | Start here |
| :--- | :--- |
| Replace Ratta's 2 GB Private Cloud stack on a Raspberry Pi, NAS, or Docker host | [Self-Hosting & Quickstart Guide](docs/guides/bootstrap_guide.md) |
| Choose between Google Gemini, local Ollama/vLLM, Apple Vision, or zero AI | [Choosing an AI Provider](docs/guides/ai_providers.md) |
| Transcribe handwriting, Bullet Journals, Mermaid diagrams, and whiteboard photos | [Handwriting OCR & Multimodal Workflows](docs/guides/ocr_and_multimodal.md) |
| Search across years of notebooks by keyword or meaning | [Search & Retrieval](docs/guides/search.md) |
| Turn your synced notes and tasks into an Obsidian-ready personal wiki | [LLM Wiki](docs/guides/llm_wiki.md) |
| Connect Claude Desktop, Claude Code, or Cursor to read notes and inspect sketches | [MCP Server & AI Assistants](docs/guides/mcp.md) |
| Export Supernote To-Dos as a calendar feed (`.ics`) or trigger Home Assistant and n8n webhooks | [Webhooks, iCal (`.ics`) & Integrations](docs/guides/webhooks_and_integrations.md) |
| Convert or author `.note` files offline from the terminal or Python | [CLI Reference](docs/reference/cli_reference.md) · [`supernote.notebook`](supernote/notebook/README.md) |

---

## Quick Tour of the Web UI

Browse synced folders with rendered `.note` cover thumbnails, switch to the **Timeline** view (`#/timeline`) to browse pages written or edited on any day across all notebooks with a **Jump to Day** mini-calendar (plus optional AI summary blurbs and handwritten-date matching), open handwritten pages side-by-side with AI Markdown transcripts (including rendered Mermaid diagrams), review reading digests, manage synced tasks, or curate your opt-in LLM Wiki—all in a mobile-friendly editorial Web UI.

<p align="center">
  <img src="docs/static-assets/web-notebook-viewer.png" alt="Handwritten Notebook Viewer side-by-side with AI Markdown OCR Transcript" width="840">
</p>

<p align="center">
  <img src="docs/static-assets/web-tasks-dashboard.png" alt="Tasks and Schedule Dashboard with task lists, priorities, due dates, and iCal feed export" width="840">
</p>

<p align="center">
  <img src="docs/static-assets/web-wiki-reader.png" alt="LLM Wiki Reader with clickable wikilinks, backlinks, provenance sources, and Obsidian export" width="840">
</p>

---

## Quick Start

For [Docker Compose](docker-compose.yml), Tailscale, Synology, Unraid, Caddy/Nginx reverse proxies, and backups, see the [Self-Hosting & Quickstart Guide](docs/guides/bootstrap_guide.md).

### 1. Start the server

**Zero-AI sync server (Docker Compose, Docker, or Python):**

```bash
curl -fsSLO https://raw.githubusercontent.com/allenporter/supernote/main/docker-compose.yml
mkdir -p storage && chown -R 1000:1000 storage
docker compose up -d
```

```bash
pip install "supernote[all]"       # Server + cloud/admin CLI (or supernote[server] for server only)
supernote serve
```

Pre-built `ghcr.io/allenporter/supernote:latest` images are published for both `linux/amd64` and `linux/arm64`. To run in **Bare Sync Mode (~135 MB RAM)** without the Web UI or MCP server:

```bash
SUPERNOTE_WEB_ENABLED=false SUPERNOTE_MCP_ENABLED=false supernote serve
```

**Add optional AI (Google Gemini default or local Ollama/vLLM):**

Set `SUPERNOTE_GEMINI_API_KEY` to enable handwriting OCR, summaries, and hybrid search with `gemini-3.5-flash-lite` and `gemini-embedding-2` (or point `config/config.yaml` at a local Ollama, llama.cpp, or vLLM server so notes never leave your network). See [Choosing an AI Provider](docs/guides/ai_providers.md) for OCR/search benchmarks, local configs, and API data-retention policies.

### 2. Create your admin account

The first registered user becomes the administrator and closes public registration:

```bash
supernote admin --url http://localhost:8080 user add you@example.com
```

If you are running with Docker Compose, run the same command inside the container:

```bash
docker exec -it supernote supernote admin --url http://localhost:8080 user add you@example.com
```

### 3. Pair your Supernote

1. On your tablet, open **Settings → Sync → Supernote Cloud** and choose **Private Cloud**.
2. Enter your server URL (for example, `http://192.168.1.5:8080`) and sign in with your new account.
3. Tap **Sync**.

---

## Documentation

### Guides
- [Self-Hosting & Quickstart](docs/guides/bootstrap_guide.md)
- [Choosing an AI Provider](docs/guides/ai_providers.md) (Gemini vs. local Ollama/vLLM vs. no AI, benchmarks, and data policies)
- [Handwriting OCR & Multimodal Workflows](docs/guides/ocr_and_multimodal.md)
- [Search & Retrieval](docs/guides/search.md)
- [LLM Wiki](docs/guides/llm_wiki.md)
- [MCP Server & AI Assistants](docs/guides/mcp.md)
- [Webhooks, iCal (`.ics`) & Integrations](docs/guides/webhooks_and_integrations.md)

### Articles & Research
- [Benchmarking Handwriting OCR on Supernote Pages](docs/articles/handwriting_ocr_benchmarks.md) (on-device MyScript vs. Apple Vision vs. Gemini on Bullet Journals and diagrams)
- [Searching Handwritten Journals for AI Context](docs/articles/local_hybrid_search.md) (keyword, vector, and hybrid retrieval benchmarks across local Ollama and cloud embeddings)

### Reference & Operations
- [Configuration Reference](docs/reference/configuration.md) (`config.yaml` & `SUPERNOTE_*` environment variables)
- [CLI Reference](docs/reference/cli_reference.md) (`supernote` local, cloud, and admin commands)
- [Prometheus & Grafana Monitoring](docs/reference/monitoring.md)
- [Security & Threat Model](docs/reference/security.md)
- [OCR Benchmarks](evals/ocr/RESULTS.md) · [Search & Embedding Benchmarks](evals/search/RESULTS.md)

### Architecture & Python SDK
- [Server Component Catalog](docs/architecture/components.md) · [Server & Sync Protocol](docs/architecture/server_architecture.md) · [Binary `.note` Format Spec](docs/architecture/notebook_spec.md)
- Python packages: [`supernote.server`](supernote/server/README.md) · [`supernote.client`](supernote/client/__init__.py) · [`supernote.notebook`](supernote/notebook/README.md) · [`supernote.models`](supernote/models/README.md)

---

## Community Ecosystem

Other open-source projects integrate with Open Private Cloud or build on the `supernote` Python library:

- [TWDickson/supernote-bridge](https://github.com/TWDickson/supernote-bridge): Obsidian plugin that syncs notebooks, OCR transcripts, titles, and links from Open Private Cloud.
- [roofone/inkbridge](https://github.com/roofone/inkbridge): Two-way Supernote and Notion sync built on the `supernote` Python library.
- [HoldenStill/sn-tui](https://github.com/HoldenStill/sn-tui): Terminal-native Rust viewer, exporter, and sync manager with Open Private Cloud support.
- [allenporter/home-assistant-supernote-cloud](https://github.com/allenporter/home-assistant-supernote-cloud): Home Assistant integration for storage monitoring, To-Do lists, and Assist queries.

---

## Installation & Contributing

```bash
pip install supernote              # Offline .note parser, converter & Markdown authoring
pip install "supernote[client]"    # + Async Cloud API client & cloud/admin CLI
pip install "supernote[server]"    # + Private Cloud server, Web UI, AI & MCP
pip install "supernote[all]"       # Everything
```

Contributions are welcome! See [Contributing](docs/CONTRIBUTING.md) and the [Database Migration Guide](docs/architecture/schema_migration_guide.md) to get started locally with `./script/bootstrap`, `./script/test`, `./script/lint`, and `./script/docs`.
