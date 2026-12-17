"""Contract tests for Slice 11 Web UI dashboard, HTTP API, CLI, and HA Ingress."""

from __future__ import annotations

import inspect
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError

import instagram_to_mealie
from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.models import PostStatus, RawPost
from instagram_to_mealie.state.sqlite_store import SqliteStateStore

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
    "web_ui_enabled",
    "web_ui_host",
    "web_ui_port",
}


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"Expected YAML file at {path}"
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), f"{path} must parse as a YAML mapping"
    return loaded


def _make_settings(**overrides: Any) -> AppSettings:
    defaults: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "ollama_base_url": "http://ollama.example.test:11434",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": "synthetic-mealie-secret-token-abc123",
    }
    defaults.update(overrides)
    return AppSettings(**defaults)


def _make_raw_post(media_id: str, *, author: str = "chef_alpha", caption: str = "Pasta") -> RawPost:
    return RawPost(
        media_id=media_id,
        shortcode=f"SC_{media_id}",
        url=f"https://instagram.example.test/p/SC_{media_id}/",
        author=author,
        caption=caption,
        fetched_at=datetime(2026, 4, 1, 10, 0, 0, tzinfo=UTC),
    )


def test_sort_enums_contract() -> None:
    """PostSortField and SortOrder expose the exact documented StrEnum members."""
    from enum import StrEnum

    from instagram_to_mealie.models import PostSortField, SortOrder

    assert issubclass(PostSortField, StrEnum)
    assert issubclass(SortOrder, StrEnum)

    assert {member.name: member.value for member in PostSortField} == {
        "FETCHED_AT": "fetched_at",
        "UPDATED_AT": "updated_at",
        "STATUS": "status",
        "AUTHOR": "author",
        "RETRY_COUNT": "retry_count",
    }
    assert {member.name: member.value for member in SortOrder} == {
        "ASC": "asc",
        "DESC": "desc",
    }


def test_app_settings_web_ui_fields_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """AppSettings defines web_ui_enabled, web_ui_host, and web_ui_port with defaults and bounds."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    settings = _make_settings()
    assert settings.web_ui_enabled is False
    assert settings.web_ui_host == "0.0.0.0"
    assert settings.web_ui_port == 8099

    custom = _make_settings(web_ui_enabled=True, web_ui_host=" 127.0.0.1 ", web_ui_port=1)
    assert custom.web_ui_enabled is True
    assert custom.web_ui_host == "127.0.0.1"
    assert custom.web_ui_port == 1

    max_port = _make_settings(web_ui_port=65535)
    assert max_port.web_ui_port == 65535

    with pytest.raises(ValidationError):
        _make_settings(web_ui_host="   ")

    for invalid_port in (0, -1, 65536):
        with pytest.raises(ValidationError):
            _make_settings(web_ui_port=invalid_port)


def test_sqlite_state_store_web_ui_method_signatures() -> None:
    """SqliteStateStore exposes list_posts, count_by_status, reset_post, and reset_posts."""
    from instagram_to_mealie.models import PostSortField, SortOrder

    list_sig = inspect.signature(SqliteStateStore.list_posts)
    assert list(list_sig.parameters) == ["self", "status", "search", "sort_by", "sort_order"]
    assert list_sig.parameters["status"].default is None
    assert list_sig.parameters["search"].default is None
    assert list_sig.parameters["sort_by"].default is PostSortField.FETCHED_AT
    assert list_sig.parameters["sort_order"].default is SortOrder.DESC

    count_sig = inspect.signature(SqliteStateStore.count_by_status)
    assert list(count_sig.parameters) == ["self"]

    reset_one_sig = inspect.signature(SqliteStateStore.reset_post)
    assert list(reset_one_sig.parameters) == ["self", "media_id"]

    reset_many_sig = inspect.signature(SqliteStateStore.reset_posts)
    assert list(reset_many_sig.parameters) == ["self", "media_ids"]


def test_web_package_exports_and_signatures() -> None:
    """instagram_to_mealie.web exports WebUiServer and create_web_server with __all__."""
    import instagram_to_mealie.web as web_pkg
    from instagram_to_mealie.web.server import WebUiServer, create_web_server
    from instagram_to_mealie.web.ui import render_dashboard_html

    assert set(web_pkg.__all__) == {"WebUiServer", "create_web_server"}
    assert web_pkg.WebUiServer is WebUiServer
    assert web_pkg.create_web_server is create_web_server
    assert callable(render_dashboard_html)

    init_sig = inspect.signature(WebUiServer.__init__)
    assert list(init_sig.parameters) == ["self", "store_factory", "host", "port", "mealie_base_url"]
    assert init_sig.parameters["host"].default == "0.0.0.0"
    assert init_sig.parameters["port"].default == 8099
    assert init_sig.parameters["mealie_base_url"].default == ""

    factory_sig = inspect.signature(create_web_server)
    assert list(factory_sig.parameters) == ["settings", "host", "port"]
    assert factory_sig.parameters["host"].default is None
    assert factory_sig.parameters["port"].default is None


def test_web_ui_http_api_and_security_contract(tmp_path: Path) -> None:
    """Live WebUiServer satisfies HTTP API routes, reset persistence, and secret isolation."""
    from instagram_to_mealie.web import WebUiServer
    from instagram_to_mealie.web.ui import render_dashboard_html

    db_path = tmp_path / "state.sqlite"
    mealie_token = "super-secret-mealie-token-9988"
    gemini_key = "super-secret-gemini-key-7766"

    with SqliteStateStore(db_path) as seed_store:
        seed_store.enqueue_new(_make_raw_post("m-proc", author="chef_one", caption="Tomato Soup"))
        seed_store.mark_processed("m-proc", "tomato-soup")

        seed_store.enqueue_new(_make_raw_post("m-fail", author="chef_two", caption="Garlic Bread"))
        seed_store.mark_failed("m-fail", "transient error", max_retries=2, retry_backoff_minutes=5)

        seed_store.enqueue_new(_make_raw_post("m-perm", author="chef_three", caption="Lemon Tart"))
        seed_store.mark_failed("m-perm", "permanent error", max_retries=0, retry_backoff_minutes=5)

    def _store_factory() -> SqliteStateStore:
        return SqliteStateStore(db_path)

    server = WebUiServer(
        _store_factory,
        host="127.0.0.1",
        port=0,
        mealie_base_url="https://mealie.example.test",
    )
    with server, httpx.Client(base_url=server.url, timeout=5.0) as client:
        for path in ("/", "/index.html"):
            page = client.get(path)
            assert page.status_code == 200
            assert page.headers["content-type"].startswith("text/html")
            assert page.text == render_dashboard_html()
            assert mealie_token not in page.text
            assert gemini_key not in page.text

        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.headers["content-type"].startswith("application/json")
        assert health.json() == {"status": "ok", "version": instagram_to_mealie.__version__}

        posts_resp = client.get("/api/posts")
        assert posts_resp.status_code == 200
        payload = posts_resp.json()
        assert payload["total"] == 3
        assert payload["mealie_base_url"] == "https://mealie.example.test"
        assert payload["version"] == instagram_to_mealie.__version__
        assert payload["counts"] == {
            "PENDING": 0,
            "PROCESSING": 0,
            "PROCESSED": 1,
            "SKIPPED_NO_RECIPE": 0,
            "FAILED": 1,
            "FAILED_PERMANENT": 1,
        }
        assert len(payload["posts"]) == 3
        assert mealie_token not in posts_resp.text
        assert gemini_key not in posts_resp.text

        invalid_posts = client.get("/api/posts", params={"status": "INVALID_STATUS"})
        assert invalid_posts.status_code == 400
        assert "error" in invalid_posts.json()

        reset_one = client.post("/api/posts/m-proc/reset")
        assert reset_one.status_code == 200
        assert reset_one.json() == {"reset": 1, "media_id": "m-proc"}

        missing_reset = client.post("/api/posts/nonexistent-id/reset")
        assert missing_reset.status_code == 404
        assert "error" in missing_reset.json()

        bad_bulk = client.post("/api/posts/reset-bulk", json={"media_ids": "not-a-list"})
        assert bad_bulk.status_code == 400
        assert "error" in bad_bulk.json()

        bulk_resp = client.post("/api/posts/reset-bulk", json={"media_ids": ["m-fail"]})
        assert bulk_resp.status_code == 200
        assert bulk_resp.json() == {"reset": 1}

        perm_resp = client.post("/api/posts/reset-failed-permanent")
        assert perm_resp.status_code == 200
        assert perm_resp.json() == {"reset": 1}

        unknown_get = client.get("/api/does-not-exist")
        assert unknown_get.status_code == 404
        assert unknown_get.json() == {"error": "Not found"}

    with SqliteStateStore(db_path) as verify_store:
        counts = verify_store.count_by_status()
        assert counts[PostStatus.PENDING] == 3
        assert all(counts[s] == 0 for s in PostStatus if s is not PostStatus.PENDING)


def test_web_ui_secrets_never_leak_via_create_web_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """create_web_server never leaks mealie_api_token or gemini_api_key in any response."""
    from instagram_to_mealie.web import create_web_server

    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    mealie_secret = "mealie-secret-should-never-appear-111"
    gemini_secret = "gemini-secret-should-never-appear-222"
    settings = _make_settings(
        llm_provider="gemini",
        gemini_api_key=gemini_secret,
        mealie_api_token=mealie_secret,
        data_dir=tmp_path / "data",
        web_ui_enabled=True,
    )
    with SqliteStateStore(settings.resolved_sqlite_path) as store:
        store.enqueue_new(_make_raw_post("m-sec-1"))

    server = create_web_server(settings, host="127.0.0.1", port=0)
    with server, httpx.Client(base_url=server.url, timeout=5.0) as client:
        for method, path in (
            ("GET", "/"),
            ("GET", "/api/health"),
            ("GET", "/api/posts"),
            ("GET", "/api/posts?status=BOGUS"),
            ("POST", "/api/posts/missing/reset"),
        ):
            resp = client.request(method, path)
            assert mealie_secret not in resp.text
            assert gemini_secret not in resp.text


def test_homeassistant_ingress_and_web_ui_config_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """homeassistant/config.yaml enables Ingress on 8099 and loads cleanly via load_settings."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    config = _load_yaml_mapping(REPO_ROOT / "homeassistant" / "config.yaml")
    assert config.get("ingress") is True
    assert config.get("ingress_port") == 8099
    assert config.get("panel_icon") == "mdi:silverware-fork-knife"
    assert config.get("panel_title") == "Instagram to Mealie"

    options = config["options"]
    schema = config["schema"]
    assert options.get("web_ui_enabled") is True
    assert options.get("web_ui_host") == "0.0.0.0"
    assert options.get("web_ui_port") == 8099

    assert schema.get("web_ui_enabled") == "bool"
    assert schema.get("web_ui_host") == "str"
    assert schema.get("web_ui_port") == "int(1,65535)"

    ha_options = dict(options)
    ha_options.update(
        {
            "ig_username": "synthetic_ha_user",
            "ig_collection_name": "Saved Recipes",
            "ollama_base_url": "http://ollama.example.test:11434",
            "mealie_base_url": "https://mealie.example.test",
            "mealie_api_token": "synthetic-ha-token",
        }
    )
    options_file = tmp_path / "options.json"
    options_file.write_text(json.dumps(ha_options), encoding="utf-8")

    settings = load_settings(options_path=options_file, env_file=None)
    assert settings.web_ui_enabled is True
    assert settings.web_ui_host == "0.0.0.0"
    assert settings.web_ui_port == 8099


def test_packaging_and_docs_document_web_ui_and_port_8099() -> None:
    """Dockerfile, compose.yaml, .env.example, homeassistant/DOCS.md, and README.md cover 8099."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^\s*EXPOSE\s+8099\b", dockerfile, re.MULTILINE)

    compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "8099" in compose_text

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in ("WEB_UI_ENABLED", "WEB_UI_HOST", "WEB_UI_PORT", "8099"):
        assert key in env_example

    ha_docs = (REPO_ROOT / "homeassistant" / "DOCS.md").read_text(encoding="utf-8").lower()
    assert "side panel" in ha_docs or "web ui" in ha_docs
    assert "ingress" in ha_docs or "8099" in ha_docs

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower()
    assert "web ui" in readme
    assert "8099" in readme
    assert "side panel" in readme or "ingress" in readme
