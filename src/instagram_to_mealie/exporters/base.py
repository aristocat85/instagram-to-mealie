"""Protocol interface for recipe exporters."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from instagram_to_mealie.models import ExtractedRecipe, RawPost


@runtime_checkable
class RecipeExporter(Protocol):
    """Abstraction over a destination system that stores extracted recipes."""

    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        """Export `recipe` originating from `source_post` and return its destination slug."""
        ...
