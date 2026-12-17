"""Unit tests for CLI entrypoint, runtime wiring, and subcommands."""

from __future__ import annotations

import getpass
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from instagram_to_mealie import __version__
from instagram_to_mealie.config import AppSettings
from instagram_to_mealie.exceptions import (
    ExtractorError,
    LlmUnavailableError,
    SourceAuthError,
    SourceError,
    StateError,
)
from instagram_to_mealie.logging_utils import REDACTED_PLACEHOLDER
from instagram_to_mealie.models import ExtractedRecipe, RawPost
from instagram_to_mealie.state import SqliteStateStore

_SETTING_ENV_KEYS = {
    "ig_username",
    "ig_collection_name",
    "ig_session_file",
    "ig_fetch_limit_per_sync",
    "ig_sync_interval_hours",
    "process_interval_seconds",
    "max_retries",
    "retry_backoff_minutes",
    "llm_provider",
    "llm_target_language",
    "ollama_base_url",
    "ollama_model",
    "ollama_target_language",
    "ollama_pipeline_mode",
    "ollama_health_timeout_s",
    "ollama_inference_timeout_s",
    "gemini_api_key",
    "gemini_model",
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


def _import_cli_module() -> Any:
    import instagram_to_mealie.cli as cli_mod

    return cli_mod


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate working directory for every CLI test."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _write_options_file(
    path: Path,
    tmp_path: Path,
    *,
    extra: dict[str, Any] | None = None,
) -> Path:
    payload: dict[str, Any] = {
        "ig_username": "synthetic_user",
        "ig_collection_name": "Saved Recipes",
        "ollama_base_url": "http://localhost:11434",
        "mealie_base_url": "https://mealie.example.test",
        "mealie_api_token": "mealie-secret-token-xyz",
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


def _make_post(media_id: str = "cli-post-1") -> RawPost:
    return RawPost(
        media_id=media_id,
        shortcode=f"SC_{media_id}",
        url=f"https://example.com/p/SC_{media_id}/",
        author="synthetic_chef",
        caption="Recipe: 100g flour and 1 egg.",
        fetched_at=datetime(2026, 3, 10, 14, 0, 0, tzinfo=UTC),
    )


def _make_recipe() -> ExtractedRecipe:
    return ExtractedRecipe(
        title="Simple Pasta",
        ingredients=["100g flour", "1 egg"],
        instructions=["Mix flour and egg."],
        tags=["pasta"],
        source_language="en",
    )


class _SpyStore(SqliteStateStore):
    def __init__(self, *, recover_error: Exception | None = None) -> None:
        super().__init__(":memory:")
        self._recover_error = recover_error
        self.recover_calls = 0

    def recover_interrupted(self) -> int:
        self.recover_calls += 1
        if self._recover_error is not None:
            raise self._recover_error
        return super().recover_interrupted()


class _FakeSource:
    def __init__(
        self,
        posts: list[RawPost] | None = None,
        *,
        error: Exception | None = None,
        on_fetch: Callable[[], None] | None = None,
    ) -> None:
        self._posts = list(posts or [])
        self._error = error
        self._on_fetch = on_fetch
        self.calls = 0

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        self.calls += 1
        if self._on_fetch is not None:
            self._on_fetch()
        if self._error is not None:
            raise self._error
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
    def __init__(self, *, slug: str = "cli-pasta", error: Exception | None = None) -> None:
        self._slug = slug
        self._error = error

    def export_recipe(self, recipe: ExtractedRecipe, source_post: RawPost) -> str:
        if self._error is not None:
            raise self._error
        return self._slug


@dataclass
class _FakeRuntime:
    store: _SpyStore
    source: _FakeSource
    extractor: _FakeExtractor
    exporter: _FakeExporter
    closed: bool = field(default=False, init=False)
    close_calls: int = field(default=0, init=False)

    def close(self) -> None:
        self.closed = True
        self.close_calls += 1
        self.store.close()


class TestCliOptionsAndEnvLoading:
    """Tests for --options-path, --env-file, --no-env-file, and ConfigError handling."""

    def test_options_path_and_no_env_file_ignores_cwd_dotenv(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        (tmp_path / ".env").write_text(
            "IG_USERNAME=from_dotenv_should_be_ignored\n", encoding="utf-8"
        )
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)

        captured_settings: list[AppSettings] = []
        runtime = _FakeRuntime(
            store=_SpyStore(),
            source=_FakeSource([]),
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        def _factory(settings: AppSettings) -> _FakeRuntime:
            captured_settings.append(settings)
            return runtime

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "sync-once"],
            runtime_factory=_factory,
        )

        assert exit_code == 0
        assert len(captured_settings) == 1
        assert captured_settings[0].ig_username == "synthetic_user"
        assert runtime.closed

    def test_custom_env_file_is_loaded(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        custom_env = tmp_path / "custom.env"
        custom_env.write_text(
            "\n".join(
                [
                    "IG_USERNAME=env_user",
                    "IG_COLLECTION_NAME=Env Recipes",
                    "OLLAMA_BASE_URL=http://localhost:11434",
                    "MEALIE_BASE_URL=https://mealie.example.test",
                    "MEALIE_API_TOKEN=env-secret-token",
                    f"DATA_DIR={tmp_path / 'env_data'}",
                ]
            ),
            encoding="utf-8",
        )
        missing_opts = tmp_path / "nonexistent_options.json"

        captured_settings: list[AppSettings] = []
        runtime = _FakeRuntime(
            store=_SpyStore(),
            source=_FakeSource([]),
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        def _factory(settings: AppSettings) -> _FakeRuntime:
            captured_settings.append(settings)
            return runtime

        exit_code = cli_mod.main(
            ["--options-path", str(missing_opts), "--env-file", str(custom_env), "sync-once"],
            runtime_factory=_factory,
        )

        assert exit_code == 0
        assert len(captured_settings) == 1
        assert captured_settings[0].ig_username == "env_user"
        assert captured_settings[0].ig_collection_name == "Env Recipes"
        assert runtime.closed

    @pytest.mark.parametrize("subcommand", ["run", "sync-once", "process-once"])
    def test_missing_config_returns_exit_code_1(self, tmp_path: Path, subcommand: str) -> None:
        cli_mod = _import_cli_module()
        missing_opts = tmp_path / "missing.json"
        factory_called = False

        def _factory(settings: AppSettings) -> _FakeRuntime:
            nonlocal factory_called
            factory_called = True
            raise AssertionError("runtime_factory should not be called on ConfigError")

        exit_code = cli_mod.main(
            ["--options-path", str(missing_opts), "--no-env-file", subcommand],
            runtime_factory=_factory,
        )

        assert exit_code == 1
        assert not factory_called

    def test_malformed_options_json_returns_exit_code_1(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        bad_opts = tmp_path / "bad.json"
        bad_opts.write_text("{not valid json", encoding="utf-8")

        exit_code = cli_mod.main(
            ["--options-path", str(bad_opts), "--no-env-file", "sync-once"],
            runtime_factory=lambda _s: pytest.fail("runtime_factory should not be called"),
        )

        assert exit_code == 1


class TestCliSyncOnce:
    """Tests for sync-once subcommand."""

    def test_sync_once_success_closes_runtime_and_returns_0(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)
        runtime = _FakeRuntime(
            store=_SpyStore(),
            source=_FakeSource([_make_post("sync-1")]),
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "sync-once"],
            runtime_factory=lambda _s: runtime,
        )

        assert exit_code == 0
        assert runtime.source.calls == 1
        assert runtime.close_calls == 1

    def test_sync_once_app_error_returns_1_and_closes_runtime(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)
        runtime = _FakeRuntime(
            store=_SpyStore(),
            source=_FakeSource(error=SourceError("instagram failed")),
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "sync-once"],
            runtime_factory=lambda _s: runtime,
        )

        assert exit_code == 1
        assert runtime.close_calls == 1


class TestCliProcessOnce:
    """Tests for process-once subcommand."""

    def test_process_once_recovers_interrupted_and_returns_0_on_processed(
        self, tmp_path: Path
    ) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)
        store = _SpyStore()
        post = _make_post("proc-recover-1")
        store.enqueue_new(post)
        store.mark_processing(post.media_id)

        runtime = _FakeRuntime(
            store=store,
            source=_FakeSource(),
            extractor=_FakeExtractor(healthy=True, recipe=_make_recipe()),
            exporter=_FakeExporter(slug="recovered-pasta"),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "process-once"],
            runtime_factory=lambda _s: runtime,
        )

        assert exit_code == 0
        assert store.recover_calls == 1
        assert runtime.close_calls == 1

    @pytest.mark.parametrize(
        ("has_post", "healthy", "recipe", "extract_error"),
        [
            (False, True, None, None),  # IDLE
            (True, True, None, None),  # SKIPPED_NO_RECIPE
            (True, False, None, None),  # LLM_UNAVAILABLE (health check false)
            (True, True, None, LlmUnavailableError("ollama down")),  # LLM_UNAVAILABLE
        ],
    )
    def test_process_once_returns_0_for_non_failure_outcomes(
        self,
        tmp_path: Path,
        has_post: bool,
        healthy: bool,
        recipe: ExtractedRecipe | None,
        extract_error: Exception | None,
    ) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)
        store = _SpyStore()
        if has_post:
            store.enqueue_new(_make_post("proc-outcome-1"))

        runtime = _FakeRuntime(
            store=store,
            source=_FakeSource(),
            extractor=_FakeExtractor(healthy=healthy, recipe=recipe, error=extract_error),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "process-once"],
            runtime_factory=lambda _s: runtime,
        )

        assert exit_code == 0
        assert runtime.close_calls == 1

    @pytest.mark.parametrize("max_retries", [1, 0])
    def test_process_once_returns_1_for_failed_and_failed_permanent(
        self, tmp_path: Path, max_retries: int
    ) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(
            tmp_path / "opts.json",
            tmp_path,
            extra={"max_retries": max_retries},
        )
        store = _SpyStore()
        store.enqueue_new(_make_post("proc-fail-1"))

        runtime = _FakeRuntime(
            store=store,
            source=_FakeSource(),
            extractor=_FakeExtractor(healthy=True, error=ExtractorError("bad output")),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "process-once"],
            runtime_factory=lambda _s: runtime,
        )

        assert exit_code == 1
        assert runtime.close_calls == 1

    def test_process_once_app_error_returns_1_and_closes_runtime(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)
        runtime = _FakeRuntime(
            store=_SpyStore(recover_error=StateError("sqlite locked")),
            source=_FakeSource(),
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "process-once"],
            runtime_factory=lambda _s: runtime,
        )

        assert exit_code == 1
        assert runtime.close_calls == 1


class TestCliRun:
    """Tests for run subcommand, signal shutdown, secret redaction, and runtime cleanup."""

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
    def test_run_handles_shutdown_signal_redacts_secrets_and_closes_runtime(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        sig: signal.Signals,
    ) -> None:
        cli_mod = _import_cli_module()
        mealie_secret = "mealie-super-secret-token-999"
        gemini_secret = "gemini-super-secret-key-888"
        opts = _write_options_file(
            tmp_path / "opts.json",
            tmp_path,
            extra={
                "llm_provider": "gemini",
                "gemini_api_key": gemini_secret,
                "mealie_api_token": mealie_secret,
                "log_level": "INFO",
            },
        )

        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)

        runtime = _FakeRuntime(
            store=_SpyStore(),
            source=_FakeSource(
                posts=[_make_post("run-1")],
                on_fetch=lambda: signal.raise_signal(sig),
            ),
            extractor=_FakeExtractor(healthy=True, recipe=_make_recipe()),
            exporter=_FakeExporter(slug="run-pasta"),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "run"],
            runtime_factory=lambda _s: runtime,
        )

        captured = capsys.readouterr()
        combined_output = captured.out + captured.err

        assert exit_code == 0
        assert runtime.close_calls == 1
        assert runtime.source.calls == 1
        assert mealie_secret not in combined_output
        assert gemini_secret not in combined_output
        assert REDACTED_PLACEHOLDER in combined_output
        assert f"v{__version__}" in combined_output
        assert signal.getsignal(signal.SIGINT) == prev_sigint
        assert signal.getsignal(signal.SIGTERM) == prev_sigterm

    def test_run_fatal_error_closes_runtime_and_returns_1(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)
        runtime = _FakeRuntime(
            store=_SpyStore(recover_error=StateError("fatal sqlite failure")),
            source=_FakeSource(),
            extractor=_FakeExtractor(),
            exporter=_FakeExporter(),
        )

        exit_code = cli_mod.main(
            ["--options-path", str(opts), "--no-env-file", "run"],
            runtime_factory=lambda _s: runtime,
        )

        assert exit_code == 1
        assert runtime.close_calls == 1


class TestCliLogin:
    """Tests for login subcommand."""

    def test_login_standalone_args_without_full_config_never_prints_password(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cli_mod = _import_cli_module()
        session_path = tmp_path / "sessions" / "ig.json"
        missing_opts = tmp_path / "no_options.json"
        login_calls: list[dict[str, Any]] = []

        def _fake_login(
            username: str,
            password: str,
            session_file: Path,
            *,
            verification_code: str = "",
        ) -> Path:
            login_calls.append(
                {
                    "username": username,
                    "password": password,
                    "session_file": session_file,
                    "verification_code": verification_code,
                }
            )
            return session_file

        secret_pw = "very-secret-ig-password-123"
        exit_code = cli_mod.main(
            [
                "--options-path",
                str(missing_opts),
                "--no-env-file",
                "login",
                "--username",
                "standalone_chef",
                "--password",
                secret_pw,
                "--verification-code",
                "654321",
                "--session-file",
                str(session_path),
            ],
            login_fn=_fake_login,
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert login_calls == [
            {
                "username": "standalone_chef",
                "password": secret_pw,
                "session_file": session_path,
                "verification_code": "654321",
            }
        ]
        assert secret_pw not in captured.out
        assert secret_pw not in captured.err

    def test_login_uses_settings_defaults_when_username_and_session_omitted(
        self, tmp_path: Path
    ) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(
            tmp_path / "opts.json",
            tmp_path,
            extra={"ig_username": "configured_chef"},
        )
        login_calls: list[tuple[str, str, Path, str]] = []

        def _fake_login(
            username: str,
            password: str,
            session_file: Path,
            *,
            verification_code: str = "",
        ) -> Path:
            login_calls.append((username, password, session_file, verification_code))
            return session_file

        exit_code = cli_mod.main(
            [
                "--options-path",
                str(opts),
                "--no-env-file",
                "login",
                "--password",
                "pw-settings-default",
            ],
            login_fn=_fake_login,
        )

        assert exit_code == 0
        assert login_calls == [
            (
                "configured_chef",
                "pw-settings-default",
                tmp_path / "data" / "session.json",
                "",
            )
        ]

    def test_login_prompts_with_getpass_when_password_omitted(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cli_mod = _import_cli_module()
        session_path = tmp_path / "session.json"
        prompted_pw = "prompted-secret-pass-456"
        getpass_prompts: list[str] = []

        def _fake_getpass(prompt: str = "Password: ") -> str:
            getpass_prompts.append(prompt)
            return prompted_pw

        monkeypatch.setattr(getpass, "getpass", _fake_getpass)
        captured_pw: list[str] = []

        def _fake_login(
            username: str,
            password: str,
            session_file: Path,
            *,
            verification_code: str = "",
        ) -> Path:
            captured_pw.append(password)
            return session_file

        exit_code = cli_mod.main(
            [
                "--options-path",
                str(tmp_path / "missing.json"),
                "--no-env-file",
                "login",
                "--username",
                "prompt_user",
                "--session-file",
                str(session_path),
            ],
            login_fn=_fake_login,
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert len(getpass_prompts) == 1
        assert captured_pw == [prompted_pw]
        assert prompted_pw not in captured.out
        assert prompted_pw not in captured.err

    def test_login_missing_username_without_settings_returns_1(self, tmp_path: Path) -> None:
        cli_mod = _import_cli_module()
        called = False

        def _fake_login(
            username: str,
            password: str,
            session_file: Path,
            *,
            verification_code: str = "",
        ) -> Path:
            nonlocal called
            called = True
            return session_file

        exit_code = cli_mod.main(
            [
                "--options-path",
                str(tmp_path / "missing.json"),
                "--no-env-file",
                "login",
                "--password",
                "unused-pw",
            ],
            login_fn=_fake_login,
        )

        assert exit_code == 1
        assert not called

    @pytest.mark.parametrize(
        "exc",
        [
            SourceAuthError("invalid credentials"),
            ValueError("password must not be empty"),
        ],
    )
    def test_login_returns_1_on_app_error_or_value_error(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        exc: Exception,
    ) -> None:
        cli_mod = _import_cli_module()
        secret_pw = "do-not-leak-password"

        def _failing_login(
            username: str,
            password: str,
            session_file: Path,
            *,
            verification_code: str = "",
        ) -> Path:
            raise exc

        exit_code = cli_mod.main(
            [
                "--options-path",
                str(tmp_path / "missing.json"),
                "--no-env-file",
                "login",
                "--username",
                "fail_user",
                "--password",
                secret_pw,
                "--session-file",
                str(tmp_path / "session.json"),
            ],
            login_fn=_failing_login,
        )

        captured = capsys.readouterr()
        assert exit_code == 1
        assert secret_pw not in captured.out
        assert secret_pw not in captured.err


class TestCliRuntimeBuilderAndModuleEntrypoint:
    """Tests for build_runtime and python -m instagram_to_mealie --help."""

    def test_build_runtime_constructs_and_closes_components_without_network(
        self, tmp_path: Path
    ) -> None:
        cli_mod = _import_cli_module()
        settings = AppSettings(
            ig_username="runtime_user",
            ig_collection_name="Saved",
            ollama_base_url="http://localhost:11434",
            mealie_base_url="https://mealie.example.test",
            mealie_api_token="runtime-token",  # type: ignore[arg-type]
            data_dir=tmp_path / "runtime_data",
        )

        runtime = cli_mod.build_runtime(settings)
        try:
            assert isinstance(runtime.store, SqliteStateStore)
            assert runtime.source is not None
            assert runtime.extractor is not None
            assert runtime.exporter is not None
        finally:
            runtime.close()
            # Closing twice should remain safe/idempotent.
            runtime.close()

    def test_python_module_help_smoke(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "instagram_to_mealie", "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0
        for token in (
            "--options-path",
            "--env-file",
            "--no-env-file",
            "run",
            "sync-once",
            "process-once",
            "login",
        ):
            assert token in result.stdout
