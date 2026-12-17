"""Domain enums and Pydantic models for instagram-to-mealie."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from instagram_to_mealie._validation import (
    normalize_optional_str,
    strip_non_empty,
    validate_http_url,
)


class PostStatus(StrEnum):
    """Lifecycle status of an ingested Instagram post."""

    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    PROCESSED = "PROCESSED"
    SKIPPED_NO_RECIPE = "SKIPPED_NO_RECIPE"
    FAILED = "FAILED"
    FAILED_PERMANENT = "FAILED_PERMANENT"


class PipelineMode(StrEnum):
    """Recipe extraction pipeline strategy."""

    TWO_STEP = "two_step"
    ONE_STEP = "one_step"


class LlmProvider(StrEnum):
    """Supported LLM extraction provider backends."""

    OLLAMA = "ollama"
    GEMINI = "gemini"


class PostSortField(StrEnum):
    """Supported sort columns for querying stored posts."""

    FETCHED_AT = "fetched_at"
    UPDATED_AT = "updated_at"
    STATUS = "status"
    AUTHOR = "author"
    RETRY_COUNT = "retry_count"


class SortOrder(StrEnum):
    """Sort direction for post queries."""

    ASC = "asc"
    DESC = "desc"


class RawPost(BaseModel):
    """Raw post fetched from an upstream source before persistence or extraction."""

    media_id: str
    shortcode: str
    url: str
    author: str
    caption: str = ""
    image_path: Path | None = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("media_id", "shortcode", "author")
    @classmethod
    def _validate_non_empty_strings(cls, value: str, info: ValidationInfo) -> str:
        return strip_non_empty(value, info.field_name or "field")

    @field_validator("url")
    @classmethod
    def _validate_http_url(cls, value: str, info: ValidationInfo) -> str:
        return validate_http_url(value, info.field_name or "url")


class BackfillChunkResult(BaseModel):
    """Result of fetching a single paginated backfill chunk from an upstream source."""

    posts: list[RawPost] = Field(default_factory=list)
    next_cursor: str | None = None

    @field_validator("next_cursor")
    @classmethod
    def _normalize_next_cursor(cls, value: str | None) -> str | None:
        return normalize_optional_str(value)


class BackfillState(BaseModel):
    """Persisted cursor and completion state for collection backfill."""

    cursor: str | None = None
    completed: bool = False
    updated_at: datetime | None = None

    @field_validator("cursor")
    @classmethod
    def _normalize_cursor(cls, value: str | None) -> str | None:
        return normalize_optional_str(value)


class StoredPost(BaseModel):
    """Persisted post representation managed by the state store."""

    media_id: str
    shortcode: str
    url: str
    author: str
    caption: str = ""
    image_path: Path | None = None
    status: PostStatus
    retry_count: int = Field(default=0, ge=0)
    last_error: str | None = None
    mealie_slug: str | None = None
    fetched_at: datetime
    updated_at: datetime
    next_retry_at: datetime | None = None


class ExtractionClassification(BaseModel):
    """Structured output schema produced during Step 1 recipe classification."""

    is_recipe: bool
    language: str = "unknown"
    reason: str | None = None
    title: str | None = None
    description: str | None = None
    prep_time: str | None = None
    cook_time: str | None = None
    total_time: str | None = None
    servings: str | None = None
    ingredients: list[str] = Field(default_factory=list)
    instructions: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class RecipeTranslation(BaseModel):
    """Structured output schema produced during Step 2 recipe translation."""

    title: str
    description: str | None = None
    prep_time: str | None = None
    cook_time: str | None = None
    total_time: str | None = None
    servings: str | None = None
    ingredients: list[str] = Field(default_factory=list)
    instructions: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class ExtractedRecipe(BaseModel):
    """Final validated recipe model passed to the Mealie exporter."""

    title: str
    description: str | None = None
    prep_time: str | None = None
    cook_time: str | None = None
    total_time: str | None = None
    servings: str | None = None
    ingredients: list[str] = Field(min_length=1)
    instructions: list[str] = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    source_language: str = "unknown"

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str, info: ValidationInfo) -> str:
        return strip_non_empty(value, info.field_name or "title")

    @field_validator("ingredients", "instructions")
    @classmethod
    def _validate_non_empty_items(cls, value: list[str], info: ValidationInfo) -> list[str]:
        field_name = info.field_name or "items"
        cleaned = [item.strip() for item in value]
        if not cleaned or any(not item for item in cleaned):
            raise ValueError(f"{field_name} must contain at least one non-empty item")
        return cleaned
