"""Unit tests for secret-redacting logging utilities."""

from __future__ import annotations

import io
import json
import logging

from instagram_to_mealie.logging_utils import (
    REDACTED_PLACEHOLDER,
    SecretRedactingFilter,
    configure_logging,
)


def _make_record(msg: object, args: object = ()) -> logging.LogRecord:
    return logging.LogRecord(
        name="instagram_to_mealie.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,  # type: ignore[arg-type]
        exc_info=None,
    )


class TestSecretRedactingFilter:
    """Tests for SecretRedactingFilter redaction behavior."""

    def test_placeholder_constant(self) -> None:
        assert REDACTED_PLACEHOLDER == "***REDACTED***"

    def test_redacts_registered_secrets_in_msg_and_tuple_args(self) -> None:
        log_filter = SecretRedactingFilter(secrets=["dummy-token-value", "second-secret"])
        record = _make_record(
            "Auth header token=dummy-token-value for %s",
            ("second-secret",),
        )

        assert log_filter.filter(record) is True
        formatted = record.getMessage()
        assert "dummy-token-value" not in formatted
        assert "second-secret" not in formatted
        assert formatted == "Auth header token=***REDACTED*** for ***REDACTED***"

    def test_redacts_secrets_in_dict_args(self) -> None:
        log_filter = SecretRedactingFilter(secrets=["dummy-token-value"])
        record = _make_record(
            "Using %(token)s for %(user)s",
            {"token": "dummy-token-value", "user": "test_user"},
        )

        assert log_filter.filter(record) is True
        formatted = record.getMessage()
        assert "dummy-token-value" not in formatted
        assert formatted == "Using ***REDACTED*** for test_user"

    def test_ignores_empty_and_whitespace_only_secrets(self) -> None:
        log_filter = SecretRedactingFilter(secrets=["", "   ", "\t", "real-dummy-secret"])
        record = _make_record("Hello world with spaces and real-dummy-secret", ())

        assert log_filter.filter(record) is True
        assert record.getMessage() == "Hello world with spaces and ***REDACTED***"

    def test_redacts_bearer_tokens_without_explicit_secret_registration(self) -> None:
        log_filter = SecretRedactingFilter()
        record = _make_record(
            "Request failed Authorization: Bearer unregistered-jwt-token-123 status=%s",
            ("Bearer another-arg-token",),
        )

        assert log_filter.filter(record) is True
        formatted = record.getMessage()
        assert "unregistered-jwt-token-123" not in formatted
        assert "another-arg-token" not in formatted
        assert "Authorization: Bearer ***REDACTED***" in formatted
        assert "status=Bearer ***REDACTED***" in formatted

    def test_handles_non_string_msg_safely(self) -> None:
        log_filter = SecretRedactingFilter(secrets=["dummy-token-value"])
        record = _make_record({"token": "dummy-token-value"}, ())

        assert log_filter.filter(record) is True
        formatted = record.getMessage()
        assert "dummy-token-value" not in formatted
        assert REDACTED_PLACEHOLDER in formatted


class TestConfigureLogging:
    """Tests for configure_logging text/json formatting and handler management."""

    def test_logger_name_propagate_and_idempotent_handler_setup(self) -> None:
        stream1 = io.StringIO()
        logger1 = configure_logging(level="INFO", log_format="text", stream=stream1)
        assert logger1.name == "instagram_to_mealie"
        assert logger1.propagate is False
        assert len(logger1.handlers) == 1

        stream2 = io.StringIO()
        logger2 = configure_logging(
            level="DEBUG",
            log_format="text",
            secrets=["dummy-token-value"],
            stream=stream2,
        )
        assert logger2 is logger1
        assert len(logger2.handlers) == 1

        logger2.debug("Debug line with dummy-token-value")
        assert stream1.getvalue() == ""
        output = stream2.getvalue()
        assert "dummy-token-value" not in output
        assert "***REDACTED***" in output

    def test_level_filtering_suppresses_lower_severity(self) -> None:
        stream = io.StringIO()
        logger = configure_logging(level="WARNING", log_format="text", stream=stream)

        logger.info("info message should not appear")
        logger.warning("warning message should appear")

        output = stream.getvalue()
        assert "info message" not in output
        assert "warning message should appear" in output

    def test_child_logger_records_are_redacted_by_handler_filter(self) -> None:
        stream = io.StringIO()
        configure_logging(
            level="INFO",
            log_format="text",
            secrets=["dummy-token-value"],
            stream=stream,
        )
        child = logging.getLogger("instagram_to_mealie.sources.instagrapi")
        child.info(
            "Fetched with token %s and Authorization: Bearer ephemeral-tok",
            "dummy-token-value",
        )

        output = stream.getvalue()
        assert "dummy-token-value" not in output
        assert "ephemeral-tok" not in output
        assert output.count("***REDACTED***") == 2

    def test_json_format_produces_valid_single_line_json_with_required_keys(self) -> None:
        stream = io.StringIO()
        logger = configure_logging(
            level="INFO",
            log_format="json",
            secrets=["dummy-token-value"],
            stream=stream,
        )

        logger.info("Syncing user %s with %s", "test_user", "dummy-token-value")
        child = logging.getLogger("instagram_to_mealie.worker")
        child.error("Authorization: Bearer raw-bearer-value")

        lines = [line for line in stream.getvalue().splitlines() if line.strip()]
        assert len(lines) == 2

        first = json.loads(lines[0])
        assert {"timestamp", "level", "logger", "message"}.issubset(first.keys())
        assert first["level"] == "INFO"
        assert first["logger"] == "instagram_to_mealie"
        assert "dummy-token-value" not in first["message"]
        assert "test_user" in first["message"]
        assert "***REDACTED***" in first["message"]

        second = json.loads(lines[1])
        assert {"timestamp", "level", "logger", "message"}.issubset(second.keys())
        assert second["level"] == "ERROR"
        assert second["logger"] == "instagram_to_mealie.worker"
        assert "raw-bearer-value" not in second["message"]
        assert "Bearer ***REDACTED***" in second["message"]
