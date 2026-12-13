"""Shared Pydantic field validation helpers."""

from __future__ import annotations

from urllib.parse import urlparse


def strip_non_empty(value: str, field_name: str) -> str:
    """Strip surrounding whitespace and reject empty or whitespace-only strings."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty or whitespace-only")
    return cleaned


def validate_http_url(
    value: str,
    field_name: str,
    *,
    strip_trailing_slash: bool = False,
) -> str:
    """Validate that `value` is an HTTP(S) URL with a network location."""
    cleaned = value.strip()
    if strip_trailing_slash:
        cleaned = cleaned.rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{field_name} must be a valid http:// or https:// URL")
    return cleaned
