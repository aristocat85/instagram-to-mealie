# Slice 8 Contract Specification: Fallback Models & Rate-Limit-Safe Retry Handling

This specification is the binding contract for **Slice 8**.
- **Agent A (Test Writer)** writes/updates tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/` and `homeassistant/` updates to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates under `src/instagram_to_mealie/`:
- `config.py` — add `gemini_fallback_models`, `llm_fallback_to_ollama`, `rate_limit_backoff_minutes`
- `state/sqlite_store.py` — add `mark_rate_limited(media_id, error, cooldown_minutes)`
- `pipeline.py` — add `mark_rate_limited` to `AppStateStore`, `rate_limit_backoff_minutes` parameter to `run_process_cycle`, and rate-limit-safe `LlmRateLimitError` handling (sets `FAILED` with cooldown `next_retry_at` WITHOUT incrementing `retry_count` or marking `FAILED_PERMANENT`)
- `scheduler.py` — pass `rate_limit_backoff_minutes` to `run_process_cycle`
- `cli.py` — wire `settings.rate_limit_backoff_minutes` into `DualCycleScheduler` and `process-once`
- `llm/gemini_client.py` — support `fallback_models: Sequence[str] = ()` in `GeminiRecipeExtractor`
- `llm/fallback.py` — `FallbackRecipeExtractor` wrapping ordered `RecipeExtractor` instances (e.g., Gemini -> Ollama)
- `llm/factory.py` — pass `settings.gemini_fallback_models` and wrap with `OllamaRecipeExtractor` via `FallbackRecipeExtractor` when `settings.llm_fallback_to_ollama` is `True`
- `llm/__init__.py` — export `FallbackRecipeExtractor` (`__all__`)
- `homeassistant/config.yaml`, `homeassistant/DOCS.md`, `.env.example`, `README.md` — expose & document the new settings

---

## 2. Config Updates (`config.py`)

Add to `AppSettings` (preserving 100% compatibility with Slice 1–7 defaults):
- `gemini_fallback_models: list[str] = Field(default_factory=list)`
  - Strips whitespace on each item, drops empty/whitespace-only entries, deduplicates preserving order (case-sensitive).
- `llm_fallback_to_ollama: bool = False`
  - When `llm_provider == LlmProvider.GEMINI` and `llm_fallback_to_ollama is True`, requires non-empty `ollama_base_url` (raises validation error / `ConfigError` otherwise).
- `rate_limit_backoff_minutes: int = Field(default=360, ge=1)`

---

## 3. State Store Update (`state/sqlite_store.py` & `pipeline.py`)

### `SqliteStateStore.mark_rate_limited(self, media_id: str, error: str, cooldown_minutes: int) -> None`
- Raises `PostNotFoundError` if `media_id` does not exist.
- Raises `ValueError` if `cooldown_minutes < 1`.
- Sets `status = PostStatus.FAILED`, `last_error = error`, `next_retry_at = now_utc + timedelta(minutes=cooldown_minutes)`, updates `updated_at`.
- **CRITICAL:** Does **NOT** increment `retry_count` (preserves existing `retry_count` so repeated rate-limits never push a healthy post into `FAILED_PERMANENT`).

### `AppStateStore` (`pipeline.py`)
- Add `def mark_rate_limited(self, media_id: str, error: str, cooldown_minutes: int) -> None: ...`.

### `run_process_cycle(...)` (`pipeline.py`)
- Add optional keyword parameter `rate_limit_backoff_minutes: int = 360` (validated `>= 1`).
- On `LlmRateLimitError`:
  - Calls `store.mark_rate_limited(pending.media_id, error=str(exc), cooldown_minutes=rate_limit_backoff_minutes)`.
  - Retains cached `image_path` on disk.
  - Returns `ProcessCycleResult(outcome=ProcessOutcome.FAILED, media_id=pending.media_id, error=str(exc))`.
  - Never increments `retry_count` and never transitions to `FAILED_PERMANENT`.
- Non-rate-limit `ExtractorError`, `ExporterError`, and `ValueError` continue using `store.mark_failed(...)` unchanged.

---

## 4. `GeminiRecipeExtractor` Fallback Models (`llm/gemini_client.py`)

Update constructor:
```python
def __init__(
    self,
    api_key: SecretStr | str,
    *,
    model: str = "gemini-flash-latest",
    fallback_models: Sequence[str] = (),
    target_language: str = "de",
    base_url: str = "https://generativelanguage.googleapis.com",
    timeout_s: float = 60.0,
    health_timeout_s: float = 5.0,
    client: httpx.Client | None = None,
) -> None:
```
- Normalizes `fallback_models`: strips each entry, rejects empty/whitespace-only entries (`ValueError`), deduplicates while excluding `self._model` and preserving order.
- `check_health()`: checks `self._model` first, then each fallback model in order; returns `True` if any responds HTTP `200`, else `False`.
- `extract(post)`:
  - If `not post.caption.strip()`: returns `None` with 0 HTTP calls.
  - Tries `[self._model, *self._fallback_models]` in order.
  - On `LlmRateLimitError` (429), `LlmUnavailableError` (502/503/504/ConnectError), or HTTP `404` `ExtractorError`: logs a warning and tries the next model in the list if one remains.
  - Does NOT fall back on authentication/client errors (400/401/403), malformed JSON/schema errors, or `ReadTimeout` (raises immediately).
  - If all models fail during fallback: re-raises `LlmRateLimitError` if one was encountered, else re-raises the last exception.

---

## 5. `FallbackRecipeExtractor` (`llm/fallback.py`) & Factory (`llm/factory.py`)

### `FallbackRecipeExtractor`
Satisfies `isinstance(extractor, RecipeExtractor)`.
- `__init__(self, extractors: Sequence[RecipeExtractor]) -> None`: raises `ValueError` if `extractors` is empty.
- `check_health(self) -> bool`: returns `True` if `any(ext.check_health() for ext in self._extractors)`.
- `extract(self, post: RawPost) -> ExtractedRecipe | None`:
  - Tries `extractors[0]` directly.
  - If an extractor raises `LlmRateLimitError` or `LlmUnavailableError`, tries subsequent extractors in order — checking `ext.check_health()` before invoking fallback extractors (`idx > 0`) and skipping unhealthy ones.
  - Non-transient `ExtractorError` (e.g., auth/schema errors) propagates immediately.
  - If all extractors fail (or fallbacks are unhealthy), re-raises the first `LlmRateLimitError` if any occurred, else the last `LlmUnavailableError`.
- `close()`, `__enter__()`, `__exit__()`: closes all child extractors that expose `close()`, safely handling partial close failures.

### `create_recipe_extractor(settings, *, client=None)`
- Passes `fallback_models=settings.gemini_fallback_models` to `GeminiRecipeExtractor`.
- When `settings.llm_provider is LlmProvider.GEMINI` and `settings.llm_fallback_to_ollama`:
  - Requires `settings.ollama_base_url` (raises `ConfigError` if missing).
  - Wraps `[gemini_extractor, ollama_extractor]` in `FallbackRecipeExtractor`.

---

## 6. Scheduler, CLI & Packaging Updates

- `DualCycleScheduler.__init__` accepts `rate_limit_backoff_minutes: int = 360` (validated `>= 1`) and forwards it to `run_process_cycle`.
- `cli.py` forwards `settings.rate_limit_backoff_minutes` in `run` and `process-once`.
- `homeassistant/config.yaml` adds `gemini_fallback_models`, `llm_fallback_to_ollama`, `rate_limit_backoff_minutes` to `options` and `schema` (matching `AppSettings.model_fields`).
- `.env.example`, `homeassistant/DOCS.md`, and `README.md` document fallback models, Ollama fallback, and rate-limit cooldown.
