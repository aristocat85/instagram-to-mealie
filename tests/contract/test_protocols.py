"""Contract tests for runtime_checkable Protocol interfaces."""

from __future__ import annotations

import inspect
from datetime import datetime
from typing import Protocol

from instagram_to_mealie.exporters.base import RecipeExporter
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.models import ExtractedRecipe, PostStatus, RawPost, StoredPost
from instagram_to_mealie.sources.base import PostSource
from instagram_to_mealie.state.base import StateStore


class _ConformingStateStore:
    def exists(self, media_id: str) -> bool:
        return False

    def enqueue_new(self, post: RawPost) -> bool:
        return True

    def get_next_pending(self, now: datetime | None = None) -> StoredPost | None:
        return None

    def mark_processing(self, media_id: str) -> None:
        return None

    def mark_processed(self, media_id: str, mealie_slug: str) -> None:
        return None

    def mark_skipped(self, media_id: str, reason: str) -> None:
        return None

    def mark_failed(
        self,
        media_id: str,
        error: str,
        max_retries: int,
        retry_backoff_minutes: int,
    ) -> PostStatus:
        return PostStatus.FAILED

    def recover_interrupted(self) -> int:
        return 0


class _IncompleteStateStore:
    def exists(self, media_id: str) -> bool:
        return False


class _ConformingPostSource:
    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        return []


class _IncompletePostSource:
    pass


class _ConformingRecipeExtractor:
    def check_health(self) -> bool:
        return True

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        return None


class _IncompleteRecipeExtractor:
    def check_health(self) -> bool:
        return True


class _ConformingRecipeExporter:
    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        return "sample-recipe-slug"


class _IncompleteRecipeExporter:
    pass


def test_all_protocols_are_protocol_subclasses() -> None:
    for proto in (StateStore, PostSource, RecipeExtractor, RecipeExporter):
        assert issubclass(proto, Protocol)  # type: ignore[arg-type]


def test_state_store_runtime_checkable_and_signatures() -> None:
    assert isinstance(_ConformingStateStore(), StateStore)
    assert not isinstance(_IncompleteStateStore(), StateStore)

    expected_params = {
        "exists": ["self", "media_id"],
        "enqueue_new": ["self", "post"],
        "get_next_pending": ["self", "now"],
        "mark_processing": ["self", "media_id"],
        "mark_processed": ["self", "media_id", "mealie_slug"],
        "mark_skipped": ["self", "media_id", "reason"],
        "mark_failed": [
            "self",
            "media_id",
            "error",
            "max_retries",
            "retry_backoff_minutes",
        ],
        "recover_interrupted": ["self"],
    }
    for method_name, params in expected_params.items():
        method = getattr(StateStore, method_name)
        sig = inspect.signature(method)
        assert list(sig.parameters.keys()) == params


def test_post_source_runtime_checkable_and_signatures() -> None:
    assert isinstance(_ConformingPostSource(), PostSource)
    assert not isinstance(_IncompletePostSource(), PostSource)

    sig = inspect.signature(PostSource.fetch_new_posts)
    assert list(sig.parameters.keys()) == ["self", "known_media_ids", "limit"]


def test_recipe_extractor_runtime_checkable_and_signatures() -> None:
    assert isinstance(_ConformingRecipeExtractor(), RecipeExtractor)
    assert not isinstance(_IncompleteRecipeExtractor(), RecipeExtractor)

    assert list(inspect.signature(RecipeExtractor.check_health).parameters.keys()) == ["self"]
    assert list(inspect.signature(RecipeExtractor.extract).parameters.keys()) == ["self", "post"]


def test_recipe_exporter_runtime_checkable_and_signatures() -> None:
    assert isinstance(_ConformingRecipeExporter(), RecipeExporter)
    assert not isinstance(_IncompleteRecipeExporter(), RecipeExporter)

    sig = inspect.signature(RecipeExporter.export_recipe)
    assert list(sig.parameters.keys()) == ["self", "recipe", "source_post"]
