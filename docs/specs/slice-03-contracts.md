# Slice 3 Contract Specification: Mealie Exporter & Schema.org Mapper

This specification is the binding contract for **Slice 3**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/instagram_to_mealie/` to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates under `src/instagram_to_mealie/`:
- `exporters/__init__.py` — export `RecipeExporter`, `MealieRecipeExporter`, `build_schema_org_recipe` (`__all__`)
- `exporters/schema_org.py` — pure mapping from `ExtractedRecipe` + `RawPost` to Schema.org `Recipe` JSON-LD
- `exporters/mealie_client.py` — HTTP client implementing `RecipeExporter` via Mealie REST API (`httpx`)

---

## 2. Schema.org Mapper (`exporters/schema_org.py`)

### Function Signature
```python
def build_schema_org_recipe(
    recipe: ExtractedRecipe,
    source_post: RawPost,
    *,
    default_tags: Sequence[str] = (),
    include_original_caption: bool = True,
) -> dict[str, Any]:
```

### Mapping Rules
Produces a Schema.org `Recipe` JSON-LD dictionary:
- `"@context"`: `"https://schema.org/"`
- `"@type"`: `"Recipe"`
- `"name"`: `recipe.title`
- `"author"`: `{"@type": "Person", "name": source_post.author}`
- `"url"`: `source_post.url`
- `"datePublished"`: `source_post.fetched_at.astimezone(UTC).date().isoformat()` (if naive, assume UTC)
- `"recipeIngredient"`: `list(recipe.ingredients)`
- `"recipeInstructions"`: `[{"@type": "HowToStep", "text": step} for step in recipe.instructions]`
- Optional timing / yield fields (included only if non-empty after stripping):
  - `"prepTime"`: `recipe.prep_time.strip()`
  - `"cookTime"`: `recipe.cook_time.strip()`
  - `"totalTime"`: `recipe.total_time.strip()`
  - `"recipeYield"`: `recipe.servings.strip()`
- `"keywords"`:
  - Combines `default_tags` followed by `recipe.tags`.
  - Strips whitespace, ignores empty tags, deduplicates case-insensitively while preserving first-seen order and casing.
  - Included only if at least one non-empty tag remains, joined with `", "`.
- `"description"`:
  - Starts with `recipe.description.strip()` if non-empty.
  - Appends a source attribution block (`"Quelle: {source_post.url} (@{source_post.author})"`) and, when `include_original_caption=True` and `source_post.caption.strip()` is non-empty, appends `"\n\nOriginaltext:\n{source_post.caption.strip()}"`.
  - If `recipe.description` is present, separates the base description and source block with `"\n\n"`.

---

## 3. `MealieRecipeExporter` (`exporters/mealie_client.py`)

Must satisfy `isinstance(exporter, RecipeExporter)`.

### Constructor & Lifecycle
```python
class MealieRecipeExporter:
    def __init__(
        self,
        base_url: str,
        api_token: SecretStr | str,
        *,
        default_tags: Sequence[str] = ("instagram",),
        include_original_caption: bool = True,
        timeout_s: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
```
- Validates `base_url` via `validate_http_url(..., strip_trailing_slash=True)`.
- Extracts raw token from `SecretStr` or `str`, strips whitespace, and raises `ValueError` if empty.
- Validates `timeout_s > 0` (raises `ValueError` otherwise).
- Uses injected `client` if provided (does NOT close an externally provided client in `close()`/`__exit__`), or creates an internal `httpx.Client(timeout=timeout_s)` that IS closed on `close()`/`__exit__()`.
- Context manager methods `__enter__` and `__exit__`.

### `export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str`
1. **Create Recipe (`POST {base_url}/api/recipes/create/html-or-json`):**
   - Headers:
     - `Authorization: Bearer <token>`
     - `Accept: application/json`
   - JSON body:
     ```json
     {
       "html": "",
       "includeTags": true,
       "data": "<json.dumps(schema_org_dict, ensure_ascii=False)>"
     }
     ```
   - Expects `2xx` HTTP response (typically `201 Created`).
   - Parses response JSON:
     - If JSON string (e.g., `"spaghetti-aglio"`): strips and returns slug.
     - If JSON object containing `"slug"` as non-empty string: strips and returns slug.
     - Otherwise raises `ExporterError`.
   - Raises `ExporterError` on any non-2xx HTTP status, `httpx.HTTPError` (network/timeout), or invalid JSON response.

2. **Upload Cover Image (only if `source_post.image_path is not None`):**
   - Verifies `source_post.image_path` exists and is a file; otherwise raises `ExporterError`.
   - Determines `extension` from `image_path.suffix.lstrip(".").lower()` (normalizing `"jpeg"` -> `"jpg"`; defaulting to `"jpg"` if no suffix).
   - Maps MIME type (`"jpg"` -> `"image/jpeg"`, `"png"` -> `"image/png"`, `"webp"` -> `"image/webp"`, fallback `"application/octet-stream"`).
   - Sends `PUT {base_url}/api/recipes/{slug}/image`:
     - Headers: `Authorization: Bearer <token>`, `Accept: application/json` (MUST NOT manually set `Content-Type` so `httpx` sets multipart boundary).
     - `files={"image": (image_path.name, file_bytes, mime_type)}`
     - `data={"extension": extension}`
   - Raises `ExporterError` on non-2xx status or `httpx.HTTPError`.

3. **Security Invariant:**
   - The `api_token` value MUST NEVER appear in any raised `ExporterError` message or representation.

4. **Return Value:**
   - Returns the created `slug` string.
