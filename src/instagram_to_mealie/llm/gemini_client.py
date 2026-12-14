"""Google Gemini REST API client implementing the RecipeExtractor protocol."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import httpx
from pydantic import SecretStr

from instagram_to_mealie._validation import (
    strip_non_empty,
    validate_http_url,
    validate_positive_timeout,
)
from instagram_to_mealie.exceptions import (
    ExtractorError,
    LlmRateLimitError,
    LlmUnavailableError,
)
from instagram_to_mealie.llm._shared import (
    HttpClientLifecycleMixin,
    build_extracted_recipe,
    parse_llm_json_model,
    post_llm_json,
)
from instagram_to_mealie.llm.prompts import build_single_step_prompt
from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    RawPost,
)

logger = logging.getLogger(__name__)


def _normalize_fallback_models(
    fallback_models: Sequence[str],
    *,
    primary_model: str,
) -> tuple[str, ...]:
    """Validate, strip, and deduplicate fallback model names excluding the primary model."""
    seen: set[str] = {primary_model}
    normalized: list[str] = []
    for idx, entry in enumerate(fallback_models):
        cleaned = strip_non_empty(entry, f"fallback_models[{idx}]")
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return tuple(normalized)


def _is_fallback_eligible(exc: ExtractorError) -> bool:
    """Return True if an extraction error should trigger model fallback."""
    return isinstance(exc, (LlmRateLimitError, LlmUnavailableError)) or exc.status_code == 404


def _extract_candidate_text(payload: Any) -> str:
    """Extract `candidates[0].content.parts[0].text` from a Gemini generateContent response."""
    if not isinstance(payload, dict):
        raise ExtractorError("Gemini response JSON must be an object")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ExtractorError("Gemini response contained no candidates")
    first_candidate = candidates[0]
    if not isinstance(first_candidate, dict):
        raise ExtractorError("Gemini candidate entry must be an object")
    content = first_candidate.get("content")
    if not isinstance(content, dict):
        raise ExtractorError("Gemini candidate is missing a 'content' object")
    parts = content.get("parts")
    if not isinstance(parts, list) or not parts:
        raise ExtractorError("Gemini candidate content contained no parts")
    first_part = parts[0]
    if not isinstance(first_part, dict):
        raise ExtractorError("Gemini content part must be an object")
    text = first_part.get("text")
    if not isinstance(text, str):
        raise ExtractorError("Gemini content part is missing string 'text'")
    return text


class GeminiRecipeExtractor(HttpClientLifecycleMixin):
    """HTTP recipe extractor backed by the Gemini `generateContent` REST API."""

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
        """Initialize the Gemini extractor and validate credentials and connection settings."""
        raw_key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        self._api_key = SecretStr(strip_non_empty(raw_key, "api_key"))
        self._model = strip_non_empty(model, "model")
        self._fallback_models = _normalize_fallback_models(
            fallback_models,
            primary_model=self._model,
        )
        self._target_language = strip_non_empty(target_language, "target_language")
        self._base_url = validate_http_url(base_url, "base_url", strip_trailing_slash=True)
        self._timeout_s = validate_positive_timeout(timeout_s, "timeout_s")
        self._health_timeout_s = validate_positive_timeout(health_timeout_s, "health_timeout_s")
        self._init_http_client(client, default_timeout_s=self._timeout_s)

    def _auth_headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._api_key.get_secret_value()}

    def _secrets(self) -> tuple[str, ...]:
        return (self._api_key.get_secret_value(),)

    def _candidate_models(self) -> tuple[str, ...]:
        return (self._model, *self._fallback_models)

    def check_health(self) -> bool:
        """Return True if Gemini responds HTTP 200 for the primary or any fallback model."""
        if self._client.is_closed:
            return False

        for model_name in self._candidate_models():
            try:
                response = self._client.get(
                    f"{self._base_url}/v1beta/models/{model_name}",
                    headers=self._auth_headers(),
                    timeout=self._health_timeout_s,
                )
            except httpx.HTTPError:
                continue

            if response.status_code == 200:
                return True

        return False

    def _extract_with_model(
        self,
        model_name: str,
        body: dict[str, Any],
        secrets: tuple[str, ...],
    ) -> ExtractedRecipe | None:
        payload = post_llm_json(
            self._client,
            f"{self._base_url}/v1beta/models/{model_name}:generateContent",
            json_body=body,
            timeout_s=self._timeout_s,
            provider_name="Gemini",
            headers=self._auth_headers(),
            secrets=secrets,
        )
        raw_text = _extract_candidate_text(payload)
        classification = parse_llm_json_model(
            ExtractionClassification,
            raw_text,
            provider_name="Gemini",
            label="response",
            secrets=secrets,
        )
        if not classification.is_recipe:
            return None

        return build_extracted_recipe(
            classification,
            source_language=classification.language,
        )

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        """Extract a structured recipe from `post`, or return None if not a recipe."""
        if not post.caption.strip():
            return None

        prompt = build_single_step_prompt(
            post.caption,
            target_language=self._target_language,
            author=post.author,
        )
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
                "responseJsonSchema": ExtractionClassification.model_json_schema(),
            },
        }
        secrets = self._secrets()
        models = self._candidate_models()
        rate_limit_error: LlmRateLimitError | None = None
        last_error: ExtractorError | None = None

        for idx, model_name in enumerate(models):
            try:
                return self._extract_with_model(model_name, body, secrets)
            except ExtractorError as exc:
                if not _is_fallback_eligible(exc):
                    raise
                if isinstance(exc, LlmRateLimitError) and rate_limit_error is None:
                    rate_limit_error = exc
                last_error = exc
                if idx + 1 < len(models):
                    logger.warning(
                        "Gemini model '%s' failed (%s); falling back to '%s'",
                        model_name,
                        exc,
                        models[idx + 1],
                    )

        if rate_limit_error is not None:
            raise rate_limit_error
        if last_error is not None:
            raise last_error
        raise ExtractorError("No Gemini models available for extraction")
