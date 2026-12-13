"""Unit tests for single-cycle sync and process pipeline orchestration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from instagram_to_mealie.exceptions import (
    ExporterError,
    ExtractorError,
    LlmRateLimitError,
    LlmUnavailableError,
    OllamaUnavailableError,
    SourceAuthError,
    SourceError,
    SourceRateLimitError,
)
from instagram_to_mealie.models import ExtractedRecipe, PostStatus, RawPost
from instagram_to_mealie.state import SqliteStateStore


def _import_pipeline_module() -> Any:
    import instagram_to_mealie.pipeline as pipeline_mod

    return pipeline_mod


def _make_post(
    media_id: str = "media-100",
    *,
    shortcode: str | None = None,
    caption: str = "Garlic herb pasta: 200g spaghetti, 2 cloves garlic.",
    image_path: Path | None = None,
    fetched_at: datetime | None = None,
) -> RawPost:
    code = shortcode or f"SC_{media_id}"
    return RawPost(
        media_id=media_id,
        shortcode=code,
        url=f"https://example.com/p/{code}/",
        author="synthetic_cook",
        caption=caption,
        image_path=image_path,
        fetched_at=fetched_at or datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC),
    )


def _make_recipe(title: str = "Garlic Herb Pasta") -> ExtractedRecipe:
    return ExtractedRecipe(
        title=title,
        description="Simple synthetic pasta dish.",
        ingredients=["200g spaghetti", "2 cloves garlic"],
        instructions=["Cook pasta.", "Toss with sautéed garlic."],
        tags=["pasta"],
        source_language="en",
    )


class _FakeSource:
    def __init__(
        self,
        posts: list[RawPost] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._posts = list(posts or [])
        self._error = error
        self.calls: list[tuple[set[str], int]] = []

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        self.calls.append((set(known_media_ids), limit))
        if self._error is not None:
            raise self._error
        return list(self._posts)


class _FakeExtractor:
    def __init__(
        self,
        *,
        healthy: bool = True,
        recipe: ExtractedRecipe | None = None,
        error: Exception | None = None,
        on_extract: Callable[[RawPost], None] | None = None,
    ) -> None:
        self._healthy = healthy
        self._recipe = recipe
        self._error = error
        self._on_extract = on_extract
        self.health_calls = 0
        self.extract_calls: list[RawPost] = []

    def check_health(self) -> bool:
        self.health_calls += 1
        return self._healthy

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        self.extract_calls.append(post)
        if self._on_extract is not None:
            self._on_extract(post)
        if self._error is not None:
            raise self._error
        return self._recipe


class _FakeExporter:
    def __init__(
        self,
        *,
        slug: str = "garlic-herb-pasta",
        error: Exception | None = None,
    ) -> None:
        self._slug = slug
        self._error = error
        self.export_calls: list[tuple[ExtractedRecipe, RawPost]] = []

    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        self.export_calls.append((recipe, source_post))
        if self._error is not None:
            raise self._error
        return self._slug


class TestRunSyncCycle:
    """Tests for run_sync_cycle."""

    @pytest.mark.parametrize("bad_limit", [0, -1, -25])
    def test_rejects_fetch_limit_below_one(self, bad_limit: int) -> None:
        pipeline_mod = _import_pipeline_module()
        source = _FakeSource()

        with (
            SqliteStateStore(":memory:") as store,
            pytest.raises(ValueError, match="fetch_limit"),
        ):
            pipeline_mod.run_sync_cycle(source, store, fetch_limit=bad_limit)

        assert source.calls == []

    def test_forwards_known_ids_and_fetch_limit(self) -> None:
        pipeline_mod = _import_pipeline_module()
        source = _FakeSource([])

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(_make_post("existing-1"))
            store.enqueue_new(_make_post("existing-2"))

            result = pipeline_mod.run_sync_cycle(source, store, fetch_limit=15)

        assert source.calls == [({"existing-1", "existing-2"}, 15)]
        assert result.fetched_count == 0
        assert result.enqueued_count == 0
        assert result.duplicate_count == 0

    def test_counts_enqueued_and_duplicate_posts(self) -> None:
        pipeline_mod = _import_pipeline_module()
        dup_existing = _make_post("dup-existing")
        new_one = _make_post("new-1")
        new_two = _make_post("new-2")
        # Include both an already-stored post and an intra-batch duplicate.
        source = _FakeSource([dup_existing, new_one, new_one, new_two])

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(dup_existing)

            result = pipeline_mod.run_sync_cycle(source, store, fetch_limit=10)

            assert result.fetched_count == 4
            assert result.enqueued_count == 2
            assert result.duplicate_count == 2
            assert store.known_media_ids() == {"dup-existing", "new-1", "new-2"}
            stored = store.get("new-1")
            assert stored is not None
            assert stored.status is PostStatus.PENDING

    @pytest.mark.parametrize(
        "exc",
        [
            SourceError("transient source failure"),
            SourceAuthError("session expired"),
            SourceRateLimitError("429 too many requests"),
        ],
    )
    def test_propagates_source_errors(self, exc: Exception) -> None:
        pipeline_mod = _import_pipeline_module()
        source = _FakeSource(error=exc)

        with SqliteStateStore(":memory:") as store, pytest.raises(type(exc), match=str(exc)):
            pipeline_mod.run_sync_cycle(source, store, fetch_limit=5)


class TestRunProcessCycle:
    """Tests for run_process_cycle."""

    def test_idle_when_no_pending_posts(self) -> None:
        pipeline_mod = _import_pipeline_module()
        extractor = _FakeExtractor(healthy=True, recipe=_make_recipe())
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=3, retry_backoff_minutes=30
            )

        assert result.outcome is pipeline_mod.ProcessOutcome.IDLE
        assert result.media_id is None
        assert result.mealie_slug is None
        assert result.error is None
        assert extractor.health_calls == 0
        assert extractor.extract_calls == []
        assert exporter.export_calls == []

    def test_respects_now_parameter_for_failed_retry_eligibility(self) -> None:
        pipeline_mod = _import_pipeline_module()
        post = _make_post("retry-timed")
        recipe = _make_recipe()
        extractor = _FakeExtractor(healthy=True, recipe=recipe)
        exporter = _FakeExporter(slug="timed-pasta")

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)
            store.mark_failed(
                post.media_id, "temporary error", max_retries=3, retry_backoff_minutes=10
            )
            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.next_retry_at is not None

            too_early = stored.next_retry_at - timedelta(seconds=1)
            early_res = pipeline_mod.run_process_cycle(
                store,
                extractor,
                exporter,
                max_retries=3,
                retry_backoff_minutes=10,
                now=too_early,
            )
            assert early_res.outcome is pipeline_mod.ProcessOutcome.IDLE

            due_res = pipeline_mod.run_process_cycle(
                store,
                extractor,
                exporter,
                max_retries=3,
                retry_backoff_minutes=10,
                now=stored.next_retry_at,
            )
            assert due_res.outcome is pipeline_mod.ProcessOutcome.PROCESSED
            assert due_res.mealie_slug == "timed-pasta"

    def test_llm_unhealthy_does_not_mark_processing_or_increment_retry_and_retains_image(
        self, tmp_path: Path
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "cached.jpg"
        img.write_bytes(b"image-bytes")
        post = _make_post("unhealthy-1", image_path=img)
        extractor = _FakeExtractor(healthy=False, recipe=_make_recipe())
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=3, retry_backoff_minutes=15
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.PENDING
            assert stored.retry_count == 0
            assert stored.image_path == img

        assert result.outcome is pipeline_mod.ProcessOutcome.LLM_UNAVAILABLE
        assert result.media_id == post.media_id
        assert result.mealie_slug is None
        assert extractor.health_calls == 1
        assert extractor.extract_calls == []
        assert exporter.export_calls == []
        assert img.exists()

    def test_processed_marks_processing_exports_deletes_image_and_clears_path(
        self, tmp_path: Path
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "dish.jpg"
        img.write_bytes(b"jpeg-data")
        fetched_at = datetime(2026, 3, 2, 8, 30, 0, tzinfo=UTC)
        post = _make_post("proc-1", image_path=img, fetched_at=fetched_at)
        recipe = _make_recipe("Synthetic Lemon Pasta")
        observed_statuses: list[PostStatus] = []

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            def _record_status(raw: RawPost) -> None:
                current = store.get(raw.media_id)
                assert current is not None
                observed_statuses.append(current.status)

            extractor = _FakeExtractor(healthy=True, recipe=recipe, on_extract=_record_status)
            exporter = _FakeExporter(slug="synthetic-lemon-pasta")

            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=3, retry_backoff_minutes=15
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.PROCESSED
            assert stored.mealie_slug == "synthetic-lemon-pasta"
            assert stored.image_path is None

        assert observed_statuses == [PostStatus.PROCESSING]
        assert result.outcome is pipeline_mod.ProcessOutcome.PROCESSED
        assert result.media_id == post.media_id
        assert result.mealie_slug == "synthetic-lemon-pasta"
        assert result.error is None
        assert len(exporter.export_calls) == 1
        exported_recipe, exported_raw = exporter.export_calls[0]
        assert exported_recipe == recipe
        assert exported_raw.media_id == post.media_id
        assert exported_raw.shortcode == post.shortcode
        assert exported_raw.url == post.url
        assert exported_raw.author == post.author
        assert exported_raw.caption == post.caption
        assert exported_raw.image_path == img
        assert exported_raw.fetched_at == fetched_at
        assert not img.exists()

    def test_skipped_no_recipe_deletes_image_and_clears_path(self, tmp_path: Path) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "non_recipe.jpg"
        img.write_bytes(b"non-recipe-img")
        post = _make_post("skip-1", caption="Just a sunset photo.", image_path=img)
        extractor = _FakeExtractor(healthy=True, recipe=None)
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=3, retry_backoff_minutes=15
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.SKIPPED_NO_RECIPE
            assert stored.last_error == "No recipe found in post text"
            assert stored.image_path is None

        assert result.outcome is pipeline_mod.ProcessOutcome.SKIPPED_NO_RECIPE
        assert result.media_id == post.media_id
        assert result.mealie_slug is None
        assert exporter.export_calls == []
        assert not img.exists()

    def test_ignores_oserror_during_image_cleanup_and_still_clears_image_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "locked.jpg"
        img.write_bytes(b"data")
        post = _make_post("oserr-1", image_path=img)
        extractor = _FakeExtractor(healthy=True, recipe=_make_recipe())
        exporter = _FakeExporter(slug="oserr-slug")

        def _fail_unlink(self: Path, missing_ok: bool = False) -> None:
            raise PermissionError("simulated permission denied")

        monkeypatch.setattr(Path, "unlink", _fail_unlink)

        with caplog.at_level(logging.WARNING), SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=3, retry_backoff_minutes=15
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.PROCESSED
            assert stored.image_path is None

        assert result.outcome is pipeline_mod.ProcessOutcome.PROCESSED
        assert img.exists()
        assert any(rec.levelno >= logging.WARNING for rec in caplog.records)

    def test_missing_image_file_on_disk_still_clears_image_path(self, tmp_path: Path) -> None:
        pipeline_mod = _import_pipeline_module()
        missing_img = tmp_path / "already_gone.jpg"
        post = _make_post("missing-img-1", image_path=missing_img)
        extractor = _FakeExtractor(healthy=True, recipe=None)
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=3, retry_backoff_minutes=15
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.SKIPPED_NO_RECIPE
            assert stored.image_path is None

        assert result.outcome is pipeline_mod.ProcessOutcome.SKIPPED_NO_RECIPE

    @pytest.mark.parametrize(
        "exc",
        [
            LlmUnavailableError("llm host down"),
            OllamaUnavailableError("ollama model missing"),
        ],
    )
    def test_llm_unavailable_during_extract_recovers_to_pending_without_retry_increment(
        self, tmp_path: Path, exc: Exception
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "keep_me.jpg"
        img.write_bytes(b"keep")
        post = _make_post("llm-down-1", image_path=img)
        extractor = _FakeExtractor(healthy=True, error=exc)
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)
            # Simulate a post that previously failed once (retry_count=1) and is now due.
            store.mark_failed(
                post.media_id, "earlier error", max_retries=3, retry_backoff_minutes=1
            )
            stored_before = store.get(post.media_id)
            assert stored_before is not None
            assert stored_before.retry_count == 1
            assert stored_before.next_retry_at is not None

            result = pipeline_mod.run_process_cycle(
                store,
                extractor,
                exporter,
                max_retries=3,
                retry_backoff_minutes=1,
                now=stored_before.next_retry_at,
            )

            stored_after = store.get(post.media_id)
            assert stored_after is not None
            assert stored_after.status is PostStatus.PENDING
            assert stored_after.retry_count == 1
            assert stored_after.image_path == img

        assert result.outcome is pipeline_mod.ProcessOutcome.LLM_UNAVAILABLE
        assert result.media_id == post.media_id
        assert result.error == str(exc)
        assert img.exists()
        assert exporter.export_calls == []

    @pytest.mark.parametrize(
        ("stage", "exc"),
        [
            ("extract", ExtractorError("invalid json schema")),
            ("extract", LlmRateLimitError("gemini quota exceeded")),
            ("extract", ValueError("malformed recipe field")),
            ("export", ExporterError("mealie returned 502")),
            ("export", ValueError("invalid slug")),
        ],
    )
    def test_recoverable_errors_mark_failed_and_retain_image(
        self, tmp_path: Path, stage: str, exc: Exception
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "retry_img.jpg"
        img.write_bytes(b"retry-bytes")
        post = _make_post("fail-retry-1", image_path=img)

        if stage == "extract":
            extractor = _FakeExtractor(healthy=True, error=exc)
            exporter = _FakeExporter()
        else:
            extractor = _FakeExtractor(healthy=True, recipe=_make_recipe())
            exporter = _FakeExporter(error=exc)

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=2, retry_backoff_minutes=20
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.FAILED
            assert stored.retry_count == 1
            assert stored.last_error == str(exc)
            assert stored.next_retry_at is not None
            assert stored.image_path == img

        assert result.outcome is pipeline_mod.ProcessOutcome.FAILED
        assert result.media_id == post.media_id
        assert result.error == str(exc)
        assert img.exists()

    @pytest.mark.parametrize(
        ("stage", "exc"),
        [
            ("extract", ExtractorError("permanent parse failure")),
            ("extract", LlmRateLimitError("rate limited out")),
            ("export", ExporterError("mealie rejected recipe")),
        ],
    )
    def test_exhausted_retries_marks_failed_permanent_and_deletes_image(
        self, tmp_path: Path, stage: str, exc: Exception
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "perm_fail.jpg"
        img.write_bytes(b"perm-bytes")
        post = _make_post("fail-perm-1", image_path=img)

        if stage == "extract":
            extractor = _FakeExtractor(healthy=True, error=exc)
            exporter = _FakeExporter()
        else:
            extractor = _FakeExtractor(healthy=True, recipe=_make_recipe())
            exporter = _FakeExporter(error=exc)

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            result = pipeline_mod.run_process_cycle(
                store, extractor, exporter, max_retries=0, retry_backoff_minutes=10
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.FAILED_PERMANENT
            assert stored.retry_count == 1
            assert stored.last_error == str(exc)
            assert stored.image_path is None

        assert result.outcome is pipeline_mod.ProcessOutcome.FAILED_PERMANENT
        assert result.media_id == post.media_id
        assert result.error == str(exc)
        assert not img.exists()
