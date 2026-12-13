"""Protocol interface for persistent post state management."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from instagram_to_mealie.models import PostStatus, RawPost, StoredPost


@runtime_checkable
class StateStore(Protocol):
    """Abstraction over persistent storage for ingested posts and processing status."""

    def exists(self, media_id: str) -> bool:
        """Return whether a post with the given media_id is already tracked."""
        ...

    def enqueue_new(self, post: RawPost) -> bool:
        """Persist a new post if unseen; return True if inserted, False if already present."""
        ...

    def get_next_pending(self, now: datetime | None = None) -> StoredPost | None:
        """Return the next eligible post ready for processing, or None."""
        ...

    def mark_processing(self, media_id: str) -> None:
        """Transition a post to PROCESSING status."""
        ...

    def mark_processed(self, media_id: str, mealie_slug: str) -> None:
        """Transition a post to PROCESSED and record its Mealie recipe slug."""
        ...

    def mark_skipped(self, media_id: str, reason: str) -> None:
        """Transition a post to SKIPPED_NO_RECIPE with an explanatory reason."""
        ...

    def mark_failed(
        self,
        media_id: str,
        error: str,
        max_retries: int,
        retry_backoff_minutes: int,
    ) -> PostStatus:
        """Record a failure, schedule retry or mark permanent failure, and return new status."""
        ...

    def recover_interrupted(self) -> int:
        """Reset posts left in PROCESSING back to PENDING and return the recovered count."""
        ...
