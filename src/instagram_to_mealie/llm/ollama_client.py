"""Ollama HTTP client implementing the RecipeExtractor protocol."""

from __future__ import annotations

from typing import Any

import httpx

from instagram_to_mealie._validation import (
    strip_non_empty,
    validate_http_url,
    validate_positive_timeout,
)
from instagram_to_mealie.exceptions import ExtractorError, OllamaUnavailableError
from instagram_to_mealie.llm._shared import (
    HttpClientLifecycleMixin,
    build_extracted_recipe,
    parse_llm_json_model,
    post_llm_json,
)
from instagram_to_mealie.llm.prompts import (
    build_classification_and_extraction_prompt,
    build_single_step_prompt,
    build_translation_prompt,
)
from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    PipelineMode,
    RawPost,
    RecipeTranslation,
)

_UNAVAILABLE_STATUS_CODES = frozenset({404, 502, 503, 504})


def _base_language_code(language: str) -> str:
    """Return the normalized primary ISO language subtag (e.g., 'de-AT' -> 'de')."""
    return language.strip().split("-")[0].lower()


def _has_matching_model(payload: Any, accepted: set[str]) -> bool:
    """Return True if an Ollama `/api/tags` payload lists a model in `accepted`."""
    if not isinstance(payload, dict):
        return False
    models = payload.get("models")
    if not isinstance(models, list):
        return False

    for entry in models:
        if not isinstance(entry, dict):
            continue
        if any(
            isinstance(value := entry.get(key), str) and value in accepted
            for key in ("name", "model")
        ):
            return True
    return False


def _extract_message_content(payload: Any) -> str:
    """Extract `message.content` string from an Ollama `/api/chat` JSON payload."""
    if not isinstance(payload, dict):
        raise ExtractorError("Ollama response JSON must be an object")
    message = payload.get("message")
    if not isinstance(message, dict):
        raise ExtractorError("Ollama response JSON is missing a valid 'message' object")
    content = message.get("content")
    if not isinstance(content, str):
        raise ExtractorError("Ollama response message is missing string 'content'")
    return content


class OllamaRecipeExtractor(HttpClientLifecycleMixin):
    """HTTP recipe extractor backed by an Ollama `/api/chat` endpoint."""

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
        """Initialize the Ollama extractor and validate connection configuration."""
        self._base_url = validate_http_url(base_url, "base_url", strip_trailing_slash=True)
        self._model = strip_non_empty(model, "model")
        self._target_language = strip_non_empty(target_language, "target_language")
        self._pipeline_mode = pipeline_mode
        self._health_timeout_s = validate_positive_timeout(health_timeout_s, "health_timeout_s")
        self._inference_timeout_s = validate_positive_timeout(
            inference_timeout_s, "inference_timeout_s"
        )
        self._init_http_client(client, default_timeout_s=self._inference_timeout_s)

    def _accepted_model_names(self) -> set[str]:
        """Return accepted Ollama tag names for the configured model."""
        if ":" in self._model:
            return {self._model}
        return {self._model, f"{self._model}:latest"}

    def check_health(self) -> bool:
        """Return True if Ollama responds on `/api/tags` and hosts the configured model."""
        if self._client.is_closed:
            return False

        try:
            response = self._client.get(
                f"{self._base_url}/api/tags",
                timeout=self._health_timeout_s,
            )
        except httpx.HTTPError:
            return False

        if response.status_code != 200:
            return False

        try:
            payload: Any = response.json()
        except ValueError:
            return False

        return _has_matching_model(payload, self._accepted_model_names())

    def _chat(self, prompt: str, schema: dict[str, Any]) -> str:
        """Send a non-streaming structured chat request to Ollama and return message content."""
        body = {
            "model": self._model,
            "stream": False,
            "options": {"temperature": 0},
            "messages": [{"role": "user", "content": prompt}],
            "format": schema,
        }
        payload = post_llm_json(
            self._client,
            f"{self._base_url}/api/chat",
            json_body=body,
            timeout_s=self._inference_timeout_s,
            provider_name="Ollama",
            unavailable_error_cls=OllamaUnavailableError,
            unavailable_status_codes=_UNAVAILABLE_STATUS_CODES,
        )
        return _extract_message_content(payload)

    def _classify_post(self, prompt: str) -> ExtractionClassification:
        """Run a structured classification chat call and parse the response."""
        raw_content = self._chat(prompt, ExtractionClassification.model_json_schema())
        return parse_llm_json_model(
            ExtractionClassification,
            raw_content,
            provider_name="Ollama",
            label="classification",
        )

    def _extract_one_step(self, post: RawPost) -> ExtractedRecipe | None:
        """Run single-step classification, extraction, and translation."""
        prompt = build_single_step_prompt(
            post.caption,
            target_language=self._target_language,
            author=post.author,
        )
        classification = self._classify_post(prompt)
        if not classification.is_recipe:
            return None
        return build_extracted_recipe(classification, source_language=classification.language)

    def _extract_two_step(self, post: RawPost) -> ExtractedRecipe | None:
        """Run Step 1 classification/extraction and conditional Step 2 translation."""
        step1_prompt = build_classification_and_extraction_prompt(
            post.caption,
            author=post.author,
        )
        classification = self._classify_post(step1_prompt)
        if not classification.is_recipe:
            return None

        # Validate required recipe fields before optionally invoking Step 2 translation.
        step1_recipe = build_extracted_recipe(
            classification,
            source_language=classification.language,
        )
        if _base_language_code(classification.language) == _base_language_code(
            self._target_language
        ):
            return step1_recipe

        step2_prompt = build_translation_prompt(
            classification,
            target_language=self._target_language,
        )
        step2_content = self._chat(step2_prompt, RecipeTranslation.model_json_schema())
        translation = parse_llm_json_model(
            RecipeTranslation,
            step2_content,
            provider_name="Ollama",
            label="translation",
        )
        return build_extracted_recipe(
            translation,
            source_language=classification.language,
        )

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        """Extract a structured recipe from `post`, or return None if not a recipe."""
        if not post.caption.strip():
            return None

        if self._pipeline_mode is PipelineMode.ONE_STEP:
            return self._extract_one_step(post)
        return self._extract_two_step(post)
