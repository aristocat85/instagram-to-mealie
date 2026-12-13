# Slice 1 Contract Specification: Setup, Domain Contracts, Config & Secret Hygiene

This specification is the binding contract for **Slice 1**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/instagram_to_mealie/` to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Module Layout

```text
src/instagram_to_mealie/
├── __init__.py
├── exceptions.py
├── models.py
├── config.py
├── logging_utils.py
├── state/
│   ├── __init__.py
│   └── base.py
├── sources/
│   ├── __init__.py
│   └── base.py
├── llm/
│   ├── __init__.py
│   └── base.py
└── exporters/
    ├── __init__.py
    └── base.py
```

---

## 2. `exceptions.py`

Exception hierarchy:
- `AppError(Exception)`
- `ConfigError(AppError)`
- `SourceError(AppError)`
- `SourceRateLimitError(SourceError)`
- `SourceAuthError(SourceError)`
- `ExtractorError(AppError)`
- `OllamaUnavailableError(ExtractorError)` — Raised when the remote Ollama host is unreachable or the configured model is missing. Must NOT consume retry attempts in the processor.
- `ExporterError(AppError)`

---

## 3. `models.py`

Uses `enum.StrEnum` and `pydantic.BaseModel`.

### Enums
- `PostStatus(StrEnum)`:
  - `PENDING = "PENDING"`
  - `PROCESSING = "PROCESSING"`
  - `PROCESSED = "PROCESSED"`
  - `SKIPPED_NO_RECIPE = "SKIPPED_NO_RECIPE"`
  - `FAILED = "FAILED"`
  - `FAILED_PERMANENT = "FAILED_PERMANENT"`
- `PipelineMode(StrEnum)`:
  - `TWO_STEP = "two_step"`
  - `ONE_STEP = "one_step"`

### Models
- `RawPost(BaseModel)`:
  - `media_id: str` (stripped, non-empty)
  - `shortcode: str` (stripped, non-empty)
  - `url: str` (must start with `http://` or `https://`)
  - `author: str` (stripped, non-empty)
  - `caption: str = ""`
  - `image_path: Path | None = None`
  - `fetched_at: datetime` (default `datetime.now(UTC)`)

- `StoredPost(BaseModel)`:
  - `media_id: str`
  - `shortcode: str`
  - `url: str`
  - `author: str`
  - `caption: str = ""`
  - `image_path: Path | None = None`
  - `status: PostStatus`
  - `retry_count: int = 0` (`>= 0`)
  - `last_error: str | None = None`
  - `mealie_slug: str | None = None`
  - `fetched_at: datetime`
  - `updated_at: datetime`
  - `next_retry_at: datetime | None = None`

- `ExtractionClassification(BaseModel)` (Structured output schema for Step 1):
  - `is_recipe: bool`
  - `language: str = "unknown"`
  - `reason: str | None = None`
  - `title: str | None = None`
  - `description: str | None = None`
  - `prep_time: str | None = None`
  - `cook_time: str | None = None`
  - `total_time: str | None = None`
  - `servings: str | None = None`
  - `ingredients: list[str] = Field(default_factory=list)`
  - `instructions: list[str] = Field(default_factory=list)`
  - `tags: list[str] = Field(default_factory=list)`

- `ExtractedRecipe(BaseModel)` (Final recipe model passed to Mealie exporter):
  - `title: str` (stripped, non-empty)
  - `description: str | None = None`
  - `prep_time: str | None = None`
  - `cook_time: str | None = None`
  - `total_time: str | None = None`
  - `servings: str | None = None`
  - `ingredients: list[str]` (`min_length=1`; empty/whitespace items rejected or stripped)
  - `instructions: list[str]` (`min_length=1`; empty/whitespace items rejected or stripped)
  - `tags: list[str] = Field(default_factory=list)`
  - `source_language: str = "unknown"`

---

## 4. `config.py`

### `AppSettings(BaseSettings)`
Priority order (highest to lowest):
1. Explicit init kwargs (if passed)
2. Environment variables (case-insensitive, e.g., `IG_USERNAME`, `MEALIE_API_TOKEN`)
3. Home Assistant `/data/options.json` (or custom `options_path` passed to `load_settings`)
4. `.env` file (if present / specified)
5. Field defaults

Fields & validation:
- `ig_username: str` (required, stripped, non-empty)
- `ig_collection_name: str` (required, stripped, non-empty)
- `ig_session_file: Path | None = None`
- `ig_fetch_limit_per_sync: int = 20` (`>= 1`)
- `ig_sync_interval_hours: int = 24` (`>= 1`)
- `process_interval_seconds: int = 600` (`>= 1`)
- `max_retries: int = 3` (`>= 0`)
- `retry_backoff_minutes: int = 30` (`>= 1`)
- `ollama_base_url: str` (required, `http://` or `https://`, trailing `/` stripped)
- `ollama_model: str = "gemma3:4b"` (non-empty)
- `ollama_target_language: str = "de"` (non-empty)
- `ollama_pipeline_mode: PipelineMode = PipelineMode.TWO_STEP`
- `ollama_health_timeout_s: float = 5.0` (`> 0`)
- `ollama_inference_timeout_s: float = 300.0` (`> 0`)
- `mealie_base_url: str` (required, `http://` or `https://`, trailing `/` stripped)
- `mealie_api_token: SecretStr` (required, non-empty when `.get_secret_value().strip()`)
- `mealie_default_tags: list[str] = Field(default_factory=lambda: ["instagram"])`
- `mealie_include_original_caption: bool = True`
- `data_dir: Path = Path("/data")`
- `sqlite_path: Path | None = None`
- `media_cache_dir: Path | None = None`
- `log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"`
- `log_format: Literal["text", "json"] = "text"`

Derived properties on `AppSettings`:
- `resolved_session_file -> Path`: returns `ig_session_file` if set, else `data_dir / "session.json"`
- `resolved_sqlite_path -> Path`: returns `sqlite_path` if set, else `data_dir / "state.sqlite"`
- `resolved_media_cache_dir -> Path`: returns `media_cache_dir` if set, else `data_dir / "media_cache"`

Methods on `AppSettings`:
- `safe_summary() -> dict[str, Any]`: returns a serializable dictionary of settings where `mealie_api_token` is masked as `"***REDACTED***"`.

### `load_settings(options_path: Path = Path("/data/options.json"), env_file: Path | None = Path(".env")) -> AppSettings`
- If `options_path` exists, reads JSON from it. Invalid JSON raises `ConfigError`.
- Environment variables MUST override values from `options.json`.
- Any Pydantic `ValidationError` is caught and raised as `ConfigError`.

---

## 5. `logging_utils.py`

- `REDACTED_PLACEHOLDER = "***REDACTED***"`
- `SecretRedactingFilter(logging.Filter)`:
  - `__init__(self, secrets: Iterable[str] = ()) -> None`
  - Filters `logging.LogRecord`:
    - Redacts every non-empty registered secret (ignoring whitespace-only strings) from `record.msg` (converted to string if needed or formatted message) and `record.args`.
    - Also redacts `Bearer <token>` patterns (e.g. `Authorization: Bearer xyz` -> `Authorization: Bearer ***REDACTED***`).
    - Returns `True` so log records continue to emit safely.
- `configure_logging(level: str = "INFO", log_format: Literal["text", "json"] = "text", secrets: Iterable[str] = (), stream: TextIO | None = None) -> logging.Logger`:
  - Returns configured logger `"instagram_to_mealie"` (with `propagate = False` to avoid duplicate output).
  - Clears existing handlers on `"instagram_to_mealie"` so repeated calls in tests don't duplicate handlers.
  - Attaches `StreamHandler(stream)` with `SecretRedactingFilter(secrets)` on the handler (so all records emitted by child loggers are also redacted).
  - When `log_format == "json"`, formats each record as valid single-line JSON containing at least `"timestamp"`, `"level"`, `"logger"`, `"message"`.

---

## 6. Protocol Interfaces (`*/base.py`)

All four are `@typing.runtime_checkable` `typing.Protocol` classes:

1. `instagram_to_mealie.state.base.StateStore(Protocol)`:
   - `def exists(self, media_id: str) -> bool: ...`
   - `def enqueue_new(self, post: RawPost) -> bool: ...`
   - `def get_next_pending(self, now: datetime | None = None) -> StoredPost | None: ...`
   - `def mark_processing(self, media_id: str) -> None: ...`
   - `def mark_processed(self, media_id: str, mealie_slug: str) -> None: ...`
   - `def mark_skipped(self, media_id: str, reason: str) -> None: ...`
   - `def mark_failed(self, media_id: str, error: str, max_retries: int, retry_backoff_minutes: int) -> PostStatus: ...`
   - `def recover_interrupted(self) -> int: ...`

2. `instagram_to_mealie.sources.base.PostSource(Protocol)`:
   - `def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]: ...`

3. `instagram_to_mealie.llm.base.RecipeExtractor(Protocol)`:
   - `def check_health(self) -> bool: ...`
   - `def extract(self, post: RawPost) -> ExtractedRecipe | None: ...`

4. `instagram_to_mealie.exporters.base.RecipeExporter(Protocol)`:
   - `def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str: ...`
