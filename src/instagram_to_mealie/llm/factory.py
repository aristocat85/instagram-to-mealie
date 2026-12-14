"""Factory for constructing the configured RecipeExtractor implementation."""

from __future__ import annotations

import httpx

from instagram_to_mealie.config import AppSettings
from instagram_to_mealie.exceptions import ConfigError
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.llm.fallback import FallbackRecipeExtractor
from instagram_to_mealie.llm.gemini_client import GeminiRecipeExtractor
from instagram_to_mealie.llm.ollama_client import OllamaRecipeExtractor
from instagram_to_mealie.models import LlmProvider


def _build_ollama_extractor(
    settings: AppSettings,
    *,
    target_language: str,
    client: httpx.Client | None,
    error_context: str,
) -> OllamaRecipeExtractor:
    """Validate `ollama_base_url` and build an `OllamaRecipeExtractor`."""
    if settings.ollama_base_url is None or not settings.ollama_base_url.strip():
        raise ConfigError(f"ollama_base_url is required when {error_context}")
    return OllamaRecipeExtractor(
        settings.ollama_base_url,
        model=settings.ollama_model,
        target_language=target_language,
        pipeline_mode=settings.ollama_pipeline_mode,
        health_timeout_s=settings.ollama_health_timeout_s,
        inference_timeout_s=settings.ollama_inference_timeout_s,
        client=client,
    )


def _build_gemini_extractor(
    settings: AppSettings,
    *,
    target_language: str,
    client: httpx.Client | None,
) -> GeminiRecipeExtractor:
    """Validate `gemini_api_key` and build a `GeminiRecipeExtractor`."""
    api_key = settings.gemini_api_key
    if api_key is None or not api_key.get_secret_value().strip():
        raise ConfigError("gemini_api_key is required when llm_provider is 'gemini'")
    return GeminiRecipeExtractor(
        api_key,
        model=settings.gemini_model,
        fallback_models=settings.gemini_fallback_models,
        target_language=target_language,
        base_url=settings.gemini_base_url,
        timeout_s=settings.gemini_timeout_s,
        client=client,
    )


def create_recipe_extractor(
    settings: AppSettings,
    *,
    client: httpx.Client | None = None,
) -> RecipeExtractor:
    """Instantiate the configured LLM `RecipeExtractor` backend from `settings`."""
    target_language = settings.resolved_target_language

    if settings.llm_provider is LlmProvider.GEMINI:
        gemini_extractor = _build_gemini_extractor(
            settings,
            target_language=target_language,
            client=client,
        )
        if not settings.llm_fallback_to_ollama:
            return gemini_extractor
        try:
            ollama_extractor = _build_ollama_extractor(
                settings,
                target_language=target_language,
                client=client,
                error_context="llm_fallback_to_ollama is enabled",
            )
        except Exception:
            gemini_extractor.close()
            raise
        return FallbackRecipeExtractor([gemini_extractor, ollama_extractor])

    if settings.llm_provider is LlmProvider.OLLAMA:
        return _build_ollama_extractor(
            settings,
            target_language=target_language,
            client=client,
            error_context="llm_provider is 'ollama'",
        )

    raise ConfigError(f"Unsupported LLM provider: {settings.llm_provider}")
