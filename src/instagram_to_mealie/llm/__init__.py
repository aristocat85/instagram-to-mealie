"""LLM recipe extraction package."""

from __future__ import annotations

from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.llm.factory import create_recipe_extractor
from instagram_to_mealie.llm.fallback import FallbackRecipeExtractor
from instagram_to_mealie.llm.gemini_client import GeminiRecipeExtractor
from instagram_to_mealie.llm.ollama_client import OllamaRecipeExtractor

__all__ = [
    "FallbackRecipeExtractor",
    "GeminiRecipeExtractor",
    "OllamaRecipeExtractor",
    "RecipeExtractor",
    "create_recipe_extractor",
]
