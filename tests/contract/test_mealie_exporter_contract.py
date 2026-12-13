"""Contract tests for Slice 3 Mealie exporter, Schema.org mapper, and package exports."""

from __future__ import annotations

import inspect
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from instagram_to_mealie.exceptions import AppError, ExporterError
from instagram_to_mealie.exporters.base import RecipeExporter
from instagram_to_mealie.models import ExtractedRecipe, RawPost


def _import_exporter_package() -> Any:
    import instagram_to_mealie.exporters as exporters_pkg

    return exporters_pkg


def _import_mealie_exporter() -> type[Any]:
    from instagram_to_mealie.exporters import MealieRecipeExporter

    return MealieRecipeExporter


def _import_schema_mapper() -> Any:
    from instagram_to_mealie.exporters import build_schema_org_recipe

    return build_schema_org_recipe


def _make_post(*, image_path: Path | None = None) -> RawPost:
    return RawPost(
        media_id="media-contract-001",
        shortcode="SYNTH001",
        url="https://example.com/p/SYNTH001/",
        author="synthetic_chef",
        caption="Warm garlic and herb pasta ready in 20 minutes.",
        image_path=image_path,
        fetched_at=datetime(2026, 2, 14, 18, 30, 0, tzinfo=UTC),
    )


def _make_recipe() -> ExtractedRecipe:
    return ExtractedRecipe(
        title="Garlic Herb Pasta",
        description="Quick weeknight pasta dish.",
        prep_time="PT10M",
        cook_time="PT15M",
        total_time="PT25M",
        servings="2 servings",
        ingredients=["200 g spaghetti", "2 cloves garlic", "2 tbsp olive oil"],
        instructions=["Boil pasta until al dente.", "Toss with sautéed garlic and olive oil."],
        tags=["Pasta", "Quick"],
        source_language="en",
    )


def test_exporters_package_exports_and_all() -> None:
    """instagram_to_mealie.exporters exports the documented public API."""
    exporters_pkg = _import_exporter_package()
    from instagram_to_mealie.exporters.mealie_client import (
        MealieRecipeExporter as DirectMealieRecipeExporter,
    )
    from instagram_to_mealie.exporters.schema_org import (
        build_schema_org_recipe as direct_build_schema_org_recipe,
    )

    expected = {"RecipeExporter", "MealieRecipeExporter", "build_schema_org_recipe"}
    assert expected.issubset(set(exporters_pkg.__all__))
    assert exporters_pkg.RecipeExporter is RecipeExporter
    assert exporters_pkg.MealieRecipeExporter is DirectMealieRecipeExporter
    assert exporters_pkg.build_schema_org_recipe is direct_build_schema_org_recipe


def test_build_schema_org_recipe_signature_contract() -> None:
    """build_schema_org_recipe exposes the documented parameters and defaults."""
    fn = _import_schema_mapper()
    sig = inspect.signature(fn)
    params = sig.parameters

    assert list(params.keys()) == [
        "recipe",
        "source_post",
        "default_tags",
        "include_original_caption",
    ]
    assert params["recipe"].kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.POSITIONAL_ONLY,
    )
    assert params["source_post"].kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.POSITIONAL_ONLY,
    )
    assert params["default_tags"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["default_tags"].default == ()
    assert params["include_original_caption"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["include_original_caption"].default is True

    result = fn(_make_recipe(), _make_post(), default_tags=["instagram"])
    assert isinstance(result, dict)
    assert result["@context"] == "https://schema.org/"
    assert result["@type"] == "Recipe"


def test_mealie_exporter_protocol_and_constructor_signature() -> None:
    """MealieRecipeExporter conforms to RecipeExporter and matches constructor contract."""
    exporter_cls = _import_mealie_exporter()
    sig = inspect.signature(exporter_cls.__init__)
    params = sig.parameters

    assert list(params.keys()) == [
        "self",
        "base_url",
        "api_token",
        "default_tags",
        "include_original_caption",
        "timeout_s",
        "client",
    ]
    assert params["default_tags"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["default_tags"].default == ("instagram",)
    assert params["include_original_caption"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["include_original_caption"].default is True
    assert params["timeout_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["timeout_s"].default == 30.0
    assert params["client"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["client"].default is None

    transport = httpx.MockTransport(lambda request: httpx.Response(201, json="garlic-herb-pasta"))
    with httpx.Client(transport=transport) as client:
        exporter = exporter_cls(
            base_url="https://mealie.example.com/",
            api_token=SecretStr("synthetic-token-abc"),
            client=client,
        )
        assert isinstance(exporter, RecipeExporter)

        proto_sig = inspect.signature(RecipeExporter.export_recipe)
        impl_sig = inspect.signature(exporter_cls.export_recipe)
        assert list(impl_sig.parameters.keys()) == list(proto_sig.parameters.keys())


def test_mealie_exporter_end_to_end_contract_with_image(tmp_path: Path) -> None:
    """End-to-end RecipeExporter flow creates the recipe and uploads its cover image."""
    exporter_cls = _import_mealie_exporter()
    image_file = tmp_path / "cover.jpg"
    image_file.write_bytes(b"\xff\xd8\xff\xe0synthetic-jpeg-bytes")

    observed: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed.append((request.method, str(request.url)))
        if request.method == "POST" and request.url.path == "/api/recipes/create/html-or-json":
            payload = json.loads(request.content.decode("utf-8"))
            assert payload["html"] == ""
            assert payload["includeTags"] is True
            recipe_json = json.loads(payload["data"])
            assert recipe_json["name"] == "Garlic Herb Pasta"
            return httpx.Response(201, json="garlic-herb-pasta")
        if request.method == "PUT" and request.url.path == "/api/recipes/garlic-herb-pasta/image":
            return httpx.Response(200, json={"image": "ok"})
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token="synthetic-token-xyz",
            client=client,
        ) as exporter,
    ):
        slug = exporter.export_recipe(_make_recipe(), _make_post(image_path=image_file))

    assert slug == "garlic-herb-pasta"
    assert observed == [
        ("POST", "https://mealie.example.com/api/recipes/create/html-or-json"),
        ("PUT", "https://mealie.example.com/api/recipes/garlic-herb-pasta/image"),
    ]


def test_exporter_error_contract_and_token_redaction() -> None:
    """ExporterError inherits from AppError and never contains the raw API token."""
    exporter_cls = _import_mealie_exporter()
    assert issubclass(ExporterError, AppError)

    secret_token = "synthetic-secret-token-99999"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Unauthorized for token {secret_token}")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        exporter_cls(
            base_url="https://mealie.example.com",
            api_token=SecretStr(secret_token),
            client=client,
        ) as exporter,
        pytest.raises(ExporterError) as exc_info,
    ):
        exporter.export_recipe(_make_recipe(), _make_post())

    assert secret_token not in str(exc_info.value)
    assert secret_token not in repr(exc_info.value)


def _accepts_sequence_tags(tags: Sequence[str]) -> dict[str, Any]:
    fn = _import_schema_mapper()
    result: dict[str, Any] = fn(_make_recipe(), _make_post(), default_tags=tags)
    return result


def test_schema_mapper_accepts_any_sequence_for_default_tags() -> None:
    """default_tags accepts arbitrary Sequence[str] such as list or tuple."""
    as_list = _accepts_sequence_tags(["instagram", "quick"])
    as_tuple = _accepts_sequence_tags(("instagram", "quick"))
    assert as_list["keywords"] == as_tuple["keywords"]
