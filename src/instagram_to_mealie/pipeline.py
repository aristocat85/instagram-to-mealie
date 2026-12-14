"""Single-cycle sync and process pipeline orchestration."""

from __future__ import annotations

import logging
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from instagram_to_mealie._validation import validate_min_int
from instagram_to_mealie.exceptions import (
    ExporterError,
    ExtractorError,
    LlmRateLimitError,
    LlmUnavailableError,
)
from instagram_to_mealie.exporters.base import RecipeExporter
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.models import PostStatus, RawPost, StoredPost
from instagram_to_mealie.sources.base import PostSource
from instagram_to_mealie.state.base import StateStore

logger = logging.getLogger(__name__)


@runtime_checkable
class AppStateStore(StateStore, Protocol):
    """Extended state store protocol required by the pipeline and scheduler."""

    def known_media_ids(self) -> set[str]:
        """Return all media IDs currently tracked in the state store."""
        ...

    def clear_image_path(self, media_id: str) -> None:
        """Clear the cached image path for a stored post."""
        ...

    def mark_rate_limited(self, media_id: str, error: str, cooldown_minutes: int) -> None:
        """Record a rate-limit failure with cooldown without incrementing retry_count."""
        ...


class SyncCycleResult(BaseModel):
    """Summary counts produced by a single sync cycle."""

    fetched_count: int = 0
    enqueued_count: int = 0
    duplicate_count: int = 0


class ProcessOutcome(StrEnum):
    """Outcome of a single post processing cycle."""

    IDLE = "IDLE"
    LLM_UNAVAILABLE = "LLM_UNAVAILABLE"
    PROCESSED = "PROCESSED"
    SKIPPED_NO_RECIPE = "SKIPPED_NO_RECIPE"
    FAILED = "FAILED"
    FAILED_PERMANENT = "FAILED_PERMANENT"


class ProcessCycleResult(BaseModel):
    """Result returned by a single process cycle."""

    outcome: ProcessOutcome
    media_id: str | None = None
    mealie_slug: str | None = None
    error: str | None = None


def _stored_post_to_raw_post(post: StoredPost) -> RawPost:
    """Convert a persisted StoredPost into a RawPost for extraction and export."""
    return RawPost(
        media_id=post.media_id,
        shortcode=post.shortcode,
        url=post.url,
        author=post.author,
        caption=post.caption,
        image_path=post.image_path,
        fetched_at=post.fetched_at,
    )


def _cleanup_cached_image(store: AppStateStore, media_id: str, image_path: Path | None) -> None:
    """Delete a cached image file if present and clear its path in the state store."""
    if image_path is None:
        return
    try:
        image_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Failed to delete cached image %s for media_id %s: %s",
            image_path,
            media_id,
            exc,
        )
    store.clear_image_path(media_id)


def _handle_process_error(
    store: AppStateStore,
    post: StoredPost,
    exc: Exception,
    *,
    max_retries: int,
    retry_backoff_minutes: int,
) -> ProcessCycleResult:
    """Record a processing failure and remove cached media if retries are exhausted."""
    error_text = str(exc)
    new_status = store.mark_failed(
        post.media_id,
        error=error_text,
        max_retries=max_retries,
        retry_backoff_minutes=retry_backoff_minutes,
    )
    if new_status is PostStatus.FAILED_PERMANENT:
        _cleanup_cached_image(store, post.media_id, post.image_path)
        logger.error(
            "Post %s permanently failed after exhausting retries: %s",
            post.media_id,
            error_text,
        )
        return ProcessCycleResult(
            outcome=ProcessOutcome.FAILED_PERMANENT,
            media_id=post.media_id,
            error=error_text,
        )

    logger.warning(
        "Post %s failed and will be retried later: %s",
        post.media_id,
        error_text,
    )
    return ProcessCycleResult(
        outcome=ProcessOutcome.FAILED,
        media_id=post.media_id,
        error=error_text,
    )


def _handle_rate_limit_error(
    store: AppStateStore,
    media_id: str,
    exc: LlmRateLimitError,
    *,
    rate_limit_backoff_minutes: int,
) -> ProcessCycleResult:
    """Defer a rate-limited post with cooldown while preserving its retry_count."""
    error_text = str(exc)
    store.mark_rate_limited(
        media_id,
        error=error_text,
        cooldown_minutes=rate_limit_backoff_minutes,
    )
    logger.warning(
        "Post %s rate-limited; deferred for %d minute(s) without incrementing retries: %s",
        media_id,
        rate_limit_backoff_minutes,
        error_text,
    )
    return ProcessCycleResult(
        outcome=ProcessOutcome.FAILED,
        media_id=media_id,
        error=error_text,
    )


def run_sync_cycle(
    source: PostSource,
    store: AppStateStore,
    *,
    fetch_limit: int,
) -> SyncCycleResult:
    """Fetch new posts from `source` and enqueue unseen items into `store`."""
    validate_min_int(fetch_limit, "fetch_limit", min_value=1)

    known_ids = store.known_media_ids()
    posts = source.fetch_new_posts(known_media_ids=known_ids, limit=fetch_limit)

    enqueued_count = 0
    duplicate_count = 0
    for post in posts:
        if store.enqueue_new(post):
            enqueued_count += 1
        else:
            duplicate_count += 1

    result = SyncCycleResult(
        fetched_count=len(posts),
        enqueued_count=enqueued_count,
        duplicate_count=duplicate_count,
    )
    logger.info(
        "Sync cycle completed: fetched=%d enqueued=%d duplicates=%d",
        result.fetched_count,
        result.enqueued_count,
        result.duplicate_count,
    )
    return result


def run_process_cycle(
    store: AppStateStore,
    extractor: RecipeExtractor,
    exporter: RecipeExporter,
    *,
    max_retries: int,
    retry_backoff_minutes: int,
    rate_limit_backoff_minutes: int = 360,
    now: datetime | None = None,
) -> ProcessCycleResult:
    """Process the next eligible pending or retryable post through extraction and export."""
    validate_min_int(rate_limit_backoff_minutes, "rate_limit_backoff_minutes", min_value=1)

    pending = store.get_next_pending(now=now)
    if pending is None:
        logger.debug("Process cycle idle: no eligible posts")
        return ProcessCycleResult(outcome=ProcessOutcome.IDLE)

    if not extractor.check_health():
        logger.warning(
            "LLM extractor unhealthy; deferring post %s without incrementing retries",
            pending.media_id,
        )
        return ProcessCycleResult(
            outcome=ProcessOutcome.LLM_UNAVAILABLE,
            media_id=pending.media_id,
        )

    store.mark_processing(pending.media_id)
    raw_post = _stored_post_to_raw_post(pending)

    try:
        recipe = extractor.extract(raw_post)
        if recipe is None:
            store.mark_skipped(pending.media_id, "No recipe found in post text")
            _cleanup_cached_image(store, pending.media_id, pending.image_path)
            logger.info("Skipped post %s: no recipe found", pending.media_id)
            return ProcessCycleResult(
                outcome=ProcessOutcome.SKIPPED_NO_RECIPE,
                media_id=pending.media_id,
            )

        slug = exporter.export_recipe(recipe, raw_post)
        store.mark_processed(pending.media_id, slug)
        _cleanup_cached_image(store, pending.media_id, pending.image_path)
        logger.info("Processed post %s -> Mealie slug '%s'", pending.media_id, slug)
        return ProcessCycleResult(
            outcome=ProcessOutcome.PROCESSED,
            media_id=pending.media_id,
            mealie_slug=slug,
        )
    except LlmRateLimitError as exc:
        return _handle_rate_limit_error(
            store,
            pending.media_id,
            exc,
            rate_limit_backoff_minutes=rate_limit_backoff_minutes,
        )
    except LlmUnavailableError as exc:
        # Return post to PENDING without incrementing retry_count when LLM is unreachable.
        store.recover_interrupted()
        logger.warning(
            "LLM unavailable while processing post %s; recovered to PENDING: %s",
            pending.media_id,
            exc,
        )
        return ProcessCycleResult(
            outcome=ProcessOutcome.LLM_UNAVAILABLE,
            media_id=pending.media_id,
            error=str(exc),
        )
    except (ExtractorError, ExporterError, ValueError) as exc:
        return _handle_process_error(
            store,
            pending,
            exc,
            max_retries=max_retries,
            retry_backoff_minutes=retry_backoff_minutes,
        )
