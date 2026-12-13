"""Mealie REST API exporter implementing RecipeExporter."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from instagram_to_mealie._validation import strip_non_empty, validate_http_url
from instagram_to_mealie.exceptions import ExporterError
from instagram_to_mealie.exporters.schema_org import build_schema_org_recipe
from instagram_to_mealie.logging_utils import redact_secrets
from instagram_to_mealie.models import ExtractedRecipe, RawPost

_IMAGE_MIME_TYPES: dict[str, str] = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}


def _resolve_image_metadata(image_path: Path) -> tuple[str, str]:
    """Return normalized (extension, mime_type) for a cover image path."""
    suffix = image_path.suffix.lstrip(".").lower()
    extension = "jpg" if not suffix or suffix == "jpeg" else suffix
    mime_type = _IMAGE_MIME_TYPES.get(extension, "application/octet-stream")
    return extension, mime_type


def _extract_slug(payload: Any) -> str:
    """Extract and validate a non-empty recipe slug from Mealie create response JSON."""
    raw_slug = payload.get("slug") if isinstance(payload, dict) else payload
    if isinstance(raw_slug, str):
        slug = raw_slug.strip()
        if slug:
            return slug
    raise ExporterError("Mealie create recipe response did not contain a valid recipe slug")


class MealieRecipeExporter:
    """HTTP exporter that creates recipes and uploads cover images to Mealie."""

    def __init__(
        self,
        base_url: str,
        api_token: SecretStr | str,
        *,
        default_tags: Sequence[str] = ("instagram",),
        include_original_caption: bool = True,
        timeout_s: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        """Initialize the Mealie exporter and validate connection configuration."""
        self._base_url = validate_http_url(base_url, "base_url", strip_trailing_slash=True)
        raw_token = api_token.get_secret_value() if isinstance(api_token, SecretStr) else api_token
        self._api_token = SecretStr(strip_non_empty(raw_token, "api_token"))

        if math.isnan(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be greater than 0")

        self._default_tags = tuple(default_tags)
        self._include_original_caption = include_original_caption
        self._owns_client = client is None
        self._client: httpx.Client = (
            client if client is not None else httpx.Client(timeout=timeout_s)
        )

    def _auth_headers(self) -> dict[str, str]:
        # Omit Content-Type so httpx sets JSON or multipart boundaries per request automatically.
        return {
            "Authorization": f"Bearer {self._api_token.get_secret_value()}",
            "Accept": "application/json",
        }

    def _redact(self, text: str) -> str:
        return redact_secrets(text, (self._api_token.get_secret_value(),))

    def _safe_response_text(self, response: httpx.Response) -> str:
        """Decode an HTTP response body safely for error messages without leaking secrets."""
        try:
            text = response.text
        except (UnicodeDecodeError, LookupError, httpx.HTTPError):
            # Fall back to lossy UTF-8 decoding when servers emit malformed bytes or charsets.
            try:
                raw = response.content
            except httpx.HTTPError:
                return "<unreadable response body>"
            text = raw.decode("utf-8", errors="replace")
        return self._redact(text)

    def _request(
        self,
        method: str,
        path: str,
        *,
        action: str,
        **request_kwargs: Any,
    ) -> httpx.Response:
        """Send an authenticated request to Mealie and verify a 2xx response."""
        # Guard explicitly because httpx raises a raw RuntimeError if called after close().
        if self._client.is_closed:
            raise ExporterError(self._redact(f"Cannot {action}: HTTP client is already closed"))

        url = f"{self._base_url}{path}"
        try:
            response = self._client.request(
                method,
                url,
                headers=self._auth_headers(),
                **request_kwargs,
            )
        except httpx.HTTPError as exc:
            raise ExporterError(self._redact(f"Failed to {action}: {exc}")) from None

        if not response.is_success:
            body = self._safe_response_text(response)
            raise ExporterError(
                self._redact(f"Mealie {action} failed with HTTP {response.status_code}: {body}")
            )
        return response

    def _read_cover_image(self, image_path: Path) -> tuple[bytes, str, str]:
        """Validate, read, and classify a local cover image file for upload."""
        try:
            if not image_path.exists():
                raise ExporterError(self._redact(f"Cover image file does not exist: {image_path}"))
            if not image_path.is_file():
                raise ExporterError(self._redact(f"Cover image path is not a file: {image_path}"))
            file_bytes = image_path.read_bytes()
        except OSError as exc:
            raise ExporterError(
                self._redact(f"Failed to read cover image file {image_path}: {exc}")
            ) from None

        extension, mime_type = _resolve_image_metadata(image_path)
        return file_bytes, extension, mime_type

    def close(self) -> None:
        """Close the underlying httpx.Client if this exporter created it."""
        if self._owns_client and not self._client.is_closed:
            self._client.close()

    def __enter__(self) -> Self:
        """Enter runtime context and return this exporter."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit runtime context and close owned HTTP resources."""
        self.close()

    def _create_recipe(self, schema_org_dict: dict[str, Any]) -> str:
        body = {
            "html": "",
            "includeTags": True,
            "data": json.dumps(schema_org_dict, ensure_ascii=False),
        }
        response = self._request(
            "POST",
            "/api/recipes/create/html-or-json",
            action="create recipe",
            json=body,
        )
        try:
            response_json: Any = response.json()
        except ValueError as exc:
            raise ExporterError(
                self._redact(f"Mealie create recipe returned invalid JSON: {exc}")
            ) from None

        return _extract_slug(response_json)

    def _upload_cover_image(self, slug: str, image_path: Path) -> None:
        file_bytes, extension, mime_type = self._read_cover_image(image_path)
        encoded_slug = quote(slug, safe="")
        self._request(
            "PUT",
            f"/api/recipes/{encoded_slug}/image",
            action=f"upload cover image for recipe '{slug}'",
            files={"image": (image_path.name, file_bytes, mime_type)},
            data={"extension": extension},
        )

    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        """Create a recipe in Mealie and optionally upload its cover image."""
        schema_org_dict = build_schema_org_recipe(
            recipe,
            source_post,
            default_tags=self._default_tags,
            include_original_caption=self._include_original_caption,
        )
        slug = self._create_recipe(schema_org_dict)

        if source_post.image_path is not None:
            self._upload_cover_image(slug, source_post.image_path)

        return slug
