"""Unit tests for pure LLM prompt builder functions."""

from __future__ import annotations

import inspect
from typing import Any

from instagram_to_mealie.models import ExtractionClassification


def _import_prompts() -> Any:
    import instagram_to_mealie.llm.prompts as prompts_mod

    return prompts_mod


def _sample_extraction() -> ExtractionClassification:
    return ExtractionClassification(
        is_recipe=True,
        language="en",
        title="Garlic Butter Pasta",
        description="Quick weeknight pasta with roasted garlic.",
        prep_time="PT10M",
        cook_time="PT15M",
        total_time="PT25M",
        servings="2 servings",
        ingredients=["200 g spaghetti", "3 tbsp unsalted butter", "4 cloves garlic"],
        instructions=[
            "Boil spaghetti in salted water for 10 minutes.",
            "Sauté minced garlic in butter at 160 C and toss with pasta.",
        ],
        tags=["Pasta", "Quick"],
    )


def test_classification_and_extraction_prompt_signature_and_content() -> None:
    """build_classification_and_extraction_prompt matches contract and embeds inputs."""
    prompts = _import_prompts()
    fn = prompts.build_classification_and_extraction_prompt
    sig = inspect.signature(fn)
    assert list(sig.parameters.keys()) == ["caption", "author"]
    assert sig.parameters["author"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["author"].default == ""

    caption = "Follow for more! #foodie\n200g flour, 2 eggs, bake at 180C for 20 min."
    prompt_a = fn(caption, author="synthetic_baker")
    prompt_b = fn(caption, author="synthetic_baker")
    assert isinstance(prompt_a, str)
    assert prompt_a == prompt_b
    assert caption in prompt_a
    assert "synthetic_baker" in prompt_a

    lowered = prompt_a.lower()
    assert "is_recipe" in prompt_a
    assert "language" in lowered
    assert "reason" in lowered
    assert "original language" in lowered or "source language" in lowered

    prompt_no_author = fn(caption)
    assert isinstance(prompt_no_author, str)
    assert caption in prompt_no_author


def test_translation_prompt_signature_and_content() -> None:
    """build_translation_prompt matches contract and embeds recipe fields and target language."""
    prompts = _import_prompts()
    fn = prompts.build_translation_prompt
    sig = inspect.signature(fn)
    assert list(sig.parameters.keys()) == ["extraction", "target_language"]
    assert sig.parameters["target_language"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["target_language"].default == "de"

    extraction = _sample_extraction()
    prompt_a = fn(extraction, target_language="fr")
    prompt_b = fn(extraction, target_language="fr")
    assert isinstance(prompt_a, str)
    assert prompt_a == prompt_b
    assert "fr" in prompt_a
    assert "Garlic Butter Pasta" in prompt_a
    assert "200 g spaghetti" in prompt_a
    assert "Boil spaghetti in salted water for 10 minutes." in prompt_a
    assert "PT10M" in prompt_a
    assert "2 servings" in prompt_a
    assert "Pasta" in prompt_a

    lowered = prompt_a.lower()
    assert "translat" in lowered
    assert "quantit" in lowered or "unit" in lowered
    assert "temperature" in lowered


def test_single_step_prompt_signature_and_content() -> None:
    """build_single_step_prompt matches contract and embeds caption, author, and target language."""
    prompts = _import_prompts()
    fn = prompts.build_single_step_prompt
    sig = inspect.signature(fn)
    assert list(sig.parameters.keys()) == ["caption", "target_language", "author"]
    assert sig.parameters["target_language"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["target_language"].default == "de"
    assert sig.parameters["author"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["author"].default == ""

    caption = "Link in bio! 300g rice, 500ml vegetable broth, simmer 18 minutes."
    prompt_a = fn(caption, target_language="es", author="synthetic_cook")
    prompt_b = fn(caption, target_language="es", author="synthetic_cook")
    assert isinstance(prompt_a, str)
    assert prompt_a == prompt_b
    assert caption in prompt_a
    assert "es" in prompt_a
    assert "synthetic_cook" in prompt_a

    lowered = prompt_a.lower()
    assert "is_recipe" in prompt_a
    assert "language" in lowered
    assert "translat" in lowered

    prompt_defaults = fn(caption)
    assert "de" in prompt_defaults
    assert caption in prompt_defaults
