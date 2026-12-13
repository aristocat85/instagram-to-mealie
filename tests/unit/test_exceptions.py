"""Unit tests for the application exception hierarchy."""

from __future__ import annotations

import pytest

from instagram_to_mealie.exceptions import (
    AppError,
    ConfigError,
    ExporterError,
    ExtractorError,
    OllamaUnavailableError,
    SourceAuthError,
    SourceError,
    SourceRateLimitError,
)


def test_exception_inheritance_hierarchy() -> None:
    """Every domain exception inherits from the documented parent classes."""
    assert issubclass(AppError, Exception)
    assert issubclass(ConfigError, AppError)
    assert issubclass(SourceError, AppError)
    assert issubclass(SourceRateLimitError, SourceError)
    assert issubclass(SourceRateLimitError, AppError)
    assert issubclass(SourceAuthError, SourceError)
    assert issubclass(SourceAuthError, AppError)
    assert issubclass(ExtractorError, AppError)
    assert issubclass(OllamaUnavailableError, ExtractorError)
    assert issubclass(OllamaUnavailableError, AppError)
    assert issubclass(ExporterError, AppError)


def test_sibling_exceptions_are_disjoint() -> None:
    """Sibling error branches do not inherit from one another."""
    assert not issubclass(ConfigError, SourceError)
    assert not issubclass(ConfigError, ExtractorError)
    assert not issubclass(ConfigError, ExporterError)
    assert not issubclass(SourceRateLimitError, SourceAuthError)
    assert not issubclass(SourceAuthError, SourceRateLimitError)
    assert not issubclass(OllamaUnavailableError, SourceError)
    assert not issubclass(ExporterError, ExtractorError)


@pytest.mark.parametrize(
    "exc_cls",
    [
        AppError,
        ConfigError,
        SourceError,
        SourceRateLimitError,
        SourceAuthError,
        ExtractorError,
        OllamaUnavailableError,
        ExporterError,
    ],
)
def test_exceptions_preserve_message_and_catch_as_app_error(exc_cls: type[AppError]) -> None:
    """All exceptions can be instantiated with a message and caught as AppError."""
    with pytest.raises(AppError) as exc_info:
        raise exc_cls("synthetic failure message")

    assert isinstance(exc_info.value, exc_cls)
    assert str(exc_info.value) == "synthetic failure message"


def test_subclasses_caught_by_intermediate_base() -> None:
    """Specialized exceptions can be caught by their intermediate domain base class."""
    with pytest.raises(SourceError):
        raise SourceRateLimitError("rate limited")

    with pytest.raises(SourceError):
        raise SourceAuthError("auth failed")

    with pytest.raises(ExtractorError):
        raise OllamaUnavailableError("host unreachable")
