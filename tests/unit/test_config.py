"""Unit tests for configuration loading, validation, and secret redaction."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.exceptions import ConfigError
from instagram_to_mealie.models import PipelineMode

_SETTING_ENV_KEYS = {
    "ig_username",
    "ig_collection_name",
    "ig_session_file",
    "ig_fetch_limit_per_sync",
    "ig_sync_interval_hours",
    "process_interval_seconds",
    "max_retries",
    "retry_backoff_minutes",
    "ollama_base_url",
    "ollama_model",
    "ollama_target_language",
    "ollama_pipeline_mode",
    "ollama_health_timeout_s",
    "ollama_inference_timeout_s",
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


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate working directory for every config test."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _valid_kwargs() -> dict[str, object]:
    return {
        "ig_username": "test_user",
        "ig_collection_name": "Saved Recipes",
        "ollama_base_url": "http://localhost:11434",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": SecretStr("dummy-token-value"),
    }


class TestAppSettingsValidation:
    """Tests for AppSettings fields, defaults, and derived properties."""

    def test_defaults_and_required_fields(self) -> None:
        settings = AppSettings(**_valid_kwargs())  # type: ignore[arg-type]

        assert settings.ig_username == "test_user"
        assert settings.ig_collection_name == "Saved Recipes"
        assert settings.ig_session_file is None
        assert settings.ig_fetch_limit_per_sync == 20
        assert settings.ig_sync_interval_hours == 24
        assert settings.process_interval_seconds == 600
        assert settings.max_retries == 3
        assert settings.retry_backoff_minutes == 30
        assert settings.ollama_base_url == "http://localhost:11434"
        assert settings.ollama_model == "gemma3:4b"
        assert settings.ollama_target_language == "de"
        assert settings.ollama_pipeline_mode is PipelineMode.TWO_STEP
        assert settings.ollama_health_timeout_s == 5.0
        assert settings.ollama_inference_timeout_s == 300.0
        assert settings.mealie_base_url == "https://mealie.example.test"
        assert settings.mealie_api_token.get_secret_value() == "dummy-token-value"
        assert settings.mealie_default_tags == ["instagram"]
        assert settings.mealie_include_original_caption is True
        assert settings.data_dir == Path("/data")
        assert settings.sqlite_path is None
        assert settings.media_cache_dir is None
        assert settings.log_level == "INFO"
        assert settings.log_format == "text"

    def test_strips_whitespace_and_trailing_slashes(self) -> None:
        kwargs = _valid_kwargs()
        kwargs["ig_username"] = "  test_user  "
        kwargs["ig_collection_name"] = "  Recipes  "
        kwargs["ollama_base_url"] = "http://localhost:11434///"
        kwargs["mealie_base_url"] = "https://mealie.example.test/"

        settings = AppSettings(**kwargs)  # type: ignore[arg-type]
        assert settings.ig_username == "test_user"
        assert settings.ig_collection_name == "Recipes"
        assert settings.ollama_base_url == "http://localhost:11434"
        assert settings.mealie_base_url == "https://mealie.example.test"

    def test_derived_paths_use_data_dir_by_default_and_respect_overrides(
        self, tmp_path: Path
    ) -> None:
        data_dir = tmp_path / "app_data"
        settings = AppSettings(
            **_valid_kwargs(),  # type: ignore[arg-type]
            data_dir=data_dir,
        )
        assert settings.resolved_session_file == data_dir / "session.json"
        assert settings.resolved_sqlite_path == data_dir / "state.sqlite"
        assert settings.resolved_media_cache_dir == data_dir / "media_cache"

        custom_session = tmp_path / "custom" / "ig.session"
        custom_sqlite = tmp_path / "custom" / "db.sqlite"
        custom_cache = tmp_path / "custom" / "cache"
        overridden = AppSettings(
            **_valid_kwargs(),  # type: ignore[arg-type]
            data_dir=data_dir,
            ig_session_file=custom_session,
            sqlite_path=custom_sqlite,
            media_cache_dir=custom_cache,
        )
        assert overridden.resolved_session_file == custom_session
        assert overridden.resolved_sqlite_path == custom_sqlite
        assert overridden.resolved_media_cache_dir == custom_cache

    def test_safe_summary_redacts_api_token_and_is_json_serializable(self) -> None:
        secret_value = "dummy-secret-mealie-token-98765"
        kwargs = _valid_kwargs()
        kwargs["mealie_api_token"] = SecretStr(secret_value)
        settings = AppSettings(**kwargs)  # type: ignore[arg-type]

        summary = settings.safe_summary()
        assert isinstance(summary, dict)
        assert summary["mealie_api_token"] == "***REDACTED***"
        assert summary["ig_username"] == "test_user"

        serialized = json.dumps(summary)
        assert secret_value not in serialized
        assert "***REDACTED***" in serialized

    def test_max_retries_allows_zero(self) -> None:
        settings = AppSettings(**_valid_kwargs(), max_retries=0)  # type: ignore[arg-type]
        assert settings.max_retries == 0

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("ig_username", "   "),
            ("ig_collection_name", ""),
            ("ollama_base_url", "localhost:11434"),
            ("ollama_base_url", "ftp://localhost:11434"),
            ("mealie_base_url", "not-a-url"),
            ("mealie_api_token", SecretStr("")),
            ("mealie_api_token", SecretStr("   ")),
            ("ollama_model", "   "),
            ("ollama_target_language", ""),
            ("ig_fetch_limit_per_sync", 0),
            ("ig_sync_interval_hours", 0),
            ("process_interval_seconds", 0),
            ("max_retries", -1),
            ("retry_backoff_minutes", 0),
            ("ollama_health_timeout_s", 0.0),
            ("ollama_inference_timeout_s", -5.0),
            ("log_level", "TRACE"),
            ("log_format", "xml"),
            ("ollama_pipeline_mode", "three_step"),
        ],
    )
    def test_invalid_field_values_raise_validation_error(
        self, field: str, value: object
    ) -> None:
        kwargs = _valid_kwargs()
        kwargs[field] = value
        with pytest.raises(ValidationError):
            AppSettings(**kwargs)  # type: ignore[arg-type]

    def test_init_kwargs_override_environment_variables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("IG_USERNAME", "env_user")
        monkeypatch.setenv("IG_COLLECTION_NAME", "Env Collection")
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://env-ollama:11434")
        monkeypatch.setenv("MEALIE_BASE_URL", "http://env-mealie:9000")
        monkeypatch.setenv("MEALIE_API_TOKEN", "env-dummy-token")

        settings = AppSettings(ig_username="kwarg_user")  # type: ignore[call-arg]
        assert settings.ig_username == "kwarg_user"
        assert settings.ig_collection_name == "Env Collection"


class TestLoadSettings:
    """Tests for load_settings priority order and ConfigError wrapping."""

    def test_priority_order_env_over_options_over_dotenv_over_defaults(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "IG_USERNAME=dotenv_user",
                    "IG_COLLECTION_NAME=Dotenv Collection",
                    "OLLAMA_BASE_URL=http://dotenv-ollama:11434",
                    "MEALIE_BASE_URL=https://dotenv.mealie.test",
                    "MEALIE_API_TOKEN=dotenv-dummy-token",
                    "OLLAMA_MODEL=dotenv-model",
                    "LOG_LEVEL=WARNING",
                    "IG_FETCH_LIMIT_PER_SYNC=10",
                ]
            ),
            encoding="utf-8",
        )

        options_path = tmp_path / "options.json"
        options_path.write_text(
            json.dumps(
                {
                    "ig_username": "options_user",
                    "ollama_model": "options-model",
                    "ig_fetch_limit_per_sync": 15,
                    "log_format": "json",
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("IG_USERNAME", "env_user")
        monkeypatch.setenv("IG_FETCH_LIMIT_PER_SYNC", "42")

        settings = load_settings(options_path=options_path, env_file=env_file)

        # env > options.json > .env > defaults
        assert settings.ig_username == "env_user"
        assert settings.ig_fetch_limit_per_sync == 42
        # options.json > .env
        assert settings.ollama_model == "options-model"
        assert settings.log_format == "json"
        # .env > defaults
        assert settings.ig_collection_name == "Dotenv Collection"
        assert settings.log_level == "WARNING"
        assert settings.mealie_api_token.get_secret_value() == "dotenv-dummy-token"
        # default untouched
        assert settings.ollama_target_language == "de"

    def test_env_case_insensitive_and_missing_options_file_allowed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("ig_username", "lower_case_user")
        monkeypatch.setenv("IG_COLLECTION_NAME", "Saved")
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434/")
        monkeypatch.setenv("MEALIE_BASE_URL", "https://mealie.local/")
        monkeypatch.setenv("mealie_api_token", "dummy-token-value")

        missing_options = tmp_path / "does_not_exist.json"
        settings = load_settings(options_path=missing_options, env_file=None)

        assert settings.ig_username == "lower_case_user"
        assert settings.ollama_base_url == "http://localhost:11434"
        assert settings.mealie_base_url == "https://mealie.local"
        assert settings.mealie_api_token.get_secret_value() == "dummy-token-value"

    def test_invalid_options_json_raises_config_error(self, tmp_path: Path) -> None:
        bad_options = tmp_path / "options.json"
        bad_options.write_text("{not valid json", encoding="utf-8")

        with pytest.raises(ConfigError):
            load_settings(options_path=bad_options, env_file=None)

    def test_non_object_options_json_raises_config_error(self, tmp_path: Path) -> None:
        list_options = tmp_path / "options.json"
        list_options.write_text('["not", "an", "object"]', encoding="utf-8")

        with pytest.raises(ConfigError):
            load_settings(options_path=list_options, env_file=None)

    def test_missing_required_settings_raises_config_error(self, tmp_path: Path) -> None:
        missing_options = tmp_path / "missing.json"
        with pytest.raises(ConfigError):
            load_settings(options_path=missing_options, env_file=None)

    def test_validation_error_in_options_raises_config_error(self, tmp_path: Path) -> None:
        options_path = tmp_path / "options.json"
        options_path.write_text(
            json.dumps(
                {
                    "ig_username": "test_user",
                    "ig_collection_name": "Recipes",
                    "ollama_base_url": "ftp://invalid-scheme",
                    "mealie_base_url": "https://mealie.local",
                    "mealie_api_token": "dummy-token-value",
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(ConfigError):
            load_settings(options_path=options_path, env_file=None)
