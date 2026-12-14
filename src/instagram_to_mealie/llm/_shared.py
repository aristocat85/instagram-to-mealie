"""Shared internal helpers for HTTP-based LLM recipe extractors."""

from __future__ import annotations

from types import TracebackType
from typing import Any, Self

import httpx
from pydantic import BaseModel, ValidationError

from instagram_to_mealie.exceptions import (
    ExtractorError,
    LlmRateLimitError,
    LlmUnavailableError,
)
from instagram_to_mealie.logging_utils import redact_secrets
from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    RecipeTranslation,
)

_DEFAULT_UNAVAILABLE_STATUS_CODES = frozenset({502, 503, 504})
_ERROR_DETAIL_MAX_LENGTH = 300


def _maybe_redact(text: str, secrets: tuple[str, ...]) -> str:
    return redact_secrets(text, secrets)


def _read_response_text(response: httpx.Response) -> str:
    """Safely decode an HTTP response body, returning an empty string if unreadable."""
    try:
        return response.text
    except (UnicodeDecodeError, LookupError, httpx.HTTPError):
        # Fall back to lossy UTF-8 decoding when servers emit malformed bytes or charsets.
        try:
            raw = response.content
        except httpx.HTTPError:
            return ""
        return raw.decode("utf-8", errors="replace")


def _format_http_error_detail(response: httpx.Response, secrets: tuple[str, ...]) -> str:
    """Decode, redact secrets, collapse whitespace, and truncate an HTTP error body snippet."""
    raw_text = _read_response_text(response)
    if not raw_text:
        return ""
    # Redact before collapsing/truncating so secrets spanning the boundary cannot leak partially.
    redacted = _maybe_redact(raw_text, secrets)
    collapsed = " ".join(redacted.split())
    if len(collapsed) <= _ERROR_DETAIL_MAX_LENGTH:
        return collapsed
    return collapsed[:_ERROR_DETAIL_MAX_LENGTH].rstrip()


def post_llm_json(
    client: httpx.Client,
    url: str,
    *,
    json_body: dict[str, Any],
    timeout_s: float,
    provider_name: str,
    headers: dict[str, str] | None = None,
    unavailable_error_cls: type[LlmUnavailableError] = LlmUnavailableError,
    unavailable_status_codes: frozenset[int] = _DEFAULT_UNAVAILABLE_STATUS_CODES,
    secrets: tuple[str, ...] = (),
) -> Any:
    """Send a JSON POST request to an LLM endpoint and decode JSON with unified error mapping."""
    if client.is_closed:
        raise ExtractorError("Cannot extract recipe: HTTP client is already closed")

    try:
        response = client.post(
            url,
            headers=headers,
            json=json_body,
            timeout=timeout_s,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        message = _maybe_redact(f"{provider_name} host unavailable: {exc}", secrets)
        # Suppress exception chaining when secrets are present so raw httpx errors cannot leak them.
        raise unavailable_error_cls(message) from (None if secrets else exc)
    except httpx.HTTPError as exc:
        message = _maybe_redact(f"{provider_name} request failed: {exc}", secrets)
        raise ExtractorError(message) from (None if secrets else exc)

    if response.status_code == 429:
        raise LlmRateLimitError(
            f"{provider_name} rate limited request (HTTP 429)",
            status_code=429,
        )
    if response.status_code in unavailable_status_codes:
        raise unavailable_error_cls(
            f"{provider_name} unavailable with HTTP {response.status_code}",
            status_code=response.status_code,
        )
    if not response.is_success:
        detail = _format_http_error_detail(response, secrets)
        message = f"{provider_name} request failed with HTTP {response.status_code}"
        if detail:
            message = f"{message}: {detail}"
        raise ExtractorError(message, status_code=response.status_code)

    try:
        return response.json()
    except ValueError as exc:
        message = _maybe_redact(f"{provider_name} returned invalid JSON: {exc}", secrets)
        raise ExtractorError(message) from (None if secrets else exc)


def parse_llm_json_model[ModelT: BaseModel](
    model_cls: type[ModelT],
    raw_json: str,
    *,
    provider_name: str,
    label: str,
    secrets: tuple[str, ...] = (),
) -> ModelT:
    """Validate raw JSON text against `model_cls`, raising `ExtractorError` on failure."""
    try:
        return model_cls.model_validate_json(raw_json)
    except ValidationError as exc:
        message = _maybe_redact(f"{provider_name} {label} failed schema validation: {exc}", secrets)
        raise ExtractorError(message) from (None if secrets else exc)


def build_extracted_recipe(
    source: ExtractionClassification | RecipeTranslation,
    *,
    source_language: str,
) -> ExtractedRecipe:
    """Convert a parsed classification or translation into a validated `ExtractedRecipe`."""
    if source.title is None:
        raise ExtractorError("Recipe extraction is missing a required title")
    try:
        return ExtractedRecipe(
            title=source.title,
            description=source.description,
            prep_time=source.prep_time,
            cook_time=source.cook_time,
            total_time=source.total_time,
            servings=source.servings,
            ingredients=source.ingredients,
            instructions=source.instructions,
            tags=source.tags,
            source_language=source_language,
        )
    except ValidationError as exc:
        raise ExtractorError(f"Extracted recipe failed validation: {exc}") from None


class HttpClientLifecycleMixin:
    """Context-manager and close lifecycle for extractors owning or borrowing an httpx.Client."""

    _client: httpx.Client
    _owns_client: bool

    def _init_http_client(
        self,
        client: httpx.Client | None,
        *,
        default_timeout_s: float,
    ) -> None:
        """Initialize the owned or borrowed `httpx.Client` instance."""
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=default_timeout_s)

    def close(self) -> None:
        """Close the underlying httpx.Client if owned by this extractor."""
        if self._owns_client and not self._client.is_closed:
            self._client.close()

    def __enter__(self) -> Self:
        """Enter runtime context and return this extractor."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit runtime context and close owned HTTP resources."""
        self.close()
