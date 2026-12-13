"""Unit tests for the Schema.org Recipe JSON-LD mapper."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from instagram_to_mealie.models import ExtractedRecipe, RawPost


def _import_build_schema_org_recipe() -> Any:
    from instagram_to_mealie.exporters.schema_org import build_schema_org_recipe

    return build_schema_org_recipe


def _make_post(
    *,
    url: str = "https://example.com/p/SYNTH100/",
    author: str = "synthetic_baker",
    caption: str = "Fresh sourdough boule baked in a Dutch oven.",
    fetched_at: datetime | None = None,
) -> RawPost:
    return RawPost(
        media_id="media-schema-001",
        shortcode="SYNTH100",
        url=url,
        author=author,
        caption=caption,
        fetched_at=fetched_at or datetime(2026, 4, 10, 14, 0, 0, tzinfo=UTC),
    )


def _make_recipe(
    *,
    title: str = "Crusty Sourdough Bread",
    description: str | None = "Weekend artisan loaf with crispy crust.",
    prep_time: str | None = "PT30M",
    cook_time: str | None = "PT45M",
    total_time: str | None = "PT4H",
    servings: str | None = "1 loaf",
    ingredients: list[str] | None = None,
    instructions: list[str] | None = None,
    tags: list[str] | None = None,
) -> ExtractedRecipe:
    return ExtractedRecipe(
        title=title,
        description=description,
        prep_time=prep_time,
        cook_time=cook_time,
        total_time=total_time,
        servings=servings,
        ingredients=ingredients
        or ["500 g bread flour", "350 ml water", "100 g starter", "10 g salt"],
        instructions=instructions
        or [
            "Mix flour, water, starter, and salt.",
            "Ferment, shape, and bake at 230C.",
        ],
        tags=["Bread", "Baking"] if tags is None else tags,
        source_language="en",
    )


def test_build_schema_org_recipe_full_mapping() -> None:
    """Maps all required and optional fields to Schema.org Recipe JSON-LD."""
    build_schema_org_recipe = _import_build_schema_org_recipe()
    post = _make_post(
        url="https://example.com/p/BREAD01/",
        author="artisan_baker",
        caption="Crispy crust sourdough!",
        fetched_at=datetime(2026, 5, 20, 9, 15, 0, tzinfo=UTC),
    )
    recipe = _make_recipe(
        title="Artisan Sourdough",
        description="  Slow-fermented loaf.  ",
        prep_time="  PT25M ",
        cook_time=" PT40M  ",
        total_time="  PT5H ",
        servings=" 8 slices ",
        ingredients=["500 g flour", "350 ml water"],
        instructions=["Knead dough.", "Bake in Dutch oven."],
        tags=["Sourdough", "Baking"],
    )

    result = build_schema_org_recipe(
        recipe,
        post,
        default_tags=("instagram",),
        include_original_caption=True,
    )

    assert result["@context"] == "https://schema.org/"
    assert result["@type"] == "Recipe"
    assert result["name"] == "Artisan Sourdough"
    assert result["author"] == {"@type": "Person", "name": "artisan_baker"}
    assert result["url"] == "https://example.com/p/BREAD01/"
    assert result["datePublished"] == "2026-05-20"
    assert result["recipeIngredient"] == ["500 g flour", "350 ml water"]
    assert result["recipeInstructions"] == [
        {"@type": "HowToStep", "text": "Knead dough."},
        {"@type": "HowToStep", "text": "Bake in Dutch oven."},
    ]
    assert result["prepTime"] == "PT25M"
    assert result["cookTime"] == "PT40M"
    assert result["totalTime"] == "PT5H"
    assert result["recipeYield"] == "8 slices"
    assert result["keywords"] == "instagram, Sourdough, Baking"
    assert result["description"] == (
        "Slow-fermented loaf.\n\n"
        "Quelle: https://example.com/p/BREAD01/ (@artisan_baker)\n\n"
        "Originaltext:\nCrispy crust sourdough!"
    )


@pytest.mark.parametrize(
    ("fetched_at", "expected_date"),
    [
        (datetime(2026, 4, 10, 23, 30, 0, tzinfo=timezone(timedelta(hours=-4))), "2026-04-11"),
        (datetime(2026, 4, 11, 1, 0, 0, tzinfo=timezone(timedelta(hours=3))), "2026-04-10"),
        (datetime(2026, 4, 10, 22, 0, 0), "2026-04-10"),
    ],
)
def test_date_published_normalizes_to_utc_date(
    fetched_at: datetime,
    expected_date: str,
) -> None:
    """datePublished converts aware datetimes to UTC and treats naive datetimes as UTC."""
    build_schema_org_recipe = _import_build_schema_org_recipe()
    post = _make_post(fetched_at=fetched_at)
    result = build_schema_org_recipe(_make_recipe(), post)

    assert result["datePublished"] == expected_date


@pytest.mark.parametrize(
    ("prep_time", "cook_time", "total_time", "servings"),
    [
        (None, None, None, None),
        ("", "   ", "\t\n", "  "),
    ],
)
def test_optional_timing_and_yield_omitted_when_none_or_whitespace(
    prep_time: str | None,
    cook_time: str | None,
    total_time: str | None,
    servings: str | None,
) -> None:
    """prepTime, cookTime, totalTime, and recipeYield are omitted when empty or None."""
    build_schema_org_recipe = _import_build_schema_org_recipe()
    recipe = _make_recipe(
        prep_time=prep_time,
        cook_time=cook_time,
        total_time=total_time,
        servings=servings,
    )

    result = build_schema_org_recipe(recipe, _make_post())

    for key in ("prepTime", "cookTime", "totalTime", "recipeYield"):
        assert key not in result


def test_optional_timing_and_yield_partial_inclusion() -> None:
    """Only non-empty stripped timing/yield fields are included."""
    build_schema_org_recipe = _import_build_schema_org_recipe()
    recipe = _make_recipe(
        prep_time=" PT10M ",
        cook_time="   ",
        total_time=None,
        servings=" 4 servings ",
    )

    result = build_schema_org_recipe(recipe, _make_post())

    assert result["prepTime"] == "PT10M"
    assert result["recipeYield"] == "4 servings"
    assert "cookTime" not in result
    assert "totalTime" not in result


def test_keywords_case_insensitive_deduplication_preserves_order_and_first_casing() -> None:
    """keywords merges default_tags + recipe.tags, strips, deduplicates CI keeping first casing."""
    build_schema_org_recipe = _import_build_schema_org_recipe()
    recipe = _make_recipe(
        tags=["instagram", "Pasta", "QUICK", "vegan", "Vegan", "  ", "\t", "PASTA"],
    )

    result = build_schema_org_recipe(
        recipe,
        _make_post(),
        default_tags=("Instagram", "  Quick ", ""),
    )

    assert result["keywords"] == "Instagram, Quick, Pasta, vegan"


def test_keywords_omitted_when_all_tags_empty_or_absent() -> None:
    """keywords key is omitted when neither default_tags nor recipe.tags has non-empty values."""
    build_schema_org_recipe = _import_build_schema_org_recipe()

    empty_recipe = _make_recipe(tags=[])
    assert "keywords" not in build_schema_org_recipe(empty_recipe, _make_post())

    whitespace_recipe = _make_recipe(tags=["", "   ", "\n"])
    assert "keywords" not in build_schema_org_recipe(
        whitespace_recipe,
        _make_post(),
        default_tags=("  ", ""),
    )


@pytest.mark.parametrize(
    ("recipe_desc", "post_caption", "include_caption", "expected_description"),
    [
        (
            "  Creamy garlic pasta.  ",
            "  Original caption here!  ",
            True,
            (
                "Creamy garlic pasta.\n\n"
                "Quelle: https://example.com/p/SYNTH100/ (@synthetic_baker)\n\n"
                "Originaltext:\nOriginal caption here!"
            ),
        ),
        (
            "  Creamy garlic pasta.  ",
            "Original caption here!",
            False,
            "Creamy garlic pasta.\n\nQuelle: https://example.com/p/SYNTH100/ (@synthetic_baker)",
        ),
        (
            "Base description",
            "   \n\t  ",
            True,
            "Base description\n\nQuelle: https://example.com/p/SYNTH100/ (@synthetic_baker)",
        ),
        (
            None,
            "  Caption text  ",
            True,
            (
                "Quelle: https://example.com/p/SYNTH100/ (@synthetic_baker)\n\n"
                "Originaltext:\nCaption text"
            ),
        ),
        (
            "   ",
            "  Caption text  ",
            True,
            (
                "Quelle: https://example.com/p/SYNTH100/ (@synthetic_baker)\n\n"
                "Originaltext:\nCaption text"
            ),
        ),
        (
            None,
            "Caption text",
            False,
            "Quelle: https://example.com/p/SYNTH100/ (@synthetic_baker)",
        ),
        (
            "",
            "   ",
            True,
            "Quelle: https://example.com/p/SYNTH100/ (@synthetic_baker)",
        ),
    ],
)
def test_description_and_caption_formatting_combinations(
    recipe_desc: str | None,
    post_caption: str,
    include_caption: bool,
    expected_description: str,
) -> None:
    """Formats description, Quelle attribution, and optional Originaltext across combinations."""
    build_schema_org_recipe = _import_build_schema_org_recipe()
    recipe = _make_recipe(description=recipe_desc)
    post = _make_post(caption=post_caption)

    result = build_schema_org_recipe(
        recipe,
        post,
        include_original_caption=include_caption,
    )

    assert result["description"] == expected_description


def test_build_schema_org_recipe_does_not_mutate_inputs_and_is_json_serializable() -> None:
    """Pure mapping does not mutate inputs and serializes cleanly with non-ASCII characters."""
    build_schema_org_recipe = _import_build_schema_org_recipe()
    ingredients = ["250 g Käse", "1 Prise Muskatnuss"]
    instructions = ["Alles gut verrühren."]
    tags = ["Käsespätzle", "Österreich"]
    default_tags = ["Instagram"]

    recipe = _make_recipe(
        title="Käsespätzle mit Röstzwiebeln",
        description="Herzhaftes Gericht für kalte Tage.",
        ingredients=ingredients,
        instructions=instructions,
        tags=tags,
    )
    post = _make_post(caption="Leckere Käsespätzle!")

    result = build_schema_org_recipe(recipe, post, default_tags=default_tags)
    serialized = json.dumps(result, ensure_ascii=False)

    assert "Käsespätzle mit Röstzwiebeln" in serialized
    assert "\\u" not in serialized
    assert result["recipeIngredient"] is not recipe.ingredients
    assert recipe.ingredients == ["250 g Käse", "1 Prise Muskatnuss"]
    assert recipe.tags == ["Käsespätzle", "Österreich"]
    assert default_tags == ["Instagram"]
