# Slice 2 Contract Specification: SQLite State Store

This specification is the binding contract for **Slice 2**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/instagram_to_mealie/` to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates to `src/instagram_to_mealie/`:
- `exceptions.py` — add `StateError(AppError)` and `PostNotFoundError(StateError)`
- `state/__init__.py` — export `StateStore` and `SqliteStateStore`
- `state/sqlite_store.py` — concrete SQLite implementation of `StateStore`

---

## 2. Exceptions (`exceptions.py`)

Add:
- `StateError(AppError)`: Base exception for persistence/state-store errors.
- `PostNotFoundError(StateError)`: Raised when transitioning or updating a `media_id` that does not exist in the state store.

---

## 3. `SqliteStateStore` (`state/sqlite_store.py`)

Must satisfy `isinstance(store, StateStore)` (from `instagram_to_mealie.state.base`).

### Lifecycle & Initialization
- `__init__(self, db_path: Path | str) -> None`:
  - Accepts a filesystem `Path` / `str` or `":memory:"`.
  - If `db_path` is a filesystem path, creates parent directories (`parents=True, exist_ok=True`) if they do not exist, and enables SQLite WAL mode (`PRAGMA journal_mode=WAL`).
  - Creates the `posts` table and index if not already present (idempotent across restarts on the same file).
- `close(self) -> None`: Closes the underlying SQLite connection safely (idempotent if called more than once).
- Context manager methods `__enter__(self) -> SqliteStateStore` and `__exit__(...) -> None` calling `close()`.

### Persistence Semantics
- Timestamps (`fetched_at`, `updated_at`, `next_retry_at`) are persisted in UTC with microsecond precision (`isoformat(timespec="microseconds")`) so lexical ordering in SQLite matches chronological order, and returned as timezone-aware UTC `datetime` objects in `StoredPost`.
- `image_path` is stored as `str | None` in SQLite and hydrated back as `Path | None` on `StoredPost`.

### Methods

1. `exists(self, media_id: str) -> bool`
   - Returns `True` if any row with `media_id` exists in `posts` (regardless of status), else `False`.

2. `known_media_ids(self) -> set[str]`
   - Returns the set of all `media_id` values currently stored in `posts`.

3. `get(self, media_id: str) -> StoredPost | None`
   - Returns the `StoredPost` for `media_id`, or `None` if not found.

4. `enqueue_new(self, post: RawPost) -> bool`
   - If `media_id` is not yet stored: inserts row with `status = PostStatus.PENDING`, `retry_count = 0`, `last_error = None`, `mealie_slug = None`, `next_retry_at = None`, `fetched_at` normalized to UTC, and `updated_at` set to current UTC time. Returns `True`.
   - If `media_id` already exists: leaves the existing row completely unchanged and returns `False`.

5. `get_next_pending(self, now: datetime | None = None) -> StoredPost | None`
   - `effective_now`: `now` normalized to UTC (if naive, assume UTC), or `datetime.now(UTC)` if `None`.
   - Selects rows eligible for processing:
     - `status == 'PENDING'`, OR
     - `status == 'FAILED'` AND (`next_retry_at IS NULL` OR `next_retry_at <= effective_now`).
   - Does NOT return `PROCESSING`, `PROCESSED`, `SKIPPED_NO_RECIPE`, `FAILED_PERMANENT`, or `FAILED` rows whose `next_retry_at > effective_now`.
   - Deterministic order: `fetched_at ASC, rowid ASC`.
   - Returns the first matching `StoredPost`, or `None`.

6. `mark_processing(self, media_id: str) -> None`
   - Raises `PostNotFoundError` if `media_id` does not exist.
   - Sets `status = PostStatus.PROCESSING`, updates `updated_at`.

7. `mark_processed(self, media_id: str, mealie_slug: str) -> None`
   - Raises `PostNotFoundError` if `media_id` does not exist.
   - Raises `ValueError` if `mealie_slug.strip()` is empty.
   - Sets `status = PostStatus.PROCESSED`, `mealie_slug = mealie_slug.strip()`, `last_error = None`, `next_retry_at = None`, updates `updated_at`.

8. `mark_skipped(self, media_id: str, reason: str) -> None`
   - Raises `PostNotFoundError` if `media_id` does not exist.
   - Sets `status = PostStatus.SKIPPED_NO_RECIPE`, `last_error = reason`, `next_retry_at = None`, updates `updated_at`.

9. `mark_failed(self, media_id: str, error: str, max_retries: int, retry_backoff_minutes: int) -> PostStatus`
   - Raises `PostNotFoundError` if `media_id` does not exist.
   - Raises `ValueError` if `max_retries < 0` or `retry_backoff_minutes < 1`.
   - Increments `retry_count` by 1 (`new_retry_count = current + 1`).
   - If `new_retry_count > max_retries`:
     - Sets `status = PostStatus.FAILED_PERMANENT`, `next_retry_at = None`.
   - Else (`new_retry_count <= max_retries`):
     - Sets `status = PostStatus.FAILED`.
     - Schedules exponential backoff: `next_retry_at = now_utc + timedelta(minutes=retry_backoff_minutes * (2 ** (new_retry_count - 1)))`.
   - Sets `last_error = error`, updates `updated_at`, and returns the resulting `PostStatus`.

10. `recover_interrupted(self) -> int`
    - Resets all rows with `status == 'PROCESSING'` back to `status = 'PENDING'` and updates `updated_at`.
    - Does NOT modify `retry_count`.
    - Returns the number of recovered rows.

11. `clear_image_path(self, media_id: str) -> None`
    - Raises `PostNotFoundError` if `media_id` does not exist.
    - Sets `image_path = None` and updates `updated_at` (used after temporary cached media is deleted).
