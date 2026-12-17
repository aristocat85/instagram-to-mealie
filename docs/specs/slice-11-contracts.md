# Slice 11 Contract Specification: Web UI Dashboard & Home Assistant Side Panel (Ingress)

This specification is the binding contract for **Slice 11**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/`, `homeassistant/`, and docs to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates:
- `src/instagram_to_mealie/models.py` — add `PostSortField(StrEnum)` and `SortOrder(StrEnum)`
- `src/instagram_to_mealie/config.py` — add `web_ui_enabled`, `web_ui_host`, `web_ui_port`
- `src/instagram_to_mealie/state/sqlite_store.py` — add `PRAGMA busy_timeout=5000;`, `list_posts`, `count_by_status`, `reset_post`, `reset_posts`
- `src/instagram_to_mealie/web/__init__.py` — export `WebUiServer`, `create_web_server` (`__all__`)
- `src/instagram_to_mealie/web/ui.py` — self-contained HTML/CSS/JS dashboard (`render_dashboard_html`)
- `src/instagram_to_mealie/web/server.py` — `WebUiServer` & `create_web_server` using `http.server.ThreadingHTTPServer`
- `src/instagram_to_mealie/cli.py` — add `web` subcommand and start `WebUiServer` during `run` when `settings.web_ui_enabled` is `True`
- `homeassistant/config.yaml`, `homeassistant/DOCS.md`, `Dockerfile`, `compose.yaml`, `.env.example`, `README.md` — Home Assistant Ingress (`ingress: true`, `ingress_port: 8099`, `panel_icon`, `panel_title`) and docs

---

## 2. Models (`models.py`) & Config (`config.py`)

### `models.py`
- `PostSortField(StrEnum)`:
  - `FETCHED_AT = "fetched_at"`
  - `UPDATED_AT = "updated_at"`
  - `STATUS = "status"`
  - `AUTHOR = "author"`
  - `RETRY_COUNT = "retry_count"`
- `SortOrder(StrEnum)`:
  - `ASC = "asc"`
  - `DESC = "desc"`

### `config.py`
Add to `AppSettings`:
- `web_ui_enabled: bool = False` (defaults to `False` in `AppSettings`; enabled as `true` in `homeassistant/config.yaml`)
- `web_ui_host: str = "0.0.0.0"` (validated non-empty via `strip_non_empty`)
- `web_ui_port: int = Field(default=8099, ge=1, le=65535)`

---

## 3. SQLite Store Extensions (`state/sqlite_store.py`)

- Set `PRAGMA busy_timeout=5000;` on file-backed connections for safe concurrent access with the Web UI.
- `list_posts(self, *, status: PostStatus | None = None, search: str | None = None, sort_by: PostSortField = PostSortField.FETCHED_AT, sort_order: SortOrder = SortOrder.DESC) -> list[StoredPost]`:
  - Filters by `status` when provided.
  - Filters by case-insensitive substring `search` (trimmed; ignored if empty/whitespace) across `media_id`, `shortcode`, `author`, `caption`, `mealie_slug`, and `last_error`, safely escaping SQL `LIKE` wildcards (`%`, `_`, `\`).
  - Sorts using an allowlisted mapping from `PostSortField` to column name and `SortOrder` to `ASC`/`DESC`, with deterministic `rowid ASC` tie-breaker.
- `count_by_status(self) -> dict[PostStatus, int]`:
  - Returns a dictionary containing every `PostStatus` member mapped to its row count (`0` if absent).
- `reset_post(self, media_id: str) -> None`:
  - Raises `PostNotFoundError` if `media_id` does not exist.
  - Sets `status = PostStatus.PENDING`, `retry_count = 0`, `last_error = None`, `next_retry_at = None`, `mealie_slug = None`, and `updated_at = now_utc`.
- `reset_posts(self, media_ids: Sequence[str]) -> int`:
  - Normalizes `media_ids` (strips whitespace, drops empty values, deduplicates). If none remain, returns `0`.
  - Resets all matching existing rows identically to `reset_post` inside a single transaction and returns the number of updated rows.

---

## 4. Web UI & HTTP Server (`web/ui.py`, `web/server.py`)

### Dashboard HTML (`web/ui.py`)
- `render_dashboard_html() -> str`:
  - Self-contained HTML5 document (inline CSS & JS, zero external CDN requests).
  - Uses **relative** fetch paths (`api/posts`, `api/posts/...`, `api/posts/reset-bulk`, `api/posts/reset-failed-permanent`) so it works seamlessly under both `/` and Home Assistant Ingress (`/api/hassio_ingress/<token>/`).
  - Displays status summary counts, status filter, search input, sort field & sort order controls, recipe/post table with status, per-row Reset action, multi-select bulk Reset, and "Reset FAILED_PERMANENT" button.

### HTTP Server (`web/server.py`)
- `WebUiServer`:
  - `__init__(self, store_factory: Callable[[], SqliteStateStore], *, host: str = "0.0.0.0", port: int = 8099, mealie_base_url: str = "") -> None`
  - Properties: `server_address -> tuple[str, int]` (reflects bound address/port even when `port=0`), `url -> str`.
  - Methods: `start() -> None`, `stop() -> None` (idempotent), `__enter__()`, `__exit__()`.
- `create_web_server(settings: AppSettings, *, host: str | None = None, port: int | None = None) -> WebUiServer`.
- HTTP routes:
  - `GET /` and `GET /index.html`: `200` `text/html; charset=utf-8` returning `render_dashboard_html()`.
  - `GET /api/health`: `200` `application/json` returning `{"status": "ok", "version": __version__}`.
  - `GET /api/posts`: query params `status`, `search`, `sort_by`, `sort_order`.
    - Invalid `status`, `sort_by`, or `sort_order` returns `400` `{"error": "..."}`.
    - Returns `200`:
      ```json
      {
        "posts": [...],
        "counts": {"PENDING": 0, "PROCESSING": 0, "PROCESSED": 0, "SKIPPED_NO_RECIPE": 0, "FAILED": 0, "FAILED_PERMANENT": 0},
        "total": 0,
        "mealie_base_url": "...",
        "version": "..."
      }
      ```
  - `POST /api/posts/{media_id}/reset`:
    - Calls `reset_post(media_id)`. Returns `200` `{"reset": 1, "media_id": "..."}`, or `404` `{"error": "..."}` on `PostNotFoundError`.
  - `POST /api/posts/reset-bulk`:
    - Expects JSON object `{"media_ids": ["...", ...]}` (returns `400` on invalid JSON, missing/non-list `media_ids`, or non-string entries).
    - Calls `reset_posts(media_ids)` and returns `200` `{"reset": count}`.
  - `POST /api/posts/reset-failed-permanent`:
    - Calls `reset_failed_permanent()` and returns `200` `{"reset": count}`.
  - Unknown routes return `404` `{"error": "Not found"}`.
  - Never includes `mealie_api_token` or `gemini_api_key` anywhere in HTML or JSON responses.

---

## 5. CLI & Home Assistant Ingress

- `cli.py`:
  - Add `web` subcommand accepting optional `--host` and `--port` overrides (falling back to `settings.web_ui_host` and `settings.web_ui_port`), starting `WebUiServer` and blocking until `SIGINT`/`SIGTERM`.
  - In `_handle_run`: when `settings.web_ui_enabled` is `True`, starts `create_web_server(settings)` before `scheduler.run_forever()` and stops it in `finally`.
- `homeassistant/config.yaml`:
  - Enable `ingress: true`, `ingress_port: 8099`, `panel_icon: mdi:silverware-fork-knife`, `panel_title: Instagram to Mealie`.
  - Add `web_ui_enabled: true`, `web_ui_host: 0.0.0.0`, `web_ui_port: 8099` in `options` and `schema` (`bool`, `str`, `int(1,65535)`).
- `Dockerfile`, `compose.yaml`, `.env.example`, `homeassistant/DOCS.md`, `README.md`:
  - Expose port `8099` and document the Web UI and optional Home Assistant Side Panel.
