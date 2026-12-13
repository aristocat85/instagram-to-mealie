"""Unit tests for MealieRecipeExporter."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from email.parser import BytesParser
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from instagram_to_mealie.exceptions import ExporterError
from instagram_to_mealie.exporters.base import RecipeExporter
from instagram_to_mealie.models import ExtractedRecipe, RawPost


def _import_mealie_exporter() -> type[Any]:
    from instagram_to_mealie.exporters.mealie_client import MealieRecipeExporter

    return MealieRecipeExporter


def _import_build_schema_org_recipe() -> Any:
    from instagram_to_mealie.exporters.schema_org import build_schema_org_recipe

    return build_schema_org_recipe


def _make_post(
    *,
    image_path: Path | None = None,
    caption: str = "Cremige Käsespätzle mit Röstzwiebeln.",
) -> RawPost:
    return RawPost(
        media_id="media-mealie-001",
        shortcode="MEALIE01",
        url="https://example.com/p/MEALIE01/",
        author="synthetic_cook",
        caption=caption,
        image_path=image_path,
        fetched_at=datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC),
    )


def _make_recipe() -> ExtractedRecipe:
    return ExtractedRecipe(
        title="Käsespätzle",
        description="Herzhafte Käsespätzle aus der Pfanne.",
        prep_time="PT15M",
        cook_time="PT20M",
        total_time="PT35M",
        servings="4 Portionen",
        ingredients=["400 g Spätzle", "200 g Bergkäse"],
        instructions=["Spätzle kochen.", "Mit Käse in der Pfanne schwenken."],
        tags=["Comfort Food", "Vegetarian"],
        source_language="de",
    )


def _parse_multipart(request: httpx.Request) -> dict[str, dict[str, Any]]:
    content_type = request.headers["content-type"]
    raw_message = (
        b"Content-Type: "
        + content_type.encode("latin-1")
        + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + request.content
    )
    parsed = BytesParser().parsebytes(raw_message)
    parts: dict[str, dict[str, Any]] = {}
    payload = parsed.get_payload()
    assert isinstance(payload, list)
    for part in payload:
        name = part.get_param("name", header="content-disposition")
        assert isinstance(name, str)
        parts[name] = {
            "filename": part.get_filename(),
            "content_type": part.get_content_type(),
            "payload": part.get_payload(decode=True),
        }
    return parts


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "mealie.example.com",
        "ftp://mealie.example.com",
        "file:///tmp/mealie",
        "https://",
        "http://",
    ],
)
def test_init_rejects_invalid_base_url(bad_url: str) -> None:
    """Constructor rejects invalid or non-HTTP(S) base URLs."""
    exporter_cls = _import_mealie_exporter()
    with pytest.raises(ValueError):
        exporter_cls(base_url=bad_url, api_token="synthetic-token")


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "   ",
        "\t\n",
        SecretStr(""),
        SecretStr("   "),
    ],
)
def test_init_rejects_empty_api_token(bad_token: SecretStr | str) -> None:
    """Constructor rejects empty or whitespace-only API tokens."""
    exporter_cls = _import_mealie_exporter()
    with pytest.raises(ValueError):
        exporter_cls(base_url="https://mealie.example.com", api_token=bad_token)


@pytest.mark.parametrize("bad_timeout", [0, 0.0, -0.1, -30.0])
def test_init_rejects_non_positive_timeout(bad_timeout: float) -> None:
    """Constructor rejects timeout_s <= 0."""
    exporter_cls = _import_mealie_exporter()
    with pytest.raises(ValueError):
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            timeout_s=bad_timeout,
        )


def test_context_manager_closes_owned_client_and_is_idempotent() -> None:
    """Internally created httpx.Client is closed on __exit__ and close() is idempotent."""
    exporter_cls = _import_mealie_exporter()
    exporter = exporter_cls(
        base_url="https://mealie.example.com/",
        api_token="synthetic-token",
        timeout_s=12.5,
    )
    assert isinstance(exporter, RecipeExporter)

    with exporter as entered:
        assert entered is exporter

    # Subsequent close() calls remain safe and idempotent; internal client is closed if exposed.
    exporter.close()
    internal_client = getattr(exporter, "_client", None)
    if isinstance(internal_client, httpx.Client):
        assert internal_client.is_closed


def test_context_manager_does_not_close_injected_client() -> None:
    """Externally injected httpx.Client stays open after close() and __exit__()."""
    exporter_cls = _import_mealie_exporter()
    transport = httpx.MockTransport(lambda request: httpx.Response(201, json="slug"))
    injected = httpx.Client(transport=transport)

    try:
        with exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=injected,
        ) as exporter:
            assert not injected.is_closed
            exporter.close()
            assert not injected.is_closed
        assert not injected.is_closed
    finally:
        injected.close()


@pytest.mark.parametrize(
    ("raw_base_url", "expected_endpoint"),
    [
        ("https://mealie.example.com", "https://mealie.example.com/api/recipes/create/html-or-json"),
        (
            "  https://mealie.example.com///  ",
            "https://mealie.example.com/api/recipes/create/html-or-json",
        ),
        (
            "http://mealie.example.com:9000/subpath/",
            "http://mealie.example.com:9000/subpath/api/recipes/create/html-or-json",
        ),
    ],
)
@pytest.mark.parametrize(
    "token_input",
    ["  synthetic-token-str  ", SecretStr("  synthetic-token-secret  ")],
)
def test_export_recipe_posts_expected_headers_url_and_schema_payload(
    raw_base_url: str,
    expected_endpoint: str,
    token_input: SecretStr | str,
) -> None:
    """POST create request sends normalized URL, Bearer token, and Schema.org JSON string."""
    exporter_cls = _import_mealie_exporter()
    build_schema_org_recipe = _import_build_schema_org_recipe()

    expected_token = (
        token_input.get_secret_value().strip()
        if isinstance(token_input, SecretStr)
        else token_input.strip()
    )
    recipe = _make_recipe()
    post = _make_post(image_path=None)

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(201, json="kaesespaetzle")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url=raw_base_url,
            api_token=token_input,
            default_tags=("instagram", "german"),
            include_original_caption=False,
            client=client,
        ) as exporter,
    ):
        slug = exporter.export_recipe(recipe, post)

    assert slug == "kaesespaetzle"
    assert len(captured) == 1

    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == expected_endpoint
    assert req.headers["authorization"] == f"Bearer {expected_token}"
    assert req.headers["accept"] == "application/json"

    raw_body = req.content.decode("utf-8")
    body = json.loads(raw_body)
    assert body["html"] == ""
    assert body["includeTags"] is True
    assert isinstance(body["data"], str)
    # ensure_ascii=False preserves non-ASCII characters unescaped inside JSON string
    assert "Käsespätzle" in body["data"]
    assert "\\u00e4" not in body["data"].lower()

    expected_schema = build_schema_org_recipe(
        recipe,
        post,
        default_tags=("instagram", "german"),
        include_original_caption=False,
    )
    assert json.loads(body["data"]) == expected_schema


@pytest.mark.parametrize(
    ("status_code", "response_json", "expected_slug"),
    [
        (201, "spaghetti-aglio", "spaghetti-aglio"),
        (200, "  spaghetti-aglio  ", "spaghetti-aglio"),
        (201, {"slug": "spaghetti-aglio", "id": "rec-1"}, "spaghetti-aglio"),
        (200, {"slug": "  spaghetti-aglio  "}, "spaghetti-aglio"),
    ],
)
def test_export_recipe_parses_string_and_dict_slug_responses(
    status_code: int,
    response_json: Any,
    expected_slug: str,
) -> None:
    """Accepts 2xx string or dict{slug} responses and strips surrounding whitespace."""
    exporter_cls = _import_mealie_exporter()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status_code, json=response_json)
    )

    with (
        httpx.Client(transport=transport) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
    ):
        slug = exporter.export_recipe(_make_recipe(), _make_post())

    assert slug == expected_slug


@pytest.mark.parametrize(
    "invalid_payload",
    [
        "",
        "   ",
        {},
        {"id": "rec-1"},
        {"slug": ""},
        {"slug": "   "},
        {"slug": None},
        {"slug": 123},
        {"slug": ["a"]},
        123,
        ["slug"],
        None,
        True,
    ],
)
def test_export_recipe_raises_exporter_error_on_invalid_slug_payload(
    invalid_payload: Any,
) -> None:
    """Raises ExporterError when create response JSON does not yield a non-empty slug."""
    exporter_cls = _import_mealie_exporter()
    transport = httpx.MockTransport(lambda request: httpx.Response(201, json=invalid_payload))

    with (
        httpx.Client(transport=transport) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post())


def test_export_recipe_raises_exporter_error_on_malformed_json() -> None:
    """Raises ExporterError when create endpoint returns invalid JSON."""
    exporter_cls = _import_mealie_exporter()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(201, content=b"{not-valid-json")
    )

    with (
        httpx.Client(transport=transport) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post())


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422, 500, 502, 503])
def test_export_recipe_raises_exporter_error_on_create_http_error(status_code: int) -> None:
    """Raises ExporterError on non-2xx HTTP status from create endpoint."""
    exporter_cls = _import_mealie_exporter()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status_code, json={"detail": "error"})
    )

    with (
        httpx.Client(transport=transport) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post())


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda req: httpx.ConnectError("connection refused", request=req),
        lambda req: httpx.ReadTimeout("read timed out", request=req),
        lambda req: httpx.RequestError("generic transport failure", request=req),
    ],
)
def test_export_recipe_raises_exporter_error_on_create_network_error(
    exc_factory: Any,
) -> None:
    """Wraps httpx.HTTPError during recipe creation into ExporterError."""
    exporter_cls = _import_mealie_exporter()

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post())


@pytest.mark.parametrize(
    ("filename", "expected_extension", "expected_mime"),
    [
        ("cover.jpg", "jpg", "image/jpeg"),
        ("cover.jpeg", "jpg", "image/jpeg"),
        ("COVER.JPEG", "jpg", "image/jpeg"),
        ("cover.png", "png", "image/png"),
        ("COVER.PNG", "png", "image/png"),
        ("cover.webp", "webp", "image/webp"),
        ("cover", "jpg", "image/jpeg"),
        ("cover.gif", "gif", "application/octet-stream"),
    ],
)
def test_export_recipe_uploads_cover_image_with_expected_multipart_fields(
    tmp_path: Path,
    filename: str,
    expected_extension: str,
    expected_mime: str,
) -> None:
    """PUT /api/recipes/{slug}/image uploads multipart image and normalized extension."""
    exporter_cls = _import_mealie_exporter()
    image_path = tmp_path / filename
    image_bytes = b"\x89PNG\r\n\x1a\nsynthetic-image-payload"
    image_path.write_bytes(image_bytes)

    put_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json="kaesespaetzle")
        if request.method == "PUT":
            put_requests.append(request)
            return httpx.Response(200, json={"image": "uploaded"})
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com/",
            api_token="synthetic-token-img",
            client=client,
        ) as exporter,
    ):
        slug = exporter.export_recipe(_make_recipe(), _make_post(image_path=image_path))

    assert slug == "kaesespaetzle"
    assert len(put_requests) == 1

    req = put_requests[0]
    assert str(req.url) == "https://mealie.example.com/api/recipes/kaesespaetzle/image"
    assert req.headers["authorization"] == "Bearer synthetic-token-img"
    assert req.headers["accept"] == "application/json"
    assert req.headers["content-type"].startswith("multipart/form-data; boundary=")

    parts = _parse_multipart(req)
    assert set(parts.keys()) == {"image", "extension"}
    assert parts["extension"]["payload"] == expected_extension.encode("utf-8")
    assert parts["image"]["filename"] == filename
    assert parts["image"]["content_type"] == expected_mime
    assert parts["image"]["payload"] == image_bytes


def test_export_recipe_skips_image_upload_when_image_path_is_none() -> None:
    """Does not send PUT image request when source_post.image_path is None."""
    exporter_cls = _import_mealie_exporter()
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(201, json="kaesespaetzle")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
    ):
        slug = exporter.export_recipe(_make_recipe(), _make_post(image_path=None))

    assert slug == "kaesespaetzle"
    assert methods == ["POST"]


def test_export_recipe_raises_exporter_error_when_image_file_missing(tmp_path: Path) -> None:
    """Raises ExporterError when image_path does not exist and avoids sending PUT."""
    exporter_cls = _import_mealie_exporter()
    missing_path = tmp_path / "does-not-exist.jpg"
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(201, json="kaesespaetzle")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post(image_path=missing_path))

    assert "PUT" not in methods


def test_export_recipe_raises_exporter_error_when_image_path_is_directory(tmp_path: Path) -> None:
    """Raises ExporterError when image_path points to a directory instead of a file."""
    exporter_cls = _import_mealie_exporter()
    dir_path = tmp_path / "not-a-file"
    dir_path.mkdir()
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(201, json="kaesespaetzle")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post(image_path=dir_path))

    assert "PUT" not in methods


@pytest.mark.parametrize("put_status", [400, 401, 413, 500])
def test_export_recipe_raises_exporter_error_on_image_upload_http_failure(
    tmp_path: Path,
    put_status: int,
) -> None:
    """Raises ExporterError when PUT /api/recipes/{slug}/image returns non-2xx."""
    exporter_cls = _import_mealie_exporter()
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"synthetic-jpg")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json="kaesespaetzle")
        return httpx.Response(put_status, json={"detail": "upload failed"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post(image_path=image_path))


def test_export_recipe_raises_exporter_error_on_image_upload_network_error(
    tmp_path: Path,
) -> None:
    """Wraps httpx.HTTPError during image upload into ExporterError."""
    exporter_cls = _import_mealie_exporter()
    image_path = tmp_path / "cover.png"
    image_path.write_bytes(b"synthetic-png")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json="kaesespaetzle")
        raise httpx.ReadTimeout("upload timed out", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token",
            client=client,
        ) as exporter,
        pytest.raises(ExporterError),
    ):
        exporter.export_recipe(_make_recipe(), _make_post(image_path=image_path))


@pytest.mark.parametrize(
    "scenario",
    [
        "post_http_body",
        "post_network_error",
        "post_invalid_json",
        "put_http_body",
        "put_network_error",
    ],
)
def test_api_token_is_never_leaked_in_exporter_error(tmp_path: Path, scenario: str) -> None:
    """api_token never appears in ExporterError message or repr across failure modes."""
    exporter_cls = _import_mealie_exporter()
    secret_token = "synthetic-ultra-secret-token-777"
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"synthetic-jpg")

    def handler(request: httpx.Request) -> httpx.Response:
        if scenario == "post_http_body":
            return httpx.Response(401, text=f"Bad Bearer {secret_token}")
        if scenario == "post_network_error":
            raise httpx.ConnectError(f"Failed auth with {secret_token}", request=request)
        if scenario == "post_invalid_json":
            return httpx.Response(201, content=f"not-json-{secret_token}".encode())
        if request.method == "POST":
            return httpx.Response(201, json="kaesespaetzle")
        if scenario == "put_http_body":
            return httpx.Response(500, text=f"Upload rejected for {secret_token}")
        raise httpx.ReadTimeout(f"Timeout carrying {secret_token}", request=request)

    post = _make_post(image_path=image_path if scenario.startswith("put_") else None)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token=SecretStr(secret_token),
            client=client,
        ) as exporter,
        pytest.raises(ExporterError) as exc_info,
    ):
        exporter.export_recipe(_make_recipe(), post)

    assert secret_token not in str(exc_info.value)
    assert secret_token not in repr(exc_info.value)
