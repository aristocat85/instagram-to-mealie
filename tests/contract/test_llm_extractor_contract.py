"""Contract tests for Slice 4 LLM models, exceptions, extractors, and factory."""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from instagram_to_mealie.config import AppSettings
from instagram_to_mealie.exceptions import AppError, ConfigError, ExtractorError
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    PipelineMode,
    RawPost,
)


def _import_llm_package() -> Any:
    import instagram_to_mealie.llm as llm_pkg

    return llm_pkg


def _import_llm_provider() -> type[StrEnum]:
    from instagram_to_mealie.models import LlmProvider

    return LlmProvider


def _import_recipe_translation() -> type[BaseModel]:
    from instagram_to_mealie.models import RecipeTranslation

    return RecipeTranslation


def _import_llm_exceptions() -> tuple[type[Exception], type[Exception], type[Exception]]:
    from instagram_to_mealie.exceptions import (
        LlmRateLimitError,
        LlmUnavailableError,
        OllamaUnavailableError,
    )

    return LlmUnavailableError, OllamaUnavailableError, LlmRateLimitError


def _import_ollama_extractor() -> type[Any]:
    from instagram_to_mealie.llm import OllamaRecipeExtractor

    return OllamaRecipeExtractor


def _import_gemini_extractor() -> type[Any]:
    from instagram_to_mealie.llm import GeminiRecipeExtractor

    return GeminiRecipeExtractor


def _import_factory() -> Any:
    from instagram_to_mealie.llm import create_recipe_extractor

    return create_recipe_extractor


def _make_post(*, caption: str = "200g spaghetti, 2 cloves garlic, olive oil.") -> RawPost:
    return RawPost(
        media_id="media-llm-contract-001",
        shortcode="LLMCONT1",
        url="https://example.com/p/LLMCONT1/",
        author="synthetic_chef",
        caption=caption,
        fetched_at=datetime(2026, 6, 10, 12, 0, 0, tzinfo=UTC),
    )


def _ollama_settings(**overrides: Any) -> AppSettings:
    llm_provider = _import_llm_provider()
    base: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "llm_provider": llm_provider.OLLAMA,
        "ollama_base_url": "http://ollama.example.test:11434/",
        "ollama_model": "gemma3:4b",
        "ollama_target_language": "de",
        "ollama_pipeline_mode": PipelineMode.ONE_STEP,
        "ollama_health_timeout_s": 4.0,
        "ollama_inference_timeout_s": 120.0,
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": SecretStr("synthetic-mealie-token"),
    }
    base.update(overrides)
    return AppSettings(**base)


def _gemini_settings(**overrides: Any) -> AppSettings:
    llm_provider = _import_llm_provider()
    base: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "llm_provider": llm_provider.GEMINI,
        "gemini_api_key": SecretStr("synthetic-gemini-key-001"),
        "gemini_model": "gemini-flash-latest",
        "gemini_base_url": "https://gemini.example.test/",
        "gemini_timeout_s": 45.0,
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": SecretStr("synthetic-mealie-token"),
    }
    base.update(overrides)
    return AppSettings(**base)


def test_llm_provider_enum_contract() -> None:
    """LlmProvider is a StrEnum with exactly 'ollama' and 'gemini' members."""
    llm_provider = _import_llm_provider()
    assert issubclass(llm_provider, StrEnum)
    assert {member.value for member in llm_provider} == {"ollama", "gemini"}
    assert llm_provider.OLLAMA == "ollama"
    assert llm_provider.GEMINI == "gemini"


def test_recipe_translation_model_contract() -> None:
    """RecipeTranslation defines the documented fields, defaults, and JSON schema."""
    recipe_translation_cls = _import_recipe_translation()
    assert issubclass(recipe_translation_cls, BaseModel)

    model_a = recipe_translation_cls(title="Knoblauch-Pasta")
    model_b = recipe_translation_cls(title="Tomatensuppe")

    assert model_a.title == "Knoblauch-Pasta"
    assert model_a.description is None
    assert model_a.prep_time is None
    assert model_a.cook_time is None
    assert model_a.total_time is None
    assert model_a.servings is None
    assert model_a.ingredients == []
    assert model_a.instructions == []
    assert model_a.tags == []

    # Default list fields must not be shared across instances.
    model_a.ingredients.append("200 g Spaghetti")
    assert model_b.ingredients == []

    schema = recipe_translation_cls.model_json_schema()
    assert isinstance(schema, dict)
    assert "title" in schema.get("properties", {})


def test_llm_exceptions_hierarchy_contract() -> None:
    """LlmUnavailableError, OllamaUnavailableError, and LlmRateLimitError inherit cleanly."""
    llm_unavailable, ollama_unavailable, llm_rate_limit = _import_llm_exceptions()

    assert issubclass(llm_unavailable, ExtractorError)
    assert issubclass(llm_unavailable, AppError)
    assert issubclass(ollama_unavailable, llm_unavailable)
    assert issubclass(ollama_unavailable, ExtractorError)
    assert issubclass(llm_rate_limit, ExtractorError)
    assert issubclass(llm_rate_limit, AppError)
    assert not issubclass(llm_rate_limit, llm_unavailable)

    with pytest.raises(llm_unavailable) as exc_info:
        raise ollama_unavailable("ollama offline")
    assert str(exc_info.value) == "ollama offline"

    with pytest.raises(ExtractorError) as rate_info:
        raise llm_rate_limit("rate limited")
    assert str(rate_info.value) == "rate limited"


def test_llm_package_exports_and_all() -> None:
    """instagram_to_mealie.llm exports all documented Slice 4 public symbols."""
    llm_pkg = _import_llm_package()
    from instagram_to_mealie.llm.factory import (
        create_recipe_extractor as direct_create_recipe_extractor,
    )
    from instagram_to_mealie.llm.gemini_client import (
        GeminiRecipeExtractor as DirectGeminiExtractor,
    )
    from instagram_to_mealie.llm.ollama_client import (
        OllamaRecipeExtractor as DirectOllamaExtractor,
    )

    expected = {
        "RecipeExtractor",
        "OllamaRecipeExtractor",
        "GeminiRecipeExtractor",
        "create_recipe_extractor",
    }
    assert expected.issubset(set(llm_pkg.__all__))
    assert llm_pkg.RecipeExtractor is RecipeExtractor
    assert llm_pkg.OllamaRecipeExtractor is DirectOllamaExtractor
    assert llm_pkg.GeminiRecipeExtractor is DirectGeminiExtractor
    assert llm_pkg.create_recipe_extractor is direct_create_recipe_extractor


def test_ollama_extractor_protocol_and_signature_contract() -> None:
    """OllamaRecipeExtractor conforms to RecipeExtractor and matches constructor signature."""
    extractor_cls = _import_ollama_extractor()
    sig = inspect.signature(extractor_cls.__init__)
    params = sig.parameters

    assert list(params.keys()) == [
        "self",
        "base_url",
        "model",
        "target_language",
        "pipeline_mode",
        "health_timeout_s",
        "inference_timeout_s",
        "client",
    ]
    assert params["model"].default == "gemma3:4b"
    assert params["target_language"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["target_language"].default == "de"
    assert params["pipeline_mode"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["pipeline_mode"].default is PipelineMode.TWO_STEP
    assert params["health_timeout_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["health_timeout_s"].default == 5.0
    assert params["inference_timeout_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["inference_timeout_s"].default == 300.0
    assert params["client"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["client"].default is None

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"models": []}))
    with httpx.Client(transport=transport) as client:
        extractor = extractor_cls("http://ollama.example.test:11434", client=client)
        assert isinstance(extractor, RecipeExtractor)

    for method_name in ("check_health", "extract"):
        proto_params = list(inspect.signature(getattr(RecipeExtractor, method_name)).parameters)
        impl_params = list(inspect.signature(getattr(extractor_cls, method_name)).parameters)
        assert impl_params == proto_params


def test_gemini_extractor_protocol_and_signature_contract() -> None:
    """GeminiRecipeExtractor conforms to RecipeExtractor and matches constructor signature."""
    extractor_cls = _import_gemini_extractor()
    sig = inspect.signature(extractor_cls.__init__)
    params = sig.parameters

    assert list(params.keys()) == [
        "self",
        "api_key",
        "model",
        "fallback_models",
        "target_language",
        "base_url",
        "timeout_s",
        "health_timeout_s",
        "client",
    ]
    assert params["model"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["model"].default == "gemini-flash-latest"
    assert params["fallback_models"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["fallback_models"].default == ()
    assert params["target_language"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["target_language"].default == "de"
    assert params["base_url"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["base_url"].default == "https://generativelanguage.googleapis.com"
    assert params["timeout_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["timeout_s"].default == 60.0
    assert params["health_timeout_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["health_timeout_s"].default == 5.0
    assert params["client"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["client"].default is None

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"name": "m"}))
    with httpx.Client(transport=transport) as client:
        extractor = extractor_cls(SecretStr("synthetic-key"), client=client)
        assert isinstance(extractor, RecipeExtractor)

    for method_name in ("check_health", "extract"):
        proto_params = list(inspect.signature(getattr(RecipeExtractor, method_name)).parameters)
        impl_params = list(inspect.signature(getattr(extractor_cls, method_name)).parameters)
        assert impl_params == proto_params


def test_factory_signature_and_builds_ollama_extractor() -> None:
    """create_recipe_extractor constructs OllamaRecipeExtractor from Ollama settings."""
    create_recipe_extractor = _import_factory()
    ollama_cls = _import_ollama_extractor()

    sig = inspect.signature(create_recipe_extractor)
    assert list(sig.parameters.keys()) == ["settings", "client"]
    assert sig.parameters["client"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["client"].default is None

    observed: list[tuple[str, str, float | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions.get("timeout", {}).get("read")
        observed.append((request.method, str(request.url), timeout))
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:4b"}]})
        if request.url.path == "/api/chat":
            payload = ExtractionClassification(
                is_recipe=True,
                language="fr",
                title="Knoblauchpasta",
                ingredients=["200 g Spaghetti"],
                instructions=["Kochen."],
            )
            return httpx.Response(200, json={"message": {"content": payload.model_dump_json()}})
        return httpx.Response(404)

    settings = _ollama_settings(llm_target_language="fr")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        extractor = create_recipe_extractor(settings, client=client)
        assert isinstance(extractor, ollama_cls)
        assert isinstance(extractor, RecipeExtractor)
        assert extractor.check_health() is True
        recipe = extractor.extract(_make_post())
        assert isinstance(recipe, ExtractedRecipe)
        assert recipe.title == "Knoblauchpasta"

    assert observed[0] == ("GET", "http://ollama.example.test:11434/api/tags", 4.0)
    assert observed[1] == ("POST", "http://ollama.example.test:11434/api/chat", 120.0)


def test_factory_builds_gemini_extractor() -> None:
    """create_recipe_extractor constructs GeminiRecipeExtractor from Gemini settings."""
    create_recipe_extractor = _import_factory()
    gemini_cls = _import_gemini_extractor()

    observed: list[tuple[str, str, str | None, float | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions.get("timeout", {}).get("read")
        observed.append(
            (
                request.method,
                str(request.url),
                request.headers.get("x-goog-api-key"),
                timeout,
                request.content.decode("utf-8") if request.content else None,
            )
        )
        if request.method == "GET":
            return httpx.Response(200, json={"name": "models/gemini-flash-latest"})
        payload = ExtractionClassification(
            is_recipe=True,
            language="en",
            title="Garlic Pasta",
            ingredients=["200 g spaghetti"],
            instructions=["Boil pasta."],
        )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": payload.model_dump_json()}]}}
                ]
            },
        )

    settings = _gemini_settings(llm_target_language="es", ollama_target_language="de")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        extractor = create_recipe_extractor(settings, client=client)
        assert isinstance(extractor, gemini_cls)
        assert isinstance(extractor, RecipeExtractor)
        assert extractor.check_health() is True
        recipe = extractor.extract(_make_post())
        assert isinstance(recipe, ExtractedRecipe)
        assert recipe.title == "Garlic Pasta"

    assert observed[0][0] == "GET"
    assert observed[0][1] == "https://gemini.example.test/v1beta/models/gemini-flash-latest"
    assert observed[0][2] == "synthetic-gemini-key-001"
    assert observed[1][0] == "POST"
    assert (
        observed[1][1]
        == "https://gemini.example.test/v1beta/models/gemini-flash-latest:generateContent"
    )
    assert observed[1][2] == "synthetic-gemini-key-001"
    assert observed[1][3] == 45.0
    body = json.loads(observed[1][4] or "{}")
    prompt_text = body["contents"][0]["parts"][0]["text"]
    assert "es" in prompt_text


def test_factory_raises_config_error_when_required_provider_param_missing() -> None:
    """create_recipe_extractor raises ConfigError if active provider param is absent."""
    create_recipe_extractor = _import_factory()
    llm_provider = _import_llm_provider()

    ollama_missing = AppSettings.model_construct(
        ig_username="synthetic_user",
        ig_collection_name="Saved",
        llm_provider=llm_provider.OLLAMA,
        ollama_base_url=None,
        ollama_model="gemma3:4b",
        ollama_target_language="de",
        ollama_pipeline_mode=PipelineMode.TWO_STEP,
        ollama_health_timeout_s=5.0,
        ollama_inference_timeout_s=300.0,
        mealie_base_url="https://mealie.example.test",
        mealie_api_token=SecretStr("synthetic-token"),
    )
    with pytest.raises(ConfigError):
        create_recipe_extractor(ollama_missing)

    gemini_missing = AppSettings.model_construct(
        ig_username="synthetic_user",
        ig_collection_name="Saved",
        llm_provider=llm_provider.GEMINI,
        gemini_api_key=None,
        gemini_model="gemini-2.5-flash",
        gemini_base_url="https://generativelanguage.googleapis.com",
        gemini_timeout_s=60.0,
        ollama_target_language="de",
        mealie_base_url="https://mealie.example.test",
        mealie_api_token=SecretStr("synthetic-token"),
    )
    with pytest.raises(ConfigError):
        create_recipe_extractor(gemini_missing)
