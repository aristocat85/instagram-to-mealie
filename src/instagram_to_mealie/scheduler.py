"""Dual-cycle scheduler coordinating independent sync and process intervals."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

from instagram_to_mealie._validation import strip_non_empty, validate_min_int
from instagram_to_mealie.exceptions import SourceError
from instagram_to_mealie.exporters.base import RecipeExporter
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.pipeline import (
    AppStateStore,
    ProcessCycleResult,
    SyncCycleResult,
    run_process_cycle,
    run_sync_cycle,
)
from instagram_to_mealie.sources.base import PostSource

logger = logging.getLogger(__name__)


def _validate_positive_interval(value: float, name: str) -> float:
    """Validate that a scheduling interval is a finite positive number."""
    if math.isnan(value) or math.isinf(value) or value <= 0:
        raise ValueError(f"{name} must be > 0")
    return value


class DualCycleScheduler:
    """Scheduler running decoupled sync and process cycles on independent intervals."""

    def __init__(
        self,
        source: PostSource,
        store: AppStateStore,
        extractor: RecipeExtractor,
        exporter: RecipeExporter,
        *,
        sync_interval_s: float,
        process_interval_s: float,
        fetch_limit: int,
        max_retries: int,
        retry_backoff_minutes: int,
        rate_limit_backoff_minutes: int = 360,
        backfill_enabled: bool = False,
        backfill_key: str = "default",
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """Initialize the scheduler and validate timing and retry settings."""
        self._source = source
        self._store = store
        self._extractor = extractor
        self._exporter = exporter
        self._sync_interval_s = _validate_positive_interval(sync_interval_s, "sync_interval_s")
        self._process_interval_s = _validate_positive_interval(
            process_interval_s, "process_interval_s"
        )
        self._fetch_limit = validate_min_int(fetch_limit, "fetch_limit", min_value=1)
        self._max_retries = validate_min_int(max_retries, "max_retries", min_value=0)
        self._retry_backoff_minutes = validate_min_int(
            retry_backoff_minutes, "retry_backoff_minutes", min_value=1
        )
        self._rate_limit_backoff_minutes = validate_min_int(
            rate_limit_backoff_minutes, "rate_limit_backoff_minutes", min_value=1
        )
        self._backfill_enabled = backfill_enabled
        self._backfill_key = strip_non_empty(backfill_key, "backfill_key")
        self._clock = clock
        self._sleep_fn = sleep_fn

        initial_now = self._clock()
        self._next_sync_at = initial_now
        self._next_process_at = initial_now

    def _run_sync_step(self) -> SyncCycleResult | None:
        """Execute a single sync cycle, isolating transient source failures."""
        try:
            return run_sync_cycle(
                self._source,
                self._store,
                fetch_limit=self._fetch_limit,
                backfill_enabled=self._backfill_enabled,
                backfill_key=self._backfill_key,
            )
        except SourceError as exc:
            logger.warning("Sync cycle failed with source error: %s", exc)
            return None

    def _run_process_step(self) -> ProcessCycleResult | None:
        """Execute a single process cycle, isolating unexpected crashes."""
        try:
            return run_process_cycle(
                self._store,
                self._extractor,
                self._exporter,
                max_retries=self._max_retries,
                retry_backoff_minutes=self._retry_backoff_minutes,
                rate_limit_backoff_minutes=self._rate_limit_backoff_minutes,
            )
        except Exception:
            logger.exception("Process cycle failed with unexpected error")
            return None

    def _wait_for_next_cycle(self, stop_event: threading.Event | None) -> bool:
        """Wait until the next due cycle, returning True if `stop_event` is triggered."""
        next_due = min(self._next_sync_at, self._next_process_at)
        delay = max(0.0, next_due - self._clock())
        if stop_event is not None:
            return stop_event.wait(delay)
        if delay > 0:
            self._sleep_fn(delay)
        return False

    def step(self) -> tuple[SyncCycleResult | None, ProcessCycleResult | None]:
        """Run any sync and/or process cycle due at the current clock timestamp."""
        now = self._clock()
        sync_result: SyncCycleResult | None = None
        process_result: ProcessCycleResult | None = None

        if now >= self._next_sync_at:
            try:
                sync_result = self._run_sync_step()
            finally:
                self._next_sync_at = now + self._sync_interval_s

        if now >= self._next_process_at:
            try:
                process_result = self._run_process_step()
            finally:
                self._next_process_at = now + self._process_interval_s

        return sync_result, process_result

    def run_forever(
        self,
        *,
        max_iterations: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Recover interrupted work and loop until `max_iterations` or `stop_event`."""
        if max_iterations is not None:
            validate_min_int(max_iterations, "max_iterations", min_value=1)

        recovered = self._store.recover_interrupted()
        if recovered > 0:
            logger.info("Recovered %d interrupted post(s) back to PENDING", recovered)

        iterations = 0
        while stop_event is None or not stop_event.is_set():
            self.step()
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if self._wait_for_next_cycle(stop_event):
                break
