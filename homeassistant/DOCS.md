# Instagram to Mealie — Home Assistant Add-on

Automatically transfers text-based recipe posts from a saved Instagram collection to your [Mealie](https://mealie.io/) instance using either a remote [Ollama](https://ollama.com/) instance or the Google Gemini API.

## Prerequisites

1. A **Mealie** instance reachable from Home Assistant and a long-lived Mealie API token (created in Mealie under **User Profile -> Manage API Tokens**).
2. Either:
   - A **remote Ollama** host (e.g., `http://192.168.1.50:11434` bound with `OLLAMA_HOST=0.0.0.0:11434` and `gemma3:4b` pulled), **or**
   - A **Google Gemini API key** (e.g., Gemini Free Tier with `gemini-flash-latest`).
3. A valid Instagram session file (`session.json`) generated via `instagram-to-mealie login`.

---

## Step 1: Create `session.json` (Instagram Onboarding)

Headless containers should **not** perform fresh username/password logins on every start. Instead, generate a persistent `session.json` once using your browser's `sessionid` cookie (recommended) or interactive login:

### Recommended: Using `--session-id`

1. Log into Instagram in a desktop browser (ideally using a dedicated secondary account).
2. Open Developer Tools -> **Application / Storage -> Cookies -> `https://www.instagram.com`** and copy the value of the `sessionid` cookie.
3. On a machine with `instagram-to-mealie` installed (or via Docker), generate `session.json`:

   ```bash
   instagram-to-mealie login \
     --session-id "<YOUR_SESSIONID_COOKIE>" \
     --session-file ./session.json
   ```

   Or using Docker (from a local clone of this repository):

   ```bash
   docker build -t instagram-to-mealie .
   docker run --rm -v "$(pwd):/data" instagram-to-mealie \
     login --session-id "<YOUR_SESSIONID_COOKIE>" --session-file /data/session.json
   ```

4. Copy the generated `session.json` into Home Assistant's mapped add-on config directory (e.g., `/addon_configs/instagram_to_mealie/session.json`) and set `ig_session_file` in the add-on configuration to `/config/session.json` (or place it directly in the add-on's persistent `/data/session.json`).

---

## Step 2: Configure the Add-on

Open the add-on **Configuration** tab in Home Assistant and set the required options:

| Option | Description |
| :--- | :--- |
| `ig_username` | Instagram username owning the saved collection. |
| `ig_collection_name` | Exact name of the Saved Collection to sync (e.g., `Rezepte`). |
| `ig_session_file` | Optional path to `session.json` (defaults to `/data/session.json`; set `/config/session.json` when using `addon_config:rw`). |
| `ig_backfill_enabled` | Gradually backfill older saved collection posts (1 page per sync cycle, cursor persisted in SQLite, default `true`). |
| `llm_provider` | `ollama` (default) or `gemini`. |
| `ollama_base_url` | Required when `llm_provider: ollama` or `llm_fallback_to_ollama: true` (e.g., `http://192.168.1.50:11434`). |
| `gemini_api_key` | Required when `llm_provider: gemini`. |
| `gemini_model` | Defaults to `gemini-flash-latest`. |
| `gemini_fallback_models` | Optional ordered list of fallback Gemini model IDs tried on `429`, `404`, or `5xx`/connectivity errors (e.g., `["gemini-3.5-flash-lite"]`). |
| `llm_fallback_to_ollama` | Set `true` to fall back from Gemini to remote Ollama when Gemini hits rate limits or is unavailable (requires `ollama_base_url`). |
| `rate_limit_backoff_minutes` | Cooldown in minutes before retrying a post after an LLM `429` rate limit (`>= 1`, default `360`). Rate-limit cooldowns do not consume `max_retries`. |
| `mealie_base_url` | Base URL of your Mealie server (e.g., `http://192.168.1.20:9000`). |
| `mealie_api_token` | Mealie Bearer API token. |
| `llm_target_language` | Optional unified target language override (falls back to `ollama_target_language`, default `de`). |
| `web_ui_enabled` | Enable the embedded Web UI dashboard server alongside the scheduler (default `true` in Home Assistant). |
| `web_ui_host` | Bind host for the Web UI HTTP server (default `0.0.0.0`). |
| `web_ui_port` | TCP port for the Web UI / Home Assistant Ingress (default `8099`). |

---

## Step 3: Start & Monitor

Start the add-on and open the **Log** tab:
- Secrets (`mealie_api_token`, `gemini_api_key`) are automatically redacted from all logs.
- The **Sync cycle** runs on `ig_sync_interval_hours` (default `24`), fetches new posts up to the first known shortcode, and caches cover images locally. When `ig_backfill_enabled: true`, it also advances one cursor-paginated backfill page per sync cycle until the entire collection has been scanned.
- The **Process cycle** runs on `process_interval_seconds` (default `600`), checks LLM health (skipping quietly without counting retries if a remote Ollama host is offline), extracts structured Schema.org recipe data, and uploads the recipe + cover image to Mealie.
- If Gemini hits rate limits (`429`), configured `gemini_fallback_models` (and optionally Ollama when `llm_fallback_to_ollama: true` and healthy) are tried first; if all backends are exhausted, the post waits for `rate_limit_backoff_minutes` without burning `max_retries`.

---

## Web UI & Home Assistant Side Panel (Ingress)

The add-on includes a built-in **Web UI** served via Home Assistant Ingress on port `8099` (`web_ui_enabled: true` by default):

- Click **Open Web UI** on the add-on's **Info** tab, or enable **Show in sidebar** to pin **Instagram to Mealie** directly to your Home Assistant Side Panel.
- **Dashboard capabilities:**
  - Live status summary counts (`PENDING`, `PROCESSING`, `PROCESSED`, `SKIPPED_NO_RECIPE`, `FAILED`, `FAILED_PERMANENT`)
  - Status filtering, full-text search (media ID, shortcode, author, caption, Mealie slug, error), and multi-column sorting (`fetched_at`, `updated_at`, `status`, `author`, `retry_count`)
  - Inspect full post captions and error messages, with direct links to Instagram and exported Mealie recipes
  - Reset individual posts, multi-selected posts, or all `FAILED_PERMANENT` posts back to `PENDING`

---

## Resetting Permanently Failed Posts

Posts that exhaust `max_retries` transition to `FAILED_PERMANENT`. After fixing the underlying issue, reset them back to `PENDING` inside the add-on/container via:

```bash
instagram-to-mealie reset-failed
```

Or pass an explicit database path (or invoke the standalone script `scripts/reset_failed_permanent.py`, which accepts `--sqlite-path`, `--options-path`, `--env-file`, and `--no-env-file` in any order):

```bash
instagram-to-mealie reset-failed --sqlite-path /data/state.sqlite
python3 scripts/reset_failed_permanent.py --sqlite-path /data/state.sqlite
```

---

## Resetting Collection Backfill Progress

To re-scan a collection from the beginning (clearing the persisted backfill cursor and completion flag), run:

```bash
instagram-to-mealie sync-once --reset-backfill
```
