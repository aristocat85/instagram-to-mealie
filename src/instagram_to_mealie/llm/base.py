"""Protocol interface for LLM-based recipe extraction."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from instagram_to_mealie.models import ExtractedRecipe, RawPost


@runtime_checkable
class RecipeExtractor(Protocol):
    """Abstraction over an LLM extractor that identifies and structures recipes."""

    def check_health(self) -> bool:
        """Return True if the extractor backend and configured model are ready."""
        ...

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        """Extract a structured recipe from `post`, or return None if not a recipe."""
        ...
