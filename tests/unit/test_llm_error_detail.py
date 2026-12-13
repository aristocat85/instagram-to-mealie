"""Unit tests for redacted, truncated HTTP error details in LLM extractors."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr

from instagram_to_mealie.exceptions import ExtractorError
from instagram_to_mealie.llm import GeminiRecipeExtractor, OllamaRecipeExtractor
from instagram_to_mealie.logging_utils import REDACTED_PLACEHOLDER
from instagram_to_mealie.models import RawPost


def _make_post() -> RawPost:
    return RawPost(
        media_id="media-err-detail-001",
        shortcode="ERRDET01",
        url="https://example.com/p/ERRDET01/",
        author="synthetic_chef",
        caption="200g pasta, 1 clove garlic, olive oil.",
        fetched_at=datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC),
    )


class TestOllamaErrorDetail:
    """Tests for OllamaRecipeExtractor non-2xx response body diagnostics."""

    def test_includes_whitespace_collapsed_error_detail(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                text="  invalid\n\tschema   for\r\n   field 'format'  ",
            )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            OllamaRecipeExtractor("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        assert (
            str(exc_info.value)
            == "Ollama request failed with HTTP 400: invalid schema for field 'format'"
        )

    @pytest.mark.parametrize("body", ["", "   ", "\n\t\r  "])
    def test_omits_colon_and_detail_when_body_is_empty_or_whitespace(self, body: str) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text=body)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            OllamaRecipeExtractor("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        message = str(exc_info.value)
        assert message == "Ollama request failed with HTTP 500"
        assert ": " not in message

    def test_truncates_long_error_body_to_at_most_300_chars(self) -> None:
        long_body = ("error-chunk " * 60).strip()
        assert len(long_body) > 300

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text=long_body)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            OllamaRecipeExtractor("http://ollama.example.test:11434", client=client) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        prefix = "Ollama request failed with HTTP 500: "
        message = str(exc_info.value)
        assert message.startswith(prefix)
        detail = message.removeprefix(prefix)
        assert 0 < len(detail) <= 300


class TestGeminiErrorDetail:
    """Tests for GeminiRecipeExtractor non-2xx response body diagnostics and redaction."""

    def test_http_404_includes_whitespace_collapsed_error_detail(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404,
                text=(
                    '{\n  "error": {\n    "code": 404,\n'
                    '    "message": "models/gemini-old is   not\tfound"\n  }\n}'
                ),
            )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            GeminiRecipeExtractor(
                SecretStr("synthetic-gemini-key"),
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        message = str(exc_info.value)
        assert message.startswith("Gemini request failed with HTTP 404: ")
        detail = message.removeprefix("Gemini request failed with HTTP 404: ")
        assert "\n" not in detail
        assert "\t" not in detail
        assert "  " not in detail
        assert "models/gemini-old is not found" in detail

    @pytest.mark.parametrize("status_code", [400, 404, 500])
    @pytest.mark.parametrize("body", ["", "   ", "\r\n\t  "])
    def test_omits_colon_and_detail_when_body_is_empty_or_whitespace(
        self,
        status_code: int,
        body: str,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text=body)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            GeminiRecipeExtractor(
                "synthetic-gemini-key",
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        message = str(exc_info.value)
        assert message == f"Gemini request failed with HTTP {status_code}"
        assert ": " not in message

    def test_truncates_long_error_body_to_at_most_300_chars(self) -> None:
        long_body = ("gemini-failure-detail\n  " * 40).strip()
        assert len(long_body) > 300

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text=long_body)

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            GeminiRecipeExtractor(
                SecretStr("synthetic-gemini-key"),
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        prefix = "Gemini request failed with HTTP 404: "
        message = str(exc_info.value)
        assert message.startswith(prefix)
        detail = message.removeprefix(prefix)
        assert 0 < len(detail) <= 300
        assert "\n" not in detail
        assert "  " not in detail

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 500])
    def test_redacts_api_key_in_response_error_snippet(self, status_code: int) -> None:
        secret_key = "synthetic-gemini-secret-key-xyz-999"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status_code,
                text=f"API key {secret_key} is\n  not valid for this endpoint",
            )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            GeminiRecipeExtractor(
                SecretStr(secret_key),
                base_url="https://gemini.example.test",
                client=client,
            ) as extractor,
            pytest.raises(ExtractorError) as exc_info,
        ):
            extractor.extract(_make_post())

        message = str(exc_info.value)
        assert secret_key not in message
        assert secret_key not in repr(exc_info.value)
        assert message == (
            f"Gemini request failed with HTTP {status_code}: "
            f"API key {REDACTED_PLACEHOLDER} is not valid for this endpoint"
        )
