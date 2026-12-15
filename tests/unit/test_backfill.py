"""Unit and integration tests for Slice 10 cursor-based collection backfill."""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
import pytest
import yaml
from instagrapi.exceptions import (
    ChallengeRequired,
    ClientError,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
)
from pydantic import BaseModel

from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.exceptions import (
    SourceAuthError,
    SourceError,
    SourceRateLimitError,
    StateError,
)
from instagram_to_mealie.models import ExtractedRecipe, PostStatus, RawPost, StoredPost
from instagram_to_mealie.sources.base import PostSource
from instagram_to_mealie.state import SqliteStateStore
from instagram_to_mealie.state.base import StateStore

REPO_ROOT = Path(__file__).resolve().parents[2]

_SETTING_ENV_KEYS = {
    "ig_username",
    "ig_collection_name",
    "ig_session_file",
    "ig_fetch_limit_per_sync",
    "ig_sync_interval_hours",
    "ig_backfill_enabled",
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


def _import_models_module() -> Any:
    import instagram_to_mealie.models as models_mod

    return models_mod


def _import_instagrapi_module() -> Any:
    import instagram_to_mealie.sources.instagrapi_source as source_mod

    return source_mod


def _import_pipeline_module() -> Any:
    import instagram_to_mealie.pipeline as pipeline_mod

    return pipeline_mod


def _import_scheduler_module() -> Any:
    import instagram_to_mealie.scheduler as scheduler_mod

    return scheduler_mod


def _import_cli_module() -> Any:
    import instagram_to_mealie.cli as cli_mod

    return cli_mod


def _make_post(
    media_id: str,
    *,
    shortcode: str | None = None,
    caption: str = "Synthetic recipe: 200g pasta, 1 tbsp olive oil.",
    fetched_at: datetime | None = None,
) -> RawPost:
    code = shortcode or f"SC_{media_id}"
    return RawPost(
        media_id=media_id,
        shortcode=code,
        url=f"https://example.com/p/{code}/",
        author="synthetic_chef",
        caption=caption,
        fetched_at=fetched_at or datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC),
    )


def _clear_setting_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)


def _write_options_file(
    path: Path,
    tmp_path: Path,
    *,
    extra: dict[str, Any] | None = None,
) -> Path:
    payload: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Rezepte",
        "ollama_base_url": "http://localhost:11434",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": "synthetic-mealie-token",
        "data_dir": str(tmp_path / "data"),
        "ig_fetch_limit_per_sync": 5,
        "process_interval_seconds": 10,
        "max_retries": 1,
        "retry_backoff_minutes": 5,
    }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestBackfillModels:
    """Tests for BackfillChunkResult and BackfillState Pydantic models."""

    def test_backfill_chunk_result_defaults_and_cursor_normalization(self) -> None:
        models_mod = _import_models_module()
        chunk_cls = models_mod.BackfillChunkResult

        assert issubclass(chunk_cls, BaseModel)
        default_chunk = chunk_cls()
        assert default_chunk.posts == []
        assert default_chunk.next_cursor is None

        post = _make_post("chunk-1")
        with_cursor = chunk_cls(posts=[post], next_cursor="cursor_page_2")
        assert with_cursor.posts == [post]
        assert with_cursor.next_cursor == "cursor_page_2"

        for blank in ("", "   ", "\t\n "):
            normalized = chunk_cls(posts=[post], next_cursor=blank)
            assert normalized.next_cursor is None

    def test_backfill_state_defaults_and_fields(self) -> None:
        models_mod = _import_models_module()
        state_cls = models_mod.BackfillState

        assert issubclass(state_cls, BaseModel)
        default_state = state_cls()
        assert default_state.cursor is None
        assert default_state.completed is False
        assert default_state.updated_at is None

        ts = datetime(2026, 4, 1, 14, 30, 0, tzinfo=UTC)
        populated = state_cls(cursor="cur-99", completed=True, updated_at=ts)
        assert populated.cursor == "cur-99"
        assert populated.completed is True
        assert populated.updated_at == ts


class TestBackfillSettings:
    """Tests for AppSettings.ig_backfill_enabled configuration."""

    def test_ig_backfill_enabled_defaults_true(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _clear_setting_env(monkeypatch)
        monkeypatch.chdir(tmp_path)
        opts = _write_options_file(tmp_path / "options.json", tmp_path)

        settings = load_settings(options_path=opts, env_file=None)
        assert settings.ig_backfill_enabled is True

    def test_ig_backfill_enabled_overridable_via_options_json(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _clear_setting_env(monkeypatch)
        monkeypatch.chdir(tmp_path)
        opts = _write_options_file(
            tmp_path / "options.json",
            tmp_path,
            extra={"ig_backfill_enabled": False},
        )

        settings = load_settings(options_path=opts, env_file=None)
        assert settings.ig_backfill_enabled is False

    def test_ig_backfill_enabled_overridable_via_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _clear_setting_env(monkeypatch)
        monkeypatch.chdir(tmp_path)
        opts = _write_options_file(
            tmp_path / "options.json",
            tmp_path,
            extra={"ig_backfill_enabled": True},
        )
        monkeypatch.setenv("IG_BACKFILL_ENABLED", "false")

        settings = load_settings(options_path=opts, env_file=None)
        assert settings.ig_backfill_enabled is False

        monkeypatch.setenv("IG_BACKFILL_ENABLED", "true")
        opts_false = _write_options_file(
            tmp_path / "options_false.json",
            tmp_path,
            extra={"ig_backfill_enabled": False},
        )
        settings_env_wins = load_settings(options_path=opts_false, env_file=None)
        assert settings_env_wins.ig_backfill_enabled is True


class TestSqliteBackfillStateStore:
    """Tests for SqliteStateStore backfill persistence methods."""

    def test_sync_state_table_and_default_state(self, tmp_path: Path) -> None:
        db_path = tmp_path / "backfill.sqlite"
        with SqliteStateStore(db_path) as store:
            state = store.get_backfill_state("Rezepte")
            assert state.cursor is None
            assert state.completed is False
            assert state.updated_at is None

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='sync_state';"
            ).fetchone()
        assert row is not None

    def test_save_upsert_cursor_normalization_and_reopen_persistence(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / "backfill_persist.sqlite"
        with SqliteStateStore(db_path) as store1:
            store1.save_backfill_state("Rezepte", cursor="  cursor-page-1  ", completed=False)
            state1 = store1.get_backfill_state("Rezepte")
            assert state1.cursor == "cursor-page-1"
            assert state1.completed is False
            assert state1.updated_at is not None
            assert state1.updated_at.tzinfo is UTC

            # Upsert with blank cursor normalizes to None and persists completed=True.
            store1.save_backfill_state("Rezepte", cursor="   ", completed=True)
            state2 = store1.get_backfill_state("Rezepte")
            assert state2.cursor is None
            assert state2.completed is True
            assert state2.updated_at is not None
            assert state2.updated_at >= state1.updated_at

        with SqliteStateStore(db_path) as store2:
            reopened = store2.get_backfill_state("Rezepte")
            assert reopened.cursor is None
            assert reopened.completed is True
            assert reopened.updated_at == state2.updated_at

    def test_separate_keys_and_reset_backfill_state(self, tmp_path: Path) -> None:
        db_path = tmp_path / "backfill_keys.sqlite"
        with SqliteStateStore(db_path) as store:
            store.save_backfill_state("Baking", cursor="bake-cur-1", completed=False)
            store.save_backfill_state("Salads", cursor=None, completed=True)

            assert store.get_backfill_state("Baking").cursor == "bake-cur-1"
            assert store.get_backfill_state("Salads").completed is True

            # Reset existing key leaves sibling keys untouched.
            store.reset_backfill_state("Salads")
            reset_salads = store.get_backfill_state("Salads")
            assert reset_salads.cursor is None
            assert reset_salads.completed is False
            assert reset_salads.updated_at is not None
            assert reset_salads.updated_at.tzinfo is UTC

            baking = store.get_backfill_state("Baking")
            assert baking.cursor == "bake-cur-1"
            assert baking.completed is False

            # Reset absent key inserts a clean reset row.
            store.reset_backfill_state("NeverSyncedBefore")
            fresh = store.get_backfill_state("NeverSyncedBefore")
            assert fresh.cursor is None
            assert fresh.completed is False
            assert fresh.updated_at is not None

        with SqliteStateStore(db_path) as reopened:
            assert reopened.get_backfill_state("Salads").completed is False
            assert reopened.get_backfill_state("Salads").cursor is None
            assert reopened.get_backfill_state("Baking").cursor == "bake-cur-1"

    @pytest.mark.parametrize("blank_key", ["", "   ", "\t\n"])
    def test_blank_collection_key_rejected(self, blank_key: str) -> None:
        with SqliteStateStore(":memory:") as store:
            with pytest.raises(ValueError, match="collection_key"):
                store.get_backfill_state(blank_key)
            with pytest.raises(ValueError, match="collection_key"):
                store.save_backfill_state(blank_key, cursor="c1", completed=False)
            with pytest.raises(ValueError, match="collection_key"):
                store.reset_backfill_state(blank_key)

    def test_closed_store_raises_state_error(self) -> None:
        store = SqliteStateStore(":memory:")
        store.close()

        with pytest.raises(StateError):
            store.get_backfill_state("Rezepte")
        with pytest.raises(StateError):
            store.save_backfill_state("Rezepte", cursor="c1", completed=False)
        with pytest.raises(StateError):
            store.reset_backfill_state("Rezepte")


@dataclass
class _FakeCollection:
    id: str | int
    name: str


@dataclass
class _FakeUser:
    username: str | None = "synthetic_chef"


@dataclass
class _FakeMedia:
    pk: int | str
    code: str
    caption_text: str | None = "Recipe caption"
    user: _FakeUser | None = field(default_factory=_FakeUser)
    thumbnail_url: str | None = None


class _BaseFakeClient:
    """Fake implementing InstagrapiClientProtocol WITHOUT chunked backfill."""

    def __init__(self, *, collections: Sequence[Any] = ()) -> None:
        self._collections = list(collections)
        self.load_calls: list[Path] = []
        self.dump_calls: list[Path] = []

    def load_settings(self, path: Path) -> dict[str, Any]:
        self.load_calls.append(path)
        return {"uuids": {"phone_id": "synthetic-phone"}}

    def dump_settings(self, path: Path) -> bool:
        self.dump_calls.append(path)
        path.write_text(json.dumps({"refreshed": True}), encoding="utf-8")
        return True

    def login(self, username: str, password: str, verification_code: str = "") -> bool:
        return True

    def collections(self) -> Sequence[Any]:
        return list(self._collections)

    def collection_medias(
        self,
        collection_pk: str,
        amount: int = 21,
        last_media_pk: int = 0,
    ) -> Sequence[Any]:
        return []


class _ChunkedFakeClient(_BaseFakeClient):
    """Fake implementing both InstagrapiClientProtocol and ChunkedCollectionClientProtocol."""

    def __init__(
        self,
        *,
        collections: Sequence[Any] = (),
        chunk_result: tuple[Sequence[Any], str] = ((), ""),
        chunk_exc: Exception | None = None,
        dump_exc: Exception | None = None,
    ) -> None:
        super().__init__(collections=collections)
        self._chunk_result = chunk_result
        self._chunk_exc = chunk_exc
        self._dump_exc = dump_exc
        self.chunk_calls: list[tuple[str, str]] = []

    def dump_settings(self, path: Path) -> bool:
        self.dump_calls.append(path)
        if self._dump_exc is not None:
            raise self._dump_exc
        path.write_text(json.dumps({"refreshed": True}), encoding="utf-8")
        return True

    def collection_medias_v1_chunk(
        self,
        collection_pk: str,
        max_id: str = "",
    ) -> tuple[Sequence[Any], str]:
        self.chunk_calls.append((collection_pk, max_id))
        if self._chunk_exc is not None:
            raise self._chunk_exc
        items, next_max_id = self._chunk_result
        return list(items), next_max_id


def _create_session_file(tmp_path: Path) -> Path:
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"session": "synthetic"}), encoding="utf-8")
    return session_file


class TestInstagrapiFetchBackfillChunk:
    """Tests for InstagrapiCollectionSource.fetch_backfill_chunk."""

    def test_chunked_protocol_and_no_early_stop_skips_known_downloads(
        self,
        tmp_path: Path,
    ) -> None:
        source_mod = _import_instagrapi_module()
        chunk_proto = source_mod.ChunkedCollectionClientProtocol
        assert isinstance(chunk_proto, type)

        session_file = _create_session_file(tmp_path)
        cache_dir = tmp_path / "media_cache"
        downloaded_urls: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            downloaded_urls.append(str(request.url))
            return httpx.Response(
                200,
                content=b"fake-jpeg-bytes",
                headers={"content-type": "image/jpeg"},
            )

        http_client = httpx.Client(transport=httpx.MockTransport(_handler))
        medias = [
            _FakeMedia(
                pk="101",
                code="KNOWN101",
                thumbnail_url="https://cdn.example.test/known101.jpg",
            ),
            _FakeMedia(
                pk="102",
                code="NEW102",
                caption_text="Unseen pasta",
                thumbnail_url="https://cdn.example.test/new102.jpg",
            ),
            _FakeMedia(
                pk="103",
                code="KNOWN103",
                thumbnail_url="https://cdn.example.test/known103.jpg",
            ),
            _FakeMedia(
                pk="",
                code="EMPTYPK",
                thumbnail_url="https://cdn.example.test/emptypk.jpg",
            ),
            _FakeMedia(
                pk="104",
                code="",
                thumbnail_url="https://cdn.example.test/emptycode.jpg",
            ),
            _FakeMedia(
                pk="105",
                code="NEW105",
                caption_text="Unseen soup",
                thumbnail_url="https://cdn.example.test/new105.jpg",
            ),
        ]
        ig_client = _ChunkedFakeClient(
            collections=[_FakeCollection(id="col-42", name="Rezepte")],
            chunk_result=(medias, "  cursor_next_page  "),
        )
        assert isinstance(ig_client, chunk_proto)

        source = source_mod.InstagrapiCollectionSource(
            "synthetic_user",
            "Rezepte",
            session_file,
            cache_dir,
            client=ig_client,
            http_client=http_client,
        )
        try:
            result = source.fetch_backfill_chunk(
                cursor="cursor_page_1",
                known_media_ids={"101", "103"},
            )
        finally:
            source.close()
            http_client.close()

        assert ig_client.chunk_calls == [("col-42", "cursor_page_1")]
        assert ig_client.dump_calls == [session_file]
        assert [p.media_id for p in result.posts] == ["102", "105"]
        assert result.next_cursor == "cursor_next_page"
        # Known items (101, 103) and skipped invalid items did not trigger image downloads.
        assert downloaded_urls == [
            "https://cdn.example.test/new102.jpg",
            "https://cdn.example.test/new105.jpg",
        ]

    def test_cursor_none_passes_empty_max_id_and_blank_next_cursor_normalizes_none(
        self,
        tmp_path: Path,
    ) -> None:
        source_mod = _import_instagrapi_module()
        session_file = _create_session_file(tmp_path)
        ig_client = _ChunkedFakeClient(
            collections=[_FakeCollection(id="col-9", name="Rezepte")],
            chunk_result=([_FakeMedia(pk="201", code="LAST201")], "   "),
        )

        with source_mod.InstagrapiCollectionSource(
            "synthetic_user",
            "Rezepte",
            session_file,
            tmp_path / "cache",
            client=ig_client,
        ) as source:
            result = source.fetch_backfill_chunk(cursor=None)

        assert ig_client.chunk_calls == [("col-9", "")]
        assert [p.media_id for p in result.posts] == ["201"]
        assert result.next_cursor is None

    def test_non_chunked_client_raises_source_error(self, tmp_path: Path) -> None:
        source_mod = _import_instagrapi_module()
        session_file = _create_session_file(tmp_path)
        non_chunked_client = _BaseFakeClient(
            collections=[_FakeCollection(id="col-1", name="Rezepte")],
        )
        assert not isinstance(non_chunked_client, source_mod.ChunkedCollectionClientProtocol)

        with (
            source_mod.InstagrapiCollectionSource(
                "synthetic_user",
                "Rezepte",
                session_file,
                tmp_path / "cache",
                client=non_chunked_client,
            ) as source,
            pytest.raises(SourceError),
        ):
            source.fetch_backfill_chunk(cursor=None)

    @pytest.mark.parametrize(
        ("exc_factory", "expected_error"),
        [
            (lambda: LoginRequired("session expired"), SourceAuthError),
            (lambda: ChallengeRequired("challenge"), SourceAuthError),
            (lambda: RateLimitError("rate limited"), SourceRateLimitError),
            (lambda: PleaseWaitFewMinutes("slow down"), SourceRateLimitError),
            (lambda: ClientError("bad cursor"), SourceError),
        ],
    )
    def test_instagrapi_exceptions_mapped_consistently(
        self,
        tmp_path: Path,
        exc_factory: Callable[[], Exception],
        expected_error: type[Exception],
    ) -> None:
        source_mod = _import_instagrapi_module()
        session_file = _create_session_file(tmp_path)
        ig_client = _ChunkedFakeClient(
            collections=[_FakeCollection(id="col-1", name="Rezepte")],
            chunk_exc=exc_factory(),
        )

        with (
            source_mod.InstagrapiCollectionSource(
                "synthetic_user",
                "Rezepte",
                session_file,
                tmp_path / "cache",
                client=ig_client,
            ) as source,
            pytest.raises(expected_error),
        ):
            source.fetch_backfill_chunk(cursor="cur-1")

    def test_dump_settings_oserror_is_best_effort(self, tmp_path: Path) -> None:
        source_mod = _import_instagrapi_module()
        session_file = _create_session_file(tmp_path)
        ig_client = _ChunkedFakeClient(
            collections=[_FakeCollection(id="col-1", name="Rezepte")],
            chunk_result=([_FakeMedia(pk="301", code="CODE301")], ""),
            dump_exc=OSError("read-only fs"),
        )

        with source_mod.InstagrapiCollectionSource(
            "synthetic_user",
            "Rezepte",
            session_file,
            tmp_path / "cache",
            client=ig_client,
        ) as source:
            result = source.fetch_backfill_chunk()

        assert [p.media_id for p in result.posts] == ["301"]
        assert result.next_cursor is None


class _ForwardOnlySource:
    def __init__(self, posts: list[RawPost] | None = None) -> None:
        self._posts = list(posts or [])
        self.forward_calls: list[tuple[set[str], int]] = []

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        self.forward_calls.append((set(known_media_ids), limit))
        return [p for p in self._posts if p.media_id not in known_media_ids][:limit]


class _FakeBackfillSource(_ForwardOnlySource):
    def __init__(
        self,
        *,
        forward_posts: list[RawPost] | None = None,
        backfill_pages: dict[str | None, Any] | None = None,
        on_forward: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(forward_posts)
        self._pages = dict(backfill_pages or {})
        self._on_forward = on_forward
        self.backfill_calls: list[tuple[str | None, set[str] | None]] = []

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        if self._on_forward is not None:
            self._on_forward()
        return super().fetch_new_posts(known_media_ids, limit)

    def fetch_backfill_chunk(
        self,
        *,
        cursor: str | None = None,
        known_media_ids: set[str] | None = None,
    ) -> Any:
        self.backfill_calls.append((cursor, set(known_media_ids) if known_media_ids else set()))
        outcome = self._pages.get(cursor)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            models_mod = _import_models_module()
            return models_mod.BackfillChunkResult(posts=[], next_cursor=None)
        return outcome


class _NonBackfillAppStore:
    """Implements AppStateStore without BackfillStateStore methods."""

    def __init__(self) -> None:
        self._posts: dict[str, RawPost] = {}

    def exists(self, media_id: str) -> bool:
        return media_id in self._posts

    def enqueue_new(self, post: RawPost) -> bool:
        if post.media_id in self._posts:
            return False
        self._posts[post.media_id] = post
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

    def known_media_ids(self) -> set[str]:
        return set(self._posts)

    def clear_image_path(self, media_id: str) -> None:
        return None

    def mark_rate_limited(self, media_id: str, error: str, cooldown_minutes: int) -> None:
        return None


class TestPipelineBackfill:
    """Tests for run_sync_cycle backfill behavior and protocols."""

    def test_backfill_protocols_and_preserved_base_contracts(self) -> None:
        pipeline_mod = _import_pipeline_module()
        source_mod = _import_instagrapi_module()

        assert issubclass(pipeline_mod.BackfillPostSource, Protocol)
        assert issubclass(pipeline_mod.BackfillStateStore, Protocol)

        # Base protocols must remain untouched per Slice 10 spec.
        assert not hasattr(StateStore, "get_backfill_state")
        assert not hasattr(StateStore, "save_backfill_state")
        assert not hasattr(StateStore, "reset_backfill_state")
        assert not hasattr(PostSource, "fetch_backfill_chunk")
        assert not hasattr(source_mod.InstagrapiClientProtocol, "collection_medias_v1_chunk")

        with SqliteStateStore(":memory:") as store:
            assert isinstance(store, pipeline_mod.BackfillStateStore)
        assert not isinstance(_NonBackfillAppStore(), pipeline_mod.BackfillStateStore)

    def test_multi_cycle_pagination_and_completion_short_circuit(self) -> None:
        pipeline_mod = _import_pipeline_module()
        models_mod = _import_models_module()

        fwd_post = _make_post("fwd-1")
        page1_posts = [_make_post("bf-1"), _make_post("bf-2")]
        page2_posts = [_make_post("bf-3"), _make_post("fwd-1")]  # fwd-1 is already known/duplicate

        source = _FakeBackfillSource(
            forward_posts=[fwd_post],
            backfill_pages={
                None: models_mod.BackfillChunkResult(posts=page1_posts, next_cursor="cursor1"),
                "cursor1": models_mod.BackfillChunkResult(posts=page2_posts, next_cursor=None),
            },
        )

        with SqliteStateStore(":memory:") as store:
            # Cycle 1: forward sync + backfill page 1 -> cursor1 stored.
            res1 = pipeline_mod.run_sync_cycle(
                source,
                store,
                fetch_limit=10,
                backfill_enabled=True,
                backfill_key="Rezepte",
            )
            assert res1.fetched_count == 1
            assert res1.enqueued_count == 1
            assert res1.duplicate_count == 0
            assert res1.backfill_fetched_count == 2
            assert res1.backfill_enqueued_count == 2
            assert res1.backfill_completed is False
            assert len(source.backfill_calls) == 1
            assert source.backfill_calls[0][0] is None
            assert source.backfill_calls[0][1] == {"fwd-1"}

            state1 = store.get_backfill_state("Rezepte")
            assert state1.cursor == "cursor1"
            assert state1.completed is False

            # Cycle 2: resumes from cursor1, reaches next_cursor=None -> completed=True.
            res2 = pipeline_mod.run_sync_cycle(
                source,
                store,
                fetch_limit=10,
                backfill_enabled=True,
                backfill_key="Rezepte",
            )
            assert res2.fetched_count == 0
            assert res2.backfill_fetched_count == 2
            assert res2.backfill_enqueued_count == 1  # bf-3 only; fwd-1 already exists
            assert res2.backfill_completed is True
            assert len(source.backfill_calls) == 2
            assert source.backfill_calls[1][0] == "cursor1"
            assert source.backfill_calls[1][1] == {"fwd-1", "bf-1", "bf-2"}

            state2 = store.get_backfill_state("Rezepte")
            assert state2.cursor is None
            assert state2.completed is True

            # Cycle 3: completed=True -> 0 backfill calls, forward sync still executes.
            res3 = pipeline_mod.run_sync_cycle(
                source,
                store,
                fetch_limit=10,
                backfill_enabled=True,
                backfill_key="Rezepte",
            )
            assert res3.backfill_fetched_count == 0
            assert res3.backfill_enqueued_count == 0
            assert res3.backfill_completed is True
            assert len(source.backfill_calls) == 2
            assert len(source.forward_calls) == 3

    def test_stale_cursor_source_error_resets_cursor_and_preserves_forward_counts(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        pipeline_mod = _import_pipeline_module()

        fwd_post = _make_post("fwd-stale-1")
        source = _FakeBackfillSource(
            forward_posts=[fwd_post],
            backfill_pages={"stale-cursor": SourceError("invalid max_id cursor")},
        )

        with SqliteStateStore(":memory:") as store:
            store.save_backfill_state("Rezepte", cursor="stale-cursor", completed=False)
            with caplog.at_level(logging.WARNING, logger="instagram_to_mealie"):
                res = pipeline_mod.run_sync_cycle(
                    source,
                    store,
                    fetch_limit=5,
                    backfill_enabled=True,
                    backfill_key="Rezepte",
                )

            assert res.fetched_count == 1
            assert res.enqueued_count == 1
            assert res.duplicate_count == 0
            assert res.backfill_fetched_count == 0
            assert res.backfill_enqueued_count == 0
            assert res.backfill_completed is False

            reset_state = store.get_backfill_state("Rezepte")
            assert reset_state.cursor is None
            assert reset_state.completed is False

        assert any(record.levelno >= logging.WARNING for record in caplog.records)

    @pytest.mark.parametrize(
        "exc",
        [
            SourceAuthError("session expired"),
            SourceRateLimitError("throttled"),
        ],
    )
    def test_auth_and_rate_limit_errors_propagate_even_with_existing_cursor(
        self,
        exc: Exception,
    ) -> None:
        pipeline_mod = _import_pipeline_module()
        source = _FakeBackfillSource(backfill_pages={"cur-1": exc})

        with SqliteStateStore(":memory:") as store:
            store.save_backfill_state("Rezepte", cursor="cur-1", completed=False)
            with pytest.raises(type(exc)):
                pipeline_mod.run_sync_cycle(
                    source,
                    store,
                    fetch_limit=5,
                    backfill_enabled=True,
                    backfill_key="Rezepte",
                )
            preserved = store.get_backfill_state("Rezepte")
            assert preserved.cursor == "cur-1"
            assert preserved.completed is False

    def test_disabled_or_non_backfill_source_or_store_skips_cleanly(self) -> None:
        pipeline_mod = _import_pipeline_module()
        models_mod = _import_models_module()

        backfill_source = _FakeBackfillSource(
            forward_posts=[_make_post("f1")],
            backfill_pages={
                None: models_mod.BackfillChunkResult(posts=[_make_post("b1")], next_cursor="c1"),
            },
        )
        with SqliteStateStore(":memory:") as store:
            res_disabled = pipeline_mod.run_sync_cycle(
                backfill_source,
                store,
                fetch_limit=5,
                backfill_enabled=False,
                backfill_key="Rezepte",
            )
            assert res_disabled.fetched_count == 1
            assert res_disabled.backfill_fetched_count == 0
            assert res_disabled.backfill_enqueued_count == 0
            assert res_disabled.backfill_completed is False
            assert backfill_source.backfill_calls == []

        forward_only = _ForwardOnlySource([_make_post("f2")])
        with SqliteStateStore(":memory:") as store:
            res_non_bf_source = pipeline_mod.run_sync_cycle(
                forward_only,
                store,
                fetch_limit=5,
                backfill_enabled=True,
                backfill_key="Rezepte",
            )
            assert res_non_bf_source.fetched_count == 1
            assert res_non_bf_source.backfill_fetched_count == 0
            assert res_non_bf_source.backfill_completed is False

        plain_store = _NonBackfillAppStore()
        res_non_bf_store = pipeline_mod.run_sync_cycle(
            backfill_source,
            plain_store,
            fetch_limit=5,
            backfill_enabled=True,
            backfill_key="Rezepte",
        )
        assert res_non_bf_store.fetched_count == 1
        assert res_non_bf_store.backfill_fetched_count == 0
        assert backfill_source.backfill_calls == []


class _FakeExtractor:
    def check_health(self) -> bool:
        return True

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        return None


class _FakeExporter:
    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        return f"slug-{source_post.media_id}"


@dataclass
class _FakeRuntime:
    store: AppStateStoreLike
    source: Any
    extractor: _FakeExtractor
    exporter: _FakeExporter
    closed: bool = field(default=False, init=False)

    def close(self) -> None:
        self.closed = True
        close_fn = getattr(self.store, "close", None)
        if callable(close_fn):
            close_fn()


AppStateStoreLike = SqliteStateStore | _NonBackfillAppStore


class TestSchedulerAndCliBackfill:
    """Tests for DualCycleScheduler and CLI backfill wiring."""

    def test_scheduler_forwards_backfill_enabled_and_key(self) -> None:
        scheduler_mod = _import_scheduler_module()
        models_mod = _import_models_module()

        source = _FakeBackfillSource(
            forward_posts=[_make_post("sched-fwd")],
            backfill_pages={
                None: models_mod.BackfillChunkResult(
                    posts=[_make_post("sched-bf-1")],
                    next_cursor="sched-cur-1",
                ),
            },
        )

        with SqliteStateStore(":memory:") as store:
            scheduler = scheduler_mod.DualCycleScheduler(
                source,
                store,
                _FakeExtractor(),
                _FakeExporter(),
                sync_interval_s=60.0,
                process_interval_s=60.0,
                fetch_limit=5,
                max_retries=1,
                retry_backoff_minutes=5,
                backfill_enabled=True,
                backfill_key="Dinner Ideas",
                clock=lambda: 100.0,
                sleep_fn=lambda _s: None,
            )
            sync_res, _ = scheduler.step()

            assert sync_res is not None
            assert sync_res.backfill_fetched_count == 1
            assert sync_res.backfill_enqueued_count == 1
            assert store.get_backfill_state("Dinner Ideas").cursor == "sched-cur-1"

    def test_cli_sync_once_forwards_backfill_settings_and_respects_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _clear_setting_env(monkeypatch)
        monkeypatch.chdir(tmp_path)
        cli_mod = _import_cli_module()
        models_mod = _import_models_module()

        # Enabled (default True)
        opts_enabled = _write_options_file(
            tmp_path / "opts_enabled.json",
            tmp_path,
            extra={"ig_collection_name": "Lunch Ideas"},
        )
        source_enabled = _FakeBackfillSource(
            backfill_pages={
                None: models_mod.BackfillChunkResult(
                    posts=[_make_post("cli-bf-1")],
                    next_cursor="cli-cur-1",
                ),
            },
        )
        store_enabled = SqliteStateStore(":memory:")
        runtime_enabled = _FakeRuntime(
            store=store_enabled,
            source=source_enabled,
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )
        exit_enabled = cli_mod.main(
            ["--options-path", str(opts_enabled), "--no-env-file", "sync-once"],
            runtime_factory=lambda _s: runtime_enabled,
        )
        assert exit_enabled == 0
        assert len(source_enabled.backfill_calls) == 1
        assert runtime_enabled.closed

        # Verify persisted state before closing by reopening file-backed DB.
        db_file = tmp_path / "cli_state.sqlite"
        with SqliteStateStore(db_file) as file_store:
            runtime_file = _FakeRuntime(
                store=file_store,
                source=_FakeBackfillSource(
                    backfill_pages={
                        None: models_mod.BackfillChunkResult(
                            posts=[_make_post("cli-bf-2")],
                            next_cursor="cli-cur-2",
                        ),
                    },
                ),
                extractor=_FakeExtractor(),
                exporter=_FakeExporter(),
            )
            assert (
                cli_mod.main(
                    ["--options-path", str(opts_enabled), "--no-env-file", "sync-once"],
                    runtime_factory=lambda _s: runtime_file,
                )
                == 0
            )
        with SqliteStateStore(db_file) as verify_store:
            assert verify_store.get_backfill_state("Lunch Ideas").cursor == "cli-cur-2"

        # Disabled via options.json
        opts_disabled = _write_options_file(
            tmp_path / "opts_disabled.json",
            tmp_path,
            extra={"ig_collection_name": "Lunch Ideas", "ig_backfill_enabled": False},
        )
        source_disabled = _FakeBackfillSource(
            backfill_pages={
                None: models_mod.BackfillChunkResult(
                    posts=[_make_post("cli-bf-3")],
                    next_cursor="cli-cur-3",
                ),
            },
        )
        runtime_disabled = _FakeRuntime(
            store=SqliteStateStore(":memory:"),
            source=source_disabled,
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )
        exit_disabled = cli_mod.main(
            ["--options-path", str(opts_disabled), "--no-env-file", "sync-once"],
            runtime_factory=lambda _s: runtime_disabled,
        )
        assert exit_disabled == 0
        assert source_disabled.backfill_calls == []

    def test_cli_sync_once_reset_backfill_flag_resets_before_syncing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _clear_setting_env(monkeypatch)
        monkeypatch.chdir(tmp_path)
        cli_mod = _import_cli_module()
        models_mod = _import_models_module()

        opts = _write_options_file(
            tmp_path / "opts_reset.json",
            tmp_path,
            extra={"ig_collection_name": "Soups"},
        )
        db_file = tmp_path / "reset_state.sqlite"
        with SqliteStateStore(db_file) as seed_store:
            seed_store.save_backfill_state("Soups", cursor="old-cursor", completed=True)

        source = _FakeBackfillSource(
            backfill_pages={
                None: models_mod.BackfillChunkResult(
                    posts=[_make_post("reset-bf-1")],
                    next_cursor="fresh-cursor-1",
                ),
            },
        )
        runtime = _FakeRuntime(
            store=SqliteStateStore(db_file),
            source=source,
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "sync-once", "--reset-backfill"],
            runtime_factory=lambda _s: runtime,
        )
        assert exit_code == 0
        assert len(source.backfill_calls) == 1
        assert source.backfill_calls[0][0] is None

        with SqliteStateStore(db_file) as verify_store:
            state = verify_store.get_backfill_state("Soups")
            assert state.cursor == "fresh-cursor-1"
            assert state.completed is False

    def test_cli_run_forwards_backfill_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _clear_setting_env(monkeypatch)
        monkeypatch.chdir(tmp_path)
        cli_mod = _import_cli_module()
        models_mod = _import_models_module()

        opts = _write_options_file(
            tmp_path / "opts_run.json",
            tmp_path,
            extra={"ig_collection_name": "Desserts", "ig_backfill_enabled": True},
        )
        db_file = tmp_path / "run_state.sqlite"
        source = _FakeBackfillSource(
            forward_posts=[_make_post("run-fwd-1")],
            backfill_pages={
                None: models_mod.BackfillChunkResult(
                    posts=[_make_post("run-bf-1")],
                    next_cursor="run-cur-1",
                ),
            },
            on_forward=lambda: signal.raise_signal(signal.SIGTERM),
        )
        runtime = _FakeRuntime(
            store=SqliteStateStore(db_file),
            source=source,
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "run"],
            runtime_factory=lambda _s: runtime,
        )
        assert exit_code == 0
        assert len(source.backfill_calls) == 1
        assert source.backfill_calls[0][0] is None

        with SqliteStateStore(db_file) as verify_store:
            state = verify_store.get_backfill_state("Desserts")
            assert state.cursor == "run-cur-1"
            assert state.completed is False


class TestHomeAssistantBackfillPackaging:
    """Tests for homeassistant/config.yaml ig_backfill_enabled exposure."""

    def test_homeassistant_config_includes_ig_backfill_enabled_and_loads_cleanly(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _clear_setting_env(monkeypatch)
        monkeypatch.chdir(tmp_path)

        config_path = REPO_ROOT / "homeassistant" / "config.yaml"
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)

        options = loaded["options"]
        schema = loaded["schema"]
        assert "ig_backfill_enabled" in options
        assert options["ig_backfill_enabled"] is True
        assert schema.get("ig_backfill_enabled") == "bool"
        assert "ig_backfill_enabled" in AppSettings.model_fields

        test_options = dict(options)
        test_options.update(
            {
                "ig_username": "synthetic_ha_user",
                "ig_collection_name": "Saved Recipes",
                "ollama_base_url": "http://ollama.example.test:11434",
                "mealie_base_url": "https://mealie.example.test",
                "mealie_api_token": "synthetic-ha-mealie-token",
            }
        )
        options_file = tmp_path / "options.json"
        options_file.write_text(json.dumps(test_options), encoding="utf-8")

        settings = load_settings(options_path=options_file, env_file=None)
        assert settings.ig_backfill_enabled is True
