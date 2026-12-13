"""Unit tests for DualCycleScheduler."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any

import pytest

from instagram_to_mealie.exceptions import SourceError
from instagram_to_mealie.models import ExtractedRecipe, PostStatus, RawPost
from instagram_to_mealie.state import SqliteStateStore


def _import_scheduler_module() -> Any:
    import instagram_to_mealie.scheduler as scheduler_mod

    return scheduler_mod


def _import_pipeline_module() -> Any:
    import instagram_to_mealie.pipeline as pipeline_mod

    return pipeline_mod


def _make_post(media_id: str = "sched-1") -> RawPost:
    return RawPost(
        media_id=media_id,
        shortcode=f"SC_{media_id}",
        url=f"https://example.com/p/SC_{media_id}/",
        author="synthetic_chef",
        caption="Recipe: 1 cup oats, 2 cups water.",
        fetched_at=datetime(2026, 3, 5, 9, 0, 0, tzinfo=UTC),
    )


def _make_recipe(title: str = "Morning Oats") -> ExtractedRecipe:
    return ExtractedRecipe(
        title=title,
        ingredients=["1 cup oats", "2 cups water"],
        instructions=["Simmer oats in water for 5 minutes."],
        tags=["breakfast"],
        source_language="en",
    )


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


class _FakeSource:
    def __init__(
        self,
        *,
        batches: list[list[RawPost] | Exception] | None = None,
        events: list[str] | None = None,
        clock: _FakeClock | None = None,
    ) -> None:
        self._batches = list(batches or [])
        self._events = events if events is not None else []
        self._clock = clock
        self.call_times: list[float] = []

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        self._events.append("sync")
        if self._clock is not None:
            self.call_times.append(self._clock())
        if not self._batches:
            return []
        item = self._batches.pop(0)
        if isinstance(item, Exception):
            raise item
        return [p for p in item if p.media_id not in known_media_ids][:limit]


class _FakeExtractor:
    def __init__(
        self,
        *,
        healthy: bool = True,
        recipe: ExtractedRecipe | None = None,
        error: Exception | None = None,
        events: list[str] | None = None,
        clock: _FakeClock | None = None,
    ) -> None:
        self._healthy = healthy
        self._recipe = recipe
        self._error = error
        self._events = events if events is not None else []
        self._clock = clock
        self.extract_times: list[float] = []

    def check_health(self) -> bool:
        return self._healthy

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        self._events.append("extract")
        if self._clock is not None:
            self.extract_times.append(self._clock())
        if self._error is not None:
            raise self._error
        return self._recipe


class _FakeExporter:
    def __init__(self, *, events: list[str] | None = None) -> None:
        self._events = events if events is not None else []

    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        self._events.append("export")
        return f"slug-{source_post.media_id}"


class _TrackingStore(SqliteStateStore):
    def __init__(self) -> None:
        super().__init__(":memory:")
        self.recover_calls = 0

    def recover_interrupted(self) -> int:
        self.recover_calls += 1
        return super().recover_interrupted()


class TestDualCycleSchedulerValidation:
    """Tests for constructor and run_forever argument validation."""

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("sync_interval_s", 0.0),
            ("sync_interval_s", -5.0),
            ("process_interval_s", 0.0),
            ("process_interval_s", -1.0),
            ("fetch_limit", 0),
            ("fetch_limit", -2),
            ("max_retries", -1),
            ("retry_backoff_minutes", 0),
            ("retry_backoff_minutes", -3),
        ],
    )
    def test_constructor_rejects_invalid_arguments(self, field: str, value: float | int) -> None:
        scheduler_mod = _import_scheduler_module()
        kwargs: dict[str, Any] = {
            "sync_interval_s": 60.0,
            "process_interval_s": 10.0,
            "fetch_limit": 5,
            "max_retries": 2,
            "retry_backoff_minutes": 10,
            "clock": _FakeClock(),
            "sleep_fn": lambda _d: None,
        }
        kwargs[field] = value

        with SqliteStateStore(":memory:") as store, pytest.raises(ValueError):
            scheduler_mod.DualCycleScheduler(
                _FakeSource(),
                store,
                _FakeExtractor(),
                _FakeExporter(),
                **kwargs,
            )

    def test_constructor_allows_zero_max_retries(self) -> None:
        scheduler_mod = _import_scheduler_module()
        with SqliteStateStore(":memory:") as store:
            sched = scheduler_mod.DualCycleScheduler(
                _FakeSource(),
                store,
                _FakeExtractor(),
                _FakeExporter(),
                sync_interval_s=60.0,
                process_interval_s=10.0,
                fetch_limit=5,
                max_retries=0,
                retry_backoff_minutes=1,
                clock=_FakeClock(),
                sleep_fn=lambda _d: None,
            )
            assert sched is not None

    @pytest.mark.parametrize("bad_max_iterations", [0, -1, -10])
    def test_run_forever_rejects_non_positive_max_iterations(
        self, bad_max_iterations: int
    ) -> None:
        scheduler_mod = _import_scheduler_module()
        with SqliteStateStore(":memory:") as store:
            sched = scheduler_mod.DualCycleScheduler(
                _FakeSource(),
                store,
                _FakeExtractor(),
                _FakeExporter(),
                sync_interval_s=60.0,
                process_interval_s=10.0,
                fetch_limit=5,
                max_retries=1,
                retry_backoff_minutes=5,
                clock=_FakeClock(),
                sleep_fn=lambda _d: None,
            )
            with pytest.raises(ValueError, match="max_iterations"):
                sched.run_forever(max_iterations=bad_max_iterations)


class TestDualCycleSchedulerExecution:
    """Tests for step scheduling, error resilience, startup recovery, and stop conditions."""

    def test_initial_step_runs_sync_before_process(self) -> None:
        scheduler_mod = _import_scheduler_module()
        pipeline_mod = _import_pipeline_module()
        events: list[str] = []
        clock = _FakeClock(initial=10.0)
        post = _make_post("first-1")
        source = _FakeSource(batches=[[post]], events=events, clock=clock)
        extractor = _FakeExtractor(recipe=_make_recipe(), events=events, clock=clock)
        exporter = _FakeExporter(events=events)

        with SqliteStateStore(":memory:") as store:
            sched = scheduler_mod.DualCycleScheduler(
                source,
                store,
                extractor,
                exporter,
                sync_interval_s=100.0,
                process_interval_s=30.0,
                fetch_limit=10,
                max_retries=2,
                retry_backoff_minutes=5,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            sync_res, proc_res = sched.step()

            assert events == ["sync", "extract", "export"]
            assert sync_res is not None
            assert sync_res.enqueued_count == 1
            assert proc_res is not None
            assert proc_res.outcome is pipeline_mod.ProcessOutcome.PROCESSED
            assert proc_res.media_id == "first-1"

            # Before either interval elapses, step() does nothing.
            clock.now = 25.0
            idle_sync, idle_proc = sched.step()
            assert idle_sync is None
            assert idle_proc is None

    def test_independent_intervals_over_simulated_time(self) -> None:
        scheduler_mod = _import_scheduler_module()
        clock = _FakeClock(initial=0.0)
        # Provide one new post at t=0 and one at t=100 so process runs extract when items exist,
        # plus we verify IDLE process runs via a custom wrapper or store get_next_pending count.
        post_0 = _make_post("t0")
        post_100 = _make_post("t100")
        source = _FakeSource(batches=[[post_0], [post_100]], clock=clock)
        extractor = _FakeExtractor(recipe=_make_recipe(), clock=clock)
        exporter = _FakeExporter()

        class _CountingStore(SqliteStateStore):
            def __init__(self) -> None:
                super().__init__(":memory:")
                self.pending_check_times: list[float] = []

            def get_next_pending(self, now: datetime | None = None) -> Any:
                self.pending_check_times.append(clock())
                return super().get_next_pending(now=now)

        with _CountingStore() as store:
            sched = scheduler_mod.DualCycleScheduler(
                source,
                store,
                extractor,
                exporter,
                sync_interval_s=100.0,
                process_interval_s=30.0,
                fetch_limit=10,
                max_retries=2,
                retry_backoff_minutes=5,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            sched.run_forever(max_iterations=5)

            assert source.call_times == [0.0, 100.0]
            assert store.pending_check_times == [0.0, 30.0, 60.0, 90.0]
            assert clock.sleeps == [30.0, 30.0, 30.0, 10.0]
            assert clock.now == 100.0

    def test_survives_source_error_and_continues_process_cycle(self) -> None:
        scheduler_mod = _import_scheduler_module()
        pipeline_mod = _import_pipeline_module()
        clock = _FakeClock(initial=50.0)
        post_pending = _make_post("already-queued")
        post_later = _make_post("synced-later")
        source = _FakeSource(
            batches=[SourceError("instagram temporarily unreachable"), [post_later]],
            clock=clock,
        )
        extractor = _FakeExtractor(recipe=_make_recipe(), clock=clock)
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post_pending)
            sched = scheduler_mod.DualCycleScheduler(
                source,
                store,
                extractor,
                exporter,
                sync_interval_s=60.0,
                process_interval_s=20.0,
                fetch_limit=5,
                max_retries=2,
                retry_backoff_minutes=5,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            sync_res, proc_res = sched.step()
            assert sync_res is None
            assert proc_res is not None
            assert proc_res.outcome is pipeline_mod.ProcessOutcome.PROCESSED
            assert proc_res.media_id == "already-queued"

            # Sync interval was still advanced, so at t=60 only process runs, not sync.
            clock.now = 70.0
            sync_res_2, proc_res_2 = sched.step()
            assert sync_res_2 is None
            assert proc_res_2 is not None
            assert proc_res_2.outcome is pipeline_mod.ProcessOutcome.IDLE
            assert len(source.call_times) == 1

            # At t=110 (50 + 60), sync runs again and succeeds.
            clock.now = 110.0
            sync_res_3, proc_res_3 = sched.step()
            assert sync_res_3 is not None
            assert sync_res_3.enqueued_count == 1
            assert proc_res_3 is not None
            assert proc_res_3.outcome is pipeline_mod.ProcessOutcome.PROCESSED
            assert proc_res_3.media_id == "synced-later"

    def test_survives_unexpected_process_exception_and_recovers(self) -> None:
        scheduler_mod = _import_scheduler_module()
        pipeline_mod = _import_pipeline_module()
        clock = _FakeClock(initial=0.0)
        post = _make_post("crash-test")
        source = _FakeSource(batches=[[post]], clock=clock)

        class _FlakyExtractor:
            def __init__(self) -> None:
                self.calls = 0

            def check_health(self) -> bool:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("unexpected internal crash")
                return True

            def extract(self, post: RawPost) -> ExtractedRecipe | None:
                return _make_recipe()

        extractor = _FlakyExtractor()
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            sched = scheduler_mod.DualCycleScheduler(
                source,
                store,
                extractor,
                exporter,
                sync_interval_s=100.0,
                process_interval_s=25.0,
                fetch_limit=5,
                max_retries=2,
                retry_backoff_minutes=5,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            sync_res, proc_res = sched.step()
            assert sync_res is not None
            assert sync_res.enqueued_count == 1
            assert proc_res is None

            # Process schedule advanced by 25s; next process run at t=25 recovers.
            clock.now = 25.0
            sync_res_2, proc_res_2 = sched.step()
            assert sync_res_2 is None
            assert proc_res_2 is not None
            assert proc_res_2.outcome is pipeline_mod.ProcessOutcome.PROCESSED

    def test_run_forever_calls_recover_interrupted_on_startup(self) -> None:
        scheduler_mod = _import_scheduler_module()
        clock = _FakeClock(initial=0.0)
        post = _make_post("interrupted-1")
        source = _FakeSource(batches=[], clock=clock)
        extractor = _FakeExtractor(recipe=_make_recipe(), clock=clock)
        exporter = _FakeExporter()

        with _TrackingStore() as store:
            store.enqueue_new(post)
            store.mark_processing(post.media_id)

            sched = scheduler_mod.DualCycleScheduler(
                source,
                store,
                extractor,
                exporter,
                sync_interval_s=60.0,
                process_interval_s=10.0,
                fetch_limit=5,
                max_retries=2,
                retry_backoff_minutes=5,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            sched.run_forever(max_iterations=1)

            assert store.recover_calls == 1
            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.PROCESSED

    def test_run_forever_stops_immediately_when_stop_event_already_set(self) -> None:
        scheduler_mod = _import_scheduler_module()
        clock = _FakeClock(initial=0.0)
        source = _FakeSource(batches=[[_make_post("never-fetched")]], clock=clock)
        extractor = _FakeExtractor(recipe=_make_recipe(), clock=clock)
        exporter = _FakeExporter()
        stop_event = threading.Event()
        stop_event.set()

        with _TrackingStore() as store:
            sched = scheduler_mod.DualCycleScheduler(
                source,
                store,
                extractor,
                exporter,
                sync_interval_s=60.0,
                process_interval_s=10.0,
                fetch_limit=5,
                max_retries=2,
                retry_backoff_minutes=5,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            sched.run_forever(stop_event=stop_event)

            assert store.recover_calls == 1
            assert source.call_times == []
            assert clock.sleeps == []

    def test_run_forever_exits_when_stop_event_set_during_iteration(self) -> None:
        scheduler_mod = _import_scheduler_module()
        clock = _FakeClock(initial=0.0)
        stop_event = threading.Event()

        class _StoppingSource(_FakeSource):
            def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
                posts = super().fetch_new_posts(known_media_ids, limit)
                stop_event.set()
                return posts

        source = _StoppingSource(batches=[[]], clock=clock)
        extractor = _FakeExtractor(recipe=_make_recipe(), clock=clock)
        exporter = _FakeExporter()

        with _TrackingStore() as store:
            sched = scheduler_mod.DualCycleScheduler(
                source,
                store,
                extractor,
                exporter,
                sync_interval_s=60.0,
                process_interval_s=10.0,
                fetch_limit=5,
                max_retries=2,
                retry_backoff_minutes=5,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            sched.run_forever(stop_event=stop_event)

            assert len(source.call_times) == 1
            # Wait used stop_event.wait(delay) which returned immediately without calling sleep_fn.
            assert clock.sleeps == []
