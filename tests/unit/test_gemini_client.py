"""Unit tests for GeminiRecipeExtractor."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from instagram_to_mealie.exceptions import ExtractorError
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    RawPost,
)


def _import_gemini_extractor() -> type[Any]:
    from instagram_to_mealie.llm.gemini_client import GeminiRecipeExtractor

    return GeminiRecipeExtractor


def _import_llm_exceptions() -> tuple[type[Exception], type[Exception]]:
    from instagram_to_mealie.exceptions import LlmRateLimitError, LlmUnavailableError

    return LlmUnavailableError, LlmRateLimitError


def _make_post(*, caption: str = "200g spaghetti, 2 cloves garlic, olive oil.") -> RawPost:
    return RawPost(
        media_id="media-gemini-001",
        shortcode="GEMINI01",
        url="https://example.com/p/GEMINI01/",
        author="synthetic_cook",
        caption=caption,
        fetched_at=datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC),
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


class TestGeminiConstructorAndLifecycle:
    """Tests for GeminiRecipeExtractor constructor validation and httpx.Client lifecycle."""

    @pytest.mark.parametrize(
        "bad_key",
        ["", "   ", "\t\n", SecretStr(""), SecretStr("   ")],
    )
    def test_rejects_empty_api_key(self, bad_key: SecretStr | str) -> None:
        extractor_cls = _import_gemini_extractor()
        with pytest.raises(ValueError):
            extractor_cls(api_key=bad_key)

    @pytest.mark.parametrize("bad_text", ["", "   ", "\t\n"])
    def test_rejects_empty_model_and_target_language(self, bad_text: str) -> None:
        extractor_cls = _import_gemini_extractor()
        with pytest.raises(ValueError):
            extractor_cls("synthetic-key", model=bad_text)

        with pytest.raises(ValueError):
            extractor_cls("synthetic-key", target_language=bad_text)

    @pytest.mark.parametrize(
        "bad_url",
        ["", "   ", "generativelanguage.googleapis.com", "ftp://example.test", "https://", "http://"],
    )
    def test_rejects_invalid_base_url(self, bad_url: str) -> None:
        extractor_cls = _import_gemini_extractor()
        with pytest.raises(ValueError):
            extractor_cls("synthetic-key", base_url=bad_url)

    @pytest.mark.parametrize("bad_timeout", [0, 0.0, -0.5, -60.0])
    def test_rejects_non_positive_timeouts(self, bad_timeout: float) -> None:
        extractor_cls = _import_gemini_extractor()
        with pytest.raises(ValueError):
            extractor_cls("synthetic-key", timeout_s=bad_timeout)

        with pytest.raises(ValueError):
            extractor_cls("synthetic-key", health_timeout_s=bad_timeout)

    def test_context_manager_closes_owned_client_and_guards_closed_extract(self) -> None:
        extractor_cls = _import_gemini_extractor()
        extractor = extractor_cls(
            SecretStr("synthetic-gemini-key"),
            base_url="  https://gemini.example.test///  ",
        )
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
        extractor_cls = _import_gemini_extractor()
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        injected = httpx.Client(transport=transport)
        try:
            with extractor_cls("synthetic-gemini-key", client=injected) as extractor:
                assert not injected.is_closed
                extractor.close()
                assert not injected.is_closed
            assert not injected.is_closed
        finally:
            injected.close()


class TestGeminiCheckHealth:
    """Tests for GeminiRecipeExtractor.check_health()."""

    @pytest.mark.parametrize(
        "api_key_input",
        ["  synthetic-gemini-key-str  ", SecretStr("  synthetic-gemini-key-sec  ")],
    )
    def test_returns_true_on_200_with_header_auth_and_no_query_key(
        self,
        api_key_input: SecretStr | str,
    ) -> None:
        extractor_cls = _import_gemini_extractor()
        expected_key = (
            api_key_input.get_secret_value().strip()
            if isinstance(api_key_input, SecretStr)
            else api_key_input.strip()
        )
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"name": "models/gemini-2.5-flash"})

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                api_key_input,
                model="  gemini-2.5-flash  ",
                base_url="https://gemini.example.test///",
                health_timeout_s=4.5,
                client=client,
            ) as extractor,
        ):
            assert extractor.check_health() is True

        assert len(captured) == 1
        req = captured[0]
        assert req.method == "GET"
        assert str(req.url) == "https://gemini.example.test/v1beta/models/gemini-2.5-flash"
        assert req.url.query == b""
        assert req.headers.get("x-goog-api-key") == expected_key
        assert req.extensions.get("timeout", {}).get("read") == 4.5

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 429, 500, 503])
    def test_returns_false_on_non_200_status(self, status_code: int) -> None:
        extractor_cls = _import_gemini_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json={"error": "failed"})

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
        ):
            assert extractor.check_health() is False

    @pytest.mark.parametrize(
        "exc_cls",
        [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout],
    )
    def test_returns_false_on_http_error(self, exc_cls: type[httpx.HTTPError]) -> None:
        extractor_cls = _import_gemini_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_cls("network error", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
        ):
            assert extractor.check_health() is False


class TestGeminiExtract:
    """Tests for GeminiRecipeExtractor.extract() request format and parsing."""

    @pytest.mark.parametrize("empty_caption", ["", "   ", "\n\t  "])
    def test_empty_caption_returns_none_without_http_calls(self, empty_caption: str) -> None:
        extractor_cls = _import_gemini_extractor()
        called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(500)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", client=client) as extractor,
        ):
            assert extractor.extract(_make_post(caption=empty_caption)) is None

        assert called is False

    def test_extract_sends_expected_generate_content_payload_and_returns_recipe(self) -> None:
        extractor_cls = _import_gemini_extractor()
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            classification = ExtractionClassification(
                is_recipe=True,
                language="en",
                title="Knoblauch-Spaghetti",
                description="Schnelle Pasta mit Knoblauch.",
                prep_time="PT5M",
                cook_time="PT10M",
                total_time="PT15M",
                servings="2 Portionen",
                ingredients=["200 g Spaghetti", "2 Knoblauchzehen", "2 EL Olivenöl"],
                instructions=["Spaghetti kochen.", "In Knoblauchöl schwenken."],
                tags=["Pasta", "Schnell"],
            )
            return _gemini_response(classification)

        post = _make_post(caption="200g spaghetti, 2 cloves garlic, 2 tbsp olive oil.")
        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                SecretStr("synthetic-gemini-key-777"),
                model="gemini-2.5-flash",
                target_language="de",
                base_url="https://gemini.example.test/",
                timeout_s=75.0,
                client=client,
            ) as extractor,
        ):
            recipe = extractor.extract(post)

        assert len(captured) == 1
        req = captured[0]
        assert req.method == "POST"
        assert (
            str(req.url)
            == "https://gemini.example.test/v1beta/models/gemini-2.5-flash:generateContent"
        )
        assert req.url.query == b""
        assert req.headers.get("x-goog-api-key") == "synthetic-gemini-key-777"
        assert req.extensions.get("timeout", {}).get("read") == 75.0

        body = json.loads(req.content.decode("utf-8"))
        prompt_text = body["contents"][0]["parts"][0]["text"]
        assert post.caption in prompt_text
        assert "de" in prompt_text
        assert body["generationConfig"] == {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseJsonSchema": ExtractionClassification.model_json_schema(),
        }

        assert isinstance(recipe, ExtractedRecipe)
        assert recipe.title == "Knoblauch-Spaghetti"
        assert recipe.description == "Schnelle Pasta mit Knoblauch."
        assert recipe.prep_time == "PT5M"
        assert recipe.cook_time == "PT10M"
        assert recipe.total_time == "PT15M"
        assert recipe.servings == "2 Portionen"
        assert recipe.ingredients == ["200 g Spaghetti", "2 Knoblauchzehen", "2 EL Olivenöl"]
        assert recipe.instructions == ["Spaghetti kochen.", "In Knoblauchöl schwenken."]
        assert recipe.tags == ["Pasta", "Schnell"]
        assert recipe.source_language == "en"

    def test_extract_non_recipe_returns_none(self) -> None:
        extractor_cls = _import_gemini_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return _gemini_response(
                ExtractionClassification(
                    is_recipe=False,
                    language="en",
                    reason="Not a cooking post.",
                )
            )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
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
        extractor_cls = _import_gemini_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return _gemini_response(incomplete)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
            pytest.raises(ExtractorError),
        ):
            extractor.extract(_make_post())

    @pytest.mark.parametrize(
        "response_factory",
        [
            lambda: httpx.Response(200, text="not-json"),
            lambda: httpx.Response(200, json={}),
            lambda: httpx.Response(200, json={"candidates": []}),
            lambda: httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]}),
            lambda: httpx.Response(200, json={"candidates": [{"content": {"parts": []}}]}),
            lambda: httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "not-json"}]}}]},
            ),
            lambda: httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": '{"language": "en"}'}]}}]},
            ),
        ],
    )
    def test_empty_blocked_candidates_or_malformed_json_raises_extractor_error(
        self,
        response_factory: Any,
    ) -> None:
        extractor_cls = _import_gemini_extractor()

        def handler(request: httpx.Request) -> httpx.Response:
            return response_factory()

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
            pytest.raises(ExtractorError),
        ):
            extractor.extract(_make_post())


class TestGeminiErrorMappingAndSecurity:
    """Tests for GeminiRecipeExtractor error mapping and API key redaction."""

    def test_429_raises_llm_rate_limit_error(self) -> None:
        extractor_cls = _import_gemini_extractor()
        llm_unavailable, llm_rate_limit = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": {"message": "Quota exceeded"}})

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
            pytest.raises(llm_rate_limit) as exc_info,
        ):
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, llm_unavailable)

    @pytest.mark.parametrize("exc_cls", [httpx.ConnectError, httpx.ConnectTimeout])
    def test_connect_errors_raise_llm_unavailable_error(
        self,
        exc_cls: type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_gemini_extractor()
        llm_unavailable, _ = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_cls("connect failed", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
            pytest.raises(llm_unavailable),
        ):
            extractor.extract(_make_post())

    @pytest.mark.parametrize("status_code", [502, 503, 504])
    def test_gateway_unavailable_statuses_raise_llm_unavailable_error(
        self,
        status_code: int,
    ) -> None:
        extractor_cls = _import_gemini_extractor()
        llm_unavailable, _ = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text="upstream unavailable")

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
            pytest.raises(llm_unavailable),
        ):
            extractor.extract(_make_post())

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 500])
    def test_client_and_500_errors_raise_plain_extractor_error(self, status_code: int) -> None:
        extractor_cls = _import_gemini_extractor()
        llm_unavailable, llm_rate_limit = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text="error")

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, llm_unavailable)
        assert not isinstance(exc_info.value, llm_rate_limit)

    @pytest.mark.parametrize(
        "exc_cls",
        [httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError],
    )
    def test_read_timeout_and_other_http_errors_raise_plain_extractor_error(
        self,
        exc_cls: type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_gemini_extractor()
        llm_unavailable, llm_rate_limit = _import_llm_exceptions()

        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_cls("timeout", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls("synthetic-key", base_url="https://gemini.example.test", client=client)
            as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert not isinstance(exc_info.value, llm_unavailable)
        assert not isinstance(exc_info.value, llm_rate_limit)

    @pytest.mark.parametrize("status_code", [401, 403, 429, 500, 503])
    def test_api_key_never_appears_in_http_error_exceptions(self, status_code: int) -> None:
        extractor_cls = _import_gemini_extractor()
        secret_key = "synthetic-super-secret-gemini-api-key-98765"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text=f"Rejected api key {secret_key} in request")

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                SecretStr(secret_key),
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert secret_key not in str(exc_info.value)
        assert secret_key not in repr(exc_info.value)

    @pytest.mark.parametrize("exc_cls", [httpx.ConnectError, httpx.ReadTimeout])
    def test_api_key_never_appears_in_transport_error_exceptions(
        self,
        exc_cls: type[httpx.HTTPError],
    ) -> None:
        extractor_cls = _import_gemini_extractor()
        secret_key = "synthetic-super-secret-gemini-api-key-12345"

        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_cls(f"Failure with header x-goog-api-key={secret_key}", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            extractor_cls(
                secret_key,
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert secret_key not in str(exc_info.value)
        assert secret_key not in repr(exc_info.value)
