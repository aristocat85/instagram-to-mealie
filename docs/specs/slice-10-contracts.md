# Slice 10 Contract Specification: Cursor-Based Gradual Collection Backfill (Option B)

This specification is the binding contract for **Slice 10**.
- **Agent A (Test Writer)** writes/updates tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/`, `homeassistant/`, and docs to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates:
- `src/instagram_to_mealie/models.py` — add `BackfillChunkResult` and `BackfillState`
- `src/instagram_to_mealie/config.py` — add `ig_backfill_enabled: bool = True`
- `src/instagram_to_mealie/state/sqlite_store.py` — add `sync_state` table + `get_backfill_state`, `save_backfill_state`, `reset_backfill_state`
- `src/instagram_to_mealie/sources/instagrapi_source.py` — add `ChunkedCollectionClientProtocol` + `InstagrapiCollectionSource.fetch_backfill_chunk`
- `src/instagram_to_mealie/pipeline.py` — add `BackfillPostSource`, `BackfillStateStore`, extend `SyncCycleResult` with defaulted backfill fields, and execute 1 backfill chunk per `run_sync_cycle` when enabled
- `src/instagram_to_mealie/scheduler.py` — accept `backfill_enabled` and `backfill_key`, forward to `run_sync_cycle`
- `src/instagram_to_mealie/cli.py` — wire `settings.ig_backfill_enabled` and `settings.ig_collection_name`; add `--reset-backfill` to `sync-once`
- `homeassistant/config.yaml`, `homeassistant/DOCS.md`, `.env.example`, `README.md` — expose & document `ig_backfill_enabled`

Note: Leave `StateStore` (`state/base.py`), `PostSource` (`sources/base.py`), and `InstagrapiClientProtocol` (`sources/instagrapi_source.py`) untouched to preserve Slice 1 & Slice 5 protocol contracts.

---

## 2. Models (`models.py`) & Config (`config.py`)

### `models.py`
- `BackfillChunkResult(BaseModel)`:
  - `posts: list[RawPost] = Field(default_factory=list)`
  - `next_cursor: str | None = None` (empty/whitespace normalized to `None`)
- `BackfillState(BaseModel)`:
  - `cursor: str | None = None`
  - `completed: bool = False`
  - `updated_at: datetime | None = None`

### `config.py`
- Add `ig_backfill_enabled: bool = True` to `AppSettings`.

---

## 3. SQLite State Store (`state/sqlite_store.py`)

Add `sync_state` table:
```sql
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    cursor TEXT NULL,
    completed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
```

Methods on `SqliteStateStore`:
- `get_backfill_state(self, collection_key: str) -> BackfillState`:
  - Validates `collection_key` via `strip_non_empty` and open connection via `_require_open_conn()`.
  - Returns stored `BackfillState` or `BackfillState(cursor=None, completed=False, updated_at=None)` if absent.
- `save_backfill_state(self, collection_key: str, *, cursor: str | None, completed: bool) -> None`:
  - Validates `collection_key` via `strip_non_empty`; normalizes `cursor` (`cursor.strip() or None` if set).
  - Upserts `(key, cursor, int(completed), updated_at)` in UTC.
- `reset_backfill_state(self, collection_key: str) -> None`:
  - Validates `collection_key` via `strip_non_empty`.
  - Sets `cursor = None`, `completed = False`, `updated_at = now_utc` (inserting or updating row).

---

## 4. Instagram Chunked Backfill (`sources/instagrapi_source.py`)

- `@runtime_checkable class ChunkedCollectionClientProtocol(Protocol)`:
  - `def collection_medias_v1_chunk(self, collection_pk: str, max_id: str = "") -> tuple[Sequence[Any], str]: ...`
- `InstagrapiCollectionSource.fetch_backfill_chunk(self, *, cursor: str | None = None, known_media_ids: set[str] | None = None) -> BackfillChunkResult`:
  - Loads session and resolves `collection_pk` (same auth/collection handling as `fetch_new_posts`).
  - Verifies `isinstance(ig_client, ChunkedCollectionClientProtocol)` (raises `SourceError` otherwise).
  - Calls `ig_client.collection_medias_v1_chunk(collection_pk, max_id=cursor or "")` wrapped in `_call_instagrapi`.
  - Iterates all items on the page without early-stop `break`:
    - Skips items with empty `pk`.
    - If `known_media_ids` is given and `media_id in known_media_ids`, skips `_build_raw_post` (avoids re-downloading cover images for already-stored posts).
    - Otherwise builds `RawPost` and appends to `posts`.
  - Normalizes `next_cursor` (`next_max_id.strip() or None` if string else `None`).
  - Persists refreshed session via `_persist_session(ig_client)`.
  - Returns `BackfillChunkResult(posts=posts, next_cursor=next_cursor)`.

---

## 5. Pipeline, Scheduler & CLI (`pipeline.py`, `scheduler.py`, `cli.py`)

### `pipeline.py`
- `@runtime_checkable class BackfillPostSource(Protocol)`:
  - `def fetch_backfill_chunk(self, *, cursor: str | None = None, known_media_ids: set[str] | None = None) -> BackfillChunkResult: ...`
- `@runtime_checkable class BackfillStateStore(Protocol)`:
  - `def get_backfill_state(self, collection_key: str) -> BackfillState: ...`
  - `def save_backfill_state(self, collection_key: str, *, cursor: str | None, completed: bool) -> None: ...`
  - `def reset_backfill_state(self, collection_key: str) -> None: ...`
- `SyncCycleResult(BaseModel)`:
  - Existing: `fetched_count: int = 0`, `enqueued_count: int = 0`, `duplicate_count: int = 0`
  - Added: `backfill_fetched_count: int = 0`, `backfill_enqueued_count: int = 0`, `backfill_completed: bool = False`
- `run_sync_cycle(source: PostSource, store: AppStateStore, *, fetch_limit: int, backfill_enabled: bool = False, backfill_key: str = "default") -> SyncCycleResult`:
  1. Executes forward sync (`source.fetch_new_posts(...)`) and enqueues unseen posts as before.
  2. If `backfill_enabled` and `isinstance(source, BackfillPostSource)` and `isinstance(store, BackfillStateStore)`:
     - Reads `state = store.get_backfill_state(backfill_key)`.
     - If `state.completed`: sets `backfill_completed = True` without calling `fetch_backfill_chunk`.
     - Else:
       - Calls `source.fetch_backfill_chunk(cursor=state.cursor, known_media_ids=store.known_media_ids())`.
       - If `state.cursor is not None` and `fetch_backfill_chunk` raises a non-auth, non-rate-limit `SourceError` (i.e. `SourceError` that is NOT `SourceAuthError` or `SourceRateLimitError`): logs warning, calls `store.reset_backfill_state(backfill_key)`, and leaves `backfill_completed = False` while returning forward sync counts cleanly.
       - `SourceAuthError` and `SourceRateLimitError` propagate to caller.
       - On success: enqueues each post via `store.enqueue_new(post)`, saves `store.save_backfill_state(backfill_key, cursor=chunk.next_cursor, completed=chunk.next_cursor is None)`, and populates `backfill_fetched_count`, `backfill_enqueued_count`, `backfill_completed`.

### `scheduler.py` & `cli.py`
- `DualCycleScheduler.__init__` accepts keyword-only `backfill_enabled: bool = False` and `backfill_key: str = "default"`, forwarding them to `run_sync_cycle`.
- `cli.py` forwards `backfill_enabled=settings.ig_backfill_enabled` and `backfill_key=settings.ig_collection_name` in `_handle_run` and `_handle_sync_once`.
- `sync-once` accepts `--reset-backfill` (calls `runtime.store.reset_backfill_state(settings.ig_collection_name)` before `run_sync_cycle` when supported by `runtime.store`).
