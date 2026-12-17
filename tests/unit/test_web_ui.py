"""Unit tests for Slice 11 Web UI models, config, SQLite queries, server, HTML, and CLI."""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.exceptions import PostNotFoundError, StateError
from instagram_to_mealie.logging_utils import REDACTED_PLACEHOLDER
from instagram_to_mealie.models import ExtractedRecipe, PostStatus, RawPost
from instagram_to_mealie.state.sqlite_store import SqliteStateStore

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
    "web_ui_enabled",
    "web_ui_host",
    "web_ui_port",
}


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate cwd for every unit test."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _make_settings(**overrides: Any) -> AppSettings:
    defaults: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "ollama_base_url": "http://ollama.example.test:11434",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": "synthetic-mealie-secret-token",
    }
    defaults.update(overrides)
    return AppSettings(**defaults)


def _make_raw_post(
    media_id: str,
    *,
    shortcode: str | None = None,
    author: str = "synthetic_cook",
    caption: str = "Synthetic recipe caption.",
    image_path: Path | None = None,
    fetched_at: datetime | None = None,
) -> RawPost:
    code = shortcode or f"SC_{media_id}"
    return RawPost(
        media_id=media_id,
        shortcode=code,
        url=f"https://instagram.example.test/p/{code}/",
        author=author,
        caption=caption,
        image_path=image_path,
        fetched_at=fetched_at or datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC),
    )


def _write_options_file(
    path: Path,
    tmp_path: Path,
    *,
    extra: dict[str, Any] | None = None,
) -> Path:
    payload: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "ollama_base_url": "http://ollama.example.test:11434",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": "synthetic-mealie-token-xyz",
        "data_dir": str(tmp_path / "data"),
        "ig_fetch_limit_per_sync": 5,
        "process_interval_seconds": 10,
    }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestModelsAndSettings:
    """Unit tests for PostSortField, SortOrder, and AppSettings Web UI fields."""

    def test_sort_enums_values_and_invalid_coercion(self) -> None:
        from instagram_to_mealie.models import PostSortField, SortOrder

        assert PostSortField("fetched_at") is PostSortField.FETCHED_AT
        assert PostSortField("updated_at") is PostSortField.UPDATED_AT
        assert PostSortField("status") is PostSortField.STATUS
        assert PostSortField("author") is PostSortField.AUTHOR
        assert PostSortField("retry_count") is PostSortField.RETRY_COUNT
        assert SortOrder("asc") is SortOrder.ASC
        assert SortOrder("desc") is SortOrder.DESC

        with pytest.raises(ValueError):
            PostSortField("invalid_field")
        with pytest.raises(ValueError):
            SortOrder("random")

    def test_app_settings_env_overrides_and_safe_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv("IG_USERNAME", "env_user")
        monkeypatch.setenv("IG_COLLECTION_NAME", "Saved")
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.example.test:11434")
        monkeypatch.setenv("MEALIE_BASE_URL", "https://mealie.example.test")
        monkeypatch.setenv("MEALIE_API_TOKEN", "mealie-secret-123")
        monkeypatch.setenv("WEB_UI_ENABLED", "true")
        monkeypatch.setenv("WEB_UI_HOST", "127.0.0.1")
        monkeypatch.setenv("WEB_UI_PORT", "9090")

        settings = load_settings(options_path=tmp_path / "missing.json", env_file=None)
        assert settings.web_ui_enabled is True
        assert settings.web_ui_host == "127.0.0.1"
        assert settings.web_ui_port == 9090

        summary = settings.safe_summary()
        assert summary["web_ui_enabled"] is True
        assert summary["web_ui_host"] == "127.0.0.1"
        assert summary["web_ui_port"] == 9090
        assert summary["mealie_api_token"] == REDACTED_PLACEHOLDER

    @pytest.mark.parametrize("bad_host", ["", "   "])
    def test_app_settings_rejects_blank_web_ui_host(self, bad_host: str) -> None:
        with pytest.raises(ValidationError):
            _make_settings(web_ui_host=bad_host)

    @pytest.mark.parametrize("bad_port", [0, -5, 65536, 99999])
    def test_app_settings_rejects_out_of_range_web_ui_port(self, bad_port: int) -> None:
        with pytest.raises(ValidationError):
            _make_settings(web_ui_port=bad_port)


class TestSqliteStoreWebUiMethods:
    """Unit tests for SqliteStateStore list_posts, count_by_status, reset_post, reset_posts."""

    def test_file_backed_store_sets_busy_timeout_for_concurrent_access(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "concurrent.sqlite"
        with SqliteStateStore(db_path) as store1:
            store1.enqueue_new(_make_raw_post("m-lock-1"))

            # Hold a brief write transaction on a raw sqlite3 connection to verify busy_timeout
            # prevents immediate OperationalError ("database is locked").
            lock_acquired = threading.Event()
            raw_conn = sqlite3.connect(db_path, check_same_thread=False)
            raw_conn.execute("BEGIN IMMEDIATE;")
            raw_conn.execute(
                "UPDATE posts SET caption = 'updated under lock' WHERE media_id = 'm-lock-1';"
            )
            lock_acquired.set()

            def _release_lock() -> None:
                lock_acquired.wait(timeout=2.0)
                time.sleep(0.08)
                raw_conn.commit()
                raw_conn.close()

            releaser = threading.Thread(target=_release_lock, daemon=True)
            releaser.start()
            try:
                store1.reset_post("m-lock-1")
            finally:
                releaser.join(timeout=2.0)

            updated = store1.get("m-lock-1")
            assert updated is not None
            assert updated.caption == "updated under lock"

    def test_count_by_status_empty_and_populated(self) -> None:
        with SqliteStateStore(":memory:") as store:
            empty_counts = store.count_by_status()
            assert set(empty_counts) == set(PostStatus)
            assert all(empty_counts[s] == 0 for s in PostStatus)

            store.enqueue_new(_make_raw_post("c-pending"))
            store.enqueue_new(_make_raw_post("c-processing"))
            store.mark_processing("c-processing")
            store.enqueue_new(_make_raw_post("c-processed-1"))
            store.mark_processed("c-processed-1", "slug-1")
            store.enqueue_new(_make_raw_post("c-processed-2"))
            store.mark_processed("c-processed-2", "slug-2")
            store.enqueue_new(_make_raw_post("c-skipped"))
            store.mark_skipped("c-skipped", "not a recipe")
            store.enqueue_new(_make_raw_post("c-failed"))
            store.mark_failed("c-failed", "timeout", max_retries=3, retry_backoff_minutes=5)
            store.enqueue_new(_make_raw_post("c-perm"))
            store.mark_failed("c-perm", "fatal", max_retries=0, retry_backoff_minutes=5)

            counts = store.count_by_status()
            assert counts == {
                PostStatus.PENDING: 1,
                PostStatus.PROCESSING: 1,
                PostStatus.PROCESSED: 2,
                PostStatus.SKIPPED_NO_RECIPE: 1,
                PostStatus.FAILED: 1,
                PostStatus.FAILED_PERMANENT: 1,
            }

    def test_list_posts_status_filter_and_empty_store(self) -> None:
        with SqliteStateStore(":memory:") as store:
            assert store.list_posts() == []

            store.enqueue_new(_make_raw_post("s-pend"))
            store.enqueue_new(_make_raw_post("s-proc"))
            store.mark_processed("s-proc", "pasta-slug")
            store.enqueue_new(_make_raw_post("s-skip"))
            store.mark_skipped("s-skip", "meme post")

            all_posts = store.list_posts()
            assert {p.media_id for p in all_posts} == {"s-pend", "s-proc", "s-skip"}

            for status, expected_ids in (
                (PostStatus.PENDING, {"s-pend"}),
                (PostStatus.PROCESSED, {"s-proc"}),
                (PostStatus.SKIPPED_NO_RECIPE, {"s-skip"}),
                (PostStatus.FAILED_PERMANENT, set()),
            ):
                filtered = store.list_posts(status=status)
                assert {p.media_id for p in filtered} == expected_ids

    def test_list_posts_search_across_all_fields_trimmed_and_case_insensitive(self) -> None:
        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(
                _make_raw_post(
                    "UniqueMediaId-42",
                    shortcode="OtherCode1",
                    author="author_one",
                    caption="plain text",
                )
            )
            store.enqueue_new(
                _make_raw_post(
                    "m-sc",
                    shortcode="SpecialShortCode-99",
                    author="author_two",
                    caption="plain text",
                )
            )
            store.enqueue_new(
                _make_raw_post(
                    "m-auth",
                    shortcode="OtherCode3",
                    author="Chef_Wonderland",
                    caption="plain text",
                )
            )
            store.enqueue_new(
                _make_raw_post(
                    "m-cap",
                    shortcode="OtherCode4",
                    author="author_four",
                    caption="Contains Saffron Risotto Recipe",
                )
            )
            store.enqueue_new(
                _make_raw_post(
                    "m-slug",
                    shortcode="OtherCode5",
                    author="author_five",
                    caption="plain text",
                )
            )
            store.mark_processed("m-slug", "garlic-confit-toast")
            store.enqueue_new(
                _make_raw_post(
                    "m-err",
                    shortcode="OtherCode6",
                    author="author_six",
                    caption="plain text",
                )
            )
            store.mark_failed(
                "m-err",
                "Timeout talking to OllamaGateway",
                max_retries=2,
                retry_backoff_minutes=5,
            )

            assert [p.media_id for p in store.list_posts(search="  uniquemediaid-42  ")] == [
                "UniqueMediaId-42"
            ]
            assert [p.media_id for p in store.list_posts(search="SPECIALSHORTCODE")] == ["m-sc"]
            assert [p.media_id for p in store.list_posts(search="wonderland")] == ["m-auth"]
            assert [p.media_id for p in store.list_posts(search="SAFFRON RISOTTO")] == ["m-cap"]
            assert [p.media_id for p in store.list_posts(search="GARLIC-CONFIT")] == ["m-slug"]
            assert [p.media_id for p in store.list_posts(search="ollamagateway")] == ["m-err"]

            # Whitespace-only or empty search is ignored.
            assert len(store.list_posts(search="")) == 6
            assert len(store.list_posts(search="   \t\n  ")) == 6

            # Combined status + search filter.
            assert [
                p.media_id
                for p in store.list_posts(status=PostStatus.PROCESSED, search="garlic-confit")
            ] == ["m-slug"]
            assert (
                store.list_posts(status=PostStatus.FAILED, search="garlic-confit") == []
            )

    def test_list_posts_escapes_sql_like_wildcards(self) -> None:
        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(
                _make_raw_post(
                    "m-pct",
                    shortcode="SC1",
                    author="chef",
                    caption="100% pure olive oil",
                )
            )
            store.enqueue_new(
                _make_raw_post(
                    "m-under",
                    shortcode="SC2",
                    author="chef",
                    caption="pasta_alla_vodka",
                )
            )
            store.enqueue_new(
                _make_raw_post(
                    "m-slash",
                    shortcode="SC3",
                    author="chef",
                    caption=r"path\to\recipe",
                )
            )
            store.enqueue_new(
                _make_raw_post(
                    "m-plain",
                    shortcode="SC4",
                    author="chef",
                    caption="100 pure olive oil and pasta alla vodka",
                )
            )

            assert [p.media_id for p in store.list_posts(search="%")] == ["m-pct"]
            assert [p.media_id for p in store.list_posts(search="_")] == ["m-under"]
            assert [p.media_id for p in store.list_posts(search="\\")] == ["m-slash"]

    def test_list_posts_all_sort_fields_orders_and_rowid_tie_breaker(self) -> None:
        from instagram_to_mealie.models import PostSortField, SortOrder

        base = datetime(2026, 4, 1, 10, 0, 0, tzinfo=UTC)
        with SqliteStateStore(":memory:") as store:
            # Insert order determines rowid: p1 (1), p2 (2), p3 (3), p4 (4)
            store.enqueue_new(
                _make_raw_post("p1", author="bravo", fetched_at=base + timedelta(minutes=20))
            )
            store.enqueue_new(
                _make_raw_post("p2", author="alpha", fetched_at=base + timedelta(minutes=10))
            )
            store.enqueue_new(
                _make_raw_post("p3", author="charlie", fetched_at=base + timedelta(minutes=30))
            )
            store.enqueue_new(
                _make_raw_post("p4", author="alpha", fetched_at=base + timedelta(minutes=10))
            )

            # Control retry_count, status, and updated_at deterministically in sequence:
            store.mark_failed("p1", "err1", max_retries=5, retry_backoff_minutes=5)
            store.mark_failed("p1", "err2", max_retries=5, retry_backoff_minutes=5)
            time.sleep(0.002)
            store.mark_failed("p2", "err1", max_retries=5, retry_backoff_minutes=5)
            time.sleep(0.002)
            store.mark_processed("p3", "slug-p3")  # retry=0, PROCESSED
            time.sleep(0.002)
            store.mark_skipped("p4", "not recipe")  # retry=0, SKIPPED_NO_RECIPE (latest updated_at)

            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.FETCHED_AT, sort_order=SortOrder.ASC
                )
            ] == ["p2", "p4", "p1", "p3"]
            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.FETCHED_AT, sort_order=SortOrder.DESC
                )
            ] == ["p3", "p1", "p2", "p4"]

            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.UPDATED_AT, sort_order=SortOrder.ASC
                )
            ] == ["p1", "p2", "p3", "p4"]
            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.UPDATED_AT, sort_order=SortOrder.DESC
                )
            ] == ["p4", "p3", "p2", "p1"]

            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.AUTHOR, sort_order=SortOrder.ASC
                )
            ] == ["p2", "p4", "p1", "p3"]
            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.AUTHOR, sort_order=SortOrder.DESC
                )
            ] == ["p3", "p1", "p2", "p4"]

            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.RETRY_COUNT, sort_order=SortOrder.ASC
                )
            ] == ["p3", "p4", "p2", "p1"]
            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.RETRY_COUNT, sort_order=SortOrder.DESC
                )
            ] == ["p1", "p2", "p3", "p4"]

            # Status alphabetical: FAILED < PROCESSED < SKIPPED_NO_RECIPE (tie uses rowid ASC)
            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.STATUS, sort_order=SortOrder.ASC
                )
            ] == ["p1", "p2", "p3", "p4"]
            assert [
                p.media_id
                for p in store.list_posts(
                    sort_by=PostSortField.STATUS, sort_order=SortOrder.DESC
                )
            ] == ["p4", "p3", "p1", "p2"]

    @pytest.mark.parametrize(
        "target_status",
        [
            PostStatus.PROCESSED,
            PostStatus.SKIPPED_NO_RECIPE,
            PostStatus.FAILED,
            PostStatus.FAILED_PERMANENT,
        ],
    )
    def test_reset_post_resets_terminal_and_failed_statuses_and_preserves_metadata(
        self,
        tmp_path: Path,
        target_status: PostStatus,
    ) -> None:
        fetched = datetime(2026, 4, 1, 9, 30, 0, tzinfo=UTC)
        image_file = tmp_path / "cover.jpg"
        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(
                _make_raw_post(
                    "m-reset-one",
                    shortcode="SC_ONE",
                    author="chef_reset",
                    caption="Original recipe caption",
                    image_path=image_file,
                    fetched_at=fetched,
                )
            )
            if target_status is PostStatus.PROCESSED:
                store.mark_processed("m-reset-one", "old-slug")
            elif target_status is PostStatus.SKIPPED_NO_RECIPE:
                store.mark_skipped("m-reset-one", "skipped reason")
            elif target_status is PostStatus.FAILED:
                store.mark_failed(
                    "m-reset-one",
                    "retry error",
                    max_retries=3,
                    retry_backoff_minutes=5,
                )
            elif target_status is PostStatus.FAILED_PERMANENT:
                store.mark_failed(
                    "m-reset-one",
                    "perm error",
                    max_retries=0,
                    retry_backoff_minutes=5,
                )

            before = store.get("m-reset-one")
            assert before is not None
            time.sleep(0.002)

            store.reset_post("m-reset-one")
            after = store.get("m-reset-one")
            assert after is not None
            assert after.status is PostStatus.PENDING
            assert after.retry_count == 0
            assert after.last_error is None
            assert after.next_retry_at is None
            assert after.mealie_slug is None
            assert after.updated_at >= before.updated_at
            # Original post metadata remains intact.
            assert after.media_id == "m-reset-one"
            assert after.shortcode == "SC_ONE"
            assert after.author == "chef_reset"
            assert after.caption == "Original recipe caption"
            assert after.image_path == image_file
            assert after.fetched_at == fetched

    def test_reset_post_missing_raises_post_not_found_error(self) -> None:
        with SqliteStateStore(":memory:") as store, pytest.raises(PostNotFoundError):
            store.reset_post("does-not-exist")

    def test_reset_posts_normalizes_deduplicates_ignores_missing_and_returns_count(self) -> None:
        with SqliteStateStore(":memory:") as store:
            store.enqueue_new(_make_raw_post("r1"))
            store.mark_processed("r1", "slug-r1")
            store.enqueue_new(_make_raw_post("r2"))
            store.mark_failed("r2", "err", max_retries=0, retry_backoff_minutes=5)
            store.enqueue_new(_make_raw_post("r3"))
            store.mark_skipped("r3", "no recipe")

            assert store.reset_posts([]) == 0
            assert store.reset_posts(["", "   "]) == 0
            assert store.reset_posts(["missing-1", "missing-2"]) == 0

            updated = store.reset_posts(["  r1  ", "r1", "", "   ", "missing", "r2\n"])
            assert updated == 2

            r1 = store.get("r1")
            r2 = store.get("r2")
            r3 = store.get("r3")
            assert r1 is not None and r1.status is PostStatus.PENDING and r1.mealie_slug is None
            assert r2 is not None and r2.status is PostStatus.PENDING and r2.retry_count == 0
            assert r3 is not None and r3.status is PostStatus.SKIPPED_NO_RECIPE

    def test_closed_store_raises_state_error_on_web_ui_methods(self) -> None:
        from instagram_to_mealie.exceptions import StateError as ImportedStateError

        assert ImportedStateError is StateError
        store = SqliteStateStore(":memory:")
        store.close()

        with pytest.raises(StateError):
            store.list_posts()
        with pytest.raises(StateError):
            store.count_by_status()
        with pytest.raises(StateError):
            store.reset_post("any")
        with pytest.raises(StateError):
            store.reset_posts(["any"])


class TestDashboardHtml:
    """Unit tests for self-contained dashboard HTML rendering."""

    def test_render_dashboard_html_is_self_contained_relative_and_has_controls(self) -> None:
        from instagram_to_mealie.web.ui import render_dashboard_html

        html = render_dashboard_html()
        lowered = html.lower()

        assert "<!doctype html>" in lowered
        assert "<html" in lowered and "</html>" in lowered
        assert "<style>" in lowered and "<script>" in lowered

        # Zero external CDN script/link tags.
        external_scripts = re.findall(
            r"<script[^>]+src=['\"](?:https?:)?//", html, flags=re.IGNORECASE
        )
        external_links = re.findall(
            r"<link[^>]+href=['\"](?:https?:)?//", html, flags=re.IGNORECASE
        )
        assert external_scripts == []
        assert external_links == []

        # Must use relative api/ paths for Home Assistant Ingress compatibility.
        assert "/api/" not in html
        assert "api/posts" in html
        assert "api/posts/reset-bulk" in html
        assert "api/posts/reset-failed-permanent" in html

        # Must expose filter, sort, search, and reset controls.
        for token in (
            "fetched_at",
            "updated_at",
            "status",
            "author",
            "retry_count",
            "asc",
            "desc",
            "FAILED_PERMANENT",
            "search",
        ):
            assert token in html


class TestWebUiServer:
    """Unit tests for WebUiServer HTTP endpoints and lifecycle."""

    def test_server_lifecycle_and_ephemeral_port_properties(self, tmp_path: Path) -> None:
        from instagram_to_mealie.web.server import WebUiServer

        db_path = tmp_path / "state.sqlite"
        server = WebUiServer(lambda: SqliteStateStore(db_path), host="127.0.0.1", port=0)

        # Calling stop() before start() is safe and idempotent.
        server.stop()
        server.start()
        try:
            host, bound_port = server.server_address
            assert host == "127.0.0.1"
            assert bound_port > 0
            assert server.url == f"http://127.0.0.1:{bound_port}"

            resp = httpx.get(f"{server.url}/api/health", timeout=5.0)
            assert resp.status_code == 200
        finally:
            server.stop()
            server.stop()

    def test_create_web_server_respects_settings_and_overrides(self, tmp_path: Path) -> None:
        from instagram_to_mealie.web.server import create_web_server

        settings = _make_settings(
            data_dir=tmp_path / "data",
            mealie_base_url="https://mealie.custom.test/",
            web_ui_host="127.0.0.1",
            web_ui_port=8123,
        )
        with SqliteStateStore(settings.resolved_sqlite_path) as store:
            store.enqueue_new(_make_raw_post("m-factory"))

        default_server = create_web_server(settings)
        assert default_server.server_address == ("127.0.0.1", 8123)

        override_server = create_web_server(settings, host="127.0.0.1", port=0)
        with override_server, httpx.Client(base_url=override_server.url, timeout=5.0) as client:
            resp = client.get("/api/posts")
            assert resp.status_code == 200
            data = resp.json()
            assert data["mealie_base_url"] == "https://mealie.custom.test"
            assert len(data["posts"]) == 1
            assert data["posts"][0]["media_id"] == "m-factory"

    def test_api_posts_filtering_sorting_and_invalid_params(self, tmp_path: Path) -> None:
        from instagram_to_mealie.web.server import WebUiServer

        db_path = tmp_path / "state.sqlite"
        base = datetime(2026, 4, 2, 10, 0, 0, tzinfo=UTC)
        with SqliteStateStore(db_path) as store:
            store.enqueue_new(
                _make_raw_post("p-a", author="zoe", caption="Pasta Carbonara", fetched_at=base)
            )
            store.mark_processed("p-a", "pasta-carbonara")
            store.enqueue_new(
                _make_raw_post(
                    "p-b",
                    author="amy",
                    caption="Banana Bread",
                    fetched_at=base + timedelta(hours=1),
                )
            )
            store.mark_failed("p-b", "network error", max_retries=2, retry_backoff_minutes=5)
            store.enqueue_new(
                _make_raw_post(
                    "p-c",
                    author="mia",
                    caption="Pasta Pesto",
                    fetched_at=base + timedelta(hours=2),
                )
            )

        server = WebUiServer(
            lambda: SqliteStateStore(db_path),
            host="127.0.0.1",
            port=0,
            mealie_base_url="https://mealie.example.test",
        )
        with server, httpx.Client(base_url=server.url, timeout=5.0) as client:
            filtered = client.get(
                "/api/posts",
                params={"search": "pasta", "sort_by": "author", "sort_order": "asc"},
            )
            assert filtered.status_code == 200
            body = filtered.json()
            assert [p["media_id"] for p in body["posts"]] == ["p-c", "p-a"]
            assert body["counts"]["PROCESSED"] == 1
            assert body["counts"]["FAILED"] == 1
            assert body["counts"]["PENDING"] == 1

            status_filtered = client.get("/api/posts", params={"status": "FAILED"})
            assert status_filtered.status_code == 200
            assert [p["media_id"] for p in status_filtered.json()["posts"]] == ["p-b"]

            for bad_params in (
                {"status": "NO_SUCH_STATUS"},
                {"sort_by": "caption"},
                {"sort_order": "sideways"},
            ):
                bad_resp = client.get("/api/posts", params=bad_params)
                assert bad_resp.status_code == 400
                assert "error" in bad_resp.json()

    def test_api_reset_endpoints_and_validation_errors(self, tmp_path: Path) -> None:
        from instagram_to_mealie.web.server import WebUiServer

        db_path = tmp_path / "state.sqlite"
        with SqliteStateStore(db_path) as store:
            store.enqueue_new(_make_raw_post("m-1"))
            store.mark_processed("m-1", "slug-1")
            store.enqueue_new(_make_raw_post("m-2"))
            store.mark_failed("m-2", "retry", max_retries=2, retry_backoff_minutes=5)
            store.enqueue_new(_make_raw_post("m-3"))
            store.mark_failed("m-3", "perm-1", max_retries=0, retry_backoff_minutes=5)
            store.enqueue_new(_make_raw_post("m-4"))
            store.mark_failed("m-4", "perm-2", max_retries=0, retry_backoff_minutes=5)

        server = WebUiServer(lambda: SqliteStateStore(db_path), host="127.0.0.1", port=0)
        with server, httpx.Client(base_url=server.url, timeout=5.0) as client:
            # Invalid bulk payloads -> 400
            bad_json = client.post(
                "/api/posts/reset-bulk",
                content=b"{not-json",
                headers={"Content-Type": "application/json"},
            )
            assert bad_json.status_code == 400
            assert "error" in bad_json.json()

            for payload in (
                [],
                {},
                {"media_ids": "m-1"},
                {"media_ids": ["m-1", 42]},
            ):
                invalid_bulk = client.post("/api/posts/reset-bulk", json=payload)
                assert invalid_bulk.status_code == 400
                assert "error" in invalid_bulk.json()

            # Reset FAILED_PERMANENT only touches m-3 and m-4
            perm_reset = client.post("/api/posts/reset-failed-permanent")
            assert perm_reset.status_code == 200
            assert perm_reset.json() == {"reset": 2}

            with SqliteStateStore(db_path) as check_store:
                assert check_store.get("m-1") is not None
                assert check_store.get("m-1").status is PostStatus.PROCESSED  # type: ignore[union-attr]
                assert check_store.get("m-2").status is PostStatus.FAILED  # type: ignore[union-attr]
                assert check_store.get("m-3").status is PostStatus.PENDING  # type: ignore[union-attr]
                assert check_store.get("m-4").status is PostStatus.PENDING  # type: ignore[union-attr]

            # Bulk reset with duplicate and missing IDs
            bulk_reset = client.post(
                "/api/posts/reset-bulk",
                json={"media_ids": ["m-1", " m-1 ", "missing-id"]},
            )
            assert bulk_reset.status_code == 200
            assert bulk_reset.json() == {"reset": 1}

            # Single reset for m-2, then 404 for absent ID
            one_reset = client.post("/api/posts/m-2/reset")
            assert one_reset.status_code == 200
            assert one_reset.json() == {"reset": 1, "media_id": "m-2"}

            missing_reset = client.post("/api/posts/never-existed/reset")
            assert missing_reset.status_code == 404
            assert "error" in missing_reset.json()

            # Unknown POST route -> 404
            unknown_post = client.post("/api/unknown")
            assert unknown_post.status_code == 404
            assert unknown_post.json() == {"error": "Not found"}


class _DummyFakeSource:
    def __init__(self, on_fetch: Any = None) -> None:
        self._on_fetch = on_fetch

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        if self._on_fetch is not None:
            self._on_fetch()
        return []


class _DummyFakeExtractor:
    def check_health(self) -> bool:
        return True

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        return None


class _DummyFakeExporter:
    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        return "unused"


class _FakeRuntime:
    def __init__(self, store: SqliteStateStore, on_fetch: Any = None) -> None:
        self.store = store
        self.source = _DummyFakeSource(on_fetch=on_fetch)
        self.extractor = _DummyFakeExtractor()
        self.exporter = _DummyFakeExporter()
        self.closed = False

    def close(self) -> None:
        self.closed = True
        self.store.close()


class TestCliWebIntegration:
    """Unit tests for `instagram-to-mealie web` and `run` Web UI lifecycle."""

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
    def test_cli_web_subcommand_starts_real_server_and_stops_on_signal(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        sig: signal.Signals,
    ) -> None:
        import instagram_to_mealie.cli as cli_mod
        from instagram_to_mealie.web.server import WebUiServer

        opts = _write_options_file(
            tmp_path / "opts.json",
            tmp_path,
            extra={"web_ui_host": "127.0.0.1", "web_ui_port": 8099},
        )
        captured_calls: list[dict[str, Any]] = []
        created_servers: list[WebUiServer] = []

        def _fake_create_web_server(
            settings: AppSettings,
            *,
            host: str | None = None,
            port: int | None = None,
        ) -> WebUiServer:
            captured_calls.append({"settings": settings, "host": host, "port": port})
            # Bind to ephemeral port=0 for collision-free live HTTP verification.
            srv = WebUiServer(
                lambda: SqliteStateStore(settings.resolved_sqlite_path),
                host="127.0.0.1",
                port=0,
                mealie_base_url=settings.mealie_base_url,
            )
            created_servers.append(srv)
            return srv

        monkeypatch.setattr(cli_mod, "create_web_server", _fake_create_web_server)

        def _trigger_shutdown() -> None:
            deadline = time.monotonic() + 5.0
            while not created_servers and time.monotonic() < deadline:
                time.sleep(0.01)
            assert created_servers, "Server was never created"
            srv = created_servers[0]
            while time.monotonic() < deadline:
                try:
                    resp = httpx.get(f"{srv.url}/api/health", timeout=1.0)
                    if resp.status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.01)
            os.kill(os.getpid(), sig)

        stopper = threading.Thread(target=_trigger_shutdown, daemon=True)
        stopper.start()

        exit_code = cli_mod.main(["--options-path", str(opts), "--no-env-file", "web"])
        stopper.join(timeout=5.0)

        assert exit_code == 0
        assert len(captured_calls) == 1
        assert captured_calls[0]["host"] == "127.0.0.1"
        assert captured_calls[0]["port"] == 8099

        # After stop(), server socket should no longer accept connections.
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"{created_servers[0].url}/api/health", timeout=0.5)

    def test_cli_web_subcommand_accepts_host_and_port_overrides(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import instagram_to_mealie.cli as cli_mod

        opts = _write_options_file(
            tmp_path / "opts.json",
            tmp_path,
            extra={"web_ui_host": "0.0.0.0", "web_ui_port": 8099},
        )
        events: list[str] = []
        captured: dict[str, Any] = {}

        class _FakeServer:
            url = "http://127.0.0.1:8199"

            def start(self) -> None:
                events.append("start")
                signal.raise_signal(signal.SIGINT)

            def stop(self) -> None:
                events.append("stop")

        def _fake_create_web_server(
            settings: AppSettings,
            *,
            host: str | None = None,
            port: int | None = None,
        ) -> _FakeServer:
            captured["host"] = host
            captured["port"] = port
            return _FakeServer()

        monkeypatch.setattr(cli_mod, "create_web_server", _fake_create_web_server)

        exit_code = cli_mod.main(
            [
                "--options-path",
                str(opts),
                "--no-env-file",
                "web",
                "--host",
                "127.0.0.1",
                "--port",
                "8199",
            ]
        )
        assert exit_code == 0
        assert captured == {"host": "127.0.0.1", "port": 8199}
        assert events == ["start", "stop"]

    def test_cli_web_subcommand_missing_config_returns_1(self, tmp_path: Path) -> None:
        import instagram_to_mealie.cli as cli_mod

        exit_code = cli_mod.main(
            ["--options-path", str(tmp_path / "missing.json"), "--no-env-file", "web"]
        )
        assert exit_code == 1

    def test_cli_run_starts_and_stops_web_ui_only_when_enabled(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import instagram_to_mealie.cli as cli_mod

        # Case 1: web_ui_enabled=False -> create_web_server is NOT called.
        opts_disabled = _write_options_file(
            tmp_path / "opts_off.json",
            tmp_path,
            extra={"web_ui_enabled": False},
        )
        monkeypatch.setattr(
            cli_mod,
            "create_web_server",
            lambda *_a, **_kw: pytest.fail("create_web_server must not run when disabled"),
        )
        rt_off = _FakeRuntime(
            SqliteStateStore(":memory:"),
            on_fetch=lambda: signal.raise_signal(signal.SIGINT),
        )
        assert (
            cli_mod.main(
                ["--options-path", str(opts_disabled), "--no-env-file", "run"],
                runtime_factory=lambda _s: rt_off,
            )
            == 0
        )
        assert rt_off.closed

        # Case 2: web_ui_enabled=True -> started before scheduler and stopped in finally.
        opts_enabled = _write_options_file(
            tmp_path / "opts_on.json",
            tmp_path,
            extra={"web_ui_enabled": True, "web_ui_host": "127.0.0.1", "web_ui_port": 8099},
        )
        lifecycle: list[str] = []

        class _FakeServer:
            url = "http://127.0.0.1:8099"

            def start(self) -> None:
                lifecycle.append("web_start")

            def stop(self) -> None:
                lifecycle.append("web_stop")

        monkeypatch.setattr(cli_mod, "create_web_server", lambda _s: _FakeServer())

        def _on_fetch() -> None:
            lifecycle.append("scheduler_fetch")
            signal.raise_signal(signal.SIGINT)

        rt_on = _FakeRuntime(SqliteStateStore(":memory:"), on_fetch=_on_fetch)
        assert (
            cli_mod.main(
                ["--options-path", str(opts_enabled), "--no-env-file", "run"],
                runtime_factory=lambda _s: rt_on,
            )
            == 0
        )
        assert lifecycle == ["web_start", "scheduler_fetch", "web_stop"]
        assert rt_on.closed

    def test_cli_run_stops_web_ui_on_scheduler_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import instagram_to_mealie.cli as cli_mod

        opts = _write_options_file(
            tmp_path / "opts_err.json",
            tmp_path,
            extra={"web_ui_enabled": True},
        )
        lifecycle: list[str] = []

        class _FakeServer:
            url = "http://127.0.0.1:8099"

            def start(self) -> None:
                lifecycle.append("web_start")

            def stop(self) -> None:
                lifecycle.append("web_stop")

        class _BrokenStore(SqliteStateStore):
            def recover_interrupted(self) -> int:
                lifecycle.append("recover_error")
                raise StateError("simulated database failure")

        monkeypatch.setattr(cli_mod, "create_web_server", lambda _s: _FakeServer())
        rt = _FakeRuntime(_BrokenStore(":memory:"))

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "run"],
            runtime_factory=lambda _s: rt,
        )
        assert exit_code == 1
        assert lifecycle == ["web_start", "recover_error", "web_stop"]
        assert rt.closed
