"""State persistence package."""

from __future__ import annotations

from instagram_to_mealie.state.base import StateStore
from instagram_to_mealie.state.sqlite_store import SqliteStateStore

__all__ = ["SqliteStateStore", "StateStore"]
