# Configuration Reference

The **Open Private Cloud for Supernote** server is configured via a YAML configuration file (`config/config.yaml` by default) and `SUPERNOTE_*` environment variables, parsed and validated by `supernote.server.config.ServerConfig`.

---

## Configuration Resolution & Priority

When `supernote.server.config.ServerConfig.load` and `supernote.server.components.config.service.ConfigService` resolve configuration at startup, settings follow four priority tiers (`env > yaml > database > default`):

1. **Environment Variables (`env`)**:
   - Any `SUPERNOTE_*` environment variable overrides `config.yaml`, database overrides, and built-in defaults, and pins the affected component as read-only (`readOnly: true`).
2. **YAML Configuration File (`yaml`)**:
   - Checks `--config-dir` CLI flag, or `SUPERNOTE_CONFIG_DIR` environment variable (defaults to `config` locally, `/data/config` in Docker), and reads `<config_dir>/config.yaml` if present.
   - Root-level `<domain>:` sections in `config.yaml` (such as `mcp:`, `metrics:`, `events:`, `http:`, `conversion:`, `processor:`, `rapid_log:`, `summary:`, `web_ui:`, `ai:`, `gemini:`, `openai:`, `webhooks:`, `wiki:`) configure the corresponding vertical component domain (`supernote.server.components.<domain>.config`) and take precedence over database overrides. Legacy top-level flat aliases (such as `mcp_enabled`, `mcp_port`, `metrics_enabled`, `web_enabled`, `web_notebook_preview`, `event_log_retention_days`, `proxy_mode`, `prompts_dir`) remain supported and resolve identically. The server never auto-writes a default `config.yaml` on first boot, so unconfigured components remain editable via the database tier.
3. **Database Overrides (`database`) & Generated Secrets**:
   - Components not pinned by `env` or `yaml` can be configured dynamically via `PUT /api/extended/system/components/{domain}` (persisted under `component_config:<domain>` in `CoordinationService`).
   - If `auth.secret_key` (`SUPERNOTE_JWT_SECRET`) is not provided via environment variable or `config.yaml`, `supernote.server.services.user.UserService` automatically generates and persists a random secret key inside the SQLite coordination store (`storage/system/supernote.db`) so tokens survive restarts without manual secret management.
4. **Built-in Defaults (`default`)**:
   - Any setting not supplied by `env`, `yaml`, or `database` falls back to the component's default configuration in `BUILTIN_COMPONENTS` (`supernote.server.components`).

> [!NOTE]
> Boolean environment variables accept `"true"`, `"1"`, `"yes"`, or `"on"` (case-insensitive) as `True`, and any other value as `False`.

---

## Complete `config.yaml` Examples

### Example 1: Zero-Config / Bare Sync Server

Minimal memory footprint (~135 MB RAM). Synchronizes notebooks, documents, and tasks with physical Supernote hardware while disabling the Web UI, background page rasterization, and MCP server.

```yaml
host: 0.0.0.0
port: 8080
storage_dir: storage

web_enabled: false
web_notebook_preview: false
mcp_enabled: false
metrics_enabled: false

auth:
  enable_registration: false
  enable_remote_password_reset: false
```

### Example 2: Full Knowledge Hub with Cloud AI — Google Gemini (Recommended)

Enables the Web UI, MCP server on port `8081`, and background AI pipeline using Google Gemini (`gemini-3.5-flash-lite` or `gemini-3.6-flash`) for handwriting OCR, structured notebook summaries, and vector embeddings. See `supernote.guides.ocr_benchmarks` for accuracy, latency, and cost comparisons across models.

```yaml
host: 0.0.0.0
port: 8080
mcp_enabled: true
mcp_port: 8081
storage_dir: storage
web_enabled: true
web_notebook_preview: true

ai:
  providers:
    gemini:
      api_key: "AIzaSyYourGeminiApiKey"
  ocr:
    provider: gemini
    model: gemini-3.5-flash-lite  # or gemini-3.6-flash
    max_concurrency: 5
  summary:
    provider: gemini
    model: gemini-3.5-flash-lite
    max_concurrency: 5
  embedding:
    provider: gemini
    model: gemini-embedding-2  # see evals/search/RESULTS.md
    max_concurrency: 5

processor:
  enable_pdf_processing: true  # Also OCR/summarize paired PDFs (off by default)
```

### Example 3: Local AI & Named OpenAI-Compatible Providers (`ollama` + `llamacpp`)

Runs 100% locally with zero external API calls using any OpenAI-compatible inference server (`type: openai`). A provider entry's backend implementation defaults to its key name (`gemini`, `openai`, `apple`), or you can set `type: openai` on multiple named entries to route capabilities across distinct local servers:

```yaml
host: 0.0.0.0
port: 8080
mcp_enabled: true
mcp_port: 8081
storage_dir: storage

ai:
  providers:
    ollama:
      type: openai
      # When running Ollama on the host machine:
      # - Native Python: http://localhost:11434/v1
      # - Inside Docker: http://host.docker.internal:11434/v1
      base_url: "http://localhost:11434/v1"
    llamacpp:
      type: openai
      base_url: "http://localhost:8082/v1"
  ocr:
    provider: ollama
    model: gemma3:27b
    max_concurrency: 1
  summary:
    provider: ollama
    model: gemma3:27b
    max_concurrency: 1
  embedding:
    provider: llamacpp
    model: embeddinggemma
    max_concurrency: 1
```

> [!TIP]
> - **Docker to Host Ollama**: When running `supernote` inside Docker and Ollama on the Docker host, set `base_url: "http://host.docker.internal:11434/v1"` and add `extra_hosts: ["host.docker.internal:host-gateway"]` to your `docker-compose.yml`.
> - **macOS On-Device Vision OCR (`apple` provider)**: On macOS (`pip install "supernote[server,apple]"`), you can configure `provider: apple` with `model: vision-accurate` (`max_concurrency: 2`) under `ai.ocr` as an offline fallback for basic prose search without an API key or model server (avoid `vision-fast`, which only detects machine-printed text).

### Example 4: Reverse-Proxied Production Setup with Quotas & Webhooks

Configured for deployment behind an HTTPS reverse proxy (Caddy/Nginx/Traefik) with per-user storage quotas, custom prompts, and signed outbound webhooks.

```yaml
host: 0.0.0.0
port: 8080
mcp_enabled: true
mcp_port: 8081
base_url: "https://notes.example.com"
mcp_base_url: "https://mcp.notes.example.com"
proxy_mode: strict
trusted_proxies:
  - "127.0.0.1"
  - "::1"
  - "172.18.0.0/16"

log_level: INFO
storage_dir: /data
default_user_quota: 10737418240  # 10 GiB per user default (0 = bounded by volume free space)
event_log_retention_days: 90
prompts_dir: /data/config/prompts
metrics_enabled: true
metrics_path: /metrics

auth:
  expiration_hours: 24
  remember_me_expiration_hours: 720
  device_expiration_hours: 87600
  enable_registration: false
  enable_remote_password_reset: false

ai:
  providers:
    gemini:
      api_key: "AIzaSyYourGeminiApiKey"
  ocr:
    provider: gemini
    model: gemini-3.5-flash-lite
    max_concurrency: 5
  summary:
    provider: gemini
    model: gemini-3.5-flash-lite
    max_concurrency: 5
  embedding:
    provider: gemini
    model: gemini-embedding-2  # see evals/search/RESULTS.md
    max_concurrency: 5

webhooks:
  enabled: true
  endpoints:
    - url: "https://homeassistant.example.com/api/webhook/supernote"
      user: "you@example.com"
      secret: "replace-with-32-byte-random-hex-secret"
      events:
        - "file.created"
        - "note.*"
```

---

## Top-Level Server & Component Alias Settings (`supernote.server.config.ServerConfig`)

| YAML Key *(Root Component Key)* | Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `host` | `SUPERNOTE_HOST` | `str` | `"0.0.0.0"` | Network interface address to bind both the main HTTP server and MCP server. |
| `port` | `SUPERNOTE_PORT` | `int` | `8080` | TCP port for the main HTTP server (Device API, Web UI, Socket.IO, OAuth 2.1 Authorization Server). |
| `mcp_enabled` *(`mcp.enabled`)* | `SUPERNOTE_MCP_ENABLED` | `bool` | `true` | Enables the Model Context Protocol (MCP) server on `mcp_port` and mounts OAuth 2.1 endpoints on `port`. |
| `mcp_port` *(`mcp.port`)* | `SUPERNOTE_MCP_PORT` | `int` | `8081` | TCP port for the Streamable HTTP MCP Resource Server (`/mcp`). |
| `base_url` | `SUPERNOTE_BASE_URL` *(or legacy `SUPERNOTE_AUTH_URL_BASE`)* | `str \| None` | `None` *(falls back to `http://<host>:<port>`)* | Publicly reachable base URL of the main server (port `8080`). Used as the OAuth 2.1 issuer URL and for signed OSS URLs when set. |
| `mcp_base_url` *(`mcp.base_url`)* | `SUPERNOTE_MCP_BASE_URL` | `str \| None` | `None` *(falls back to `http://<host>:<mcp_port>`)* | Publicly reachable base URL of the MCP server (port `8081`). Used in RFC 9728 Protected Resource metadata (`/.well-known/oauth-protected-resource`). |
| `storage_dir` | `SUPERNOTE_STORAGE_DIR` | `str` | `"storage"` *(`"/data"` in Docker)* | Root directory for SQLite (`system/supernote.db`), trace logs, user file blobs (`supernote-user-data/`), and PNG/PDF cache (`supernote-cache/`). |
| `default_user_quota` | `SUPERNOTE_DEFAULT_USER_QUOTA` | `int` | `0` | Default per-user storage quota in bytes (`0` = uncapped per-user quota, bounded by storage volume free space). Individual users can override this via `UserDO.total_capacity` (`supernote admin user set-quota`). |
| `enable_pdf_processing` *(`processor.enable_pdf_processing`)* | — *(YAML / DB)* | `bool` | `false` | Enables background OCR, embedding, and summary generation for paired `.pdf` files (PDFs with a same-directory `.pdf.mark` annotation sidecar). `.note` processing is unaffected. On-demand annotated-PDF rendering and first-page thumbnails always stay available regardless of this setting. Changing this requires a server restart to take effect. |
| `enable_image_processing` *(`processor.enable_image_processing`)* | — *(YAML / DB)* | `bool` | `true` | Enables background OCR and indexing for standalone raster images (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.bmp`). |
| `image_include_patterns` *(`processor.image_include_patterns`)* | — *(YAML / DB)* | `list[str]` | `[]` | Optional VFS path globs restricting standalone image indexing (empty allows all paths not excluded). |
| `image_exclude_patterns` *(`processor.image_exclude_patterns`)* | — *(YAML / DB)* | `list[str]` | `["MyStyle/**", "EXPORT/**"]` | VFS path globs excluded from standalone image indexing. |
| `event_log_retention_days` *(`events.retention_days`)* | `SUPERNOTE_EVENT_LOG_RETENTION_DAYS` | `int` | `90` | Number of days to retain domain events in `f_user_event` (`UserEventDO`, managed by `supernote.server.components.events.service.EventLogService`). Set `0` to retain indefinitely. |
| `proxy_mode` *(`http.proxy_mode`)* | `SUPERNOTE_PROXY_MODE` | `str \| None` | `None` | Reverse proxy header handling: `None`/`"disabled"` (ignore `X-Forwarded-*`), `"relaxed"` (trust immediate upstream proxy and disable MCP DNS rebinding check), or `"strict"` (only trust `trusted_proxies`). |
| `trusted_proxies` *(`http.trusted_proxies`)* | `SUPERNOTE_TRUSTED_PROXIES` | `list[str]` *(comma-separated in env)* | `["127.0.0.1", "::1", "172.17.0.0/16"]` | IP addresses or CIDR ranges trusted when `proxy_mode` is `"strict"`. |
| `web_enabled` *(`web_ui.enabled`)* | `SUPERNOTE_WEB_ENABLED` | `bool` | `true` | Serves the single-page Web UI dashboard at `/` and static assets at `/static/`. |
| `web_notebook_preview` *(`conversion.notebook_preview`)* | `SUPERNOTE_WEB_NOTEBOOK_PREVIEW` | `bool` | `true` | Enables background PNG rasterization of `.note` pages for Web UI viewing. Automatically enabled if `ai.ocr` is configured. |
| `prompts_dir` *(`ai.prompts_dir`)* | `SUPERNOTE_PROMPTS_DIR` | `str \| None` | `None` | Path to a directory containing custom Markdown prompt overrides for `ocr/` and `summary/`. |
| `metrics_enabled` *(`metrics.enabled`)* | `SUPERNOTE_METRICS_ENABLED` | `bool` | `true` | Enables Prometheus request, processing, and blob storage inventory metrics (`supernote.server.components.metrics.storage.StorageMetricsCollector`) and exposes the metrics endpoint. |
| `metrics_path` *(`metrics.path`)* | `SUPERNOTE_METRICS_PATH` | `str` | `"/metrics"` | URL path on the main server (`port`) where Prometheus metrics are exposed. |
| `log_level` | `SUPERNOTE_LOG_LEVEL` | `str` | `"INFO"` | Server logging verbosity (`"DEBUG"`, `"INFO"`, `"WARNING"`, `"ERROR"`). |
| `trace_log_file` | `SUPERNOTE_TRACE_LOG_FILE` | `str \| None` | `<storage_dir>/system/trace.log` | File path for structured HTTP request/response trace logging. Set to `""` (empty string) to disable writing trace logs to disk. |
| `trace_log_unsafe` | `SUPERNOTE_TRACE_LOG_UNSAFE` | `bool` | `false` | Disables credential, cookie, and token redaction across `trace.log` and HTTP access logs. Use only for local protocol debugging. |
| *(runtime property)* | `SUPERNOTE_EPHEMERAL` | `bool` | `false` | Internal flag set by `supernote serve --ephemeral` to bootstrap `debug@example.com` on startup. |

---

## Authentication Settings (`supernote.server.config.AuthConfig`)

Configured under the `auth:` block in `config.yaml`.

| YAML Key | Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `auth.secret_key` | `SUPERNOTE_JWT_SECRET` | `str` | `""` *(auto-generated in DB)* | Secret key used to sign JWT session tokens and HMAC-signed OSS file URLs. If empty, a persistent secret is generated and stored in SQLite (`system:jwt_secret_key`) on first boot. |
| `auth.expiration_hours` | `SUPERNOTE_JWT_EXPIRATION_HOURS` | `int` | `24` | Lifetime (in hours) of Web UI and CLI JWT access tokens. |
| `auth.remember_me_expiration_hours` | `SUPERNOTE_REMEMBER_ME_EXPIRATION_HOURS` | `int` | `720` *(30 days)* | Lifetime (in hours) of Web UI JWT access tokens when **Remember me on this computer** is checked at sign-in. |
| `auth.device_expiration_hours` | `SUPERNOTE_DEVICE_EXPIRATION_HOURS` | `int` | `87600` *(10 years)* | Lifetime (in hours) of JWT tokens issued to physical Supernote hardware devices (`equipment_no` present). |
| `auth.enable_registration` | `SUPERNOTE_ENABLE_REGISTRATION` | `bool` | `false` | When `false`, public registration is only permitted when 0 users exist in the database (Admin-First bootstrap). Set to `true` to allow open public signup at any time. |
| `auth.enable_remote_password_reset` | `SUPERNOTE_ENABLE_REMOTE_PASSWORD_RESET` | `bool` | `false` | When `false`, unauthenticated public password reset endpoints return `403 Forbidden` (administrators can always reset passwords via `supernote admin user reset-password`). |

---

## AI Pipeline Settings (`supernote.server.config.AiConfig`)

Configured under the `ai:` block in `config.yaml`. Each capability (`ocr`, `summary`, `embedding`, `text`) is optional; omitting a capability disables that stage of the pipeline (`ai.text` is an optional override for structured JSON text generation used by the opt-in LLM Wiki and falls back to `ai.summary` when unset).

### Provider Configuration (`supernote.server.config.ProviderConfig`)

Defined as entries under `ai.providers.<provider_name>`:

| YAML Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `ai.providers.<name>.type` | `str \| None` | `None` *(defaults to `<name>`)* | Backend implementation (`"gemini"`, `"openai"`, `"apple"`, `"fake_ai"`). Set explicitly (e.g. `type: openai`) to configure multiple servers of the same kind under distinct entry names (`ollama`, `llamacpp`). |
| `ai.providers.<name>.api_key` | `str \| None` | `None` | API key for authenticating with the provider (required for `gemini` and hosted `openai`; optional for local Ollama/vLLM/llama.cpp). |
| `ai.providers.<name>.base_url` | `str \| None` | `None` | Custom base URL for OpenAI-compatible servers (e.g. `"http://localhost:11434/v1"` for Ollama). |

### Capability Model Configuration (`supernote.server.config.ModelConfig`)

Defined at `ai.ocr`, `ai.summary`, `ai.embedding`, and `ai.text`:

| YAML Key | Type | Default | Validation & Behavior |
| :--- | :--- | :--- | :--- |
| `ai.<capability>.provider` | `str` | `"gemini"` | Name of the provider entry in `ai.providers` (or a built-in provider type such as `"gemini"`, `"openai"`, `"apple"`). Non-empty string required. |
| `ai.<capability>.model` | `str` | `""` | Provider-specific model identifier (e.g., `"gemini-3.5-flash-lite"`, `"gemini-3.6-flash"`, `"gemini-embedding-2"`, `"gemma3:27b"`, `"embeddinggemma"`, `"vision-accurate"`). Non-empty string required; see [OCR](../../evals/ocr/RESULTS.md) and [Search & Embedding](../../evals/search/RESULTS.md) benchmarks. |
| `ai.<capability>.max_concurrency` | `int` | `5` | Maximum concurrent in-flight API requests for this capability (`>= 1`). Lower to `1` or `2` when using local GPU/CPU inference servers or macOS `apple` Vision. |
| `ai.ocr.prompt_override` | `str \| None` | `None` | Optional fixed prompt that replaces the composed page-metadata and legend prompt when calling the OCR model. Non-empty string required when set. |

For dedicated OCR models trained on a single fixed instruction (such as DeepSeek-OCR or GLM-OCR), set `prompt_override` so the model receives its native instruction instead of the composed prompt:

```yaml
ai:
  providers:
    local:
      type: openai
      base_url: "http://localhost:8000/v1"
  ocr:
    provider: local
    model: DeepSeek-OCR-8bit
    max_concurrency: 1
    prompt_override: "Convert the document to markdown."
```

### Legacy Top-Level Gemini Environment Variables

For single-variable Docker deployments, `supernote.server.config.ServerConfig` also supports top-level Gemini environment variables that automatically populate `ai.providers.gemini` and `ai.{ocr,summary,embedding}` when those blocks are not explicitly configured:

| Legacy YAML Key | Environment Variable | Default | Mapped Target |
| :--- | :--- | :--- | :--- |
| `gemini_api_key` | `SUPERNOTE_GEMINI_API_KEY` | `None` | `ai.providers.gemini.api_key` (and enables `ocr`, `summary`, `embedding` if unset) |
| `gemini_ocr_model` | `SUPERNOTE_GEMINI_OCR_MODEL` | `"gemini-3.5-flash-lite"` | `ai.ocr.model` and `ai.summary.model` |
| `gemini_embedding_model` | `SUPERNOTE_GEMINI_EMBEDDING_MODEL` | `"gemini-embedding-2"` | `ai.embedding.model` |
| `gemini_max_concurrency` | `SUPERNOTE_GEMINI_MAX_CONCURRENCY` | `5` | `ai.{ocr,summary,embedding}.max_concurrency` |

---

## Outbound Webhook Settings (`supernote.server.components.webhooks.config.WebhookConfig`)

Configured under the `webhooks:` block in `config.yaml`, consumed by `supernote.server.components.webhooks.service.WebhookService` (see `supernote.guides.webhooks_and_integrations`).

| YAML Key | Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `webhooks.enabled` | `SUPERNOTE_WEBHOOKS_ENABLED` | `bool` | `false` | Master switch for outbound webhook delivery. |
| `webhooks.endpoints` | — | `list[WebhookEndpointConfig]` | `[]` | List of subscriber endpoint definitions (`supernote.server.components.webhooks.config.WebhookEndpointConfig`). |
| `webhooks.endpoints[].url` | — | `str` | *(required)* | Target `http://` or `https://` URL to receive `POST` requests. Validated at startup. |
| `webhooks.endpoints[].user` | — | `str` | *(required)* | Email address of the Supernote user whose events trigger this endpoint. |
| `webhooks.endpoints[].secret` | — | `str` | `""` | Shared secret used to compute the `X-Supernote-Signature: sha256=<hex>` HMAC-SHA256 header. Never logged. |
| `webhooks.endpoints[].events` | — | `list[str]` | `[]` *(all events)* | Event filter list accepting exact event names (e.g. `"file.created"`, `"note.processing_completed"`, `"rapid_log.diffs_recorded"`), namespace prefix wildcards (`"note.*"`, `"file.*"`, `"rapid_log.*"`, `"schedule.*"`, `"summary.*"`), or `"*"`. When empty, the endpoint receives all domain events for `user`. |

---

## LLM Wiki Settings (`supernote.server.components.wiki.config.WikiConfig`)

Configured under the `wiki:` block in `config.yaml`. Requires an AI text generation model (uses `ai.text` when configured, or falls back to `ai.summary`).

```yaml
wiki:
  enabled: true
  auto_compile: true
  debounce_seconds: 15.0
  max_pages_per_batch: 5
  max_source_pages_per_turn: 8
  daily_token_budget: 200000
```

| YAML Key | Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `wiki.enabled` | `SUPERNOTE_WIKI_ENABLED` | `bool` | `false` | Enables the LLM Wiki HTTP API, MCP tools, Obsidian `.zip` export, and Web UI tab. |
| `wiki.auto_compile` | — | `bool` | `true` | Automatically runs incremental wiki compilation in the background when notebook or task domain events arrive. Set to `false` for manual or MCP-only updates. |
| `wiki.debounce_seconds` | — | `float` | `15.0` | Per-user debounce window (seconds) coalescing multi-page sync bursts (`>= 0`). |
| `wiki.max_pages_per_batch` | — | `int` | `5` | Maximum wiki pages modified per single compilation turn (`>= 1`). |
| `wiki.max_source_pages_per_turn` | — | `int` | `8` | Maximum OCR notebook pages sent to the LLM in a single backfill turn (`>= 1`). |
| `wiki.daily_token_budget` | — | `int` | `200000` | Per-user UTC daily LLM token cap across compile and lint passes (`>= 0`). |
| `wiki.lint_event_threshold` | — | `int` | `10` | Minimum compiled events before triggering a thresholded LLM semantic lint pass (`>= 1`). |
| `wiki.lint_interval_days` | — | `int` | `7` | Maximum days between thresholded LLM semantic lint passes when dirty (`>= 1`). |

---

## Rapid Logging Settings (`supernote.server.components.rapid_log`)

Configured under the `rapid_log:` block in `config.yaml`. When enabled, `RapidLogService` parses OCR transcripts for Bullet Journal Rapid Logging signifiers, persists item-level structural diffs to `f_rapid_log_diff`, and emits `rapid_log.diffs_recorded` domain events onto the shared event feed (`/api/extended/events`).

```yaml
rapid_log:
  enabled: true
```

| YAML Key | Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `rapid_log.enabled` | `SUPERNOTE_RAPID_LOG_ENABLED` | `bool` | `false` | Enables Rapid Logging diff indexing and `rapid_log.diffs_recorded` domain events. |

---

## Notebook Summary (Digest) Settings (`supernote.server.components.summary.config.SummaryConfig`)

Configured under the `summary:` block in `config.yaml`. Controls the Digest component and how `SummaryModule` chunks, caches, and stitches AI notebook summaries (requires `ai.summary` to be configured).

```yaml
summary:
  enabled: true
  max_pages_per_chunk: 8
  max_chars_per_chunk: 16000
  incremental: true
  carry_over_context: true
```

| YAML Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `summary.enabled` | `bool` | `true` | Enables the summary (Digest) component, including tablet Digest HTTP sync and AI notebook summarization. |
| `summary.max_pages_per_chunk` | `int` | `8` | Maximum non-blank pages sent to the LLM in a single summarization chunk (`>= 0`). Large notebooks are split into ordered chunks (preferring date boundaries) and stitched into one Digest summary. Set to `0` to disable chunking and summarize the entire notebook in one LLM call. |
| `summary.max_chars_per_chunk` | `int` | `16000` | Maximum formatted transcript characters per chunk (`>= 1`), preventing dense pages from exceeding prompt budgets. |
| `summary.incremental` | `bool` | `true` | Reuses cached per-chunk summaries for unchanged chunks when pages are appended or edited. Changing the model, prompt type, or chunk settings invalidates affected chunks automatically, and manually reprocessing an unchanged notebook bypasses the cache. When `false`, every chunk is re-summarized from scratch on each run. |
| `summary.carry_over_context` | `bool` | `true` | Passes a bounded tail of the prior chunk's summary (up to 2 segments / 1,200 chars) as read-only `PRIOR CONTEXT` to the next chunk so undated continuation pages crossing a chunk boundary inherit the active date and topic without re-sending earlier transcripts. When `false`, chunks are summarized independently (no cross-chunk dependency on mid-notebook edits, but undated boundary pages may lose date context). |
