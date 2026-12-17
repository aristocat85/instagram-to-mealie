# instagram-to-mealie

Reliably transfer text-based Instagram recipe posts from a specific Saved Collection into your self-hosted [Mealie](https://mealie.io/) instance using either a remote [Ollama](https://ollama.com/) server or the Google Gemini API.

Designed to run cleanly as a standalone **Docker** container, via **Docker Compose**, or as a **Home Assistant** Add-on.

---

## Architecture Overview: Two Decoupled Cycles

Because Instagram availability, local storage, and a home workstation running Ollama rarely share the same uptime, `instagram-to-mealie` separates ingestion and LLM processing into two independent cycles backed by SQLite (`state.sqlite`) and a local media cache (`media_cache/`):

```text
+-----------------------------------------------------------------------+
|  CYCLE 1: Instagram Sync (default: every 24h)                         |
|  1. Reuses persistent session.json -> queries named Saved Collection  |
|  2. Paged fetch with early-stop at the first known shortcode          |
|  3. Optional gradual backfill: 1 older cursor page per sync cycle     |
|  4. Downloads caption, author, post URL & cover image immediately     |
|     (prevents expiring Instagram CDN image URLs)                      |
|  5. Enqueues new posts in SQLite with status PENDING                  |
+-----------------------------------+-----------------------------------+
                                    |
                                    v  (SQLite Queue + local media_cache)
+-----------------------------------------------------------------------+
|  CYCLE 2: Recipe Processor (default: every 600s)                      |
|  1. Claims one PENDING or retry-eligible FAILED post from SQLite      |
|  2. Runs LLM pre-flight health check (if offline: skips cleanly with  |
|     zero retry penalty so sleeping Ollama hosts never exhaust retries)|
|  3. Extracts structured recipe JSON (skipping non-recipe posts)       |
|  4. Creates Mealie recipe via Schema.org JSON-LD + uploads image      |
|  5. Marks PROCESSED / SKIPPED_NO_RECIPE and cleans up cached image    |
+-----------------------------------------------------------------------+
```

### Key Reliability & Safety Features

- **Crash recovery:** Any row left in `PROCESSING` after an unexpected restart is reset to `PENDING` before the next process cycle.
- **Duplicate protection:** Posts are tracked by `media_id` and `shortcode` in SQLite, and Mealie exports include the source post URL in the Schema.org `url` field (stored by Mealie as `orgURL`).
- **Optional original caption preservation:** When `MEALIE_INCLUDE_ORIGINAL_CAPTION=true`, the original Instagram author, URL, and caption are included in the Mealie recipe description for easy verification.
- **Secret redaction:** `MEALIE_API_TOKEN`, `GEMINI_API_KEY`, login passwords, `--session-id` values, and `Bearer` tokens are automatically redacted from logs and error messages.

---

## Prerequisites

- **Mealie** (v1+/v2+) reachable over HTTP/HTTPS with an API token
- **Instagram account** with a named Saved Collection (e.g., `Rezepte`)
- **LLM backend** (choose one):
  - **Remote Ollama** host with `gemma3:4b` (or another structured-output model), **or**
  - **Google Gemini API** key (Gemini Free Tier works well with `gemini-flash-latest`)
- **Runtime:** Python 3.12+ (or `uv`), Docker / Docker Compose, or Home Assistant OS / Supervised

---

## Quickstart

### Option 1: Docker / Docker Compose (Recommended)

1. Copy the example environment file and fill in your values:

   ```bash
   cp .env.example .env
   ```

2. Create the persistent `./data` directory and generate `session.json` (see [Instagram Onboarding](#instagram-onboarding)):

   ```bash
   mkdir -p data
   docker compose run --rm instagram-to-mealie login --session-id "<YOUR_SESSIONID_COOKIE>"
   ```

3. Start the continuous scheduler:

   ```bash
   docker compose up -d
   ```

4. Optional one-shot / Web UI commands:

   ```bash
   docker compose run --rm instagram-to-mealie sync-once
   docker compose run --rm instagram-to-mealie sync-once --reset-backfill
   docker compose run --rm instagram-to-mealie process-once
   docker compose run --rm --service-ports instagram-to-mealie web
   ```

### Option 2: Local Python / `uv`

1. Install dependencies into a virtual environment:

   ```bash
   uv sync
   ```

2. Configure `.env` from `.env.example`:

   ```bash
   cp .env.example .env
   ```

3. Authenticate with Instagram once to create `session.json`:

   ```bash
   .venv/bin/instagram-to-mealie login --session-id "<YOUR_SESSIONID_COOKIE>"
   ```

4. Run continuously or execute individual cycles / standalone Web UI:

   ```bash
   .venv/bin/instagram-to-mealie run
   .venv/bin/instagram-to-mealie sync-once
   .venv/bin/instagram-to-mealie sync-once --reset-backfill
   .venv/bin/instagram-to-mealie process-once
   .venv/bin/instagram-to-mealie web --port 8099
   ```

### Option 3: Home Assistant Add-on

1. In Home Assistant, go to **Settings -> Add-ons -> Add-on Store -> Repositories** (top-right menu) and add:
   `https://github.com/aristocat85/instagram-to-mealie`
2. Install **Instagram to Mealie**.
3. Generate `session.json` using `--session-id` (see [homeassistant/DOCS.md](homeassistant/DOCS.md)) and place it in `/addon_configs/instagram_to_mealie/session.json` (with `ig_session_file: /config/session.json`) or `/data/session.json`.
4. Configure your Instagram, Mealie, and LLM (`ollama` or `gemini`) options in the add-on UI and start the add-on.

Settings are loaded with the following precedence (highest to lowest):
1. Environment variables
2. `/data/options.json` (Home Assistant Supervisor options)
3. `.env` file
4. Built-in defaults

---

## Instagram Onboarding

### Why a Secondary Account + Low-Frequency Sync is Recommended

Instagram restricts automated access to its private API. To keep block/checkpoint risk minimal:
- Use a **dedicated secondary Instagram account** for collecting recipes rather than your primary personal account.
- Sync infrequently (`IG_SYNC_INTERVAL_HOURS=24` by default) with a small page limit (`IG_FETCH_LIMIT_PER_SYNC=20`). Normal daily runs stop at the first already-known post, and when `IG_BACKFILL_ENABLED=true` (default), at most one older collection page is fetched per sync cycle until the full collection is covered. To restart backfill from the newest page, run `instagram-to-mealie sync-once --reset-backfill`.
- Never log in with username/password on every container restart—reuse a persistent `session.json`.

### Recommended Walkthrough: `login --session-id`

1. Sign in to Instagram in a desktop browser using your recipe account.
2. Open browser Developer Tools -> **Application / Storage -> Cookies -> `https://www.instagram.com`**.
3. Copy the `sessionid` cookie value.
4. Generate `session.json`:

   ```bash
   instagram-to-mealie login \
     --session-id "<YOUR_SESSIONID_COOKIE>" \
     --session-file ./data/session.json
   ```

   *(If `--session-file` is omitted, it writes to `IG_SESSION_FILE` or `<DATA_DIR>/session.json` as defined in your configuration.)*

5. Alternatively, interactive username/password login (with optional `--verification-code` for 2FA) is supported via:

   ```bash
   instagram-to-mealie login --username your_secondary_ig_username
   ```

---

## LLM Configuration

Set `LLM_PROVIDER` to `ollama` (default) or `gemini`, and optionally set `LLM_TARGET_LANGUAGE` (defaults to `OLLAMA_TARGET_LANGUAGE`, which defaults to `de`).

### Option A: Google Gemini (Free Tier or Paid API)

1. Create an API key in Google AI Studio.
2. Set in `.env` (or Home Assistant configuration):

   ```env
   LLM_PROVIDER=gemini
   GEMINI_API_KEY=your_gemini_api_key
   GEMINI_MODEL=gemini-flash-latest
   GEMINI_FALLBACK_MODELS=["gemini-3.5-flash-lite"]
   LLM_TARGET_LANGUAGE=de
   ```

- Uses Gemini's single-step structured JSON output (`responseJsonSchema`).
- Optionally tries `GEMINI_FALLBACK_MODELS` in order on transient/rate-limit (`429`, `502`/`503`/`504`, connect errors) or `404` model errors.
- Optionally set `LLM_FALLBACK_TO_OLLAMA=true` (with `OLLAMA_BASE_URL` configured) to fall back to a healthy remote Ollama instance if Gemini is rate-limited or unreachable.
- If all models/providers are rate-limited, posts are deferred by `RATE_LIMIT_BACKOFF_MINUTES` (default `360`) without incrementing `retry_count`, and API keys are never leaked in logs.

### Option B: Remote Ollama

1. On your Ollama host, ensure Ollama is bound to the network interface (for example, `OLLAMA_HOST=0.0.0.0:11434`) and pull the model:

   ```bash
   ollama pull gemma3:4b
   ```

2. Set in `.env` (or Home Assistant configuration):

   ```env
   LLM_PROVIDER=ollama
   OLLAMA_BASE_URL=http://192.168.1.50:11434
   OLLAMA_MODEL=gemma3:4b
   OLLAMA_PIPELINE_MODE=two_step
   OLLAMA_TARGET_LANGUAGE=de
   ```

- `two_step` mode classifies & extracts in the source language first, and only runs a second translation pass if the detected language differs from the target language.
- If the remote Ollama host is turned off, the pre-flight `GET /api/tags` check (`OLLAMA_HEALTH_TIMEOUT_S=5`) exits the cycle cleanly without incrementing `retry_count`.

---

## Mealie API Token Creation

1. Log in to your Mealie web UI.
2. Click your **User Profile -> Manage API Tokens**.
3. Create a new token (e.g., `instagram-to-mealie`) and copy the generated token immediately.
4. Set `MEALIE_BASE_URL` (e.g., `http://192.168.1.20:9000`) and `MEALIE_API_TOKEN` in `.env` or Home Assistant add-on options.

---

## Web UI & Home Assistant Side Panel

`instagram-to-mealie` includes a self-contained **Web UI** dashboard (default port `8099`) for monitoring and managing synced posts:

- **With `run` (Docker / CLI):** Set `WEB_UI_ENABLED=true` in `.env` (exposed on port `8099` in `compose.yaml` and `Dockerfile`).
- **Standalone:** Run `instagram-to-mealie web` (with optional `--host` and `--port` flags).
- **Home Assistant Add-on (Ingress / Side Panel):** `web_ui_enabled: true` is enabled by default with Ingress configured on port `8099`. Open it via **Open Web UI** or toggle **Show in sidebar** in the add-on's **Info** tab.
- **Features:** Status summary cards, status filtering, substring search across posts and errors, sorting by `fetched_at`, `updated_at`, `status`, `author`, or `retry_count`, caption/error inspection, links to Instagram and Mealie, and one-click reset for individual posts, multi-selected posts, or all `FAILED_PERMANENT` posts.

---

## Resetting Permanently Failed Posts

Posts that exhaust `MAX_RETRIES` are marked `FAILED_PERMANENT` so they are not retried indefinitely. Once you have resolved the underlying issue (for example, updated LLM/Mealie settings), you can move them back to `PENDING` (resetting `retry_count`, `last_error`, and `next_retry_at`) with:

```bash
instagram-to-mealie reset-failed
```

To target a specific SQLite database without loading full configuration, pass `--sqlite-path`:

```bash
instagram-to-mealie reset-failed --sqlite-path ./data/state.sqlite
```

You can also use the standalone helper script (which accepts global flags such as `--options-path`, `--env-file`, and `--no-env-file` alongside `--sqlite-path` in any order):

```bash
./scripts/reset_failed_permanent.py --sqlite-path ./data/state.sqlite
```

---

## Configuration Reference

| Variable | Default | Description |
| :--- | :--- | :--- |
| `IG_USERNAME` | *(required)* | Instagram username owning the Saved Collection |
| `IG_COLLECTION_NAME` | *(required)* | Exact name of the Instagram Saved Collection |
| `IG_SESSION_FILE` | `<DATA_DIR>/session.json` | Path to persistent `instagrapi` session JSON |
| `IG_FETCH_LIMIT_PER_SYNC` | `20` | Max posts fetched per sync cycle (`>= 1`) |
| `IG_SYNC_INTERVAL_HOURS` | `24` | Hours between Instagram sync cycles (`>= 1`) |
| `IG_BACKFILL_ENABLED` | `true` | Gradually backfill older collection posts (1 cursor page per sync cycle) |
| `PROCESS_INTERVAL_SECONDS` | `600` | Seconds between recipe processing cycles (`>= 1`) |
| `MAX_RETRIES` | `3` | Max failed attempts before marking `FAILED_PERMANENT` (`>= 0`) |
| `RETRY_BACKOFF_MINUTES` | `30` | Base retry backoff in minutes (`>= 1`) |
| `RATE_LIMIT_BACKOFF_MINUTES` | `360` | Cooldown in minutes after LLM `429` rate limit (`>= 1`, preserves `retry_count`) |
| `LLM_PROVIDER` | `ollama` | LLM backend: `ollama` or `gemini` |
| `LLM_TARGET_LANGUAGE` | `None` (falls back to `OLLAMA_TARGET_LANGUAGE`) | Target language for extracted recipes (e.g., `de`, `en`) |
| `LLM_FALLBACK_TO_OLLAMA` | `false` | Fall back from Gemini to Ollama on rate limits or unavailability |
| `OLLAMA_BASE_URL` | `None` *(required if `ollama` or `LLM_FALLBACK_TO_OLLAMA=true`)* | Base URL of remote Ollama instance |
| `OLLAMA_MODEL` | `gemma3:4b` | Ollama model name |
| `OLLAMA_TARGET_LANGUAGE` | `de` | Default target language |
| `OLLAMA_PIPELINE_MODE` | `two_step` | Ollama extraction mode: `two_step` or `one_step` |
| `OLLAMA_HEALTH_TIMEOUT_S` | `5.0` | Timeout in seconds for Ollama health check (`> 0`) |
| `OLLAMA_INFERENCE_TIMEOUT_S` | `300.0` | Timeout in seconds for Ollama inference (`> 0`) |
| `GEMINI_API_KEY` | `None` *(required if `gemini`)* | Google Gemini API key |
| `GEMINI_MODEL` | `gemini-flash-latest` | Gemini model ID |
| `GEMINI_FALLBACK_MODELS` | `[]` | Ordered fallback Gemini model IDs tried on `429`/`404`/`5xx` |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com` | Gemini API base URL |
| `GEMINI_TIMEOUT_S` | `60.0` | Timeout in seconds for Gemini requests (`> 0`) |
| `MEALIE_BASE_URL` | *(required)* | Base URL of your Mealie instance |
| `MEALIE_API_TOKEN` | *(required)* | Mealie API token |
| `MEALIE_DEFAULT_TAGS` | `["instagram"]` | Default tags applied to exported Mealie recipes |
| `MEALIE_INCLUDE_ORIGINAL_CAPTION` | `true` | Include original Instagram caption & metadata in recipe notes |
| `DATA_DIR` | `/data` | Base directory for persistent state, session, and media cache |
| `SQLITE_PATH` | `<DATA_DIR>/state.sqlite` | Override path for SQLite state database |
| `MEDIA_CACHE_DIR` | `<DATA_DIR>/media_cache` | Override path for temporary downloaded cover images |
| `LOG_LEVEL` | `INFO` | Logging verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `LOG_FORMAT` | `text` | Log output format: `text` or `json` |
| `WEB_UI_ENABLED` | `false` (`true` in HA add-on) | Start the embedded Web UI HTTP server alongside `run` |
| `WEB_UI_HOST` | `0.0.0.0` | Host interface for the Web UI HTTP server |
| `WEB_UI_PORT` | `8099` | TCP port for the Web UI HTTP server / HA Ingress (`1`–`65535`) |

---

## Development & Contract-First TDD Workflow

This project follows strict **Contract-First TDD** (`docs/specs/` + `tests/contract/` + `tests/unit/`):

1. Install development dependencies:

   ```bash
   uv sync --extra dev
   ```

2. Run the full test suite, linter, formatter check, and strict type checker:

   ```bash
   .venv/bin/pytest
   .venv/bin/ruff check src tests
   .venv/bin/ruff format --check src
   .venv/bin/mypy src
   ```
