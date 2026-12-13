# Slice 4 Contract Specification: Configurable LLM Recipe Extraction (Ollama & Gemini)

This specification is the binding contract for **Slice 4**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/instagram_to_mealie/` to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates under `src/instagram_to_mealie/`:
- `models.py` — add `LlmProvider(StrEnum)` and `RecipeTranslation(BaseModel)`
- `exceptions.py` — add `LlmUnavailableError(ExtractorError)`, `LlmRateLimitError(ExtractorError)`, and make `OllamaUnavailableError` inherit from `LlmUnavailableError` (preserving `issubclass(OllamaUnavailableError, ExtractorError)`)
- `config.py` — add `llm_provider`, `llm_target_language`, `gemini_api_key`, `gemini_model`, `gemini_base_url`, `gemini_timeout_s`; make `ollama_base_url` optional when `llm_provider == LlmProvider.GEMINI` and required when `llm_provider == LlmProvider.OLLAMA`; require `gemini_api_key` when `llm_provider == LlmProvider.GEMINI`; redact `gemini_api_key` in `safe_summary()`
- `llm/__init__.py` — export `RecipeExtractor`, `OllamaRecipeExtractor`, `GeminiRecipeExtractor`, `create_recipe_extractor` (`__all__`)
- `llm/prompts.py` — prompt builder functions for classification/extraction, translation, and single-step extraction
- `llm/ollama_client.py` — `OllamaRecipeExtractor` implementing `RecipeExtractor`
- `llm/gemini_client.py` — `GeminiRecipeExtractor` implementing `RecipeExtractor`
- `llm/factory.py` — `create_recipe_extractor(settings: AppSettings, *, client: httpx.Client | None = None) -> RecipeExtractor`

---

## 2. Models & Exceptions

### `models.py`
- `LlmProvider(StrEnum)`:
  - `OLLAMA = "ollama"`
  - `GEMINI = "gemini"`
- `RecipeTranslation(BaseModel)` (Structured output schema for Step 2 translation):
  - `title: str`
  - `description: str | None = None`
  - `prep_time: str | None = None`
  - `cook_time: str | None = None`
  - `total_time: str | None = None`
  - `servings: str | None = None`
  - `ingredients: list[str] = Field(default_factory=list)`
  - `instructions: list[str] = Field(default_factory=list)`
  - `tags: list[str] = Field(default_factory=list)`

### `exceptions.py`
- `LlmUnavailableError(ExtractorError)` — raised when the remote LLM provider is temporarily offline/unreachable or the configured model is missing (must NOT consume retry attempts in the processor).
- `OllamaUnavailableError(LlmUnavailableError)` — preserves Slice 1 inheritance (`issubclass(OllamaUnavailableError, LlmUnavailableError)` and `issubclass(OllamaUnavailableError, ExtractorError)`).
- `LlmRateLimitError(ExtractorError)` — raised when the LLM provider returns HTTP `429`.

---

## 3. Config Updates (`config.py`)

Preserve 100% backwards compatibility with existing Slice 1 `AppSettings` usage (where `llm_provider` defaults to `LlmProvider.OLLAMA`):
- `llm_provider: LlmProvider = LlmProvider.OLLAMA`
- `llm_target_language: str | None = None` (validated non-empty via `strip_non_empty` if provided)
- `ollama_base_url: str | None = None` (validated as HTTP URL with trailing slash stripped if provided; **required** when `llm_provider == LlmProvider.OLLAMA`)
- `gemini_api_key: SecretStr | None = None` (non-empty when stripped if provided; **required** when `llm_provider == LlmProvider.GEMINI`)
- `gemini_model: str = "gemini-flash-latest"` (stripped, non-empty)
- `gemini_base_url: str = "https://generativelanguage.googleapis.com"` (valid HTTP URL, trailing slash stripped)
- `gemini_timeout_s: float = Field(default=60.0, gt=0)`

Derived property on `AppSettings`:
- `resolved_target_language -> str`: returns `llm_target_language` if set, else `ollama_target_language`.

`safe_summary()`:
- Masks `mealie_api_token` as `REDACTED_PLACEHOLDER`.
- Masks `gemini_api_key` as `REDACTED_PLACEHOLDER` when not `None` (keeps `None` when unset).

---

## 4. Prompt Builders (`llm/prompts.py`)

Pure deterministic functions:
- `build_classification_and_extraction_prompt(caption: str, *, author: str = "") -> str`
  - Instructs the LLM to decide `is_recipe`, detect ISO 639-1 `language`, extract recipe fields faithfully in the original language, ignore social media filler, and provide a `reason` when `is_recipe=False`.
- `build_translation_prompt(extraction: ExtractionClassification, *, target_language: str = "de") -> str`
  - Instructs the LLM to translate the structured recipe fields accurately into `target_language`, preserving quantities, units, and temperatures.
- `build_single_step_prompt(caption: str, *, target_language: str = "de", author: str = "") -> str`
  - Instructs the LLM to decide `is_recipe`, detect `language` (of source caption), ignore filler, and extract all recipe fields directly translated into `target_language`.

---

## 5. `OllamaRecipeExtractor` (`llm/ollama_client.py`)

Satisfies `isinstance(extractor, RecipeExtractor)`.

### Constructor & Lifecycle
```python
class OllamaRecipeExtractor:
    def __init__(
        self,
        base_url: str,
        model: str = "gemma3:4b",
        *,
        target_language: str = "de",
        pipeline_mode: PipelineMode = PipelineMode.TWO_STEP,
        health_timeout_s: float = 5.0,
        inference_timeout_s: float = 300.0,
        client: httpx.Client | None = None,
    ) -> None:
```
- Validates `base_url` via `validate_http_url(..., strip_trailing_slash=True)`.
- Validates non-empty `model` and `target_language` via `strip_non_empty`.
- Validates `health_timeout_s > 0` and `inference_timeout_s > 0`.
- Supports owned vs injected `httpx.Client`, `close()`, `__enter__()`, `__exit__()`.

### `check_health(self) -> bool`
- Sends `GET {base_url}/api/tags` with `timeout=self._health_timeout_s`.
- Returns `True` iff HTTP `200`, valid JSON `{"models": [...]}`, and at least one entry's `"name"` or `"model"` matches `self._model` (exact match, or `f"{self._model}:latest"` when `":" not in self._model`).
- Returns `False` on any HTTP error, connection/timeout error, invalid JSON, or missing model (does NOT raise).

### `extract(self, post: RawPost) -> ExtractedRecipe | None`
- If `not post.caption.strip()`: returns `None` immediately without HTTP calls.
- Sends `POST {base_url}/api/chat` with `timeout=self._inference_timeout_s` and JSON body:
  - `"model": self._model`
  - `"stream": False`
  - `"options": {"temperature": 0}`
  - `"messages": [{"role": "user", "content": prompt}]`
  - `"format": <Pydantic model_json_schema()>`
- **Mode `TWO_STEP`:**
  1. Step 1 uses `build_classification_and_extraction_prompt` and `ExtractionClassification.model_json_schema()`.
  2. Parses `message.content` via `ExtractionClassification.model_validate_json(...)`.
  3. If `not classification.is_recipe`: returns `None`.
  4. Validates that `title`, `ingredients`, and `instructions` yield a valid `ExtractedRecipe` (if `is_recipe=True` yet required recipe fields are missing/empty, raises `ExtractorError`).
  5. Compares base ISO language code (`classification.language.strip().split("-")[0].lower()`) against target base code (`self._target_language.strip().split("-")[0].lower()`):
     - If equal: returns `ExtractedRecipe` directly without a Step 2 call.
     - If different (including `"unknown"`): calls Step 2 `/api/chat` with `build_translation_prompt` and `RecipeTranslation.model_json_schema()`, then builds `ExtractedRecipe(..., source_language=classification.language)`.
- **Mode `ONE_STEP`:**
  1. Single `/api/chat` call using `build_single_step_prompt` and `ExtractionClassification.model_json_schema()`.
  2. Returns `None` if `not classification.is_recipe`, else builds and validates `ExtractedRecipe`.
- **Error mapping:**
  - `httpx.ConnectError`, `httpx.ConnectTimeout`, HTTP `404`, `502`, `503`, `504` -> `OllamaUnavailableError`.
  - HTTP `429` -> `LlmRateLimitError`.
  - `httpx.ReadTimeout` / other `httpx.HTTPError`, other non-2xx HTTP errors, malformed response JSON, or Pydantic validation error -> `ExtractorError`.
  - Calling `extract()` on a closed owned client raises `OllamaUnavailableError` or `ExtractorError` (specifically `ExtractorError` when client is closed).

---

## 6. `GeminiRecipeExtractor` (`llm/gemini_client.py`)

Satisfies `isinstance(extractor, RecipeExtractor)`.

### Constructor & Lifecycle
```python
class GeminiRecipeExtractor:
    def __init__(
        self,
        api_key: SecretStr | str,
        *,
        model: str = "gemini-flash-latest",
        target_language: str = "de",
        base_url: str = "https://generativelanguage.googleapis.com",
        timeout_s: float = 60.0,
        health_timeout_s: float = 5.0,
        client: httpx.Client | None = None,
    ) -> None:
```
- Validates non-empty `api_key`, `model`, `target_language`; validates `base_url` via `validate_http_url(..., strip_trailing_slash=True)`; validates `timeout_s > 0` and `health_timeout_s > 0`.
- Supports owned vs injected `httpx.Client`, `close()`, `__enter__()`, `__exit__()`.
- Authenticates via `x-goog-api-key` header (NOT URL query parameters).

### `check_health(self) -> bool`
- Sends `GET {base_url}/v1beta/models/{model}` with `x-goog-api-key` header and `timeout=self._health_timeout_s`.
- Returns `True` on HTTP `200`, `False` on non-200 or `httpx.HTTPError` (does NOT raise).

### `extract(self, post: RawPost) -> ExtractedRecipe | None`
- If `not post.caption.strip()`: returns `None` immediately without HTTP calls.
- Sends `POST {base_url}/v1beta/models/{model}:generateContent` with `x-goog-api-key` header, `timeout=self._timeout_s`, and JSON body:
  ```json
  {
    "contents": [{"parts": [{"text": "..."}]}],
    "generationConfig": {
      "temperature": 0,
      "responseMimeType": "application/json",
      "responseJsonSchema": ExtractionClassification.model_json_schema()
    }
  }
  ```
- Extracts text from `candidates[0].content.parts[0].text` and parses `ExtractionClassification.model_validate_json(...)`.
- If `not classification.is_recipe`: returns `None`.
- Builds and validates `ExtractedRecipe` (raising `ExtractorError` if `is_recipe=True` yet title/ingredients/instructions are missing/empty).
- **Error mapping:**
  - HTTP `429` -> `LlmRateLimitError`.
  - `httpx.ConnectError`, `httpx.ConnectTimeout`, HTTP `502`, `503`, `504` -> `LlmUnavailableError`.
  - HTTP `400`/`401`/`403`/`404`/other non-2xx, `ReadTimeout` / other `httpx.HTTPError`, empty/blocked `candidates`, malformed JSON, or Pydantic validation error -> `ExtractorError`.
- **Security Invariant:** `api_key` MUST NEVER appear in any raised exception `str()` or `repr()`.

---

## 7. Factory (`llm/factory.py`)

```python
def create_recipe_extractor(
    settings: AppSettings,
    *,
    client: httpx.Client | None = None,
) -> RecipeExtractor:
```
- When `settings.llm_provider == LlmProvider.GEMINI`: constructs `GeminiRecipeExtractor` using `settings.gemini_api_key`, `settings.gemini_model`, `settings.resolved_target_language`, `settings.gemini_base_url`, `settings.gemini_timeout_s`, and `client`.
- When `settings.llm_provider == LlmProvider.OLLAMA`: constructs `OllamaRecipeExtractor` using `settings.ollama_base_url`, `settings.ollama_model`, `settings.resolved_target_language`, `settings.ollama_pipeline_mode`, `settings.ollama_health_timeout_s`, `settings.ollama_inference_timeout_s`, and `client`.
- Raises `ConfigError` if the active provider's required connection parameter is missing.
