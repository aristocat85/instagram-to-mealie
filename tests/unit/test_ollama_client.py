"""Unit tests for OllamaRecipeExtractor."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from instagram_to_mealie.exceptions import ExtractorError, OllamaUnavailableError
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    PipelineMode,
    RawPost,
)


def _import_ollama_extractor() -> type[Any]:
    from instagram_to_mealie.llm.ollama_client import OllamaRecipeExtractor

    return OllamaRecipeExtractor


def _import_recipe_translation() -> type[BaseModel]:
    from instagram_to_mealie.models import RecipeTranslation

    return RecipeTranslation


def _import_llm_exceptions() -> tuple[type[Exception], type[Exception]]:
    from instagram_to_mealie.exceptions import LlmRateLimitError, LlmUnavailableError

    return LlmUnavailableError, LlmRateLimitError


def _make_post(*, caption: str = "200g Spaghetti, 2 Knoblauchzehen, Olivenöl.") -> RawPost:
    return RawPost(
        media_id="media-ollama-001",
        shortcode="OLLAMA01",
        url="https://example.com/p/OLLAMA01/",
        author="synthetic_cook",
        caption=caption,
        fetched_at=datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC),
    )


def _chat_response(content_model: BaseModel) -> httpx.Response:
    return httpx.Response(
        200,
        json={"message": {"role": "assistant", "content": content_model.model_dump_json()}},
    )


class TestOllamaConstructorAndLifecycle:
    """Tests for OllamaRecipeExtractor constructor validation and httpx.Client lifecycle."""

    @pytest.mark.parametrize(
        "bad_url",
        ["", "   ", "localhost:11434", "ftp://ollama.example.test", "https://", "http://"],
    )
    def test_rejects_invalid_base_url(self, bad_url: str) -> None:
        extractor_cls = _import_ollama_extractor()
        with pytest.raises(ValueError):
            extractor_cls(base_url=bad_url)

    @pytest.mark.parametrize("bad_text", ["", "   ", "\t\n"])
    def test_rejects_empty_model_and_target_language(self, bad_text: str) -> None:
        extractor_cls = _import_ollama_extractor()
        with pytest.raises(ValueError):
            extractor_cls("http://ollama.example.test:11434", model=bad_text)

        with pytest.raises(ValueError):
            extractor_cls("http://ollama.example.test:11434", target_language=bad_text)

    @pytest.mark.parametrize("bad_timeout", [0, 0.0, -0.5, -10.0])
    def test_rejects_non_positive_timeouts(self, bad_timeout: float) -> None:
        extractor_cls = _import_ollama_extractor()
        with pytest.raises(ValueError):
            extractor_cls("http://ollama.example.test:11434", health_timeout_s=bad_timeout)

        with pytest.raises(ValueError):
            extractor_cls("http://ollama.example.test:11434", inference_timeout_s=bad_timeout)

    def test_context_manager_closes_owned_client_and_guards_closed_extract(self) -> None:
        extractor_cls = _import_ollama_extractor()
        extractor = extractor_cls("  http://ollama.example.test:11434///  ")
        assert isinstance(extractor, RecipeExtractor)

        with extractor as entered:
            assert entered is extractor

        extractor.close()
        internal_client = getattr(extractor, "_client", None)
        if isinstance(internal_client, httpx.Client):
            assert internal_client.is_closed

        with pytest.raises(ExtractorError):
            extractor.extract(_make_post())

    def test_injected_client_is_not_closed_on_close_or_exit(self) -> None:
        extractor_cls = _import_ollama_extractor()
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"models": []}))
        injected = httpx.Client(transport=transport)
        try:
            with extractor_cls(
                "http://ollama.example.test:11434",
                client=injected,
            ) as extractor:
                assert not injected.is_closed
                extractor.close()
                assert not injected.is_closed
            assert not injected.is_closed
        finally:
            injected.close()


class TestOllamaCheckHealth:
    """Tests for OllamaRecipeExtractor.check_health()."""

    def test_returns_true_on_matching_model_name_or_model_field(self) -> None:
        extractor_cls = _import_ollama_extractor()
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "llama3:8b"},
                        {"model": "gemma3:4b"},
                    ]
                },
            )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "  http://ollama.example.test:11434///  ",
                model="  gemma3:4b  ",
                health_timeout_s=3.5,
                client=client,
            ) as extractor,
        ):
            assert extractor.check_health() is True

        assert len(captured) == 1
        assert captured[0].method == "GET"
        assert str(captured[0].url) == "http://ollama.example.test:11434/api/tags"
        assert captured[0].extensions.get("timeout", {}).get("read") == 3.5

    def test_normalizes_latest_tag_only_when_model_has_no_tag(self) -> None:
        extractor_cls = _import_ollama_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"models": [{"name": "gemma3:latest"}]})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            untagged = extractor_cls(
                "http://ollama.example.test:11434",
                model="gemma3",
                client=client,
            )
            assert untagged.check_health() is True

            tagged = extractor_cls(
                "http://ollama.example.test:11434",
                model="gemma3:4b",
                client=client,
            )
            assert tagged.check_health() is False

    @pytest.mark.parametrize(
        "response_factory",
        [
            lambda: httpx.Response(200, json={"models": []}),
            lambda: httpx.Response(200, json={"models": [{"name": "other-model:latest"}]}),
            lambda: httpx.Response(200, json={"models": "invalid"}),
            lambda: httpx.Response(200, text="not-valid-json"),
            lambda: httpx.Response(404, json={"error": "not found"}),
            lambda: httpx.Response(500, text="internal error"),
            lambda: httpx.Response(503, text="unavailable"),
        ],
    )
    def test_returns_false_on_missing_model_malformed_json_or_non_200(
        self,
        response_factory: Any,
    ) -> None:
        extractor_cls = _import_ollama_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return response_factory()

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
        ):
            assert extractor.check_health() is False

    @pytest.mark.parametrize(
        "exc_cls",
        [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout],
    )
    def test_returns_false_on_network_or_timeout_error(
        self,
        exc_cls: type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_ollama_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_cls("network issue", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
        ):
            assert extractor.check_health() is False


class TestOllamaExtractPipelines:
    """Tests for OllamaRecipeExtractor.extract() in TWO_STEP and ONE_STEP modes."""

    @pytest.mark.parametrize("empty_caption", ["", "   ", "\n\t  "])
    def test_empty_caption_returns_none_without_http_calls(self, empty_caption: str) -> None:
        extractor_cls = _import_ollama_extractor()
        called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(500)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
        ):
            assert extractor.extract(_make_post(caption=empty_caption)) is None

        assert called is False

    def test_two_step_non_recipe_returns_none_after_single_call(self) -> None:
        extractor_cls = _import_ollama_extractor()
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            classification = ExtractionClassification(
                is_recipe=False,
                language="en",
                reason="Travel vlog caption without ingredients or steps.",
            )
            return _chat_response(classification)

        post = _make_post(caption="Sunset walk by the beach today! #travel")
        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "http://ollama.example.test:11434",
                model="gemma3:4b",
                inference_timeout_s=222.0,
                client=client,
            ) as extractor,
        ):
            assert extractor.extract(post) is None

        assert len(captured) == 1
        req = captured[0]
        assert req.method == "POST"
        assert str(req.url) == "http://ollama.example.test:11434/api/chat"
        assert req.extensions.get("timeout", {}).get("read") == 222.0
        body = json.loads(req.content.decode("utf-8"))
        assert body["model"] == "gemma3:4b"
        assert body["stream"] is False
        assert body["options"] == {"temperature": 0}
        assert body["format"] == ExtractionClassification.model_json_schema()
        assert body["messages"][0]["role"] == "user"
        assert post.caption in body["messages"][0]["content"]

    @pytest.mark.parametrize(
        ("detected_lang", "target_lang"),
        [
            ("de", "de"),
            ("de-DE", "de"),
            ("DE", "de-AT"),
        ],
    )
    def test_two_step_matching_base_language_skips_translation_call(
        self,
        detected_lang: str,
        target_lang: str,
    ) -> None:
        extractor_cls = _import_ollama_extractor()
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            classification = ExtractionClassification(
                is_recipe=True,
                language=detected_lang,
                title="Knoblauch-Spaghetti",
                description="Schnelle Pasta.",
                prep_time="PT5M",
                cook_time="PT10M",
                total_time="PT15M",
                servings="2 Portionen",
                ingredients=["200 g Spaghetti", "2 Zehen Knoblauch"],
                instructions=["Spaghetti kochen.", "Mit Knoblauch schwenken."],
                tags=["Pasta"],
            )
            return _chat_response(classification)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "http://ollama.example.test:11434",
                target_language=target_lang,
                pipeline_mode=PipelineMode.TWO_STEP,
                client=client,
            ) as extractor,
        ):
            recipe = extractor.extract(_make_post())

        assert calls == 1
        assert isinstance(recipe, ExtractedRecipe)
        assert recipe.title == "Knoblauch-Spaghetti"
        assert recipe.ingredients == ["200 g Spaghetti", "2 Zehen Knoblauch"]
        assert recipe.instructions == ["Spaghetti kochen.", "Mit Knoblauch schwenken."]
        assert recipe.source_language == detected_lang

    @pytest.mark.parametrize("detected_lang", ["en", "unknown"])
    def test_two_step_different_or_unknown_language_runs_translation_step(
        self,
        detected_lang: str,
    ) -> None:
        extractor_cls = _import_ollama_extractor()
        recipe_translation_cls = _import_recipe_translation()
        requests: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            requests.append(body)
            if len(requests) == 1:
                classification = ExtractionClassification(
                    is_recipe=True,
                    language=detected_lang,
                    title="Garlic Spaghetti",
                    description="Quick pasta dish.",
                    prep_time="PT5M",
                    cook_time="PT10M",
                    total_time="PT15M",
                    servings="2 servings",
                    ingredients=["200 g spaghetti", "2 cloves garlic"],
                    instructions=["Boil pasta.", "Toss with garlic."],
                    tags=["Pasta"],
                )
                return _chat_response(classification)

            translation = recipe_translation_cls(
                title="Knoblauch-Spaghetti",
                description="Schnelles Pastagericht.",
                prep_time="PT5M",
                cook_time="PT10M",
                total_time="PT15M",
                servings="2 Portionen",
                ingredients=["200 g Spaghetti", "2 Knoblauchzehen"],
                instructions=["Nudeln kochen.", "Mit Knoblauch schwenken."],
                tags=["Pasta"],
            )
            return _chat_response(translation)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "http://ollama.example.test:11434",
                target_language="de",
                pipeline_mode=PipelineMode.TWO_STEP,
                client=client,
            ) as extractor,
        ):
            recipe = extractor.extract(_make_post(caption="200g spaghetti and 2 cloves garlic."))

        assert len(requests) == 2
        assert requests[0]["format"] == ExtractionClassification.model_json_schema()
        assert requests[1]["format"] == recipe_translation_cls.model_json_schema()
        assert requests[1]["stream"] is False
        assert requests[1]["options"] == {"temperature": 0}
        assert "Garlic Spaghetti" in requests[1]["messages"][0]["content"]
        assert "de" in requests[1]["messages"][0]["content"]

        assert isinstance(recipe, ExtractedRecipe)
        assert recipe.title == "Knoblauch-Spaghetti"
        assert recipe.description == "Schnelles Pastagericht."
        assert recipe.ingredients == ["200 g Spaghetti", "2 Knoblauchzehen"]
        assert recipe.instructions == ["Nudeln kochen.", "Mit Knoblauch schwenken."]
        assert recipe.source_language == detected_lang

    def test_one_step_mode_makes_single_chat_call_even_across_languages(self) -> None:
        extractor_cls = _import_ollama_extractor()
        requests: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            requests.append(body)
            classification = ExtractionClassification(
                is_recipe=True,
                language="en",
                title="Knoblauch-Spaghetti",
                ingredients=["200 g Spaghetti"],
                instructions=["Spaghetti kochen."],
            )
            return _chat_response(classification)

        post = _make_post(caption="200g spaghetti, boil for 10 minutes.")
        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "http://ollama.example.test:11434",
                target_language="de",
                pipeline_mode=PipelineMode.ONE_STEP,
                client=client,
            ) as extractor,
        ):
            recipe = extractor.extract(post)

        assert len(requests) == 1
        assert requests[0]["format"] == ExtractionClassification.model_json_schema()
        assert post.caption in requests[0]["messages"][0]["content"]
        assert "de" in requests[0]["messages"][0]["content"]
        assert isinstance(recipe, ExtractedRecipe)
        assert recipe.title == "Knoblauch-Spaghetti"
        assert recipe.source_language == "en"

    def test_one_step_non_recipe_returns_none(self) -> None:
        extractor_cls = _import_ollama_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return _chat_response(ExtractionClassification(is_recipe=False, language="en"))

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "http://ollama.example.test:11434",
                pipeline_mode=PipelineMode.ONE_STEP,
                client=client,
            ) as extractor,
        ):
            assert extractor.extract(_make_post()) is None

    @pytest.mark.parametrize(
        "incomplete",
        [
            ExtractionClassification(
                is_recipe=True,
                language="de",
                title=None,
                ingredients=["200 g Spaghetti"],
                instructions=["Kochen."],
            ),
            ExtractionClassification(
                is_recipe=True,
                language="de",
                title="   ",
                ingredients=["200 g Spaghetti"],
                instructions=["Kochen."],
            ),
            ExtractionClassification(
                is_recipe=True,
                language="de",
                title="Pasta",
                ingredients=[],
                instructions=["Kochen."],
            ),
            ExtractionClassification(
                is_recipe=True,
                language="de",
                title="Pasta",
                ingredients=["200 g Spaghetti"],
                instructions=[],
            ),
        ],
    )
    def test_is_recipe_true_with_missing_required_fields_raises_extractor_error(
        self,
        incomplete: ExtractionClassification,
    ) -> None:
        extractor_cls = _import_ollama_extractor()
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return _chat_response(incomplete)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(ExtractorError),
        ):
            extractor.extract(_make_post())

        assert calls == 1


class TestOllamaErrorMapping:
    """Tests for OllamaRecipeExtractor HTTP, transport, and payload error mapping."""

    @pytest.mark.parametrize("exc_cls", [httpx.ConnectError, httpx.ConnectTimeout])
    def test_connect_errors_raise_ollama_unavailable_error(
        self,
        exc_cls: type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_ollama_extractor()
        llm_unavailable, _ = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_cls("connection failed", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(OllamaUnavailableError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert isinstance(exc_info.value, llm_unavailable)

    @pytest.mark.parametrize("status_code", [404, 502, 503, 504])
    def test_unavailable_status_codes_raise_ollama_unavailable_error(
        self,
        status_code: int,
    ) -> None:
        extractor_cls = _import_ollama_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text="unavailable")

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(OllamaUnavailableError),
        ):
            extractor.extract(_make_post())

    def test_429_raises_llm_rate_limit_error(self) -> None:
        extractor_cls = _import_ollama_extractor()
        llm_unavailable, llm_rate_limit = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, text="too many requests")

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(llm_rate_limit) as exc_info,
        ):
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, llm_unavailable)

    @pytest.mark.parametrize(
        "exc_cls",
        [httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError],
    )
    def test_read_timeout_and_other_http_errors_raise_extractor_error(
        self,
        exc_cls: type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_ollama_extractor()
        llm_unavailable, llm_rate_limit = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_cls("transport timeout", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, llm_unavailable)
        assert not isinstance(exc_info.value, llm_rate_limit)

    @pytest.mark.parametrize("status_code", [400, 500])
    def test_400_and_500_raise_plain_extractor_error(self, status_code: int) -> None:
        extractor_cls = _import_ollama_extractor()
        llm_unavailable, llm_rate_limit = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text="bad request or server error")

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, llm_unavailable)
        assert not isinstance(exc_info.value, llm_rate_limit)

    @pytest.mark.parametrize(
        "response_factory",
        [
            lambda: httpx.Response(200, text="not-json"),
            lambda: httpx.Response(200, json={}),
            lambda: httpx.Response(200, json={"message": {}}),
            lambda: httpx.Response(200, json={"message": {"content": "not-json"}}),
            lambda: httpx.Response(200, json={"message": {"content": '{"language": "en"}'}}),
        ],
    )
    def test_malformed_json_or_schema_failure_raises_extractor_error(
        self,
        response_factory: Any,
    ) -> None:
        extractor_cls = _import_ollama_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return response_factory()

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(ExtractorError),
        ):
            extractor.extract(_make_post())

    def test_step_2_invalid_translation_json_raises_extractor_error(self) -> None:
        extractor_cls = _import_ollama_extractor()
        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _chat_response(
                    ExtractionClassification(
                        is_recipe=True,
                        language="en",
                        title="Soup",
                        ingredients=["Water"],
                        instructions=["Boil."],
                    )
                )
            return httpx.Response(200, json={"message": {"content": '{"ingredients": []}'}})

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                "http://ollama.example.test:11434",
                target_language="de",
                pipeline_mode=PipelineMode.TWO_STEP,
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError),
        ):
            extractor.extract(_make_post())
