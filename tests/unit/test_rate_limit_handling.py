"""Unit tests for Slice 8 rate-limit state handling, scheduler/CLI forwarding, and packaging."""

from __future__ import annotations

import json
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.exceptions import (
    ExtractorError,
    LlmRateLimitError,
    PostNotFoundError,
)
from instagram_to_mealie.models import ExtractedRecipe, LlmProvider, PostStatus, RawPost
from instagram_to_mealie.state import SqliteStateStore

REPO_ROOT = Path(__file__).resolve().parents[2]

_SETTING_ENV_KEYS = {
    "ig_username",
    "ig_collection_name",
    "ig_session_file",
    "ig_fetch_limit_per_sync",
    "ig_sync_interval_hours",
    "process_interval_seconds",
    "max_retries",
    "retry_backoff_minutes",
    "rate_limit_backoff_minutes",
    "llm_provider",
    "llm_target_language",
    "llm_fallback_to_ollama",
    "ollama_base_url",
    "ollama_model",
    "ollama_target_language",
    "ollama_pipeline_mode",
    "ollama_health_timeout_s",
    "ollama_inference_timeout_s",
    "gemini_api_key",
    "gemini_model",
    "gemini_fallback_models",
    "gemini_base_url",
    "gemini_timeout_s",
    "mealie_base_url",
    "mealie_api_token",
    "mealie_default_tags",
    "mealie_include_original_caption",
    "data_dir",
    "sqlite_path",
    "media_cache_dir",
    "log_level",
    "log_format",
}


def _import_pipeline_module() -> Any:
    import instagram_to_mealie.pipeline as pipeline_mod

    return pipeline_mod


def _import_scheduler_module() -> Any:
    import instagram_to_mealie.scheduler as scheduler_mod

    return scheduler_mod


def _import_cli_module() -> Any:
    import instagram_to_mealie.cli as cli_mod

    return cli_mod


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate working directory for every test."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _make_post(
    media_id: str = "rate-limit-1",
    *,
    image_path: Path | None = None,
    fetched_at: datetime | None = None,
) -> RawPost:
    return RawPost(
        media_id=media_id,
        shortcode=f"SC_{media_id}",
        url=f"https://example.com/p/SC_{media_id}/",
        author="synthetic_chef",
        caption="Recipe: 200g spaghetti, 2 cloves garlic.",
        image_path=image_path,
        fetched_at=fetched_at or datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC),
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
        posts: list[RawPost] | None = None,
        *,
        on_fetch: Callable[[], None] | None = None,
    ) -> None:
        self._posts = list(posts or [])
        self._on_fetch = on_fetch

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        if self._on_fetch is not None:
            self._on_fetch()
        return [p for p in self._posts if p.media_id not in known_media_ids][:limit]


class _FakeExtractor:
    def __init__(
        self,
        *,
        healthy: bool = True,
        recipe: ExtractedRecipe | None = None,
        error: Exception | None = None,
    ) -> None:
        self._healthy = healthy
        self._recipe = recipe
        self._error = error

    def check_health(self) -> bool:
        return self._healthy

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        if self._error is not None:
            raise self._error
        return self._recipe


class _FakeExporter:
    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        return f"slug-{source_post.media_id}"


@dataclass
class _FakeRuntime:
    store: SqliteStateStore
    source: _FakeSource
    extractor: _FakeExtractor
    exporter: _FakeExporter
    close_calls: int = field(default=0, init=False)

    def close(self) -> None:
        self.close_calls += 1
        self.store.close()


class TestSqliteStateStoreMarkRateLimited:
    """Tests for SqliteStateStore.mark_rate_limited."""

    def test_raises_post_not_found_for_unknown_media_id(self) -> None:
        with SqliteStateStore(":memory:") as store, pytest.raises(PostNotFoundError):
            store.mark_rate_limited("unknown-media-id", "429 quota", cooldown_minutes=60)

    @pytest.mark.parametrize("bad_cooldown", [0, -1, -360])
    def test_raises_value_error_for_non_positive_cooldown(self, bad_cooldown: int) -> None:
        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(_make_post("rl-bad-cooldown"))
            before = store.get("rl-bad-cooldown")
            with pytest.raises(ValueError):
                store.mark_rate_limited(
                    "rl-bad-cooldown", "429 quota", cooldown_minutes=bad_cooldown
                )
            assert store.get("rl-bad-cooldown") == before

    def test_sets_failed_cooldown_and_preserves_retry_count_across_repeated_calls(self) -> None:
        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(_make_post("rl-preserve"))
            # Advance retry_count to 1 via a normal failure first.
            status = store.mark_failed(
                "rl-preserve",
                "transient parse error",
                max_retries=3,
                retry_backoff_minutes=5,
            )
            assert status is PostStatus.FAILED
            initial_state = store.get("rl-preserve")
            assert initial_state is not None
            assert initial_state.retry_count == 1

            for idx, cooldown in enumerate((360, 180, 90), start=1):
                before_call = datetime.now(UTC)
                store.mark_rate_limited(
                    "rl-preserve",
                    f"rate limit #{idx}",
                    cooldown_minutes=cooldown,
                )
                after_call = datetime.now(UTC)

                stored = store.get("rl-preserve")
                assert stored is not None
                assert stored.status is PostStatus.FAILED
                assert stored.last_error == f"rate limit #{idx}"
                assert stored.retry_count == 1
                assert stored.updated_at >= initial_state.updated_at
                assert stored.next_retry_at is not None
                expected_low = before_call + timedelta(minutes=cooldown) - timedelta(seconds=2)
                expected_high = after_call + timedelta(minutes=cooldown) + timedelta(seconds=2)
                assert expected_low <= stored.next_retry_at <= expected_high

                # Respects next_retry_at eligibility boundary.
                not_yet = stored.next_retry_at - timedelta(seconds=1)
                assert store.get_next_pending(now=not_yet) is None
                due = store.get_next_pending(now=stored.next_retry_at)
                assert due is not None and due.media_id == "rl-preserve"


class TestRunProcessCycleRateLimitHandling:
    """Tests for run_process_cycle handling LlmRateLimitError without burning retries."""

    @pytest.mark.parametrize("bad_cooldown", [0, -1, -60])
    def test_rejects_invalid_rate_limit_backoff_minutes(self, bad_cooldown: int) -> None:
        pipeline_mod = _import_pipeline_module()
        with (
            SqliteStateStore(":memory:") as store,
            pytest.raises(ValueError, match="rate_limit_backoff_minutes"),
        ):
            pipeline_mod.run_process_cycle(
                store,
                _FakeExtractor(),
                _FakeExporter(),
                max_retries=3,
                retry_backoff_minutes=10,
                rate_limit_backoff_minutes=bad_cooldown,
            )

    def test_rate_limit_defers_with_cooldown_retains_image_and_never_burns_retries(
        self, tmp_path: Path
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "cached_post.jpg"
        img.write_bytes(b"synthetic-image-bytes")
        post = _make_post("rl-cycle-1", image_path=img)
        exc = LlmRateLimitError("429 quota exceeded across all models")
        extractor = _FakeExtractor(healthy=True, error=exc)
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)

            # Even with max_retries=0 and repeated rate-limit hits, retry_count stays 0
            # and status never transitions to FAILED_PERMANENT.
            current_now: datetime | None = None
            for _ in range(3):
                before_call = datetime.now(UTC)
                result = pipeline_mod.run_process_cycle(
                    store,
                    extractor,
                    exporter,
                    max_retries=0,
                    retry_backoff_minutes=5,
                    rate_limit_backoff_minutes=240,
                    now=current_now,
                )
                after_call = datetime.now(UTC)

                assert result.outcome is pipeline_mod.ProcessOutcome.FAILED
                assert result.media_id == post.media_id
                assert result.error == str(exc)

                stored = store.get(post.media_id)
                assert stored is not None
                assert stored.status is PostStatus.FAILED
                assert stored.retry_count == 0
                assert stored.last_error == str(exc)
                assert stored.image_path == img
                assert img.exists()
                assert stored.next_retry_at is not None
                expected_low = before_call + timedelta(minutes=240) - timedelta(seconds=2)
                expected_high = after_call + timedelta(minutes=240) + timedelta(seconds=2)
                assert expected_low <= stored.next_retry_at <= expected_high
                current_now = stored.next_retry_at + timedelta(seconds=1)

    def test_non_rate_limit_extractor_error_still_uses_mark_failed(self, tmp_path: Path) -> None:
        pipeline_mod = _import_pipeline_module()
        img = tmp_path / "perm_err.jpg"
        img.write_bytes(b"synthetic-image-bytes")
        post = _make_post("non-rl-1", image_path=img)
        extractor = _FakeExtractor(healthy=True, error=ExtractorError("401 unauthorized"))
        exporter = _FakeExporter()

        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(post)
            result = pipeline_mod.run_process_cycle(
                store,
                extractor,
                exporter,
                max_retries=0,
                retry_backoff_minutes=5,
                rate_limit_backoff_minutes=360,
            )

            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.FAILED_PERMANENT
            assert stored.retry_count == 1
            assert stored.image_path is None

        assert result.outcome is pipeline_mod.ProcessOutcome.FAILED_PERMANENT
        assert not img.exists()


class TestSchedulerAndCliRateLimitForwarding:
    """Tests that DualCycleScheduler and CLI forward rate_limit_backoff_minutes."""

    @pytest.mark.parametrize("bad_cooldown", [0, -1, -120])
    def test_scheduler_rejects_invalid_rate_limit_backoff_minutes(self, bad_cooldown: int) -> None:
        scheduler_mod = _import_scheduler_module()
        clock = _FakeClock()
        with SqliteStateStore(":memory:") as store, pytest.raises(ValueError):
            scheduler_mod.DualCycleScheduler(
                _FakeSource(),
                store,
                _FakeExtractor(),
                _FakeExporter(),
                sync_interval_s=60.0,
                process_interval_s=10.0,
                fetch_limit=5,
                max_retries=2,
                retry_backoff_minutes=10,
                rate_limit_backoff_minutes=bad_cooldown,
                clock=clock,
                sleep_fn=clock.sleep,
            )

    def test_scheduler_forwards_rate_limit_backoff_minutes_to_process_cycle(self) -> None:
        scheduler_mod = _import_scheduler_module()
        clock = _FakeClock()
        post = _make_post("sched-rl-1")

        with SqliteStateStore(":memory:") as store:
            scheduler = scheduler_mod.DualCycleScheduler(
                _FakeSource([post]),
                store,
                _FakeExtractor(healthy=True, error=LlmRateLimitError("429 quota")),
                _FakeExporter(),
                sync_interval_s=60.0,
                process_interval_s=10.0,
                fetch_limit=5,
                max_retries=0,
                retry_backoff_minutes=5,
                rate_limit_backoff_minutes=480,
                clock=clock,
                sleep_fn=clock.sleep,
            )

            before = datetime.now(UTC)
            _, process_res = scheduler.step()
            after = datetime.now(UTC)

            assert process_res is not None
            assert process_res.media_id == post.media_id
            stored = store.get(post.media_id)
            assert stored is not None
            assert stored.status is PostStatus.FAILED
            assert stored.retry_count == 0
            assert stored.next_retry_at is not None
            assert (
                before + timedelta(minutes=480) - timedelta(seconds=2)
                <= stored.next_retry_at
                <= after + timedelta(minutes=480) + timedelta(seconds=2)
            )

    def test_cli_process_once_forwards_rate_limit_backoff_minutes(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        opts = tmp_path / "opts.json"
        opts.write_text(
            json.dumps(
                {
                    "ig_username": "synthetic_user",
                    "ig_collection_name": "Saved Recipes",
                    "ollama_base_url": "http://localhost:11434",
                    "mealie_base_url": "https://mealie.example.test",
                    "mealie_api_token": "synthetic-mealie-token",
                    "data_dir": str(tmp_path / "data"),
                    "max_retries": 0,
                    "retry_backoff_minutes": 5,
                    "rate_limit_backoff_minutes": 180,
                }
            ),
            encoding="utf-8",
        )

        img = tmp_path / "cli_rl.jpg"
        img.write_bytes(b"synthetic-jpg")
        store = SqliteStateStore(":memory:")
        post = _make_post("cli-proc-rl-1", image_path=img)
        store.enqueue_new(post)

        runtime = _FakeRuntime(
            store=store,
            source=_FakeSource(),
            extractor=_FakeExtractor(healthy=True, error=LlmRateLimitError("429 quota")),
            exporter=_FakeExporter(),
        )

        before = datetime.now(UTC)
        # Re-open/read before runtime.close() closes the :memory: connection:
        observed_stored: list[Any] = []
        orig_close = runtime.close

        def _capture_and_close() -> None:
            observed_stored.append(store.get(post.media_id))
            orig_close()

        runtime.close = _capture_and_close  # type: ignore[method-assign]

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "process-once"],
            runtime_factory=lambda _s: runtime,
        )
        after = datetime.now(UTC)

        assert exit_code == 1
        assert len(observed_stored) == 1
        stored = observed_stored[0]
        assert stored is not None
        assert stored.status is PostStatus.FAILED
        assert stored.retry_count == 0
        assert img.exists()
        assert stored.next_retry_at is not None
        assert (
            before + timedelta(minutes=180) - timedelta(seconds=2)
            <= stored.next_retry_at
            <= after + timedelta(minutes=180) + timedelta(seconds=2)
        )

    def test_cli_run_forwards_rate_limit_backoff_minutes(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        opts = tmp_path / "opts.json"
        opts.write_text(
            json.dumps(
                {
                    "ig_username": "synthetic_user",
                    "ig_collection_name": "Saved Recipes",
                    "ollama_base_url": "http://localhost:11434",
                    "mealie_base_url": "https://mealie.example.test",
                    "mealie_api_token": "synthetic-mealie-token",
                    "data_dir": str(tmp_path / "data"),
                    "max_retries": 0,
                    "retry_backoff_minutes": 5,
                    "rate_limit_backoff_minutes": 720,
                }
            ),
            encoding="utf-8",
        )

        post = _make_post("cli-run-rl-1")
        store = SqliteStateStore(":memory:")
        runtime = _FakeRuntime(
            store=store,
            source=_FakeSource(
                [post],
                on_fetch=lambda: signal.raise_signal(signal.SIGINT),
            ),
            extractor=_FakeExtractor(healthy=True, error=LlmRateLimitError("429 quota")),
            exporter=_FakeExporter(),
        )

        observed_stored: list[Any] = []
        orig_close = runtime.close

        def _capture_and_close() -> None:
            observed_stored.append(store.get(post.media_id))
            orig_close()

        runtime.close = _capture_and_close  # type: ignore[method-assign]

        before = datetime.now(UTC)
        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "run"],
            runtime_factory=lambda _s: runtime,
        )
        after = datetime.now(UTC)

        assert exit_code == 0
        assert len(observed_stored) == 1
        stored = observed_stored[0]
        assert stored is not None
        assert stored.status is PostStatus.FAILED
        assert stored.retry_count == 0
        assert stored.next_retry_at is not None
        assert (
            before + timedelta(minutes=720) - timedelta(seconds=2)
            <= stored.next_retry_at
            <= after + timedelta(minutes=720) + timedelta(seconds=2)
        )


class TestSlice8PackagingAlignment:
    """Tests that homeassistant/config.yaml exposes and validates Slice 8 options."""

    def test_homeassistant_config_yaml_includes_slice8_options_and_schema(self) -> None:
        config_path = REPO_ROOT / "homeassistant" / "config.yaml"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert isinstance(config, dict)

        options = config["options"]
        schema = config["schema"]
        assert isinstance(options, dict)
        assert isinstance(schema, dict)

        for key in (
            "gemini_fallback_models",
            "llm_fallback_to_ollama",
            "rate_limit_backoff_minutes",
        ):
            assert key in options
            assert key in schema
            assert key in AppSettings.model_fields

        assert options["gemini_fallback_models"] == []
        assert options["llm_fallback_to_ollama"] is False
        assert options["rate_limit_backoff_minutes"] == 360

    def test_homeassistant_config_options_with_slice8_fields_load_cleanly(
        self, tmp_path: Path
    ) -> None:
        config_path = REPO_ROOT / "homeassistant" / "config.yaml"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        options = dict(config["options"])
        options.update(
            {
                "ig_username": "synthetic_ha_user",
                "ig_collection_name": "Saved Recipes",
                "mealie_base_url": "https://mealie.example.test",
                "mealie_api_token": "synthetic-ha-mealie-token",
                "llm_provider": "gemini",
                "gemini_api_key": "synthetic-ha-gemini-key",
                "gemini_fallback_models": ["gemini-2.5-flash-lite", "gemini-2.0-flash"],
                "llm_fallback_to_ollama": True,
                "ollama_base_url": "http://ollama.example.test:11434",
                "rate_limit_backoff_minutes": 180,
            }
        )

        options_file = tmp_path / "options.json"
        options_file.write_text(json.dumps(options), encoding="utf-8")

        settings = load_settings(options_path=options_file, env_file=None)
        assert settings.llm_provider is LlmProvider.GEMINI
        assert settings.gemini_fallback_models == ["gemini-2.5-flash-lite", "gemini-2.0-flash"]
        assert settings.llm_fallback_to_ollama is True
        assert settings.ollama_base_url == "http://ollama.example.test:11434"
        assert settings.rate_limit_backoff_minutes == 180
