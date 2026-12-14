"""Unit tests for Slice 8 fallback config, Gemini fallback models, and FallbackRecipeExtractor."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.exceptions import (
    ConfigError,
    ExtractorError,
    LlmRateLimitError,
    LlmUnavailableError,
)
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    LlmProvider,
    RawPost,
)

_SETTING_ENV_KEYS = {
    "ig_username",
    "ig_collection_name",
    "ig_session_file",
    "ig_fetch_limit_per_sync",
    "ig_sync_interval_hours",
    "process_interval_seconds",
    "max_retries",
    "retry_backoff_minutes",
    "rate_limit_backoff_minutes",
    "llm_provider",
    "llm_target_language",
    "llm_fallback_to_ollama",
    "ollama_base_url",
    "ollama_model",
    "ollama_target_language",
    "ollama_pipeline_mode",
    "ollama_health_timeout_s",
    "ollama_inference_timeout_s",
    "gemini_api_key",
    "gemini_model",
    "gemini_fallback_models",
    "gemini_base_url",
    "gemini_timeout_s",
    "mealie_base_url",
    "mealie_api_token",
    "mealie_default_tags",
    "mealie_include_original_caption",
    "data_dir",
    "sqlite_path",
    "media_cache_dir",
    "log_level",
    "log_format",
}


def _import_gemini_extractor() -> type[Any]:
    from instagram_to_mealie.llm.gemini_client import GeminiRecipeExtractor

    return GeminiRecipeExtractor


def _import_fallback_extractor() -> type[Any]:
    from instagram_to_mealie.llm.fallback import FallbackRecipeExtractor

    return FallbackRecipeExtractor


def _import_llm_package() -> Any:
    import instagram_to_mealie.llm as llm_pkg

    return llm_pkg


def _import_factory() -> Any:
    from instagram_to_mealie.llm import create_recipe_extractor

    return create_recipe_extractor


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate working directory for every test."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _base_kwargs() -> dict[str, Any]:
    return {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": SecretStr("synthetic-mealie-token"),
    }


def _gemini_kwargs(**overrides: Any) -> dict[str, Any]:
    data = _base_kwargs()
    data["llm_provider"] = LlmProvider.GEMINI
    data["gemini_api_key"] = SecretStr("synthetic-gemini-key")
    data.update(overrides)
    return data


def _make_post(*, caption: str = "200g spaghetti, 2 cloves garlic, olive oil.") -> RawPost:
    return RawPost(
        media_id="media-fallback-001",
        shortcode="FALLBCK1",
        url="https://example.com/p/FALLBCK1/",
        author="synthetic_cook",
        caption=caption,
        fetched_at=datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC),
    )


def _make_recipe(title: str = "Garlic Spaghetti") -> ExtractedRecipe:
    return ExtractedRecipe(
        title=title,
        ingredients=["200g spaghetti", "2 cloves garlic"],
        instructions=["Boil pasta.", "Toss with garlic oil."],
        tags=["pasta"],
        source_language="en",
    )


def _gemini_response(classification: ExtractionClassification) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": classification.model_dump_json()}],
                    }
                }
            ]
        },
    )


class _SpyChildExtractor:
    """Synthetic RecipeExtractor test double for FallbackRecipeExtractor."""

    def __init__(
        self,
        *,
        healthy: bool = True,
        recipe: ExtractedRecipe | None = None,
        extract_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self._healthy = healthy
        self._recipe = recipe
        self._extract_error = extract_error
        self._close_error = close_error
        self.health_calls = 0
        self.extract_calls: list[RawPost] = []
        self.close_calls = 0

    def check_health(self) -> bool:
        self.health_calls += 1
        return self._healthy

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        self.extract_calls.append(post)
        if self._extract_error is not None:
            raise self._extract_error
        return self._recipe

    def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error


class _NoCloseChildExtractor:
    """Synthetic RecipeExtractor without a close() method."""

    def __init__(self, *, healthy: bool = True, recipe: ExtractedRecipe | None = None) -> None:
        self._healthy = healthy
        self._recipe = recipe
        self.extract_calls: list[RawPost] = []

    def check_health(self) -> bool:
        return self._healthy

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        self.extract_calls.append(post)
        return self._recipe


class TestSlice8AppSettingsValidation:
    """Tests for gemini_fallback_models, llm_fallback_to_ollama, and rate_limit_backoff_minutes."""

    def test_defaults_preserve_backward_compatibility(self) -> None:
        settings = AppSettings(
            **_base_kwargs(),
            ollama_base_url="http://ollama.example.test:11434",
        )
        assert settings.gemini_fallback_models == []
        assert settings.llm_fallback_to_ollama is False
        assert settings.rate_limit_backoff_minutes == 360

    def test_gemini_fallback_models_strips_drops_whitespace_and_deduplicates_case_sensitive(
        self,
    ) -> None:
        settings = AppSettings(
            **_gemini_kwargs(
                gemini_fallback_models=[
                    "  gemini-2.5-flash  ",
                    "",
                    "   ",
                    "\t\n",
                    "gemini-2.0-flash",
                    "gemini-2.5-flash",
                    "Gemini-2.0-Flash",
                ]
            )
        )
        assert settings.gemini_fallback_models == [
            "gemini-2.5-flash",
            "gemini-2.0-flash",
            "Gemini-2.0-Flash",
        ]

    def test_gemini_with_llm_fallback_to_ollama_requires_ollama_base_url(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValidationError):
            AppSettings(**_gemini_kwargs(llm_fallback_to_ollama=True))

        with pytest.raises(ValidationError):
            AppSettings(**_gemini_kwargs(llm_fallback_to_ollama=True, ollama_base_url=None))

        with pytest.raises(ValidationError):
            AppSettings(**_gemini_kwargs(llm_fallback_to_ollama=True, ollama_base_url="   "))

        valid = AppSettings(
            **_gemini_kwargs(
                llm_fallback_to_ollama=True,
                ollama_base_url="  http://ollama.example.test:11434///  ",
            )
        )
        assert valid.llm_fallback_to_ollama is True
        assert valid.ollama_base_url == "http://ollama.example.test:11434"

        options_file = tmp_path / "options.json"
        options_file.write_text(
            json.dumps(
                {
                    "ig_username": "ha_user",
                    "ig_collection_name": "Saved",
                    "llm_provider": "gemini",
                    "gemini_api_key": "synthetic-gemini-key",
                    "llm_fallback_to_ollama": True,
                    "mealie_base_url": "https://mealie.example.test",
                    "mealie_api_token": "synthetic-mealie-token",
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError):
            load_settings(options_path=options_file, env_file=None)

    @pytest.mark.parametrize("bad_minutes", [0, -1, -360])
    def test_rate_limit_backoff_minutes_rejects_values_below_one(self, bad_minutes: int) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AppSettings(**_gemini_kwargs(rate_limit_backoff_minutes=bad_minutes))
        assert "rate_limit_backoff_minutes" in str(exc_info.value)

    def test_rate_limit_backoff_minutes_accepts_positive_integers(self) -> None:
        settings = AppSettings(**_gemini_kwargs(rate_limit_backoff_minutes=1))
        assert settings.rate_limit_backoff_minutes == 1


class TestGeminiFallbackModels:
    """Tests for GeminiRecipeExtractor fallback_models normalization, health, and extract."""

    @pytest.mark.parametrize("bad_entry", ["", "   ", "\t\n"])
    def test_rejects_empty_or_whitespace_only_fallback_entry(self, bad_entry: str) -> None:
        extractor_cls = _import_gemini_extractor()
        with pytest.raises(ValueError):
            extractor_cls(
                "synthetic-key",
                fallback_models=["gemini-2.5-flash-lite", bad_entry],
            )

    def test_deduplicates_fallback_models_and_excludes_primary_model(self) -> None:
        extractor_cls = _import_gemini_extractor()
        visited_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            model_name = request.url.path.split("/v1beta/models/")[-1].split(":")[0]
            visited_models.append(model_name)
            return httpx.Response(429, json={"error": "rate limited"})

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "synthetic-key",
                model="  gemini-2.5-flash  ",
                fallback_models=[
                    "gemini-2.5-flash",
                    "  gemini-2.5-flash-lite  ",
                    "gemini-2.0-flash",
                    "gemini-2.5-flash-lite",
                    "  gemini-2.5-flash  ",
                ],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(LlmRateLimitError),
        ):
            extractor.extract(_make_post())

        assert visited_models == [
            "gemini-2.5-flash",
            "gemini-2.5-flash-lite",
            "gemini-2.0-flash",
        ]

    def test_check_health_returns_true_when_primary_or_any_fallback_returns_200(self) -> None:
        extractor_cls = _import_gemini_extractor()
        checked_paths: list[str] = []

        def handler_fallback_ok(request: httpx.Request) -> httpx.Response:
            checked_paths.append(request.url.path)
            if request.url.path.endswith("/gemini-primary"):
                return httpx.Response(503)
            if request.url.path.endswith("/gemini-fb-1"):
                return httpx.Response(200, json={"name": "models/gemini-fb-1"})
            return httpx.Response(200, json={"name": "models/gemini-fb-2"})

        with (
            httpx.Client(transport=httpx.MockTransport(handler_fallback_ok)) as client,
            extractor_cls(
                "synthetic-key",
                model="gemini-primary",
                fallback_models=["gemini-fb-1", "gemini-fb-2"],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
        ):
            assert extractor.check_health() is True

        assert checked_paths == [
            "/v1beta/models/gemini-primary",
            "/v1beta/models/gemini-fb-1",
        ]

        checked_fail_paths: list[str] = []

        def handler_all_fail(request: httpx.Request) -> httpx.Response:
            checked_fail_paths.append(request.url.path)
            return httpx.Response(404)

        with (
            httpx.Client(transport=httpx.MockTransport(handler_all_fail)) as client,
            extractor_cls(
                "synthetic-key",
                model="gemini-primary",
                fallback_models=["gemini-fb-1"],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
        ):
            assert extractor.check_health() is False

        assert checked_fail_paths == [
            "/v1beta/models/gemini-primary",
            "/v1beta/models/gemini-fb-1",
        ]

    def test_empty_caption_skips_http_even_with_fallback_models(self) -> None:
        extractor_cls = _import_gemini_extractor()
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "synthetic-key",
                fallback_models=["gemini-fb-1"],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
        ):
            assert extractor.extract(_make_post(caption="   \n\t ")) is None

        assert calls == 0

    @pytest.mark.parametrize(
        "first_outcome",
        [429, 502, 503, 504, 404, httpx.ConnectError],
    )
    def test_extract_falls_back_on_transient_or_404_errors(
        self,
        first_outcome: int | type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_gemini_extractor()
        visited_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            model_name = request.url.path.split("/v1beta/models/")[-1].split(":")[0]
            visited_models.append(model_name)
            if model_name == "gemini-primary":
                if isinstance(first_outcome, type):
                    raise first_outcome("connect failed", request=request)
                return httpx.Response(first_outcome, text="model failed")
            return _gemini_response(
                ExtractionClassification(
                    is_recipe=True,
                    language="en",
                    title="Fallback Pasta",
                    ingredients=["200g pasta"],
                    instructions=["Cook pasta."],
                )
            )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "synthetic-key",
                model="gemini-primary",
                fallback_models=["gemini-fb-1", "gemini-fb-2"],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
        ):
            recipe = extractor.extract(_make_post())

        assert isinstance(recipe, ExtractedRecipe)
        assert recipe.title == "Fallback Pasta"
        assert visited_models == ["gemini-primary", "gemini-fb-1"]

    @pytest.mark.parametrize(
        "non_fallback_outcome",
        [
            400,
            401,
            403,
            "malformed_json",
            httpx.ReadTimeout,
        ],
    )
    def test_extract_does_not_fall_back_on_auth_client_malformed_or_read_timeout(
        self,
        non_fallback_outcome: int | str | type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_gemini_extractor()
        visited_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            model_name = request.url.path.split("/v1beta/models/")[-1].split(":")[0]
            visited_models.append(model_name)
            if isinstance(non_fallback_outcome, int):
                return httpx.Response(non_fallback_outcome, text="fatal error")
            if non_fallback_outcome == "malformed_json":
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": "not-json"}]}}]},
                )
            assert isinstance(non_fallback_outcome, type)
            raise non_fallback_outcome("read timed out", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "synthetic-key",
                model="gemini-primary",
                fallback_models=["gemini-fb-1", "gemini-fb-2"],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, LlmRateLimitError)
        assert not isinstance(exc_info.value, LlmUnavailableError)
        assert visited_models == ["gemini-primary"]

    def test_extract_reraises_rate_limit_error_when_all_models_hit_429_or_mixed_429(self) -> None:
        extractor_cls = _import_gemini_extractor()

        def handler_all_429(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": {"message": "Quota exceeded"}})

        with (
            httpx.Client(transport=httpx.MockTransport(handler_all_429)) as client,
            extractor_cls(
                "synthetic-key",
                model="gemini-primary",
                fallback_models=["gemini-fb-1", "gemini-fb-2"],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(LlmRateLimitError),
        ):
            extractor.extract(_make_post())

        def handler_429_then_503(request: httpx.Request) -> httpx.Response:
            if "gemini-primary" in request.url.path:
                return httpx.Response(429, text="quota exceeded")
            return httpx.Response(503, text="service unavailable")

        with (
            httpx.Client(transport=httpx.MockTransport(handler_429_then_503)) as client,
            extractor_cls(
                "synthetic-key",
                model="gemini-primary",
                fallback_models=["gemini-fb-1"],
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(LlmRateLimitError),
        ):
            extractor.extract(_make_post())


class TestFallbackRecipeExtractor:
    """Tests for FallbackRecipeExtractor export, protocol, fallback ordering, and lifecycle."""

    def test_exported_in_llm_all_and_satisfies_recipe_extractor_protocol(self) -> None:
        llm_pkg = _import_llm_package()
        fallback_cls = _import_fallback_extractor()

        assert "FallbackRecipeExtractor" in llm_pkg.__all__
        assert llm_pkg.FallbackRecipeExtractor is fallback_cls

        extractor = fallback_cls([_SpyChildExtractor()])
        assert isinstance(extractor, RecipeExtractor)

    def test_rejects_empty_extractor_sequence(self) -> None:
        fallback_cls = _import_fallback_extractor()
        with pytest.raises(ValueError):
            fallback_cls([])
        with pytest.raises(ValueError):
            fallback_cls(())

    def test_check_health_true_if_any_extractor_healthy_else_false(self) -> None:
        fallback_cls = _import_fallback_extractor()

        ext_a = _SpyChildExtractor(healthy=False)
        ext_b = _SpyChildExtractor(healthy=True)
        ext_c = _SpyChildExtractor(healthy=False)
        assert fallback_cls([ext_a, ext_b, ext_c]).check_health() is True

        ext_d = _SpyChildExtractor(healthy=False)
        ext_e = _SpyChildExtractor(healthy=False)
        assert fallback_cls([ext_d, ext_e]).check_health() is False

    def test_tries_primary_directly_and_returns_none_without_fallback(self) -> None:
        fallback_cls = _import_fallback_extractor()
        primary = _SpyChildExtractor(healthy=False, recipe=None)
        secondary = _SpyChildExtractor(healthy=True, recipe=_make_recipe("Should Not Run"))
        post = _make_post()

        extractor = fallback_cls([primary, secondary])
        assert extractor.extract(post) is None
        assert primary.health_calls == 0
        assert len(primary.extract_calls) == 1
        assert secondary.health_calls == 0
        assert secondary.extract_calls == []

    @pytest.mark.parametrize(
        "primary_exc",
        [
            LlmRateLimitError("gemini rate limited"),
            LlmUnavailableError("gemini unreachable"),
        ],
    )
    def test_falls_back_to_healthy_secondary_and_skips_unhealthy_fallbacks(
        self,
        primary_exc: Exception,
    ) -> None:
        fallback_cls = _import_fallback_extractor()
        primary = _SpyChildExtractor(extract_error=primary_exc)
        unhealthy_fb = _SpyChildExtractor(healthy=False, recipe=_make_recipe("Unhealthy"))
        healthy_fb = _SpyChildExtractor(healthy=True, recipe=_make_recipe("Healthy Ollama"))
        post = _make_post()

        extractor = fallback_cls([primary, unhealthy_fb, healthy_fb])
        recipe = extractor.extract(post)

        assert recipe is not None
        assert recipe.title == "Healthy Ollama"
        assert len(primary.extract_calls) == 1
        assert unhealthy_fb.health_calls == 1
        assert unhealthy_fb.extract_calls == []
        assert healthy_fb.health_calls == 1
        assert len(healthy_fb.extract_calls) == 1

    def test_non_transient_extractor_error_propagates_immediately(self) -> None:
        fallback_cls = _import_fallback_extractor()
        primary = _SpyChildExtractor(extract_error=ExtractorError("401 unauthorized"))
        secondary = _SpyChildExtractor(healthy=True, recipe=_make_recipe())

        extractor = fallback_cls([primary, secondary])
        with pytest.raises(ExtractorError, match="401 unauthorized") as exc_info:
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, LlmRateLimitError)
        assert not isinstance(exc_info.value, LlmUnavailableError)
        assert secondary.health_calls == 0
        assert secondary.extract_calls == []

    def test_reraises_first_rate_limit_error_when_all_extractors_fail(self) -> None:
        fallback_cls = _import_fallback_extractor()

        first_rl = LlmRateLimitError("primary 429 first")
        second_rl = LlmRateLimitError("secondary 429 second")
        primary = _SpyChildExtractor(extract_error=first_rl)
        secondary = _SpyChildExtractor(
            healthy=True, extract_error=LlmUnavailableError("ollama down")
        )
        tertiary = _SpyChildExtractor(healthy=True, extract_error=second_rl)

        extractor = fallback_cls([primary, secondary, tertiary])
        with pytest.raises(LlmRateLimitError) as exc_info:
            extractor.extract(_make_post())

        assert exc_info.value is first_rl

    def test_reraises_unavailable_when_all_fallbacks_unhealthy_or_unavailable(self) -> None:
        fallback_cls = _import_fallback_extractor()
        primary = _SpyChildExtractor(extract_error=LlmUnavailableError("primary down"))
        unhealthy = _SpyChildExtractor(healthy=False)

        extractor = fallback_cls([primary, unhealthy])
        with pytest.raises(LlmUnavailableError, match="primary down"):
            extractor.extract(_make_post())

    def test_close_and_context_manager_close_all_children_resiliently(self) -> None:
        fallback_cls = _import_fallback_extractor()
        child_1 = _SpyChildExtractor(close_error=RuntimeError("close boom"))
        child_2 = _NoCloseChildExtractor()
        child_3 = _SpyChildExtractor()

        with fallback_cls([child_1, child_2, child_3]) as extractor:
            assert isinstance(extractor, fallback_cls)

        assert child_1.close_calls == 1
        assert child_3.close_calls == 1


class TestCreateRecipeExtractorSlice8:
    """Tests for create_recipe_extractor wiring fallback_models and FallbackRecipeExtractor."""

    def test_passes_gemini_fallback_models_when_ollama_fallback_disabled(self) -> None:
        create_recipe_extractor = _import_factory()
        gemini_cls = _import_gemini_extractor()
        fallback_cls = _import_fallback_extractor()
        visited_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            model_name = request.url.path.split("/v1beta/models/")[-1].split(":")[0]
            visited_models.append(model_name)
            if model_name == "gemini-flash-latest":
                return httpx.Response(429, text="quota exceeded")
            return _gemini_response(
                ExtractionClassification(
                    is_recipe=True,
                    language="en",
                    title="Gemini Fallback Recipe",
                    ingredients=["100g rice"],
                    instructions=["Boil rice."],
                )
            )

        settings = AppSettings(
            **_gemini_kwargs(
                gemini_fallback_models=["gemini-2.5-flash-lite"],
                llm_fallback_to_ollama=False,
            )
        )
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            extractor = create_recipe_extractor(settings, client=client)
            assert isinstance(extractor, gemini_cls)
            assert not isinstance(extractor, fallback_cls)
            recipe = extractor.extract(_make_post())

        assert recipe is not None
        assert recipe.title == "Gemini Fallback Recipe"
        assert visited_models == ["gemini-flash-latest", "gemini-2.5-flash-lite"]

    def test_wraps_gemini_and_ollama_in_fallback_extractor_when_enabled(self) -> None:
        create_recipe_extractor = _import_factory()
        fallback_cls = _import_fallback_extractor()
        observed_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            observed_urls.append(str(request.url))
            if request.url.host == "gemini.example.test":
                return httpx.Response(429, text="gemini exhausted")
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "gemma3:4b"}]})
            if request.url.path == "/api/chat":
                payload = ExtractionClassification(
                    is_recipe=True,
                    language="de",
                    title="Ollama Fallback Recipe",
                    ingredients=["200g lentils"],
                    instructions=["Simmer lentils."],
                )
                return httpx.Response(
                    200,
                    json={"message": {"content": payload.model_dump_json()}},
                )
            return httpx.Response(404)

        settings = AppSettings(
            **_gemini_kwargs(
                gemini_base_url="https://gemini.example.test",
                gemini_fallback_models=["gemini-2.5-flash-lite"],
                llm_fallback_to_ollama=True,
                ollama_base_url="http://ollama.example.test:11434",
            )
        )
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            extractor = create_recipe_extractor(settings, client=client)
            assert isinstance(extractor, fallback_cls)
            assert isinstance(extractor, RecipeExtractor)
            recipe = extractor.extract(_make_post())

        assert recipe is not None
        assert recipe.title == "Ollama Fallback Recipe"
        assert observed_urls == [
            "https://gemini.example.test/v1beta/models/gemini-flash-latest:generateContent",
            "https://gemini.example.test/v1beta/models/gemini-2.5-flash-lite:generateContent",
            "http://ollama.example.test:11434/api/tags",
            "http://ollama.example.test:11434/api/chat",
        ]

    def test_factory_raises_config_error_when_ollama_fallback_enabled_without_url(self) -> None:
        create_recipe_extractor = _import_factory()
        bad_settings = AppSettings.model_construct(
            ig_username="synthetic_user",
            ig_collection_name="Saved",
            llm_provider=LlmProvider.GEMINI,
            gemini_api_key=SecretStr("synthetic-gemini-key"),
            gemini_model="gemini-flash-latest",
            gemini_fallback_models=[],
            gemini_base_url="https://generativelanguage.googleapis.com",
            gemini_timeout_s=60.0,
            llm_fallback_to_ollama=True,
            ollama_base_url=None,
            ollama_target_language="de",
            mealie_base_url="https://mealie.example.test",
            mealie_api_token=SecretStr("synthetic-token"),
        )
        with pytest.raises(ConfigError):
            create_recipe_extractor(bad_settings)
