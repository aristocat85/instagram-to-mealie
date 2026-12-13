"""Unit tests for domain enums and Pydantic models."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

import pytest
from pydantic import ValidationError

from instagram_to_mealie.models import (
    ExtractedRecipe,
    ExtractionClassification,
    PipelineMode,
    PostStatus,
    RawPost,
    StoredPost,
)


class TestEnums:
    """Tests for PostStatus and PipelineMode StrEnums."""

    def test_post_status_values(self) -> None:
        assert issubclass(PostStatus, StrEnum)
        assert {member.value for member in PostStatus} == {
            "PENDING",
            "PROCESSING",
            "PROCESSED",
            "SKIPPED_NO_RECIPE",
            "FAILED",
            "FAILED_PERMANENT",
        }
        assert PostStatus.PENDING == "PENDING"
        assert str(PostStatus.FAILED_PERMANENT) == "FAILED_PERMANENT"

    def test_pipeline_mode_values(self) -> None:
        assert issubclass(PipelineMode, StrEnum)
        assert {member.value for member in PipelineMode} == {"two_step", "one_step"}
        assert PipelineMode.TWO_STEP == "two_step"
        assert PipelineMode.ONE_STEP == "one_step"


class TestRawPost:
    """Tests for RawPost validation and defaults."""

    def test_valid_minimal_raw_post_and_defaults(self) -> None:
        before = datetime.now(UTC)
        post = RawPost(
            media_id="  123456789  ",
            shortcode="  CAbCdEf123  ",
            url="https://www.instagram.com/p/CAbCdEf123/",
            author="  test_chef  ",
        )
        after = datetime.now(UTC)

        assert post.media_id == "123456789"
        assert post.shortcode == "CAbCdEf123"
        assert post.url == "https://www.instagram.com/p/CAbCdEf123/"
        assert post.author == "test_chef"
        assert post.caption == ""
        assert post.image_path is None
        assert isinstance(post.fetched_at, datetime)
        assert post.fetched_at.tzinfo is not None
        assert before - timedelta(seconds=1) <= post.fetched_at <= after + timedelta(seconds=1)

    def test_raw_post_accepts_http_url_and_image_path(self, tmp_path: Path) -> None:
        img = tmp_path / "post.jpg"
        post = RawPost(
            media_id="987",
            shortcode="XYZ",
            url="http://localhost:8080/p/XYZ",
            author="test_user",
            caption="Simple pasta recipe",
            image_path=img,
        )
        assert post.image_path == img
        assert post.caption == "Simple pasta recipe"

    @pytest.mark.parametrize("field_name", ["media_id", "shortcode", "author"])
    @pytest.mark.parametrize("bad_value", ["", "   ", "\t\n"])
    def test_raw_post_rejects_empty_or_whitespace_strings(
        self, field_name: str, bad_value: str
    ) -> None:
        payload: dict[str, object] = {
            "media_id": "12345",
            "shortcode": "ABC",
            "url": "https://example.com/p/ABC",
            "author": "test_user",
        }
        payload[field_name] = bad_value
        with pytest.raises(ValidationError):
            RawPost(**payload)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "ftp://instagram.com/p/ABC",
            "instagram.com/p/ABC",
            "/p/ABC",
        ],
    )
    def test_raw_post_rejects_invalid_url(self, bad_url: str) -> None:
        with pytest.raises(ValidationError):
            RawPost(
                media_id="12345",
                shortcode="ABC",
                url=bad_url,
                author="test_user",
            )


class TestStoredPost:
    """Tests for StoredPost fields and constraints."""

    def test_valid_stored_post_defaults(self) -> None:
        now = datetime.now(UTC)
        stored = StoredPost(
            media_id="111",
            shortcode="SC111",
            url="https://example.com/p/SC111",
            author="test_user",
            status=PostStatus.PENDING,
            fetched_at=now,
            updated_at=now,
        )
        assert stored.caption == ""
        assert stored.image_path is None
        assert stored.status is PostStatus.PENDING
        assert stored.retry_count == 0
        assert stored.last_error is None
        assert stored.mealie_slug is None
        assert stored.next_retry_at is None

    def test_stored_post_accepts_full_fields_and_string_status(self, tmp_path: Path) -> None:
        now = datetime.now(UTC)
        retry_at = now + timedelta(minutes=30)
        stored = StoredPost(
            media_id="222",
            shortcode="SC222",
            url="https://example.com/p/SC222",
            author="test_user",
            caption="Tomato soup",
            image_path=tmp_path / "soup.jpg",
            status="FAILED",  # type: ignore[arg-type]
            retry_count=2,
            last_error="Timeout connecting to Ollama",
            mealie_slug="tomato-soup",
            fetched_at=now,
            updated_at=now,
            next_retry_at=retry_at,
        )
        assert stored.status is PostStatus.FAILED
        assert stored.retry_count == 2
        assert stored.mealie_slug == "tomato-soup"
        assert stored.next_retry_at == retry_at

    def test_stored_post_rejects_negative_retry_count(self) -> None:
        now = datetime.now(UTC)
        with pytest.raises(ValidationError):
            StoredPost(
                media_id="333",
                shortcode="SC333",
                url="https://example.com/p/SC333",
                author="test_user",
                status=PostStatus.PENDING,
                retry_count=-1,
                fetched_at=now,
                updated_at=now,
            )

    def test_stored_post_rejects_unknown_status(self) -> None:
        now = datetime.now(UTC)
        with pytest.raises(ValidationError):
            StoredPost(
                media_id="444",
                shortcode="SC444",
                url="https://example.com/p/SC444",
                author="test_user",
                status="NOT_A_STATUS",  # type: ignore[arg-type]
                fetched_at=now,
                updated_at=now,
            )


class TestExtractionClassification:
    """Tests for ExtractionClassification structured output model."""

    def test_non_recipe_defaults_and_list_isolation(self) -> None:
        first = ExtractionClassification(is_recipe=False, reason="Travel photo")
        second = ExtractionClassification(is_recipe=False)

        assert first.is_recipe is False
        assert first.language == "unknown"
        assert first.reason == "Travel photo"
        assert first.title is None
        assert first.ingredients == []
        assert first.instructions == []
        assert first.tags == []

        first.ingredients.append("salt")
        first.instructions.append("stir")
        first.tags.append("soup")
        assert second.ingredients == []
        assert second.instructions == []
        assert second.tags == []

    def test_json_roundtrip(self) -> None:
        raw_json = (
            '{"is_recipe": true, "language": "en", "title": "Pancakes", '
            '"ingredients": ["200g flour", "2 eggs"], '
            '"instructions": ["Mix", "Fry"], "tags": ["breakfast"]}'
        )
        parsed = ExtractionClassification.model_validate_json(raw_json)
        assert parsed.is_recipe is True
        assert parsed.language == "en"
        assert parsed.title == "Pancakes"
        assert parsed.ingredients == ["200g flour", "2 eggs"]
        assert parsed.instructions == ["Mix", "Fry"]
        assert parsed.tags == ["breakfast"]


class TestExtractedRecipe:
    """Tests for ExtractedRecipe validation."""

    def test_valid_extracted_recipe_and_defaults(self) -> None:
        recipe = ExtractedRecipe(
            title="  Linsensuppe  ",
            ingredients=["200g rote Linsen", "1L Gemuesebruehe"],
            instructions=["Linsen waschen", "20 Minuten kochen"],
        )
        assert recipe.title == "Linsensuppe"
        assert recipe.description is None
        assert recipe.prep_time is None
        assert recipe.cook_time is None
        assert recipe.total_time is None
        assert recipe.servings is None
        assert recipe.tags == []
        assert recipe.source_language == "unknown"

    def test_extracted_recipe_mutable_tags_isolated(self) -> None:
        r1 = ExtractedRecipe(
            title="Dish 1",
            ingredients=["1 egg"],
            instructions=["Boil"],
        )
        r2 = ExtractedRecipe(
            title="Dish 2",
            ingredients=["1 potato"],
            instructions=["Bake"],
        )
        r1.tags.append("quick")
        assert r2.tags == []

    @pytest.mark.parametrize("bad_title", ["", "   ", "\n\t"])
    def test_extracted_recipe_rejects_empty_title(self, bad_title: str) -> None:
        with pytest.raises(ValidationError):
            ExtractedRecipe(
                title=bad_title,
                ingredients=["1 egg"],
                instructions=["Cook"],
            )

    @pytest.mark.parametrize("bad_list", [[], [""], ["   "], ["", "  \t "]])
    def test_extracted_recipe_rejects_empty_ingredients(self, bad_list: list[str]) -> None:
        with pytest.raises(ValidationError):
            ExtractedRecipe(
                title="Toast",
                ingredients=bad_list,
                instructions=["Toast bread"],
            )

    @pytest.mark.parametrize("bad_list", [[], [""], ["   "], ["", "  \t "]])
    def test_extracted_recipe_rejects_empty_instructions(self, bad_list: list[str]) -> None:
        with pytest.raises(ValidationError):
            ExtractedRecipe(
                title="Toast",
                ingredients=["2 slices bread"],
                instructions=bad_list,
            )
