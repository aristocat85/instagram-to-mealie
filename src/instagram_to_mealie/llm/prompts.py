"""Deterministic prompt builders for recipe classification, extraction, and translation."""

from __future__ import annotations

import json

from instagram_to_mealie.models import ExtractionClassification


def _format_caption_block(caption: str, *, author: str) -> str:
    """Format an optional author header and caption section for LLM prompts."""
    author_line = f"Author: {author}\n" if author.strip() else ""
    return f"{author_line}Caption:\n{caption}"


def _build_caption_extraction_prompt(
    caption: str,
    *,
    author: str,
    role_description: str,
    task_summary: str,
    extraction_instruction: str,
) -> str:
    """Build a classification-and-extraction caption prompt from shared rules."""
    return (
        f"You are a {role_description}.\n"
        f"{task_summary}\n"
        "Instructions:\n"
        "- Set `is_recipe` to true only if the caption contains actual recipe content "
        "(ingredients and/or preparation steps); otherwise set `is_recipe` to false.\n"
        "- Detect the source `language` of the caption as an ISO 639-1 code "
        '(e.g., "en", "de", "fr"), or "unknown" if unclear.\n'
        "- If `is_recipe` is false, provide a brief `reason` explaining why.\n"
        f"{extraction_instruction}\n"
        "- Ignore social media filler such as hashtags, promotional links, and calls to action.\n"
        "- Return only JSON matching the requested schema.\n\n"
        f"{_format_caption_block(caption, author=author)}"
    )


def build_classification_and_extraction_prompt(caption: str, *, author: str = "") -> str:
    """Build Step 1 prompt to classify an Instagram caption and extract recipe fields."""
    return _build_caption_extraction_prompt(
        caption,
        author=author,
        role_description="culinary information extraction assistant",
        task_summary=(
            "Analyze the following Instagram post caption and determine whether it contains "
            "a recipe."
        ),
        extraction_instruction=(
            "- If `is_recipe` is true, extract `title`, `description`, `prep_time`, `cook_time`, "
            "`total_time`, `servings`, `ingredients`, `instructions`, and `tags` faithfully in the "
            "original language of the caption without translating."
        ),
    )


def build_translation_prompt(
    extraction: ExtractionClassification,
    *,
    target_language: str = "de",
) -> str:
    """Build Step 2 prompt to translate extracted recipe fields into `target_language`."""
    recipe_payload = extraction.model_dump(
        include={
            "title",
            "description",
            "prep_time",
            "cook_time",
            "total_time",
            "servings",
            "ingredients",
            "instructions",
            "tags",
        }
    )
    serialized_recipe = json.dumps(recipe_payload, ensure_ascii=False, indent=2)
    return (
        "You are a culinary translation assistant.\n"
        f"Translate the following structured recipe into target language `{target_language}`.\n"
        "Instructions:\n"
        "- Translate `title`, `description`, `servings`, `ingredients`, `instructions`, and `tags` "
        f"accurately and naturally into `{target_language}`.\n"
        "- Preserve all quantities, units, and temperatures faithfully.\n"
        "- Keep ISO 8601 duration strings (e.g., `prep_time`, `cook_time`, `total_time`) unchanged "
        "if present.\n"
        "- Return only JSON matching the requested schema.\n\n"
        f"Recipe JSON:\n{serialized_recipe}"
    )


def build_single_step_prompt(
    caption: str,
    *,
    target_language: str = "de",
    author: str = "",
) -> str:
    """Build a single-step prompt to classify, extract, and translate into `target_language`."""
    return _build_caption_extraction_prompt(
        caption,
        author=author,
        role_description="culinary information extraction and translation assistant",
        task_summary=(
            "Analyze the following Instagram post caption, classify whether it is a recipe, and "
            f"extract the structured recipe directly translated into `{target_language}`."
        ),
        extraction_instruction=(
            "- If `is_recipe` is true, extract `title`, `description`, `prep_time`, `cook_time`, "
            "`total_time`, `servings`, `ingredients`, `instructions`, and `tags` translated "
            f"accurately into `{target_language}`, preserving quantities, units, and temperatures."
        ),
    )
