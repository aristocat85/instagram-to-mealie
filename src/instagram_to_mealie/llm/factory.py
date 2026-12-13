"""Factory for constructing the configured RecipeExtractor implementation."""

from __future__ import annotations

import httpx

from instagram_to_mealie.config import AppSettings
from instagram_to_mealie.exceptions import ConfigError
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.llm.gemini_client import GeminiRecipeExtractor
from instagram_to_mealie.llm.ollama_client import OllamaRecipeExtractor
from instagram_to_mealie.models import LlmProvider


def create_recipe_extractor(
    settings: AppSettings,
    *,
    client: httpx.Client | None = None,
) -> RecipeExtractor:
    """Instantiate the configured LLM `RecipeExtractor` backend from `settings`."""
    target_language = settings.resolved_target_language

    if settings.llm_provider is LlmProvider.GEMINI:
        api_key = settings.gemini_api_key
        if api_key is None or not api_key.get_secret_value().strip():
            raise ConfigError("gemini_api_key is required when llm_provider is 'gemini'")
        return GeminiRecipeExtractor(
            api_key,
            model=settings.gemini_model,
            target_language=target_language,
            base_url=settings.gemini_base_url,
            timeout_s=settings.gemini_timeout_s,
            client=client,
        )

    if settings.llm_provider is LlmProvider.OLLAMA:
        if settings.ollama_base_url is None or not settings.ollama_base_url.strip():
            raise ConfigError("ollama_base_url is required when llm_provider is 'ollama'")
        return OllamaRecipeExtractor(
            settings.ollama_base_url,
            model=settings.ollama_model,
            target_language=target_language,
            pipeline_mode=settings.ollama_pipeline_mode,
            health_timeout_s=settings.ollama_health_timeout_s,
            inference_timeout_s=settings.ollama_inference_timeout_s,
            client=client,
        )

    raise ConfigError(f"Unsupported LLM provider: {settings.llm_provider}")
