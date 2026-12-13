"""Unit tests for SqliteStateStore."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from instagram_to_mealie.models import PostStatus, RawPost


def _import_store_cls() -> type[Any]:
    from instagram_to_mealie.state.sqlite_store import SqliteStateStore

    return SqliteStateStore


def _import_not_found_cls() -> type[Exception]:
    from instagram_to_mealie.exceptions import PostNotFoundError

    return PostNotFoundError


def _make_raw_post(
    media_id: str = "media-001",
    *,
    shortcode: str | None = None,
    url: str | None = None,
    author: str = "synthetic_cook",
    caption: str = "Synthetic tomato basil soup recipe.",
    image_path: Path | None = None,
    fetched_at: datetime | None = None,
) -> RawPost:
    code = shortcode or f"SC_{media_id}"
    return RawPost(
        media_id=media_id,
        shortcode=code,
        url=url or f"https://example.com/p/{code}/",
        author=author,
        caption=caption,
        image_path=image_path,
        fetched_at=fetched_at or datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC),
    )


def test_init_accepts_memory_and_creates_nested_parent_dirs_with_wal(tmp_path: Path) -> None:
    """SqliteStateStore supports ':memory:', str/Path paths, parent dir creation, and WAL."""
    store_cls = _import_store_cls()

    with store_cls(":memory:") as mem_store:
        assert mem_store.known_media_ids() == set()

    nested_path = tmp_path / "deep" / "nested" / "state" / "posts.db"
    assert not nested_path.parent.exists()

    with store_cls(str(nested_path)) as file_store:
        assert nested_path.parent.is_dir()
        assert file_store.enqueue_new(_make_raw_post("m-wal")) is True

    with sqlite3.connect(nested_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(journal_mode).lower() == "wal"


def test_file_backed_persistence_across_close_and_reopen(tmp_path: Path) -> None:
    """All post fields and transitions persist across close() and reopening the same DB."""
    store_cls = _import_store_cls()
    db_path = tmp_path / "state.db"
    image_file = tmp_path / "cache" / "media-persist.jpg"
    fetched = datetime(2026, 3, 2, 8, 30, 15, 654321, tzinfo=UTC)

    store1 = store_cls(db_path)
    assert store1.enqueue_new(
        _make_raw_post(
            "media-persist",
            shortcode="PERSIST01",
            author="baker_one",
            caption="Sourdough bread steps",
            image_path=image_file,
            fetched_at=fetched,
        )
    )
    store1.mark_processing("media-persist")
    store1.mark_failed("media-persist", "timeout error", max_retries=3, retry_backoff_minutes=5)
    before_close = store1.get("media-persist")
    assert before_close is not None
    store1.close()
    # close() is idempotent.
    store1.close()

    # Reopening the existing file is idempotent and preserves all hydrated fields.
    with store_cls(db_path) as store2:
        after_reopen = store2.get("media-persist")
        assert after_reopen == before_close
        assert after_reopen is not None
        assert after_reopen.media_id == "media-persist"
        assert after_reopen.shortcode == "PERSIST01"
        assert after_reopen.author == "baker_one"
        assert after_reopen.caption == "Sourdough bread steps"
        assert after_reopen.image_path == image_file
        assert isinstance(after_reopen.image_path, Path)
        assert after_reopen.status == PostStatus.FAILED
        assert after_reopen.retry_count == 1
        assert after_reopen.last_error == "timeout error"
        assert after_reopen.fetched_at == fetched
        assert after_reopen.fetched_at.tzinfo == UTC
        assert after_reopen.updated_at.tzinfo == UTC
        assert after_reopen.next_retry_at is not None
        assert after_reopen.next_retry_at.tzinfo == UTC


def test_context_manager_closes_on_exception_and_allows_explicit_close(tmp_path: Path) -> None:
    """__exit__ closes the connection on error and tolerates prior close()."""
    store_cls = _import_store_cls()
    db_path = tmp_path / "ctx.db"

    with pytest.raises(RuntimeError, match="boom"), store_cls(db_path) as store:
        store.enqueue_new(_make_raw_post("m-ctx-err"))
        raise RuntimeError("boom")

    with store_cls(db_path) as store:
        assert store.exists("m-ctx-err") is True
        store.close()


def test_enqueue_new_exists_known_ids_get_and_idempotency(tmp_path: Path) -> None:
    """enqueue_new inserts defaults, tracks known IDs, and leaves duplicates unchanged."""
    store_cls = _import_store_cls()

    with store_cls(":memory:") as store:
        assert store.exists("m-1") is False
        assert store.get("m-1") is None
        assert store.known_media_ids() == set()

        img = tmp_path / "img1.jpg"
        fetched = datetime(2026, 4, 1, 9, 15, 30, 123456, tzinfo=UTC)
        before_insert = datetime.now(UTC)
        inserted = store.enqueue_new(
            _make_raw_post(
                "m-1",
                shortcode="ORIG01",
                author="orig_author",
                caption="Original caption",
                image_path=img,
                fetched_at=fetched,
            )
        )
        after_insert = datetime.now(UTC)

        assert inserted is True
        assert store.exists("m-1") is True
        assert store.known_media_ids() == {"m-1"}

        stored = store.get("m-1")
        assert stored is not None
        assert stored.status == PostStatus.PENDING
        assert stored.retry_count == 0
        assert stored.last_error is None
        assert stored.mealie_slug is None
        assert stored.next_retry_at is None
        assert stored.image_path == img
        assert stored.fetched_at == fetched
        assert before_insert <= stored.updated_at <= after_insert

        # Transition row before attempting duplicate insert.
        store.mark_processing("m-1")
        store.mark_processed("m-1", "original-slug")
        snapshot = store.get("m-1")
        assert snapshot is not None

        duplicate = _make_raw_post(
            "m-1",
            shortcode="CHANGED01",
            url="https://example.com/p/CHANGED01/",
            author="other_author",
            caption="Completely overwritten caption",
            image_path=tmp_path / "other.jpg",
            fetched_at=datetime(2026, 5, 1, 0, 0, 0, tzinfo=UTC),
        )
        assert store.enqueue_new(duplicate) is False
        assert store.get("m-1") == snapshot


def test_known_media_ids_and_exists_cover_all_statuses() -> None:
    """exists() and known_media_ids() include rows across every PostStatus."""
    store_cls = _import_store_cls()

    with store_cls(":memory:") as store:
        for idx in range(1, 7):
            assert store.enqueue_new(_make_raw_post(f"m-{idx}")) is True

        store.mark_processing("m-2")
        store.mark_processed("m-3", "slug-3")
        store.mark_skipped("m-4", "announcement")
        store.mark_failed("m-5", "retryable", max_retries=2, retry_backoff_minutes=5)
        store.mark_failed("m-6", "fatal", max_retries=0, retry_backoff_minutes=5)

        expected_ids = {"m-1", "m-2", "m-3", "m-4", "m-5", "m-6"}
        assert store.known_media_ids() == expected_ids
        for media_id in expected_ids:
            assert store.exists(media_id) is True


def test_timestamp_normalization_utc_and_microseconds() -> None:
    """Non-UTC and naive timestamps normalize to UTC with microsecond precision."""
    store_cls = _import_store_cls()
    plus_two = timezone(timedelta(hours=2))
    minus_five = timezone(timedelta(hours=-5))

    aware_non_utc = datetime(2026, 6, 10, 14, 20, 30, 987654, tzinfo=plus_two)
    naive_dt = datetime(2026, 6, 10, 10, 0, 0, 111222)

    with store_cls(":memory:") as store:
        store.enqueue_new(_make_raw_post("m-aware", fetched_at=aware_non_utc))
        store.enqueue_new(_make_raw_post("m-naive", fetched_at=naive_dt))

        aware_stored = store.get("m-aware")
        naive_stored = store.get("m-naive")
        assert aware_stored is not None
        assert naive_stored is not None

        assert aware_stored.fetched_at == datetime(2026, 6, 10, 12, 20, 30, 987654, tzinfo=UTC)
        assert aware_stored.fetched_at.tzinfo == UTC
        assert naive_stored.fetched_at == datetime(2026, 6, 10, 10, 0, 0, 111222, tzinfo=UTC)
        assert naive_stored.fetched_at.tzinfo == UTC

        # get_next_pending accepts non-UTC aware and naive `now` values.
        store.mark_failed("m-naive", "err", max_retries=2, retry_backoff_minutes=5)
        naive_failed = store.get("m-naive")
        assert naive_failed is not None and naive_failed.next_retry_at is not None

        # Before retry with naive and non-UTC `now`: m-aware is returned, not m-naive.
        store.mark_processed("m-aware", "aware-slug")
        due_utc = naive_failed.next_retry_at
        due_minus_five = due_utc.astimezone(minus_five)
        due_naive_utc = due_utc.replace(tzinfo=None)

        assert store.get_next_pending(now=due_naive_utc - timedelta(microseconds=1)) is None
        found_non_utc = store.get_next_pending(now=due_minus_five)
        assert found_non_utc is not None
        assert found_non_utc.media_id == "m-naive"


def test_get_next_pending_ordering_tie_breaking_and_filtering() -> None:
    """get_next_pending orders by fetched_at ASC, rowid ASC and filters ineligible rows."""
    store_cls = _import_store_cls()

    with store_cls(":memory:") as store:
        t1 = datetime(2026, 1, 1, 10, 0, 0, 100000, tzinfo=UTC)
        t2 = datetime(2026, 1, 1, 10, 0, 0, 200000, tzinfo=UTC)
        t3 = datetime(2026, 1, 1, 11, 0, 0, 0, tzinfo=UTC)

        # Insert out of chronological order; tie-break two posts at t2 by insertion order.
        store.enqueue_new(_make_raw_post("m-latest", fetched_at=t3))
        store.enqueue_new(_make_raw_post("m-tie-first", fetched_at=t2))
        store.enqueue_new(_make_raw_post("m-tie-second", fetched_at=t2))
        store.enqueue_new(_make_raw_post("m-earliest", fetched_at=t1))

        # Add ineligible rows with earlier fetched_at to verify status filtering.
        t0 = datetime(2026, 1, 1, 9, 0, 0, 0, tzinfo=UTC)
        for status_id in ("m-proc", "m-done", "m-skip", "m-perm"):
            store.enqueue_new(_make_raw_post(status_id, fetched_at=t0))
        store.mark_processing("m-proc")
        store.mark_processed("m-done", "done-slug")
        store.mark_skipped("m-skip", "not a recipe")
        store.mark_failed("m-perm", "fatal", max_retries=0, retry_backoff_minutes=5)

        first = store.get_next_pending()
        assert first is not None and first.media_id == "m-earliest"
        store.mark_processed("m-earliest", "earliest-slug")

        second = store.get_next_pending()
        assert second is not None and second.media_id == "m-tie-first"
        store.mark_processed("m-tie-first", "tie-first-slug")

        third = store.get_next_pending()
        assert third is not None and third.media_id == "m-tie-second"
        store.mark_processed("m-tie-second", "tie-second-slug")

        fourth = store.get_next_pending()
        assert fourth is not None and fourth.media_id == "m-latest"
        store.mark_processed("m-latest", "latest-slug")

        assert store.get_next_pending() is None


def test_get_next_pending_retry_boundary_and_null_next_retry_at(tmp_path: Path) -> None:
    """FAILED posts obey next_retry_at <= effective_now and treat NULL next_retry_at as due."""
    store_cls = _import_store_cls()
    db_path = tmp_path / "retry_boundary.db"

    with store_cls(db_path) as store:
        t_failed_later = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
        t_pending_later = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        store.enqueue_new(_make_raw_post("m-failed-earlier", fetched_at=t_failed_later))
        store.enqueue_new(_make_raw_post("m-pending-later", fetched_at=t_pending_later))

        store.mark_failed("m-failed-earlier", "err", max_retries=2, retry_backoff_minutes=5)
        failed_post = store.get("m-failed-earlier")
        assert failed_post is not None and failed_post.next_retry_at is not None

        # Before retry window: m-failed-earlier is deferred, so m-pending-later is returned.
        before_due = failed_post.next_retry_at - timedelta(microseconds=1)
        picked_before = store.get_next_pending(now=before_due)
        assert picked_before is not None and picked_before.media_id == "m-pending-later"

        # Exactly at next_retry_at: m-failed-earlier becomes eligible and beats m-pending-later.
        picked_exact = store.get_next_pending(now=failed_post.next_retry_at)
        assert picked_exact is not None and picked_exact.media_id == "m-failed-earlier"

        # After next_retry_at: still eligible.
        picked_after = store.get_next_pending(
            now=failed_post.next_retry_at + timedelta(microseconds=1)
        )
        assert picked_after is not None and picked_after.media_id == "m-failed-earlier"

    # Also verify FAILED with next_retry_at IS NULL is eligible.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE posts SET next_retry_at = NULL WHERE media_id = ?",
            ("m-failed-earlier",),
        )
        conn.commit()

    with store_cls(db_path) as store:
        picked_null_retry = store.get_next_pending(now=datetime(2000, 1, 1, tzinfo=UTC))
        assert picked_null_retry is not None
        assert picked_null_retry.media_id == "m-failed-earlier"


def test_mark_processing_updates_status_and_timestamp() -> None:
    """mark_processing transitions status to PROCESSING and updates updated_at."""
    store_cls = _import_store_cls()
    not_found_cls = _import_not_found_cls()

    with store_cls(":memory:") as store:
        store.enqueue_new(_make_raw_post("m-proc"))
        before = store.get("m-proc")
        assert before is not None

        store.mark_processing("m-proc")
        after = store.get("m-proc")
        assert after is not None
        assert after.status == PostStatus.PROCESSING
        assert after.updated_at >= before.updated_at
        assert after.retry_count == 0
        assert after.last_error is None
        assert after.mealie_slug is None

        with pytest.raises(not_found_cls):
            store.mark_processing("nonexistent")


def test_mark_processed_strips_slug_clears_error_and_validates() -> None:
    """mark_processed sets PROCESSED, strips slug, clears error/retry, and rejects empty slug."""
    store_cls = _import_store_cls()
    not_found_cls = _import_not_found_cls()

    with store_cls(":memory:") as store:
        store.enqueue_new(_make_raw_post("m-ok"))
        store.mark_failed("m-ok", "previous failure", max_retries=3, retry_backoff_minutes=5)
        failed_state = store.get("m-ok")
        assert failed_state is not None
        assert failed_state.last_error == "previous failure"
        assert failed_state.next_retry_at is not None

        # Blank slug raises ValueError and does not modify the row.
        for bad_slug in ("", "   ", "\t\n "):
            with pytest.raises(ValueError):
                store.mark_processed("m-ok", bad_slug)
        assert store.get("m-ok") == failed_state

        store.mark_processed("m-ok", "  creamy-tomato-soup  ")
        processed = store.get("m-ok")
        assert processed is not None
        assert processed.status == PostStatus.PROCESSED
        assert processed.mealie_slug == "creamy-tomato-soup"
        assert processed.last_error is None
        assert processed.next_retry_at is None
        assert processed.updated_at >= failed_state.updated_at

        with pytest.raises(not_found_cls):
            store.mark_processed("unknown-id", "valid-slug")


def test_mark_skipped_records_reason_and_clears_next_retry_at() -> None:
    """mark_skipped transitions to SKIPPED_NO_RECIPE with reason and clears next_retry_at."""
    store_cls = _import_store_cls()
    not_found_cls = _import_not_found_cls()

    with store_cls(":memory:") as store:
        store.enqueue_new(_make_raw_post("m-skip"))
        store.mark_failed("m-skip", "transient", max_retries=2, retry_backoff_minutes=5)
        before = store.get("m-skip")
        assert before is not None and before.next_retry_at is not None

        store.mark_skipped("m-skip", "Caption contains no recipe ingredients")
        after = store.get("m-skip")
        assert after is not None
        assert after.status == PostStatus.SKIPPED_NO_RECIPE
        assert after.last_error == "Caption contains no recipe ingredients"
        assert after.next_retry_at is None
        assert after.updated_at >= before.updated_at

        with pytest.raises(not_found_cls):
            store.mark_skipped("unknown-id", "no recipe")


def test_mark_failed_exponential_backoff_and_max_retries_boundaries() -> None:
    """mark_failed applies exponential backoff up to max_retries then FAILED_PERMANENT."""
    store_cls = _import_store_cls()

    with store_cls(":memory:") as store:
        store.enqueue_new(_make_raw_post("m-backoff"))

        expected_minutes = [5, 10, 20]  # 5 * 2**(1-1), 5 * 2**(2-1), 5 * 2**(3-1)
        for idx, minutes in enumerate(expected_minutes, start=1):
            before = datetime.now(UTC)
            status = store.mark_failed(
                "m-backoff",
                error=f"error attempt {idx}",
                max_retries=3,
                retry_backoff_minutes=5,
            )
            after = datetime.now(UTC)
            stored = store.get("m-backoff")

            assert status == PostStatus.FAILED
            assert stored is not None
            assert stored.status == PostStatus.FAILED
            assert stored.retry_count == idx
            assert stored.last_error == f"error attempt {idx}"
            assert stored.next_retry_at is not None
            expected_delta = timedelta(minutes=minutes)
            assert before + expected_delta <= stored.next_retry_at <= after + expected_delta

        # 4th failure exceeds max_retries=3 -> FAILED_PERMANENT.
        status_final = store.mark_failed(
            "m-backoff",
            error="error attempt 4",
            max_retries=3,
            retry_backoff_minutes=5,
        )
        stored_final = store.get("m-backoff")
        assert status_final == PostStatus.FAILED_PERMANENT
        assert stored_final is not None
        assert stored_final.status == PostStatus.FAILED_PERMANENT
        assert stored_final.retry_count == 4
        assert stored_final.last_error == "error attempt 4"
        assert stored_final.next_retry_at is None


def test_mark_failed_zero_max_retries_and_invalid_arguments() -> None:
    """max_retries=0 permanently fails on first failure; invalid args raise ValueError."""
    store_cls = _import_store_cls()
    not_found_cls = _import_not_found_cls()

    with store_cls(":memory:") as store:
        store.enqueue_new(_make_raw_post("m-zero"))
        snapshot = store.get("m-zero")
        assert snapshot is not None

        with pytest.raises(ValueError):
            store.mark_failed("m-zero", "err", max_retries=-1, retry_backoff_minutes=5)
        with pytest.raises(ValueError):
            store.mark_failed("m-zero", "err", max_retries=2, retry_backoff_minutes=0)
        with pytest.raises(ValueError):
            store.mark_failed("m-zero", "err", max_retries=2, retry_backoff_minutes=-2)

        assert store.get("m-zero") == snapshot

        status = store.mark_failed(
            "m-zero", "immediate fatal", max_retries=0, retry_backoff_minutes=5
        )
        stored = store.get("m-zero")
        assert status == PostStatus.FAILED_PERMANENT
        assert stored is not None
        assert stored.status == PostStatus.FAILED_PERMANENT
        assert stored.retry_count == 1
        assert stored.next_retry_at is None
        assert stored.last_error == "immediate fatal"

        with pytest.raises(not_found_cls):
            store.mark_failed("missing", "err", max_retries=1, retry_backoff_minutes=5)


def test_recover_interrupted_resets_only_processing_without_incrementing_retry_count() -> None:
    """recover_interrupted resets PROCESSING -> PENDING and leaves other statuses untouched."""
    store_cls = _import_store_cls()

    with store_cls(":memory:") as store:
        assert store.recover_interrupted() == 0

        for mid in (
            "m-pending",
            "m-proc-1",
            "m-proc-2",
            "m-processed",
            "m-skipped",
            "m-failed",
            "m-perm",
        ):
            store.enqueue_new(_make_raw_post(mid))

        # Give m-proc-2 a prior retry_count and error before it entered PROCESSING.
        store.mark_failed("m-proc-2", "prior err", max_retries=3, retry_backoff_minutes=5)
        store.mark_processing("m-proc-1")
        store.mark_processing("m-proc-2")

        store.mark_processed("m-processed", "done-recipe")
        store.mark_skipped("m-skipped", "not recipe")
        store.mark_failed("m-failed", "retry later", max_retries=3, retry_backoff_minutes=5)
        store.mark_failed("m-perm", "permanent", max_retries=0, retry_backoff_minutes=5)

        snapshots_untouched = {
            mid: store.get(mid)
            for mid in ("m-pending", "m-processed", "m-skipped", "m-failed", "m-perm")
        }
        proc1_before = store.get("m-proc-1")
        proc2_before = store.get("m-proc-2")
        assert proc1_before is not None and proc2_before is not None

        recovered_count = store.recover_interrupted()
        assert recovered_count == 2

        proc1_after = store.get("m-proc-1")
        proc2_after = store.get("m-proc-2")
        assert proc1_after is not None and proc2_after is not None

        assert proc1_after.status == PostStatus.PENDING
        assert proc1_after.retry_count == 0
        assert proc1_after.updated_at >= proc1_before.updated_at

        assert proc2_after.status == PostStatus.PENDING
        assert proc2_after.retry_count == 1
        assert proc2_after.updated_at >= proc2_before.updated_at

        for mid, expected in snapshots_untouched.items():
            assert store.get(mid) == expected

        # Second call finds nothing left in PROCESSING.
        assert store.recover_interrupted() == 0


def test_clear_image_path_clears_path_is_idempotent_and_validates_existence(
    tmp_path: Path,
) -> None:
    """clear_image_path sets image_path=None, updates updated_at, and validates media_id."""
    store_cls = _import_store_cls()
    not_found_cls = _import_not_found_cls()
    cached = tmp_path / "cached.jpg"

    with store_cls(":memory:") as store:
        store.enqueue_new(_make_raw_post("m-img", image_path=cached))
        before = store.get("m-img")
        assert before is not None and before.image_path == cached

        store.clear_image_path("m-img")
        after = store.get("m-img")
        assert after is not None
        assert after.image_path is None
        assert after.updated_at >= before.updated_at

        # Idempotent when image_path is already None.
        store.clear_image_path("m-img")
        after_second = store.get("m-img")
        assert after_second is not None
        assert after_second.image_path is None
        assert after_second.updated_at >= after.updated_at

        with pytest.raises(not_found_cls):
            store.clear_image_path("missing-img")
