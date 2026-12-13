"""Unit tests for browser sessionid login, NoneType encryption hint, and CLI --session-id."""

from __future__ import annotations

import getpass
import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from instagrapi.exceptions import (
    ChallengeRequired,
    ClientError,
    ClientThrottledError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
    TwoFactorRequired,
)

from instagram_to_mealie.exceptions import (
    SourceAuthError,
    SourceError,
    SourceRateLimitError,
)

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


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear setting env vars and isolate working directory for every test."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _import_login_by_session_id() -> Any:
    from instagram_to_mealie.sources.instagrapi_source import login_by_session_id_and_save_session

    return login_by_session_id_and_save_session


def _import_login_and_save_session() -> Any:
    from instagram_to_mealie.sources.instagrapi_source import login_and_save_session

    return login_and_save_session


def _import_session_id_protocol() -> Any:
    from instagram_to_mealie.sources.instagrapi_source import SessionIdLoginClientProtocol

    return SessionIdLoginClientProtocol


def _import_cli_module() -> Any:
    import instagram_to_mealie.cli as cli_mod

    return cli_mod


class _MemoryLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def joined_messages(self) -> str:
        return "\n".join(self.format(record) for record in self.records)


@contextmanager
def _capture_package_logs(level: int = logging.DEBUG) -> Iterator[_MemoryLogHandler]:
    logger = logging.getLogger("instagram_to_mealie")
    previous_level = logger.level
    handler = _MemoryLogHandler()
    handler.setLevel(level)
    logger.addHandler(handler)
    if logger.level == logging.NOTSET or logger.level > level:
        logger.setLevel(level)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


class _FakeSessionIdClient:
    """In-memory fake implementing SessionIdLoginClientProtocol."""

    def __init__(
        self,
        *,
        login_result: bool = True,
        login_exc: Exception | None = None,
        dump_exc: Exception | None = None,
    ) -> None:
        self._login_result = login_result
        self._login_exc = login_exc
        self._dump_exc = dump_exc
        self.sessionid_calls: list[str] = []
        self.dump_calls: list[Path] = []

    def login_by_sessionid(self, sessionid: str) -> bool:
        self.sessionid_calls.append(sessionid)
        if self._login_exc is not None:
            raise self._login_exc
        return self._login_result

    def dump_settings(self, path: Path) -> bool:
        self.dump_calls.append(path)
        if self._dump_exc is not None:
            raise self._dump_exc
        path.write_text(json.dumps({"session": True}), encoding="utf-8")
        return True


class _FakePasswordLoginClient:
    """In-memory fake implementing InstagrapiClientProtocol for login_and_save_session."""

    def __init__(self, *, login_exc: Exception | None = None) -> None:
        self._login_exc = login_exc
        self.login_calls: list[tuple[str, str, str]] = []
        self.dump_calls: list[Path] = []

    def load_settings(self, path: Path) -> dict[str, Any]:
        return {}

    def dump_settings(self, path: Path) -> bool:
        self.dump_calls.append(path)
        path.write_text(json.dumps({"dumped": True}), encoding="utf-8")
        return True

    def login(self, username: str, password: str, verification_code: str = "") -> bool:
        self.login_calls.append((username, password, verification_code))
        if self._login_exc is not None:
            raise self._login_exc
        return True

    def collections(self) -> list[Any]:
        return []

    def collection_medias(
        self,
        collection_pk: str,
        amount: int = 21,
        last_media_pk: int = 0,
    ) -> list[Any]:
        return []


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
    }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestLoginBySessionIdAndSaveSession:
    """Unit tests for login_by_session_id_and_save_session and its exports."""

    def test_exported_from_sources_package_and_protocol_defined(self) -> None:
        from instagram_to_mealie import sources

        fn_from_module = _import_login_by_session_id()
        protocol_cls = _import_session_id_protocol()

        assert sources.login_by_session_id_and_save_session is fn_from_module
        assert "login_by_session_id_and_save_session" in sources.__all__
        assert isinstance(_FakeSessionIdClient(), protocol_cls)

    @pytest.mark.parametrize("bad_session_id", ["", "   ", "\t\n"])
    def test_rejects_empty_or_whitespace_session_id(
        self, tmp_path: Path, bad_session_id: str
    ) -> None:
        login_fn = _import_login_by_session_id()
        fake_client = _FakeSessionIdClient()

        with pytest.raises(ValueError):
            login_fn(bad_session_id, tmp_path / "session.json", client=fake_client)

        assert fake_client.sessionid_calls == []
        assert fake_client.dump_calls == []

    @pytest.mark.parametrize(
        ("raw_cookie", "expected_decoded"),
        [
            ("123456%3Aabcdef%3A1", "123456:abcdef:1"),
            ("  123456%3Aabcdef%3A1%3AAYg9x%2B  ", "123456:abcdef:1:AYg9x+"),
            ("123456:abcdef:1", "123456:abcdef:1"),
        ],
    )
    def test_url_decodes_cookie_creates_parent_dirs_and_saves_session(
        self,
        tmp_path: Path,
        raw_cookie: str,
        expected_decoded: str,
    ) -> None:
        login_fn = _import_login_by_session_id()
        session_file = tmp_path / "deep" / "nested" / "ig_session.json"
        fake_client = _FakeSessionIdClient()

        returned = login_fn(raw_cookie, session_file, client=fake_client)

        assert returned == session_file
        assert session_file.is_file()
        assert fake_client.sessionid_calls == [expected_decoded]
        assert fake_client.dump_calls == [session_file]

    def test_false_return_raises_source_auth_error(self, tmp_path: Path) -> None:
        login_fn = _import_login_by_session_id()
        fake_client = _FakeSessionIdClient(login_result=False)

        with pytest.raises(SourceAuthError):
            login_fn("123456%3Aabcdef%3A1", tmp_path / "session.json", client=fake_client)

        assert fake_client.dump_calls == []

    @pytest.mark.parametrize(
        ("ig_exc", "expected_exc_type"),
        [
            (LoginRequired("sessionid rejected"), SourceAuthError),
            (ChallengeRequired("checkpoint required"), SourceAuthError),
            (TwoFactorRequired("2fa required"), SourceAuthError),
            (AssertionError("invalid sessionid format"), SourceAuthError),
            (PleaseWaitFewMinutes("wait a few minutes"), SourceRateLimitError),
            (ClientThrottledError("throttled"), SourceRateLimitError),
            (RateLimitError("rate limited"), SourceRateLimitError),
            (FeedbackRequired("feedback required"), SourceRateLimitError),
            (ClientError("generic client error"), SourceError),
            (RuntimeError("unexpected failure"), SourceError),
        ],
    )
    def test_maps_instagrapi_and_format_exceptions_to_domain_errors(
        self,
        tmp_path: Path,
        ig_exc: Exception,
        expected_exc_type: type[SourceError],
    ) -> None:
        login_fn = _import_login_by_session_id()
        fake_client = _FakeSessionIdClient(login_exc=ig_exc)

        with pytest.raises(expected_exc_type) as exc_info:
            login_fn("123456%3Aabcdef%3A1", tmp_path / "session.json", client=fake_client)

        assert type(exc_info.value) is expected_exc_type
        assert fake_client.dump_calls == []

    def test_maps_dump_settings_failure_to_source_error_without_leaking_cookie(
        self, tmp_path: Path
    ) -> None:
        login_fn = _import_login_by_session_id()
        raw_cookie = "998877%3Adump-secret-cookie%3A7"
        decoded_cookie = unquote(raw_cookie)
        fake_client = _FakeSessionIdClient(
            dump_exc=ClientError(f"cannot save {raw_cookie} / {decoded_cookie}")
        )

        with (
            _capture_package_logs(logging.DEBUG) as logs,
            pytest.raises(SourceError) as exc_info,
        ):
            login_fn(raw_cookie, tmp_path / "session.json", client=fake_client)

        assert raw_cookie not in str(exc_info.value)
        assert decoded_cookie not in str(exc_info.value)
        assert raw_cookie not in repr(exc_info.value)
        assert decoded_cookie not in repr(exc_info.value)
        assert raw_cookie not in logs.joined_messages()
        assert decoded_cookie not in logs.joined_messages()

    @pytest.mark.parametrize(
        ("exc_factory", "expected_exc_type"),
        [
            (
                lambda raw, decoded: LoginRequired(f"Rejected raw={raw} decoded={decoded}"),
                SourceAuthError,
            ),
            (
                lambda raw, decoded: AssertionError(f"Bad sessionid {decoded} from {raw}"),
                SourceAuthError,
            ),
            (
                lambda raw, decoded: RateLimitError(f"Throttled cookie {raw} ({decoded})"),
                SourceRateLimitError,
            ),
            (
                lambda raw, decoded: ClientError(f"Client error with {decoded} and {raw}"),
                SourceError,
            ),
            (
                lambda raw, decoded: RuntimeError(f"Unexpected failure {raw} {decoded}"),
                SourceError,
            ),
        ],
    )
    def test_raw_and_decoded_session_id_never_leak_in_exception_or_logs(
        self,
        tmp_path: Path,
        exc_factory: Any,
        expected_exc_type: type[SourceError],
    ) -> None:
        login_fn = _import_login_by_session_id()
        raw_cookie = "123456%3Asynthetic-cookie-secret%3A42"
        decoded_cookie = unquote(raw_cookie)
        fake_client = _FakeSessionIdClient(login_exc=exc_factory(raw_cookie, decoded_cookie))

        with (
            _capture_package_logs(logging.DEBUG) as logs,
            pytest.raises(expected_exc_type) as exc_info,
        ):
            login_fn(raw_cookie, tmp_path / "session.json", client=fake_client)

        assert raw_cookie not in str(exc_info.value)
        assert decoded_cookie not in str(exc_info.value)
        assert raw_cookie not in repr(exc_info.value)
        assert decoded_cookie not in repr(exc_info.value)
        assert raw_cookie not in logs.joined_messages()
        assert decoded_cookie not in logs.joined_messages()


class TestLoginNoneTypeEncryptionHint:
    """Unit tests for the helpful --session-id hint on NoneType encryption TypeError."""

    def test_nonetype_int_type_error_preserves_message_and_suggests_session_id(
        self, tmp_path: Path
    ) -> None:
        login_fn = _import_login_and_save_session()
        original_msg = (
            "int() argument must be a string, a bytes-like object or a real number, not 'NoneType'"
        )
        fake_client = _FakePasswordLoginClient(login_exc=TypeError(original_msg))

        with pytest.raises(SourceError) as exc_info:
            login_fn(
                "synthetic_user",
                "synthetic-secret-pw",
                tmp_path / "session.json",
                client=fake_client,
            )

        assert type(exc_info.value) is SourceError
        message = str(exc_info.value)
        assert original_msg in message
        assert "--session-id" in message
        assert "synthetic-secret-pw" not in message

    def test_unrelated_type_error_still_maps_to_source_error_without_hint(
        self, tmp_path: Path
    ) -> None:
        login_fn = _import_login_and_save_session()
        fake_client = _FakePasswordLoginClient(
            login_exc=TypeError("unexpected type failure with synthetic-secret-pw")
        )

        with pytest.raises(SourceError) as exc_info:
            login_fn(
                "synthetic_user",
                "synthetic-secret-pw",
                tmp_path / "session.json",
                client=fake_client,
            )

        assert type(exc_info.value) is SourceError
        message = str(exc_info.value)
        assert "synthetic-secret-pw" not in message
        assert "--session-id" not in message


class TestCliLoginSessionId:
    """Unit tests for `instagram-to-mealie login --session-id`."""

    def test_login_with_session_id_and_session_file_skips_settings_and_getpass(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cli_mod = _import_cli_module()
        session_file = tmp_path / "custom" / "session.json"
        raw_cookie = "123456%3Asecret"
        decoded_cookie = unquote(raw_cookie)

        def _forbid_getpass(_prompt: str = "") -> str:
            raise AssertionError("getpass.getpass should not be called with --session-id")

        monkeypatch.setattr(getpass, "getpass", _forbid_getpass)

        password_login_calls: list[Any] = []
        session_id_calls: list[tuple[str, Path]] = []

        def _forbid_password_login(*args: Any, **kwargs: Any) -> Path:
            password_login_calls.append((args, kwargs))
            raise AssertionError("login_fn should not be called when --session-id is provided")

        def _fake_session_id_login(session_id: str, target_file: Path) -> Path:
            session_id_calls.append((session_id, target_file))
            return target_file

        exit_code = cli_mod.main(
            [
                "--no-env-file",
                "login",
                "--session-id",
                raw_cookie,
                "--session-file",
                str(session_file),
            ],
            login_fn=_forbid_password_login,
            session_id_login_fn=_fake_session_id_login,
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert password_login_calls == []
        assert session_id_calls == [(raw_cookie, session_file)]
        assert raw_cookie not in captured.out
        assert raw_cookie not in captured.err
        assert decoded_cookie not in captured.out
        assert decoded_cookie not in captured.err

    def test_login_with_session_id_resolves_session_file_from_settings_when_omitted(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cli_mod = _import_cli_module()
        opts = _write_options_file(tmp_path / "opts.json", tmp_path)
        expected_session_file = tmp_path / "data" / "session.json"
        raw_cookie = "789012%3Asettings-cookie%3A3"
        decoded_cookie = unquote(raw_cookie)

        def _forbid_getpass(_prompt: str = "") -> str:
            raise AssertionError("getpass.getpass should not be called with --session-id")

        monkeypatch.setattr(getpass, "getpass", _forbid_getpass)

        session_id_calls: list[tuple[str, Path]] = []

        def _fake_session_id_login(session_id: str, target_file: Path) -> Path:
            session_id_calls.append((session_id, target_file))
            return target_file

        exit_code = cli_mod.main(
            [
                "--options-path",
                str(opts),
                "--no-env-file",
                "login",
                "--session-id",
                raw_cookie,
            ],
            session_id_login_fn=_fake_session_id_login,
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert session_id_calls == [(raw_cookie, expected_session_file)]
        assert raw_cookie not in captured.out
        assert raw_cookie not in captured.err
        assert decoded_cookie not in captured.out
        assert decoded_cookie not in captured.err
        assert "mealie-secret-token-xyz" not in captured.out
        assert "mealie-secret-token-xyz" not in captured.err

    def test_login_with_session_id_omitted_session_file_and_missing_settings_returns_1(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cli_mod = _import_cli_module()
        raw_cookie = "555555%3Amissing-settings-secret%3A9"
        called = False

        def _fake_session_id_login(session_id: str, target_file: Path) -> Path:
            nonlocal called
            called = True
            return target_file

        exit_code = cli_mod.main(
            [
                "--options-path",
                str(tmp_path / "missing.json"),
                "--no-env-file",
                "login",
                "--session-id",
                raw_cookie,
            ],
            session_id_login_fn=_fake_session_id_login,
        )

        captured = capsys.readouterr()
        assert exit_code == 1
        assert not called
        assert raw_cookie not in captured.out
        assert raw_cookie not in captured.err

    @pytest.mark.parametrize(
        "exc_factory",
        [
            lambda raw, decoded: SourceAuthError(f"auth failed for {raw} ({decoded})"),
            lambda raw, decoded: SourceRateLimitError(f"rate limited {raw} ({decoded})"),
            lambda raw, decoded: SourceError(f"api error {raw} ({decoded})"),
            lambda raw, decoded: ValueError(f"invalid session_id {raw} ({decoded})"),
        ],
    )
    def test_login_with_session_id_returns_1_on_error_and_redacts_secret(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        exc_factory: Any,
    ) -> None:
        cli_mod = _import_cli_module()
        raw_cookie = "123456%3Ado-not-leak-cookie%3A1"
        decoded_cookie = unquote(raw_cookie)

        def _failing_session_id_login(session_id: str, target_file: Path) -> Path:
            raise exc_factory(raw_cookie, decoded_cookie)

        exit_code = cli_mod.main(
            [
                "--no-env-file",
                "login",
                "--session-id",
                raw_cookie,
                "--session-file",
                str(tmp_path / "session.json"),
            ],
            session_id_login_fn=_failing_session_id_login,
        )

        captured = capsys.readouterr()
        assert exit_code == 1
        assert raw_cookie not in captured.out
        assert raw_cookie not in captured.err
        assert decoded_cookie not in captured.out
        assert decoded_cookie not in captured.err
