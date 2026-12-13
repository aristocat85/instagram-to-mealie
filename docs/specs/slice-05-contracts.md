# Slice 5 Contract Specification: Instagram Collection Source (`instagrapi`)

This specification is the binding contract for **Slice 5**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/instagram_to_mealie/` to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates under `src/instagram_to_mealie/`:
- `sources/__init__.py` — export `PostSource`, `InstagrapiCollectionSource`, `login_and_save_session` (`__all__`)
- `sources/instagrapi_source.py` — `InstagrapiCollectionSource` implementing `PostSource` + `login_and_save_session` helper

---

## 2. Client Abstraction & Dependencies

`InstagrapiCollectionSource` wraps `instagrapi.Client` behind a structural protocol (`InstagrapiClientProtocol`) for testability and strict typing:
- `load_settings(path: Path) -> dict[str, Any]`
- `dump_settings(path: Path) -> bool`
- `login(username: str, password: str, verification_code: str = "") -> bool`
- `collections() -> Sequence[Any]`
- `collection_medias(collection_pk: str, amount: int = 21, last_media_pk: int = 0) -> Sequence[Any]`

Media objects returned by `collection_medias` expose attributes matching `instagrapi.types.Media`:
- `pk: int | str`
- `code: str`
- `caption_text: str | None`
- `user: Any` (with `.username: str | None`)
- `thumbnail_url: Any | None` (may be `str`, `HttpUrl`, or `None`)
- `resources: Sequence[Any] | None` (carousel items with `.thumbnail_url`)
- `image_versions2: dict[str, Any] | None` (optional `{"candidates": [{"url": ...}]}`)

---

## 3. `InstagrapiCollectionSource` (`sources/instagrapi_source.py`)

Must satisfy `isinstance(source, PostSource)`.

### Constructor & Lifecycle
```python
class InstagrapiCollectionSource:
    def __init__(
        self,
        username: str,
        collection_name: str,
        session_file: Path,
        media_cache_dir: Path,
        *,
        image_timeout_s: float = 30.0,
        client: InstagrapiClientProtocol | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
```
- Validates `username` and `collection_name` via `strip_non_empty`.
- Validates `image_timeout_s > 0` via `validate_positive_timeout`.
- Stores `session_file` and `media_cache_dir` (`Path`).
- Uses injected `client` if provided, or lazily/eagerly creates an `instagrapi.Client()`.
- Uses injected `http_client` if provided (not closed on `close()`/`__exit__`), or creates an internal `httpx.Client(timeout=image_timeout_s, follow_redirects=True)` that IS closed on `close()`/`__exit__()`.

### `fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]`
1. **Validation & Session Check:**
   - Raises `ValueError` if `limit < 1`.
   - Checks that `session_file` exists and is a file; otherwise raises `SourceAuthError`.
   - Loads session settings via `client.load_settings(session_file)`. Any `OSError` / `ValueError` / `ClientError` raises `SourceAuthError`.

2. **Collection Resolution:**
   - Calls `client.collections()`.
   - Finds the collection whose `.name` matches `collection_name` (exact match first; if not found, case-insensitive stripped match).
   - If no matching collection is found, raises `SourceError(f"Collection not found: {self._collection_name}")`.

3. **Paged Fetch & Early-Stop:**
   - Calls `client.collection_medias(str(collection.id), amount=limit)`.
   - Iterates through the returned medias (newest-first):
     - Normalizes `media_id = str(media.pk).strip()`.
     - **Early-Stop:** As soon as `media_id in known_media_ids`, immediately stops iterating (`break`) and does NOT include this or subsequent older posts.
     - Stops if `len(results) >= limit`.
     - Extracts:
       - `shortcode = str(media.code).strip()`
       - `url = f"https://www.instagram.com/p/{shortcode}/"`
       - `author = (media.user.username or "").strip() if getattr(media, "user", None) else ""` (fallback `"unknown"` if empty)
       - `caption = (media.caption_text or "")`
       - `image_path`: resolves cover image URL (1. `media.thumbnail_url`, 2. first non-null `resource.thumbnail_url` in `media.resources`, 3. `media.image_versions2["candidates"][0]["url"]` if present). If a URL is found, downloads the image into `media_cache_dir / f"{shortcode}.{ext}"` (creating `media_cache_dir` if needed; extension derived from `Content-Type` `image/jpeg`->`jpg`, `image/png`->`png`, `image/webp`->`webp`, else URL suffix, fallback `jpg`). If downloading fails (`httpx.HTTPError`, non-2xx status, empty body, or `OSError`), logs a warning and sets `image_path = None` rather than failing the batch.
     - Appends `RawPost(...)` to results.

4. **Session Refresh & Return:**
   - After a successful fetch, persists updated session state via `client.dump_settings(session_file)` (if `dump_settings` raises `OSError`, logs a warning without discarding fetched posts).
   - Returns `results` in newest-first (or fetched) order.

5. **Exception Mapping (for Instagram API calls):**
   - `instagrapi.exceptions.LoginRequired`, `ChallengeRequired`, `TwoFactorRequired` -> `SourceAuthError`
   - `instagrapi.exceptions.PleaseWaitFewMinutes`, `ClientThrottledError`, `RateLimitError`, `FeedbackRequired` -> `SourceRateLimitError`
   - `instagrapi.exceptions.ClientError` or other unexpected errors -> `SourceError`

---

## 4. Interactive Login Helper (`login_and_save_session`)

```python
def login_and_save_session(
    username: str,
    password: str,
    session_file: Path,
    *,
    verification_code: str = "",
    client: InstagrapiClientProtocol | None = None,
) -> Path:
```
- Validates `username` and `password` are non-empty (stripped `username`, non-empty `password`; raises `ValueError` otherwise).
- Creates `session_file.parent` (`parents=True, exist_ok=True`).
- Calls `client.login(username, password, verification_code=verification_code)`.
- Maps `instagrapi` exceptions identically (`LoginRequired`/`ChallengeRequired`/`TwoFactorRequired` -> `SourceAuthError`; rate-limit exceptions -> `SourceRateLimitError`; `ClientError` -> `SourceError`).
- Saves session via `client.dump_settings(session_file)` and returns `session_file`.
- **Security Invariant:** `password` MUST NEVER appear in any raised exception `str()` or `repr()` or log output.
