"""Protocol interface for upstream post sources."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from instagram_to_mealie.models import RawPost


@runtime_checkable
class PostSource(Protocol):
    """Abstraction over an upstream source that supplies saved posts."""

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        """Fetch up to `limit` unseen posts not in `known_media_ids`."""
        ...
