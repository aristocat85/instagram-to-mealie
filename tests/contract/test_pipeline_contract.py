"""Contract tests for Slice 6 pipeline, scheduler, and CLI interfaces."""

from __future__ import annotations

import inspect
import time
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from instagram_to_mealie.models import ExtractedRecipe, PostStatus, RawPost, StoredPost
from instagram_to_mealie.state import SqliteStateStore
from instagram_to_mealie.state.base import StateStore


def _import_pipeline_module() -> Any:
    import instagram_to_mealie.pipeline as pipeline_mod

    return pipeline_mod


def _import_scheduler_module() -> Any:
    import instagram_to_mealie.scheduler as scheduler_mod

    return scheduler_mod


def _import_cli_module() -> Any:
    import instagram_to_mealie.cli as cli_mod

    return cli_mod


def _import_main_module() -> Any:
    import instagram_to_mealie.__main__ as main_mod

    return main_mod


class _StateStoreOnly:
    def exists(self, media_id: str) -> bool:
        return False

    def enqueue_new(self, post: RawPost) -> bool:
        return True

    def get_next_pending(self, now: datetime | None = None) -> StoredPost | None:
        return None

    def mark_processing(self, media_id: str) -> None:
        return None

    def mark_processed(self, media_id: str, mealie_slug: str) -> None:
        return None

    def mark_skipped(self, media_id: str, reason: str) -> None:
        return None

    def mark_failed(
        self,
        media_id: str,
        error: str,
        max_retries: int,
        retry_backoff_minutes: int,
    ) -> PostStatus:
        return PostStatus.FAILED

    def recover_interrupted(self) -> int:
        return 0


class _ContractFakeSource:
    def __init__(self, posts: list[RawPost]) -> None:
        self._posts = list(posts)
        self.seen_known_ids: list[set[str]] = []

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        self.seen_known_ids.append(set(known_media_ids))
        return [post for post in self._posts if post.media_id not in known_media_ids][:limit]


class _ContractFakeExtractor:
    def check_health(self) -> bool:
        return True

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        if "recipe" not in post.caption.lower():
            return None
        return ExtractedRecipe(
            title="Contract Lemon Pasta",
            ingredients=["200g pasta", "1 lemon"],
            instructions=["Boil pasta.", "Toss with lemon."],
            tags=["pasta"],
            source_language="en",
        )


class _ContractFakeExporter:
    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        return f"slug-{source_post.media_id}"


def test_app_state_store_protocol_conformance_and_sqlite_store() -> None:
    """AppStateStore extends StateStore and is satisfied by SqliteStateStore."""
    pipeline_mod = _import_pipeline_module()
    app_state_store_cls = pipeline_mod.AppStateStore

    assert issubclass(app_state_store_cls, Protocol)
    assert issubclass(app_state_store_cls, StateStore)

    # StateStore in state/base.py must remain unchanged without AppStateStore-only methods.
    assert not hasattr(StateStore, "known_media_ids")
    assert not hasattr(StateStore, "clear_image_path")
    assert not hasattr(StateStore, "mark_rate_limited")

    assert list(inspect.signature(app_state_store_cls.known_media_ids).parameters) == ["self"]
    assert list(inspect.signature(app_state_store_cls.clear_image_path).parameters) == [
        "self",
        "media_id",
    ]
    assert list(inspect.signature(app_state_store_cls.mark_rate_limited).parameters) == [
        "self",
        "media_id",
        "error",
        "cooldown_minutes",
    ]

    plain_store = _StateStoreOnly()
    assert isinstance(plain_store, StateStore)
    assert not isinstance(plain_store, app_state_store_cls)

    with SqliteStateStore(":memory:") as sqlite_store:
        assert isinstance(sqlite_store, StateStore)
        assert isinstance(sqlite_store, app_state_store_cls)


def test_pipeline_models_and_process_outcome_contract() -> None:
    """SyncCycleResult, ProcessOutcome, and ProcessCycleResult match documented schemas."""
    pipeline_mod = _import_pipeline_module()
    sync_result_cls = pipeline_mod.SyncCycleResult
    process_outcome_cls = pipeline_mod.ProcessOutcome
    process_result_cls = pipeline_mod.ProcessCycleResult

    assert issubclass(sync_result_cls, BaseModel)
    sync_default = sync_result_cls()
    assert sync_default.fetched_count == 0
    assert sync_default.enqueued_count == 0
    assert sync_default.duplicate_count == 0

    assert issubclass(process_outcome_cls, StrEnum)
    assert [member.value for member in process_outcome_cls] == [
        "IDLE",
        "LLM_UNAVAILABLE",
        "PROCESSED",
        "SKIPPED_NO_RECIPE",
        "FAILED",
        "FAILED_PERMANENT",
    ]

    assert issubclass(process_result_cls, BaseModel)
    process_default = process_result_cls(outcome=process_outcome_cls.IDLE)
    assert process_default.outcome is process_outcome_cls.IDLE
    assert process_default.media_id is None
    assert process_default.mealie_slug is None
    assert process_default.error is None


def test_pipeline_function_signatures() -> None:
    """run_sync_cycle and run_process_cycle expose the documented parameter signatures."""
    pipeline_mod = _import_pipeline_module()

    sync_sig = inspect.signature(pipeline_mod.run_sync_cycle)
    assert list(sync_sig.parameters.keys()) == [
        "source",
        "store",
        "fetch_limit",
        "backfill_enabled",
        "backfill_key",
    ]
    for kw_name in ("fetch_limit", "backfill_enabled", "backfill_key"):
        assert sync_sig.parameters[kw_name].kind is inspect.Parameter.KEYWORD_ONLY
    assert sync_sig.parameters["backfill_enabled"].default is False
    assert sync_sig.parameters["backfill_key"].default == "default"

    proc_sig = inspect.signature(pipeline_mod.run_process_cycle)
    assert list(proc_sig.parameters.keys()) == [
        "store",
        "extractor",
        "exporter",
        "max_retries",
        "retry_backoff_minutes",
        "rate_limit_backoff_minutes",
        "now",
    ]
    for kw_name in ("max_retries", "retry_backoff_minutes", "rate_limit_backoff_minutes", "now"):
        assert proc_sig.parameters[kw_name].kind is inspect.Parameter.KEYWORD_ONLY
    assert proc_sig.parameters["rate_limit_backoff_minutes"].default == 360
    assert proc_sig.parameters["now"].default is None


def test_scheduler_public_signatures() -> None:
    """DualCycleScheduler exposes the documented constructor, step, and run_forever signatures."""
    scheduler_mod = _import_scheduler_module()
    scheduler_cls = scheduler_mod.DualCycleScheduler

    init_sig = inspect.signature(scheduler_cls.__init__)
    init_params = list(init_sig.parameters.keys())
    assert init_params[:5] == ["self", "source", "store", "extractor", "exporter"]
    expected_kw_params = {
        "sync_interval_s",
        "process_interval_s",
        "fetch_limit",
        "max_retries",
        "retry_backoff_minutes",
        "rate_limit_backoff_minutes",
        "backfill_enabled",
        "backfill_key",
        "clock",
        "sleep_fn",
    }
    assert set(init_params[5:]) == expected_kw_params
    for kw_name in expected_kw_params:
        assert init_sig.parameters[kw_name].kind is inspect.Parameter.KEYWORD_ONLY
    assert init_sig.parameters["rate_limit_backoff_minutes"].default == 360
    assert init_sig.parameters["backfill_enabled"].default is False
    assert init_sig.parameters["backfill_key"].default == "default"
    assert init_sig.parameters["clock"].default is time.monotonic
    assert init_sig.parameters["sleep_fn"].default is time.sleep

    step_sig = inspect.signature(scheduler_cls.step)
    assert list(step_sig.parameters.keys()) == ["self"]

    run_sig = inspect.signature(scheduler_cls.run_forever)
    assert list(run_sig.parameters.keys()) == ["self", "max_iterations", "stop_event"]
    assert run_sig.parameters["max_iterations"].kind is inspect.Parameter.KEYWORD_ONLY
    assert run_sig.parameters["max_iterations"].default is None
    assert run_sig.parameters["stop_event"].kind is inspect.Parameter.KEYWORD_ONLY
    assert run_sig.parameters["stop_event"].default is None


def test_cli_and_main_module_contracts() -> None:
    """cli.py and __main__.py expose AppRuntime, build_runtime, and main contracts."""
    cli_mod = _import_cli_module()
    main_mod = _import_main_module()

    assert hasattr(cli_mod, "AppRuntime")
    assert hasattr(cli_mod, "build_runtime")
    assert hasattr(cli_mod, "main")
    assert callable(cli_mod.AppRuntime.close)

    build_sig = inspect.signature(cli_mod.build_runtime)
    assert list(build_sig.parameters.keys()) == ["settings"]

    main_sig = inspect.signature(cli_mod.main)
    assert list(main_sig.parameters.keys()) == [
        "argv",
        "runtime_factory",
        "login_fn",
        "session_id_login_fn",
    ]
    assert main_sig.parameters["argv"].default is None
    assert main_sig.parameters["runtime_factory"].kind is inspect.Parameter.KEYWORD_ONLY
    assert main_sig.parameters["runtime_factory"].default is cli_mod.build_runtime
    assert main_sig.parameters["login_fn"].kind is inspect.Parameter.KEYWORD_ONLY
    assert callable(main_sig.parameters["login_fn"].default)
    assert main_sig.parameters["session_id_login_fn"].kind is inspect.Parameter.KEYWORD_ONLY
    assert callable(main_sig.parameters["session_id_login_fn"].default)

    assert hasattr(main_mod, "main")


def test_end_to_end_pipeline_contract_with_sqlite_and_fakes(tmp_path: Path) -> None:
    """Sync and process cycles coordinate cleanly across SqliteStateStore and fakes."""
    pipeline_mod = _import_pipeline_module()

    img_1 = tmp_path / "post_1.jpg"
    img_2 = tmp_path / "post_2.jpg"
    img_1.write_bytes(b"synthetic-jpeg-1")
    img_2.write_bytes(b"synthetic-jpeg-2")

    post_1 = RawPost(
        media_id="media-001",
        shortcode="CODE001",
        url="https://example.com/p/CODE001/",
        author="synthetic_chef",
        caption="Recipe: 200g pasta and 1 lemon.",
        image_path=img_1,
        fetched_at=datetime(2026, 2, 1, 10, 0, 0, tzinfo=UTC),
    )
    post_2 = RawPost(
        media_id="media-002",
        shortcode="CODE002",
        url="https://example.com/p/CODE002/",
        author="synthetic_chef",
        caption="Sunny afternoon walk in the park.",
        image_path=img_2,
        fetched_at=datetime(2026, 2, 1, 10, 5, 0, tzinfo=UTC),
    )

    source = _ContractFakeSource([post_1, post_2])
    extractor = _ContractFakeExtractor()
    exporter = _ContractFakeExporter()

    with SqliteStateStore(":memory:") as store:
        sync_res = pipeline_mod.run_sync_cycle(source, store, fetch_limit=10)
        assert sync_res.fetched_count == 2
        assert sync_res.enqueued_count == 2
        assert sync_res.duplicate_count == 0

        res_1 = pipeline_mod.run_process_cycle(
            store, extractor, exporter, max_retries=2, retry_backoff_minutes=10
        )
        assert res_1.outcome is pipeline_mod.ProcessOutcome.PROCESSED
        assert res_1.media_id == "media-001"
        assert res_1.mealie_slug == "slug-media-001"
        assert not img_1.exists()
        stored_1 = store.get("media-001")
        assert stored_1 is not None
        assert stored_1.status is PostStatus.PROCESSED
        assert stored_1.image_path is None

        res_2 = pipeline_mod.run_process_cycle(
            store, extractor, exporter, max_retries=2, retry_backoff_minutes=10
        )
        assert res_2.outcome is pipeline_mod.ProcessOutcome.SKIPPED_NO_RECIPE
        assert res_2.media_id == "media-002"
        assert not img_2.exists()
        stored_2 = store.get("media-002")
        assert stored_2 is not None
        assert stored_2.status is PostStatus.SKIPPED_NO_RECIPE
        assert stored_2.image_path is None

        res_3 = pipeline_mod.run_process_cycle(
            store, extractor, exporter, max_retries=2, retry_backoff_minutes=10
        )
        assert res_3.outcome is pipeline_mod.ProcessOutcome.IDLE

        second_sync = pipeline_mod.run_sync_cycle(source, store, fetch_limit=10)
        assert second_sync.fetched_count == 0
        assert source.seen_known_ids[-1] == {"media-001", "media-002"}
