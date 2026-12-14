"""Unit tests for resetting FAILED_PERMANENT posts across store, CLI, and script."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from instagram_to_mealie import cli
from instagram_to_mealie.exceptions import StateError
from instagram_to_mealie.models import PostStatus, RawPost
from instagram_to_mealie.state.sqlite_store import SqliteStateStore

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "reset_failed_permanent.py"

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


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate working directory for every test."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _make_raw_post(
    media_id: str,
    *,
    fetched_at: datetime | None = None,
) -> RawPost:
    code = f"SC_{media_id}"
    return RawPost(
        media_id=media_id,
        shortcode=code,
        url=f"https://example.com/p/{code}/",
        author="synthetic_cook",
        caption=f"Synthetic recipe caption for {media_id}.",
        fetched_at=fetched_at or datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC),
    )


def _mark_permanently_failed(
    store: SqliteStateStore,
    media_id: str,
    *,
    error: str = "permanent extraction failure",
    max_retries: int = 1,
) -> None:
    """Transition an existing post to FAILED_PERMANENT via normal retry exhaustion."""
    for attempt in range(max_retries + 1):
        status = store.mark_failed(
            media_id,
            f"{error} (attempt {attempt + 1})",
            max_retries=max_retries,
            retry_backoff_minutes=5,
        )
    assert status == PostStatus.FAILED_PERMANENT


def _write_options_file(path: Path, data_dir: Path, *, sqlite_path: Path | None = None) -> Path:
    payload: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "ollama_base_url": "http://localhost:11434",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": "synthetic-mealie-token",
        "data_dir": str(data_dir),
    }
    if sqlite_path is not None:
        payload["sqlite_path"] = str(sqlite_path)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _load_script_module() -> ModuleType:
    assert _SCRIPT_PATH.is_file(), f"Expected standalone script at {_SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location("reset_failed_permanent", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _subprocess_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in _SETTING_ENV_KEYS
    }
    venv_bin = str(Path(sys.executable).parent)
    existing_path = env.get("PATH", "")
    env["PATH"] = f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else venv_bin
    src_dir = str(_REPO_ROOT / "src")
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_dir}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else src_dir
    )
    return env


class TestSqliteStateStoreResetFailedPermanent:
    """Contract tests for SqliteStateStore.reset_failed_permanent()."""

    def test_returns_zero_when_no_failed_permanent_rows_exist(self) -> None:
        with SqliteStateStore(":memory:") as store:
            assert store.reset_failed_permanent() == 0

            store.enqueue_new(_make_raw_post("m-pending"))
            store.enqueue_new(_make_raw_post("m-failed"))
            store.mark_failed("m-failed", "transient", max_retries=2, retry_backoff_minutes=5)

            pending_before = store.get("m-pending")
            failed_before = store.get("m-failed")

            assert store.reset_failed_permanent() == 0
            assert store.get("m-pending") == pending_before
            assert store.get("m-failed") == failed_before

    def test_resets_failed_permanent_rows_and_makes_eligible_for_processing(self) -> None:
        with SqliteStateStore(":memory:") as store:
            t1 = datetime(2026, 3, 1, 10, 0, 0, tzinfo=UTC)
            t2 = datetime(2026, 3, 1, 11, 0, 0, tzinfo=UTC)
            store.enqueue_new(_make_raw_post("m-perm-2", fetched_at=t2))
            store.enqueue_new(_make_raw_post("m-perm-1", fetched_at=t1))

            _mark_permanently_failed(store, "m-perm-1", max_retries=1)
            _mark_permanently_failed(store, "m-perm-2", max_retries=2)

            before_1 = store.get("m-perm-1")
            before_2 = store.get("m-perm-2")
            assert before_1 is not None and before_2 is not None
            assert before_1.status == PostStatus.FAILED_PERMANENT
            assert before_1.retry_count == 2
            assert before_1.last_error is not None
            assert before_2.status == PostStatus.FAILED_PERMANENT
            assert before_2.retry_count == 3
            assert store.get_next_pending() is None

            time.sleep(0.002)
            reset_count = store.reset_failed_permanent()
            assert reset_count == 2

            after_1 = store.get("m-perm-1")
            after_2 = store.get("m-perm-2")
            assert after_1 is not None and after_2 is not None

            for before, after in ((before_1, after_1), (before_2, after_2)):
                assert after.status == PostStatus.PENDING
                assert after.retry_count == 0
                assert after.last_error is None
                assert after.next_retry_at is None
                assert after.updated_at > before.updated_at

            # Earliest fetched post becomes immediately eligible in get_next_pending().
            next_post = store.get_next_pending(now=t1 - timedelta(days=1))
            assert next_post is not None
            assert next_post.media_id == "m-perm-1"

            # Subsequent call returns 0 because none remain FAILED_PERMANENT.
            assert store.reset_failed_permanent() == 0

    def test_leaves_all_other_statuses_untouched(self) -> None:
        with SqliteStateStore(":memory:") as store:
            for mid in (
                "m-pending",
                "m-processing",
                "m-processed",
                "m-skipped",
                "m-failed",
                "m-perm-a",
                "m-perm-b",
            ):
                store.enqueue_new(_make_raw_post(mid))

            store.mark_processing("m-processing")
            store.mark_processed("m-processed", "recipe-slug-1")
            store.mark_skipped("m-skipped", "not a recipe")
            store.mark_failed("m-failed", "retry later", max_retries=3, retry_backoff_minutes=5)
            _mark_permanently_failed(store, "m-perm-a", max_retries=0)
            _mark_permanently_failed(store, "m-perm-b", max_retries=1)

            untouched_snapshots = {
                mid: store.get(mid)
                for mid in ("m-pending", "m-processing", "m-processed", "m-skipped", "m-failed")
            }

            assert store.reset_failed_permanent() == 2

            for mid, expected in untouched_snapshots.items():
                assert store.get(mid) == expected

            for mid in ("m-perm-a", "m-perm-b"):
                reset_post = store.get(mid)
                assert reset_post is not None
                assert reset_post.status == PostStatus.PENDING
                assert reset_post.retry_count == 0
                assert reset_post.last_error is None
                assert reset_post.next_retry_at is None

    def test_raises_state_error_on_closed_store(self) -> None:
        store = SqliteStateStore(":memory:")
        store.close()

        with pytest.raises(StateError):
            store.reset_failed_permanent()


class TestCliResetFailed:
    """Contract tests for the `reset-failed` CLI subcommand."""

    def test_with_sqlite_path_works_without_settings_and_resets_rows(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        db_path = tmp_path / "custom.sqlite"
        with SqliteStateStore(db_path) as store:
            store.enqueue_new(_make_raw_post("cli-perm-1"))
            store.enqueue_new(_make_raw_post("cli-perm-2"))
            store.enqueue_new(_make_raw_post("cli-processed"))
            _mark_permanently_failed(store, "cli-perm-1", max_retries=0)
            _mark_permanently_failed(store, "cli-perm-2", max_retries=1)
            store.mark_processed("cli-processed", "kept-slug")

        exit_code = cli.main(
            ["--no-env-file", "reset-failed", "--sqlite-path", str(db_path)]
        )
        captured = capsys.readouterr()

        assert exit_code == 0
        assert "Reset 2 FAILED_PERMANENT post(s) to PENDING." in captured.out

        with SqliteStateStore(db_path) as store:
            for mid in ("cli-perm-1", "cli-perm-2"):
                post = store.get(mid)
                assert post is not None
                assert post.status == PostStatus.PENDING
                assert post.retry_count == 0
                assert post.last_error is None
                assert post.next_retry_at is None
            processed = store.get("cli-processed")
            assert processed is not None
            assert processed.status == PostStatus.PROCESSED

        # Re-running reports 0 reset rows cleanly.
        exit_code_second = cli.main(
            ["--no-env-file", "reset-failed", "--sqlite-path", str(db_path)]
        )
        captured_second = capsys.readouterr()
        assert exit_code_second == 0
        assert "Reset 0 FAILED_PERMANENT post(s) to PENDING." in captured_second.out

    def test_missing_sqlite_path_returns_1_without_creating_file(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        missing_db = tmp_path / "nested" / "missing.sqlite"
        assert not missing_db.exists()

        exit_code = cli.main(
            ["--no-env-file", "reset-failed", "--sqlite-path", str(missing_db)]
        )
        captured = capsys.readouterr()

        assert exit_code == 1
        assert captured.err.strip() != ""
        assert not missing_db.exists()
        assert not missing_db.parent.exists()

    def test_sqlite_path_pointing_to_directory_returns_1(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        db_dir = tmp_path / "a_directory"
        db_dir.mkdir()

        exit_code = cli.main(
            ["--no-env-file", "reset-failed", "--sqlite-path", str(db_dir)]
        )
        captured = capsys.readouterr()

        assert exit_code == 1
        assert captured.err.strip() != ""

    def test_corrupt_sqlite_file_returns_1_on_state_error(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        bad_db = tmp_path / "corrupt.sqlite"
        bad_db.write_text("this is not a valid sqlite database", encoding="utf-8")

        exit_code = cli.main(
            ["--no-env-file", "reset-failed", "--sqlite-path", str(bad_db)]
        )
        captured = capsys.readouterr()

        assert exit_code == 1
        assert captured.err.strip() != ""

    def test_without_sqlite_path_loads_settings_and_resets_resolved_db(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        data_dir = tmp_path / "data"
        options_path = _write_options_file(tmp_path / "options.json", data_dir)
        resolved_db = data_dir / "state.sqlite"

        with SqliteStateStore(resolved_db) as store:
            store.enqueue_new(_make_raw_post("settings-perm-1"))
            _mark_permanently_failed(store, "settings-perm-1", max_retries=0)

        exit_code = cli.main(
            ["--options-path", str(options_path), "--no-env-file", "reset-failed"]
        )
        captured = capsys.readouterr()

        assert exit_code == 0
        assert "Reset 1 FAILED_PERMANENT post(s) to PENDING." in captured.out

        with SqliteStateStore(resolved_db) as store:
            post = store.get("settings-perm-1")
            assert post is not None
            assert post.status == PostStatus.PENDING
            assert post.retry_count == 0

    def test_without_sqlite_path_returns_1_on_config_error(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        missing_options = tmp_path / "missing_options.json"

        exit_code = cli.main(
            ["--options-path", str(missing_options), "--no-env-file", "reset-failed"]
        )
        captured = capsys.readouterr()

        assert exit_code == 1
        assert captured.err.strip() != ""


class TestStandaloneResetScript:
    """Contract tests for scripts/reset_failed_permanent.py."""

    def test_script_exists_is_executable_and_has_python3_shebang(self) -> None:
        assert _SCRIPT_PATH.is_file(), f"Missing standalone script: {_SCRIPT_PATH}"
        assert os.access(_SCRIPT_PATH, os.X_OK), f"Script is not executable: {_SCRIPT_PATH}"
        first_line = _SCRIPT_PATH.read_text(encoding="utf-8").splitlines()[0]
        assert first_line.startswith("#!/usr/bin/env python3")

    def test_script_import_main_supports_flags_in_any_order(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        module = _load_script_module()
        db_path = tmp_path / "import_test.sqlite"
        with SqliteStateStore(db_path) as store:
            store.enqueue_new(_make_raw_post("script-imp-1"))
            _mark_permanently_failed(store, "script-imp-1", max_retries=0)

        # Subcommand-style flag before global flags.
        exit_code = module.main(
            [
                "--sqlite-path",
                str(db_path),
                "--options-path",
                str(tmp_path / "unused_missing.json"),
                "--no-env-file",
            ]
        )
        captured = capsys.readouterr()

        assert exit_code == 0
        assert "Reset 1 FAILED_PERMANENT post(s) to PENDING." in captured.out

        with SqliteStateStore(db_path) as store:
            post = store.get("script-imp-1")
            assert post is not None
            assert post.status == PostStatus.PENDING

    @pytest.mark.parametrize(
        "flag_order",
        [
            "sqlite_first",
            "global_first",
        ],
    )
    def test_script_subprocess_succeeds_with_flags_in_any_order(
        self,
        tmp_path: Path,
        flag_order: str,
    ) -> None:
        assert _SCRIPT_PATH.is_file()
        db_path = tmp_path / f"sub_{flag_order}.sqlite"
        with SqliteStateStore(db_path) as store:
            store.enqueue_new(_make_raw_post("sub-perm-1"))
            _mark_permanently_failed(store, "sub-perm-1", max_retries=1)

        missing_options = tmp_path / "nonexistent_options.json"
        if flag_order == "sqlite_first":
            args = [
                "--sqlite-path",
                str(db_path),
                "--options-path",
                str(missing_options),
                "--no-env-file",
            ]
        else:
            args = [
                "--no-env-file",
                "--options-path",
                str(missing_options),
                "--sqlite-path",
                str(db_path),
            ]

        result = subprocess.run(
            [str(_SCRIPT_PATH), *args],
            cwd=tmp_path,
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0
        assert "Reset 1 FAILED_PERMANENT post(s) to PENDING." in result.stdout

        with SqliteStateStore(db_path) as store:
            post = store.get("sub-perm-1")
            assert post is not None
            assert post.status == PostStatus.PENDING
            assert post.retry_count == 0
            assert post.last_error is None
            assert post.next_retry_at is None

    def test_script_subprocess_with_options_path_without_sqlite_path(
        self,
        tmp_path: Path,
    ) -> None:
        assert _SCRIPT_PATH.is_file()
        data_dir = tmp_path / "script_data"
        options_path = _write_options_file(tmp_path / "options.json", data_dir)
        resolved_db = data_dir / "state.sqlite"
        with SqliteStateStore(resolved_db) as store:
            store.enqueue_new(_make_raw_post("sub-opts-1"))
            _mark_permanently_failed(store, "sub-opts-1", max_retries=0)

        result = subprocess.run(
            [
                str(_SCRIPT_PATH),
                "--options-path",
                str(options_path),
                "--no-env-file",
            ],
            cwd=tmp_path,
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0
        assert "Reset 1 FAILED_PERMANENT post(s) to PENDING." in result.stdout

    def test_script_subprocess_missing_db_exits_1_without_creating_file(
        self,
        tmp_path: Path,
    ) -> None:
        assert _SCRIPT_PATH.is_file()
        missing_db = tmp_path / "missing_script.sqlite"

        result = subprocess.run(
            [str(_SCRIPT_PATH), "--sqlite-path", str(missing_db), "--no-env-file"],
            cwd=tmp_path,
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 1
        assert result.stderr.strip() != ""
        assert not missing_db.exists()
