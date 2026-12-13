# Slice 6 Contract Specification: Dual-Cycle Pipeline, Scheduler & CLI

This specification is the binding contract for **Slice 6**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/instagram_to_mealie/` to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates under `src/instagram_to_mealie/`:
- `pipeline.py` — single-cycle orchestration (`run_sync_cycle`, `run_process_cycle`, `AppStateStore`, `SyncCycleResult`, `ProcessOutcome`, `ProcessCycleResult`)
- `scheduler.py` — `DualCycleScheduler` managing decoupled Sync and Process intervals
- `cli.py` — CLI entrypoints (`main`, subcommands `run`, `sync-once`, `process-once`, `login`)
- `__main__.py` — module entrypoint (`python -m instagram_to_mealie`)

Note: Do NOT modify `StateStore` in `state/base.py` (must preserve existing Slice 1 `test_protocols.py` signature checks). Define `AppStateStore(StateStore, Protocol)` in `pipeline.py` instead.

---

## 2. `pipeline.py`

### Protocols & Models
- `AppStateStore(StateStore, Protocol)` (`@runtime_checkable`):
  - Inherits all `StateStore` methods plus:
    - `def known_media_ids(self) -> set[str]: ...`
    - `def clear_image_path(self, media_id: str) -> None: ...`
  (Already satisfied by `SqliteStateStore`.)

- `SyncCycleResult(BaseModel)`:
  - `fetched_count: int = 0`
  - `enqueued_count: int = 0`
  - `duplicate_count: int = 0`

- `ProcessOutcome(StrEnum)`:
  - `IDLE = "IDLE"`
  - `LLM_UNAVAILABLE = "LLM_UNAVAILABLE"`
  - `PROCESSED = "PROCESSED"`
  - `SKIPPED_NO_RECIPE = "SKIPPED_NO_RECIPE"`
  - `FAILED = "FAILED"`
  - `FAILED_PERMANENT = "FAILED_PERMANENT"`

- `ProcessCycleResult(BaseModel)`:
  - `outcome: ProcessOutcome`
  - `media_id: str | None = None`
  - `mealie_slug: str | None = None`
  - `error: str | None = None`

### `run_sync_cycle(source: PostSource, store: AppStateStore, *, fetch_limit: int) -> SyncCycleResult`
- Raises `ValueError` if `fetch_limit < 1`.
- Retrieves `known_ids = store.known_media_ids()`.
- Calls `posts = source.fetch_new_posts(known_media_ids=known_ids, limit=fetch_limit)`.
- Enqueues each returned `RawPost` via `store.enqueue_new(post)`:
  - Increments `enqueued_count` when `True`, `duplicate_count` when `False`.
- Returns `SyncCycleResult(fetched_count=len(posts), enqueued_count=..., duplicate_count=...)`.
- Lets `SourceError` / `SourceAuthError` / `SourceRateLimitError` propagate to caller.

### `run_process_cycle(store: AppStateStore, extractor: RecipeExtractor, exporter: RecipeExporter, *, max_retries: int, retry_backoff_minutes: int, now: datetime | None = None) -> ProcessCycleResult`
- Fetches `pending = store.get_next_pending(now=now)`.
- If `pending is None`: returns `ProcessCycleResult(outcome=ProcessOutcome.IDLE)`.
- Checks `extractor.check_health()`:
  - If `False`: does NOT call `mark_processing` or `mark_failed`; returns `ProcessCycleResult(outcome=ProcessOutcome.LLM_UNAVAILABLE, media_id=pending.media_id)`.
- Calls `store.mark_processing(pending.media_id)`.
- Converts `pending` into `RawPost`.
- Calls `recipe = extractor.extract(raw_post)`:
  - If `recipe is None`:
    - Calls `store.mark_skipped(pending.media_id, "No recipe found in post text")`.
    - Deletes cached image file on disk if `pending.image_path` is set and exists (ignoring `OSError` with warning), and calls `store.clear_image_path(pending.media_id)`.
    - Returns `ProcessCycleResult(outcome=ProcessOutcome.SKIPPED_NO_RECIPE, media_id=pending.media_id)`.
  - Calls `slug = exporter.export_recipe(recipe, raw_post)`.
  - Calls `store.mark_processed(pending.media_id, slug)`.
  - Deletes cached image file on disk if `pending.image_path` is set and exists, and calls `store.clear_image_path(pending.media_id)`.
  - Returns `ProcessCycleResult(outcome=ProcessOutcome.PROCESSED, media_id=pending.media_id, mealie_slug=slug)`.
- Error handling during `extract` / `export_recipe`:
  - `LlmUnavailableError` (including `OllamaUnavailableError`):
    - Calls `store.recover_interrupted()` so the post returns to `PENDING` **without** incrementing `retry_count`.
    - Keeps cached image file intact.
    - Returns `ProcessCycleResult(outcome=ProcessOutcome.LLM_UNAVAILABLE, media_id=pending.media_id, error=str(exc))`.
  - `ExtractorError` (including `LlmRateLimitError`), `ExporterError`, or `ValueError`:
    - Calls `new_status = store.mark_failed(pending.media_id, error=str(exc), max_retries=max_retries, retry_backoff_minutes=retry_backoff_minutes)`.
    - If `new_status == PostStatus.FAILED_PERMANENT`: deletes cached image file (if present) and calls `store.clear_image_path(pending.media_id)`; returns `ProcessOutcome.FAILED_PERMANENT`.
    - Otherwise (`PostStatus.FAILED`): keeps cached image file for future retry; returns `ProcessOutcome.FAILED`.

---

## 3. `scheduler.py`

### `DualCycleScheduler`
```python
class DualCycleScheduler:
    def __init__(
        self,
        source: PostSource,
        store: AppStateStore,
        extractor: RecipeExtractor,
        exporter: RecipeExporter,
        *,
        sync_interval_s: float,
        process_interval_s: float,
        fetch_limit: int,
        max_retries: int,
        retry_backoff_minutes: int,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
```
- Validates `sync_interval_s > 0`, `process_interval_s > 0`, `fetch_limit >= 1`, `max_retries >= 0`, `retry_backoff_minutes >= 1`.
- On initial setup, both sync and process are immediately due at the initial `clock()` timestamp (so sync runs first, then process).
- `step(self) -> tuple[SyncCycleResult | None, ProcessCycleResult | None]`:
  - Reads `now = self._clock()`.
  - If sync is due (`now >= next_sync_at`):
    - Runs `run_sync_cycle(...)` inside `try/except SourceError` (logs warning/error and sets `sync_result = None` on `SourceError` so the scheduler loop survives transient Instagram errors).
    - Advances `next_sync_at = now + self._sync_interval_s`.
  - If process is due (`now >= next_process_at`):
    - Runs `run_process_cycle(...)` inside `try/except Exception` (logs error and sets `process_result = None` on unexpected crash).
    - Advances `next_process_at = now + self._process_interval_s`.
  - Returns `(sync_result, process_result)`.
- `run_forever(self, *, max_iterations: int | None = None, stop_event: threading.Event | None = None) -> None`:
  - Validates `max_iterations >= 1` if provided.
  - Calls `self._store.recover_interrupted()` once on startup.
  - Loops:
    - If `stop_event is not None and stop_event.is_set()`: breaks.
    - Calls `self.step()`.
    - Increments iteration count; breaks if `max_iterations is not None and iterations >= max_iterations`.
    - Computes remaining wait until `min(next_sync_at, next_process_at)` (`max(0.0, ...)`).
    - If `stop_event is not None`: waits via `stop_event.wait(delay)` (breaks if set); else calls `self._sleep_fn(delay)` when `delay > 0`.

---

## 4. `cli.py` & `__main__.py`

### `RuntimeDependencies` / `RuntimeFactory`
To keep `cli.py` cleanly testable without monkeypatching internals:
- `AppRuntime` (dataclass or NamedTuple with `store`, `source`, `extractor`, `exporter` and `close()` method).
- `build_runtime(settings: AppSettings) -> AppRuntime`: constructs `SqliteStateStore`, `InstagrapiCollectionSource`, `create_recipe_extractor`, `MealieRecipeExporter`.

### `main(argv: Sequence[str] | None = None, *, runtime_factory: Callable[[AppSettings], AppRuntime] = build_runtime, login_fn: Callable[..., Path] = login_and_save_session) -> int`
Supported CLI flags & subcommands:
- Global options:
  - `--options-path PATH` (default `/data/options.json`)
  - `--env-file PATH` (default `.env`; `--no-env-file` disables `.env` loading)
- Subcommands (required):
  1. `run` — loads settings, configures logging with registered secrets (`mealie_api_token`, `gemini_api_key`), logs `settings.safe_summary()`, builds runtime, runs `DualCycleScheduler.run_forever()` (supporting `SIGINT`/`SIGTERM` shutdown), closes runtime in `finally`, returns `0` (`1` on `ConfigError` or fatal error).
  2. `sync-once` — loads settings, configures logging, builds runtime, runs `run_sync_cycle`, closes runtime in `finally`. Returns `0` on success, `1` on `AppError`.
  3. `process-once` — loads settings, configures logging, builds runtime, calls `store.recover_interrupted()`, runs `run_process_cycle`, closes runtime in `finally`. Returns `0` on `IDLE`/`PROCESSED`/`SKIPPED_NO_RECIPE`/`LLM_UNAVAILABLE`, `1` on `FAILED`/`FAILED_PERMANENT` or `AppError`.
  4. `login` — interactive Instagram login saving `session.json`:
     - `--username` (optional if available via `load_settings`, required if settings cannot be loaded)
     - `--password` (optional CLI arg; if omitted, prompts via `getpass.getpass`)
     - `--verification-code` (default `""`)
     - `--session-file` (optional `Path`; falls back to `settings.resolved_session_file`)
     - Calls `login_fn(...)`, returns `0` on success, `1` on `AppError` / `ValueError`. Never prints/logs password.

`__main__.py`:
- Calls `raise SystemExit(main())` under `if __name__ == "__main__":`.
