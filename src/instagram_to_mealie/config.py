"""Application configuration loading, validation, and secret redaction."""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from instagram_to_mealie._validation import strip_non_empty, validate_http_url
from instagram_to_mealie.exceptions import ConfigError
from instagram_to_mealie.logging_utils import REDACTED_PLACEHOLDER
from instagram_to_mealie.models import LlmProvider, PipelineMode

_DEFAULT_OPTIONS_PATH = Path("/data/options.json")


@dataclass(frozen=True, slots=True)
class _LoadContext:
    options_data: dict[str, Any]
    env_file: Path | None


_load_context_var: ContextVar[_LoadContext | None] = ContextVar(
    "_load_context_var",
    default=None,
)


def _read_options_json(options_path: Path) -> dict[str, Any]:
    """Read and validate a JSON object from `options_path`, returning `{}` if absent."""
    if not options_path.exists():
        return {}
    try:
        raw_text = options_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Failed to read options JSON from {options_path}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ConfigError(f"Options JSON in {options_path} must be a JSON object")
    return parsed


def _resolve_dotenv_source(
    settings_cls: type[BaseSettings],
    ctx: _LoadContext | None,
    default_dotenv: PydanticBaseSettingsSource,
) -> PydanticBaseSettingsSource | None:
    """Resolve the active `.env` settings source for the current load context."""
    if ctx is None:
        return default_dotenv
    if ctx.env_file is None:
        return None
    return DotEnvSettingsSource(
        settings_cls,
        env_file=ctx.env_file,
        env_file_encoding="utf-8",
        case_sensitive=False,
    )


class _DictSettingsSource(PydanticBaseSettingsSource):
    """Settings source backed by an in-memory dictionary (e.g., Home Assistant options.json)."""

    def __init__(self, settings_cls: type[BaseSettings], data: dict[str, Any]) -> None:
        super().__init__(settings_cls)
        self._data = data

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        value = self._data.get(field_name)
        return value, field_name, False

    def __call__(self) -> dict[str, Any]:
        return {
            field_name: self._data[field_name]
            for field_name in self.settings_cls.model_fields
            if field_name in self._data
        }


class AppSettings(BaseSettings):
    """Validated runtime settings for instagram-to-mealie."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ig_username: str
    ig_collection_name: str
    ig_session_file: Path | None = None
    ig_fetch_limit_per_sync: int = Field(default=20, ge=1)
    ig_sync_interval_hours: int = Field(default=24, ge=1)
    ig_backfill_enabled: bool = True
    process_interval_seconds: int = Field(default=600, ge=1)
    max_retries: int = Field(default=3, ge=0)
    retry_backoff_minutes: int = Field(default=30, ge=1)
    rate_limit_backoff_minutes: int = Field(default=360, ge=1)
    llm_provider: LlmProvider = LlmProvider.OLLAMA
    llm_target_language: str | None = None
    llm_fallback_to_ollama: bool = False
    ollama_base_url: str | None = None
    ollama_model: str = "gemma3:4b"
    ollama_target_language: str = "de"
    ollama_pipeline_mode: PipelineMode = PipelineMode.TWO_STEP
    ollama_health_timeout_s: float = Field(default=5.0, gt=0)
    ollama_inference_timeout_s: float = Field(default=300.0, gt=0)
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-flash-latest"
    gemini_fallback_models: list[str] = Field(default_factory=list)
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    gemini_timeout_s: float = Field(default=60.0, gt=0)
    mealie_base_url: str
    mealie_api_token: SecretStr
    mealie_default_tags: list[str] = Field(default_factory=lambda: ["instagram"])
    mealie_include_original_caption: bool = True
    data_dir: Path = Path("/data")
    sqlite_path: Path | None = None
    media_cache_dir: Path | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["text", "json"] = "text"
    web_ui_enabled: bool = False
    web_ui_host: str = "0.0.0.0"
    web_ui_port: int = Field(default=8099, ge=1, le=65535)

    @field_validator(
        "ig_username",
        "ig_collection_name",
        "ollama_model",
        "ollama_target_language",
        "gemini_model",
        "web_ui_host",
    )
    @classmethod
    def _validate_non_empty_strings(cls, value: str, info: ValidationInfo) -> str:
        return strip_non_empty(value, info.field_name or "field")

    @field_validator("llm_target_language")
    @classmethod
    def _validate_optional_non_empty_string(
        cls,
        value: str | None,
        info: ValidationInfo,
    ) -> str | None:
        if value is None:
            return None
        return strip_non_empty(value, info.field_name or "llm_target_language")

    @field_validator("ollama_base_url")
    @classmethod
    def _validate_optional_http_url(
        cls,
        value: str | None,
        info: ValidationInfo,
    ) -> str | None:
        if value is None:
            return None
        return validate_http_url(
            value,
            info.field_name or "ollama_base_url",
            strip_trailing_slash=True,
        )

    @field_validator("mealie_base_url", "gemini_base_url")
    @classmethod
    def _validate_urls(cls, value: str, info: ValidationInfo) -> str:
        return validate_http_url(
            value,
            info.field_name or "url",
            strip_trailing_slash=True,
        )

    @field_validator("mealie_api_token")
    @classmethod
    def _validate_api_token(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        strip_non_empty(value.get_secret_value(), info.field_name or "mealie_api_token")
        return value

    @field_validator("gemini_api_key")
    @classmethod
    def _validate_optional_gemini_api_key(
        cls,
        value: SecretStr | None,
        info: ValidationInfo,
    ) -> SecretStr | None:
        if value is None:
            return None
        strip_non_empty(value.get_secret_value(), info.field_name or "gemini_api_key")
        return value

    @field_validator("gemini_fallback_models")
    @classmethod
    def _validate_gemini_fallback_models(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        normalized: list[str] = []
        for item in value:
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @model_validator(mode="after")
    def _validate_provider_requirements(self) -> Self:
        if self.llm_provider is LlmProvider.OLLAMA and self.ollama_base_url is None:
            raise ValueError("ollama_base_url is required when llm_provider is 'ollama'")
        if self.llm_provider is LlmProvider.GEMINI:
            if self.gemini_api_key is None:
                raise ValueError("gemini_api_key is required when llm_provider is 'gemini'")
            if self.llm_fallback_to_ollama and self.ollama_base_url is None:
                raise ValueError(
                    "ollama_base_url is required when llm_provider is 'gemini' "
                    "and llm_fallback_to_ollama is true"
                )
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        ctx = _load_context_var.get()
        options_data = (
            ctx.options_data if ctx is not None else _read_options_json(_DEFAULT_OPTIONS_PATH)
        )
        active_dotenv = _resolve_dotenv_source(settings_cls, ctx, dotenv_settings)

        sources: list[PydanticBaseSettingsSource] = [
            init_settings,
            env_settings,
            _DictSettingsSource(settings_cls, options_data),
        ]
        if active_dotenv is not None:
            sources.append(active_dotenv)
        sources.append(file_secret_settings)
        return tuple(sources)

    @property
    def resolved_session_file(self) -> Path:
        """Return the configured session file path or default inside data_dir."""
        return (
            self.ig_session_file
            if self.ig_session_file is not None
            else self.data_dir / "session.json"
        )

    @property
    def resolved_sqlite_path(self) -> Path:
        """Return the configured SQLite path or default inside data_dir."""
        return self.sqlite_path if self.sqlite_path is not None else self.data_dir / "state.sqlite"

    @property
    def resolved_media_cache_dir(self) -> Path:
        """Return the configured media cache directory or default inside data_dir."""
        return (
            self.media_cache_dir
            if self.media_cache_dir is not None
            else self.data_dir / "media_cache"
        )

    @property
    def resolved_target_language(self) -> str:
        """Return the configured target language, preferring llm_target_language."""
        return (
            self.llm_target_language
            if self.llm_target_language is not None
            else self.ollama_target_language
        )

    def safe_summary(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of settings with secrets redacted."""
        summary = self.model_dump(mode="json")
        summary["mealie_api_token"] = REDACTED_PLACEHOLDER
        if self.gemini_api_key is not None:
            summary["gemini_api_key"] = REDACTED_PLACEHOLDER
        return summary


def load_settings(
    options_path: Path = _DEFAULT_OPTIONS_PATH,
    env_file: Path | None = Path(".env"),
) -> AppSettings:
    """Load and validate application settings from env, options.json, .env, and defaults."""
    options_data = _read_options_json(options_path)
    token = _load_context_var.set(_LoadContext(options_data=options_data, env_file=env_file))
    try:
        return AppSettings()
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration: {exc}") from exc
    finally:
        _load_context_var.reset(token)
