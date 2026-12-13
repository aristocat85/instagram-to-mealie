"""Schema.org Recipe JSON-LD mapper for Mealie export."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from instagram_to_mealie._validation import normalize_utc
from instagram_to_mealie.models import ExtractedRecipe, RawPost


def _merge_keywords(default_tags: Sequence[str], recipe_tags: Sequence[str]) -> str | None:
    """Merge, strip, and case-insensitively deduplicate tags while preserving first casing."""
    seen: set[str] = set()
    merged: list[str] = []
    for raw_tag in (*default_tags, *recipe_tags):
        cleaned = raw_tag.strip()
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        merged.append(cleaned)
    return ", ".join(merged) if merged else None


def _format_description(
    recipe: ExtractedRecipe,
    source_post: RawPost,
    *,
    include_original_caption: bool,
) -> str:
    """Build the Mealie recipe description with source attribution and optional caption."""
    sections: list[str] = []
    if recipe.description is not None:
        base_description = recipe.description.strip()
        if base_description:
            sections.append(base_description)

    sections.append(f"Quelle: {source_post.url} (@{source_post.author})")

    if include_original_caption:
        caption = source_post.caption.strip()
        if caption:
            sections.append(f"Originaltext:\n{caption}")

    return "\n\n".join(sections)


def build_schema_org_recipe(
    recipe: ExtractedRecipe,
    source_post: RawPost,
    *,
    default_tags: Sequence[str] = (),
    include_original_caption: bool = True,
) -> dict[str, Any]:
    """Map an ExtractedRecipe and its source RawPost to a Schema.org Recipe JSON-LD dict."""
    date_published = normalize_utc(source_post.fetched_at).date().isoformat()

    payload: dict[str, Any] = {
        "@context": "https://schema.org/",
        "@type": "Recipe",
        "name": recipe.title,
        "author": {"@type": "Person", "name": source_post.author},
        "url": source_post.url,
        "datePublished": date_published,
        "description": _format_description(
            recipe,
            source_post,
            include_original_caption=include_original_caption,
        ),
        "recipeIngredient": list(recipe.ingredients),
        "recipeInstructions": [
            {"@type": "HowToStep", "text": step} for step in recipe.instructions
        ],
    }

    optional_fields = (
        ("prepTime", recipe.prep_time),
        ("cookTime", recipe.cook_time),
        ("totalTime", recipe.total_time),
        ("recipeYield", recipe.servings),
    )
    for schema_key, raw_value in optional_fields:
        if raw_value is None:
            continue
        cleaned = raw_value.strip()
        if cleaned:
            payload[schema_key] = cleaned

    keywords = _merge_keywords(default_tags, recipe.tags)
    if keywords is not None:
        payload["keywords"] = keywords

    return payload
