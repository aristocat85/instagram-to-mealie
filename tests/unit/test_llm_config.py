"""Unit tests for Slice 4 LLM configuration fields, validation, and secret redaction."""

from __future__ import annotations

import json
import os
from enum import StrEnum
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.exceptions import ConfigError
from instagram_to_mealie.logging_utils import REDACTED_PLACEHOLDER

_SETTING_ENV_KEYS = {
    "ig_username",
    "ig_collection_name",
    "ig_session_file",
    "ig_fetch_limit_per_sync",
    "ig_sync_interval_hours",
    "process_interval_seconds",
    "max_retries",
    "retry_backoff_minutes",
    "llm_provider",
    "llm_target_language",
    "ollama_base_url",
    "ollama_model",
    "ollama_target_language",
    "ollama_pipeline_mode",
    "ollama_health_timeout_s",
    "ollama_inference_timeout_s",
    "gemini_api_key",
    "gemini_model",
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


def _import_llm_provider() -> type[StrEnum]:
    from instagram_to_mealie.models import LlmProvider

    return LlmProvider


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate working directory for every config test."""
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


def _ollama_kwargs(**overrides: Any) -> dict[str, Any]:
    data = _base_kwargs()
    data["ollama_base_url"] = "http://ollama.example.test:11434"
    data.update(overrides)
    return data


def _gemini_kwargs(**overrides: Any) -> dict[str, Any]:
    data = _base_kwargs()
    data["llm_provider"] = "gemini"
    data["gemini_api_key"] = SecretStr("synthetic-gemini-key")
    data.update(overrides)
    return data


class TestLlmProviderDefaultsAndRequirementRules:
    """Tests for Ollama vs Gemini provider selection and conditional field requirements."""

    def test_defaults_preserve_slice1_ollama_compatibility(self) -> None:
        llm_provider = _import_llm_provider()
        settings = AppSettings(**_ollama_kwargs())

        assert settings.llm_provider is llm_provider.OLLAMA
        assert settings.llm_target_language is None
        assert settings.gemini_api_key is None
        assert settings.gemini_model == "gemini-flash-latest"
        assert settings.gemini_base_url == "https://generativelanguage.googleapis.com"
        assert settings.gemini_timeout_s == 60.0
        assert settings.resolved_target_language == "de"

    def test_ollama_provider_requires_ollama_base_url(self) -> None:
        with pytest.raises(ValidationError):
            AppSettings(**_base_kwargs())

        with pytest.raises(ValidationError):
            AppSettings(**_base_kwargs(), ollama_base_url=None)

    def test_ollama_provider_does_not_require_gemini_api_key(self) -> None:
        llm_provider = _import_llm_provider()
        settings = AppSettings(**_ollama_kwargs(), llm_provider=llm_provider.OLLAMA)
        assert settings.llm_provider is llm_provider.OLLAMA
        assert settings.gemini_api_key is None

    def test_gemini_provider_does_not_require_ollama_base_url(self) -> None:
        llm_provider = _import_llm_provider()
        settings = AppSettings(**_gemini_kwargs())

        assert settings.llm_provider is llm_provider.GEMINI
        assert settings.ollama_base_url is None
        assert settings.gemini_api_key is not None
        assert settings.gemini_api_key.get_secret_value() == "synthetic-gemini-key"

    def test_gemini_provider_requires_non_empty_api_key(self) -> None:
        with pytest.raises(ValidationError) as missing_exc:
            AppSettings(**_base_kwargs(), llm_provider="gemini")
        assert "gemini_api_key" in str(missing_exc.value)

        with pytest.raises(ValidationError) as none_exc:
            AppSettings(**_base_kwargs(), llm_provider="gemini", gemini_api_key=None)
        assert "gemini_api_key" in str(none_exc.value)

    @pytest.mark.parametrize(
        "bad_key",
        ["", "   ", "\t\n", SecretStr(""), SecretStr("   ")],
    )
    def test_rejects_empty_or_whitespace_gemini_api_key_for_both_providers(
        self,
        bad_key: SecretStr | str,
    ) -> None:
        with pytest.raises(ValidationError) as gem_exc:
            AppSettings(**_gemini_kwargs(gemini_api_key=bad_key))
        assert "gemini_api_key" in str(gem_exc.value)

        with pytest.raises(ValidationError) as oll_exc:
            AppSettings(**_ollama_kwargs(gemini_api_key=bad_key))
        assert "gemini_api_key" in str(oll_exc.value)

    def test_gemini_provider_still_validates_optional_ollama_base_url_if_provided(self) -> None:
        settings = AppSettings(
            **_gemini_kwargs(ollama_base_url="  http://ollama.example.test:11434///  ")
        )
        assert settings.ollama_base_url == "http://ollama.example.test:11434"

        with pytest.raises(ValidationError):
            AppSettings(**_gemini_kwargs(ollama_base_url="not-a-valid-url"))

    def test_rejects_unknown_llm_provider(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AppSettings(**_ollama_kwargs(llm_provider="anthropic"))
        assert "llm_provider" in str(exc_info.value)


class TestSlice4FieldValidationAndDerivedProperties:
    """Tests for Slice 4 field validators, resolved_target_language, and safe_summary."""

    def test_strips_gemini_model_base_url_and_llm_target_language(self) -> None:
        settings = AppSettings(
            **_gemini_kwargs(
                gemini_model="  gemini-2.5-pro  ",
                gemini_base_url="  https://gemini-proxy.example.test/v1///  ",
                gemini_timeout_s=90.5,
                llm_target_language="  fr  ",
            )
        )
        assert settings.gemini_model == "gemini-2.5-pro"
        assert settings.gemini_base_url == "https://gemini-proxy.example.test/v1"
        assert settings.gemini_timeout_s == 90.5
        assert settings.llm_target_language == "fr"

    @pytest.mark.parametrize("bad_value", ["", "   ", "\n\t"])
    def test_rejects_empty_gemini_model_and_llm_target_language(self, bad_value: str) -> None:
        with pytest.raises(ValidationError) as model_exc:
            AppSettings(**_gemini_kwargs(gemini_model=bad_value))
        assert "gemini_model" in str(model_exc.value)

        with pytest.raises(ValidationError) as lang_exc:
            AppSettings(**_gemini_kwargs(llm_target_language=bad_value))
        assert "llm_target_language" in str(lang_exc.value)

    @pytest.mark.parametrize(
        "bad_url",
        ["", "   ", "generativelanguage.googleapis.com", "ftp://example.com", "https://"],
    )
    def test_rejects_invalid_gemini_base_url(self, bad_url: str) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AppSettings(**_gemini_kwargs(gemini_base_url=bad_url))
        assert "gemini_base_url" in str(exc_info.value)

    @pytest.mark.parametrize("bad_timeout", [0, 0.0, -0.5, -60.0])
    def test_rejects_non_positive_gemini_timeout_s(self, bad_timeout: float) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AppSettings(**_gemini_kwargs(gemini_timeout_s=bad_timeout))
        assert "gemini_timeout_s" in str(exc_info.value)

    def test_resolved_target_language_prefers_llm_target_language_over_ollama_target_language(
        self,
    ) -> None:
        fallback = AppSettings(
            **_ollama_kwargs(ollama_target_language="en", llm_target_language=None)
        )
        assert fallback.resolved_target_language == "en"

        overridden = AppSettings(
            **_ollama_kwargs(ollama_target_language="en", llm_target_language="es")
        )
        assert overridden.resolved_target_language == "es"

    def test_safe_summary_redacts_gemini_api_key_when_set_and_preserves_none_when_unset(
        self,
    ) -> None:
        ollama_settings = AppSettings(**_ollama_kwargs())
        ollama_summary = ollama_settings.safe_summary()
        assert ollama_summary["mealie_api_token"] == REDACTED_PLACEHOLDER
        assert ollama_summary["gemini_api_key"] is None
        json.dumps(ollama_summary)

        gemini_secret = "synthetic-super-secret-gemini-key-123"
        gemini_settings = AppSettings(**_gemini_kwargs(gemini_api_key=SecretStr(gemini_secret)))
        gemini_summary = gemini_settings.safe_summary()
        assert gemini_summary["mealie_api_token"] == REDACTED_PLACEHOLDER
        assert gemini_summary["gemini_api_key"] == REDACTED_PLACEHOLDER
        serialized = json.dumps(gemini_summary)
        assert gemini_secret not in serialized
        assert "synthetic-mealie-token" not in serialized


class TestLoadSettingsSlice4Sources:
    """Tests for loading Slice 4 settings from env vars and options.json."""

    def test_load_gemini_settings_from_env_without_ollama_base_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        llm_provider = _import_llm_provider()
        monkeypatch.setenv("IG_USERNAME", "env_user")
        monkeypatch.setenv("IG_COLLECTION_NAME", "Env Recipes")
        monkeypatch.setenv("MEALIE_BASE_URL", "https://mealie.example.test")
        monkeypatch.setenv("MEALIE_API_TOKEN", "synthetic-mealie-env-token")
        monkeypatch.setenv("LLM_PROVIDER", "gemini")
        monkeypatch.setenv("GEMINI_API_KEY", "synthetic-gemini-env-key")
        monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash-lite")
        monkeypatch.setenv("GEMINI_BASE_URL", "https://gemini-env.example.test/")
        monkeypatch.setenv("GEMINI_TIMEOUT_S", "42.5")
        monkeypatch.setenv("LLM_TARGET_LANGUAGE", "en")

        settings = load_settings(options_path=tmp_path / "missing.json", env_file=None)
        assert settings.llm_provider is llm_provider.GEMINI
        assert settings.ollama_base_url is None
        assert settings.gemini_api_key is not None
        assert settings.gemini_api_key.get_secret_value() == "synthetic-gemini-env-key"
        assert settings.gemini_model == "gemini-2.5-flash-lite"
        assert settings.gemini_base_url == "https://gemini-env.example.test"
        assert settings.gemini_timeout_s == 42.5
        assert settings.resolved_target_language == "en"

    def test_load_gemini_settings_from_options_json_and_missing_key_raises_config_error(
        self,
        tmp_path: Path,
    ) -> None:
        llm_provider = _import_llm_provider()
        options_file = tmp_path / "options.json"
        options_file.write_text(
            json.dumps(
                {
                    "ig_username": "ha_user",
                    "ig_collection_name": "HA Recipes",
                    "llm_provider": "gemini",
                    "gemini_api_key": "synthetic-ha-gemini-key",
                    "mealie_base_url": "https://mealie.example.test",
                    "mealie_api_token": "synthetic-ha-mealie-token",
                }
            ),
            encoding="utf-8",
        )
        settings = load_settings(options_path=options_file, env_file=None)
        assert settings.llm_provider is llm_provider.GEMINI
        assert settings.ollama_base_url is None

        missing_key_file = tmp_path / "missing_key_options.json"
        missing_key_file.write_text(
            json.dumps(
                {
                    "ig_username": "ha_user",
                    "ig_collection_name": "HA Recipes",
                    "llm_provider": "gemini",
                    "mealie_base_url": "https://mealie.example.test",
                    "mealie_api_token": "synthetic-ha-mealie-token",
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError):
            load_settings(options_path=missing_key_file, env_file=None)
