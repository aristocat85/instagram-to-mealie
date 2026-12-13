"""Contract tests for Slice 2 state store, exports, and exception contracts."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from instagram_to_mealie.exceptions import (
    AppError,
    ConfigError,
    ExporterError,
    ExtractorError,
    SourceError,
)
from instagram_to_mealie.models import PostStatus, RawPost
from instagram_to_mealie.state.base import StateStore


def _import_state_exceptions() -> tuple[type[Exception], type[Exception]]:
    from instagram_to_mealie.exceptions import PostNotFoundError, StateError

    return StateError, PostNotFoundError


def _import_sqlite_store() -> type[Any]:
    from instagram_to_mealie.state import SqliteStateStore

    return SqliteStateStore


def _make_raw_post(
    media_id: str = "media-contract-001",
    *,
    shortcode: str | None = None,
    fetched_at: datetime | None = None,
    image_path: Path | None = None,
) -> RawPost:
    code = shortcode or f"CODE_{media_id}"
    return RawPost(
        media_id=media_id,
        shortcode=code,
        url=f"https://example.com/p/{code}/",
        author="synthetic_chef",
        caption="Synthetic olive oil pasta recipe with garlic and herbs.",
        image_path=image_path,
        fetched_at=fetched_at or datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC),
    )


def test_state_exceptions_inheritance_and_disjointness() -> None:
    """StateError and PostNotFoundError follow the documented exception hierarchy."""
    state_error_cls, not_found_cls = _import_state_exceptions()

    assert issubclass(state_error_cls, AppError)
    assert issubclass(not_found_cls, state_error_cls)
    assert issubclass(not_found_cls, AppError)

    for sibling in (ConfigError, SourceError, ExtractorError, ExporterError):
        assert not issubclass(state_error_cls, sibling)
        assert not issubclass(sibling, state_error_cls)


def test_state_exceptions_preserve_message_and_catch_hierarchy() -> None:
    """PostNotFoundError can be caught as PostNotFoundError, StateError, and AppError."""
    state_error_cls, not_found_cls = _import_state_exceptions()

    with pytest.raises(state_error_cls) as state_exc:
        raise state_error_cls("sqlite write failed")
    assert str(state_exc.value) == "sqlite write failed"

    with pytest.raises(AppError) as app_exc:
        raise not_found_cls("missing media_id: media-999")
    assert isinstance(app_exc.value, state_error_cls)
    assert isinstance(app_exc.value, not_found_cls)
    assert str(app_exc.value) == "missing media_id: media-999"


def test_state_package_exports_sqlite_state_store() -> None:
    """instagram_to_mealie.state exports StateStore and SqliteStateStore."""
    import instagram_to_mealie.state as state_pkg
    from instagram_to_mealie.state.sqlite_store import SqliteStateStore as DirectSqliteStateStore

    exported_cls = _import_sqlite_store()
    assert exported_cls is DirectSqliteStateStore
    assert state_pkg.StateStore is StateStore
    assert "StateStore" in state_pkg.__all__
    assert "SqliteStateStore" in state_pkg.__all__


def test_sqlite_state_store_satisfies_runtime_protocol_and_signatures() -> None:
    """SqliteStateStore satisfies isinstance(..., StateStore) and documented signatures."""
    store_cls = _import_sqlite_store()

    with store_cls(":memory:") as store:
        assert isinstance(store, StateStore)

        expected_params = {
            "exists": ["self", "media_id"],
            "known_media_ids": ["self"],
            "get": ["self", "media_id"],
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
            "clear_image_path": ["self", "media_id"],
            "close": ["self"],
        }
        for method_name, params in expected_params.items():
            method = getattr(store_cls, method_name)
            assert list(inspect.signature(method).parameters.keys()) == params


def test_contract_state_transitions_and_terminal_filtering() -> None:
    """Verify full StateStore lifecycle contract across PENDING/PROCESSING/PROCESSED/SKIPPED."""
    store_cls = _import_sqlite_store()

    with store_cls(":memory:") as store:
        assert store.get_next_pending() is None
        assert store.recover_interrupted() == 0

        p1 = _make_raw_post("m-1", fetched_at=datetime(2026, 2, 1, 10, 0, tzinfo=UTC))
        p2 = _make_raw_post("m-2", fetched_at=datetime(2026, 2, 1, 11, 0, tzinfo=UTC))

        assert store.enqueue_new(p1) is True
        assert store.enqueue_new(p1) is False
        assert store.enqueue_new(p2) is True
        assert store.exists("m-1") is True
        assert store.exists("m-2") is True
        assert store.exists("m-unknown") is False

        next_post = store.get_next_pending()
        assert next_post is not None
        assert next_post.media_id == "m-1"
        assert next_post.status == PostStatus.PENDING

        store.mark_processing("m-1")
        next_after_processing = store.get_next_pending()
        assert next_after_processing is not None
        assert next_after_processing.media_id == "m-2"

        store.mark_processed("m-1", "synthetic-pasta")
        store.mark_processing("m-2")
        store.mark_skipped("m-2", "not a recipe")

        assert store.get_next_pending() is None


def test_contract_retry_and_recovery_invariants() -> None:
    """Verify retry scheduling, permanent failure, and interrupted recovery contract."""
    store_cls = _import_sqlite_store()

    with store_cls(":memory:") as store:
        post_retry = _make_raw_post("m-retry", fetched_at=datetime(2026, 2, 1, 9, 0, tzinfo=UTC))
        post_interrupted = _make_raw_post(
            "m-interrupted",
            fetched_at=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
        )
        assert store.enqueue_new(post_retry) is True
        assert store.enqueue_new(post_interrupted) is True

        store.mark_processing("m-retry")
        first_status = store.mark_failed(
            "m-retry",
            error="transient network error",
            max_retries=1,
            retry_backoff_minutes=5,
        )
        assert first_status == PostStatus.FAILED

        # Interrupted post recovered back to PENDING without touching retry_count.
        store.mark_processing("m-interrupted")
        assert store.recover_interrupted() == 1
        recovered = store.get("m-interrupted")
        assert recovered is not None
        assert recovered.status == PostStatus.PENDING
        assert recovered.retry_count == 0

        # Before retry window elapses, only the recovered PENDING post is eligible.
        before_retry = store.get("m-retry")
        assert before_retry is not None
        assert before_retry.next_retry_at is not None

        pre_retry_window = before_retry.next_retry_at - timedelta(seconds=1)
        picked_recovered = store.get_next_pending(now=pre_retry_window)
        assert picked_recovered is not None
        assert picked_recovered.media_id == "m-interrupted"
        store.mark_processing("m-interrupted")
        store.mark_processed("m-interrupted", "recovered-slug")

        # Now m-retry is skipped until next_retry_at; once elapsed, it is eligible again.
        assert store.get_next_pending(now=pre_retry_window) is None
        due = store.get_next_pending(now=before_retry.next_retry_at)
        assert due is not None
        assert due.media_id == "m-retry"

        second_status = store.mark_failed(
            "m-retry",
            error="persistent failure",
            max_retries=1,
            retry_backoff_minutes=5,
        )
        assert second_status == PostStatus.FAILED_PERMANENT
        assert store.get_next_pending(now=datetime(2099, 1, 1, tzinfo=UTC)) is None


def test_contract_unknown_media_id_raises_post_not_found_on_all_mutations() -> None:
    """All mutation methods raise PostNotFoundError when media_id does not exist."""
    _, not_found_cls = _import_state_exceptions()
    store_cls = _import_sqlite_store()

    with store_cls(":memory:") as store:
        with pytest.raises(not_found_cls):
            store.mark_processing("missing-id")
        with pytest.raises(not_found_cls):
            store.mark_processed("missing-id", "valid-slug")
        with pytest.raises(not_found_cls):
            store.mark_skipped("missing-id", "no recipe")
        with pytest.raises(not_found_cls):
            store.mark_failed("missing-id", "boom", max_retries=3, retry_backoff_minutes=5)
        with pytest.raises(not_found_cls):
            store.clear_image_path("missing-id")
