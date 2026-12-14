"""Domain exception hierarchy for instagram-to-mealie."""

from __future__ import annotations


class AppError(Exception):
    """Base exception for all application-specific errors."""


class ConfigError(AppError):
    """Raised when configuration loading or validation fails."""


class SourceError(AppError):
    """Base exception for errors originating from a post source."""


class SourceRateLimitError(SourceError):
    """Raised when the upstream post source rate-limits requests."""


class SourceAuthError(SourceError):
    """Raised when authentication with the upstream post source fails."""


class ExtractorError(AppError):
    """Base exception for recipe extraction errors."""

    def __init__(self, *args: object, status_code: int | None = None) -> None:
        super().__init__(*args)
        self.status_code = status_code


class LlmUnavailableError(ExtractorError):
    """Raised when the remote LLM provider is unreachable or the configured model is missing."""


class OllamaUnavailableError(LlmUnavailableError):
    """Raised when the remote Ollama host is unreachable or the configured model is missing."""


class LlmRateLimitError(ExtractorError):
    """Raised when the remote LLM provider rate-limits requests."""


class ExporterError(AppError):
    """Raised when exporting a recipe to the destination fails."""


class StateError(AppError):
    """Base exception for persistence and state-store errors."""


class PostNotFoundError(StateError):
    """Raised when transitioning or updating a media_id not found in the state store."""
