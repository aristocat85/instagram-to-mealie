"""Secret-redacting logging filter and structured logger configuration."""

from __future__ import annotations

import json
import logging
import re
import traceback
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal, TextIO

REDACTED_PLACEHOLDER = "***REDACTED***"

_BEARER_PATTERN = re.compile(r"(Bearer\s+)(\S+)", re.IGNORECASE)


def _normalize_secrets(secrets: Iterable[str]) -> tuple[str, ...]:
    unique_secrets = {secret for secret in secrets if secret and secret.strip()}
    # Match longest secrets first so shorter substrings do not leave partial tokens behind.
    return tuple(sorted(unique_secrets, key=len, reverse=True))


def _apply_redaction(text: str, sorted_secrets: Iterable[str]) -> str:
    redacted = text
    for secret in sorted_secrets:
        redacted = redacted.replace(secret, REDACTED_PLACEHOLDER)
    return _BEARER_PATTERN.sub(rf"\g<1>{REDACTED_PLACEHOLDER}", redacted)


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Replace explicit secrets and Bearer tokens in `text` with `REDACTED_PLACEHOLDER`."""
    return _apply_redaction(text, _normalize_secrets(secrets))


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts registered secrets and Bearer tokens from log records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = _normalize_secrets(secrets)

    def _redact_text(self, text: str) -> str:
        return _apply_redaction(text, self._secrets)

    def _redact_arg(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redact_text(value)
        if isinstance(value, Exception):
            return self._redact_text(str(value))
        return value

    def _redact_args(self, args: Any) -> Any:
        if isinstance(args, dict):
            return {key: self._redact_arg(val) for key, val in args.items()}
        if isinstance(args, tuple):
            return tuple(self._redact_arg(val) for val in args)
        return args

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact secrets from message, args, and exception info in place."""
        try:
            formatted = record.getMessage()
        except Exception:
            # Never crash logging if msg/args formatting fails; redact raw values defensively.
            record.msg = self._redact_text(str(record.msg))
            record.args = self._redact_args(record.args)
        else:
            record.msg = self._redact_text(formatted)
            record.args = None

        if record.exc_info and not record.exc_text:
            # Pre-render exc_text before formatters run so tracebacks are redacted too.
            record.exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
        if record.exc_text:
            record.exc_text = self._redact_text(record.exc_text)
        return True


class _JsonFormatter(logging.Formatter):
    """Single-line JSON log formatter."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info is not None:
            payload["exc_info"] = record.exc_text or self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(
    level: str = "INFO",
    log_format: Literal["text", "json"] = "text",
    secrets: Iterable[str] = (),
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure and return the application root logger with secret redaction."""
    logger = logging.getLogger("instagram_to_mealie")
    logger.setLevel(level.upper())
    logger.propagate = False
    logger.handlers.clear()

    handler: logging.StreamHandler[TextIO] = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactingFilter(secrets=secrets))

    if log_format == "json":
        formatter: logging.Formatter = _JsonFormatter()
    else:
        formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger
