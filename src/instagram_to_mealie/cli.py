"""Command-line interface and runtime wiring for instagram-to-mealie."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import signal
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from urllib.parse import unquote

from instagram_to_mealie import __version__
from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.exceptions import AppError, ConfigError, StateError
from instagram_to_mealie.exporters.base import RecipeExporter
from instagram_to_mealie.exporters.mealie_client import MealieRecipeExporter
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.llm.factory import create_recipe_extractor
from instagram_to_mealie.logging_utils import configure_logging, redact_secrets
from instagram_to_mealie.pipeline import (
    AppStateStore,
    BackfillStateStore,
    ProcessOutcome,
    run_process_cycle,
    run_sync_cycle,
)
from instagram_to_mealie.scheduler import DualCycleScheduler
from instagram_to_mealie.sources.base import PostSource
from instagram_to_mealie.sources.instagrapi_source import (
    InstagrapiCollectionSource,
    login_and_save_session,
    login_by_session_id_and_save_session,
)
from instagram_to_mealie.state.sqlite_store import SqliteStateStore
from instagram_to_mealie.web import WebUiServer, create_web_server

logger = logging.getLogger(__name__)

type _SignalHandler = signal.Handlers | Callable[[int, FrameType | None], object] | int | None


def _close_component(component: object) -> None:
    """Close a runtime component if it exposes close(), logging any failure."""
    close_fn = getattr(component, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            logger.exception("Error while closing runtime component %s", type(component))


@dataclass(slots=True)
class AppRuntime:
    """Container holding instantiated runtime dependencies and closing resources."""

    store: AppStateStore
    source: PostSource
    extractor: RecipeExtractor
    exporter: RecipeExporter

    def close(self) -> None:
        """Close all runtime components that expose a close() method."""
        for component in (self.source, self.extractor, self.exporter, self.store):
            _close_component(component)


def build_runtime(settings: AppSettings) -> AppRuntime:
    """Build production runtime components from validated application settings."""
    # Register each component for cleanup immediately so partial startup failures never leak.
    with ExitStack() as stack:
        store = SqliteStateStore(settings.resolved_sqlite_path)
        stack.callback(_close_component, store)

        source = InstagrapiCollectionSource(
            settings.ig_username,
            settings.ig_collection_name,
            settings.resolved_session_file,
            settings.resolved_media_cache_dir,
        )
        stack.callback(_close_component, source)

        extractor = create_recipe_extractor(settings)
        stack.callback(_close_component, extractor)

        exporter = MealieRecipeExporter(
            settings.mealie_base_url,
            settings.mealie_api_token,
            default_tags=settings.mealie_default_tags,
            include_original_caption=settings.mealie_include_original_caption,
        )
        stack.callback(_close_component, exporter)

        stack.pop_all()
        return AppRuntime(
            store=store,
            source=source,
            extractor=extractor,
            exporter=exporter,
        )


def _collect_secrets(settings: AppSettings) -> tuple[str, ...]:
    """Extract configured secret values for log redaction."""
    secrets = [settings.mealie_api_token.get_secret_value()]
    if settings.gemini_api_key is not None:
        secrets.append(settings.gemini_api_key.get_secret_value())
    return tuple(secrets)


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser with global flags and subcommands."""
    parser = argparse.ArgumentParser(
        prog="instagram-to-mealie",
        description="Sync saved Instagram recipe posts to Mealie.",
    )
    parser.add_argument(
        "--options-path",
        type=Path,
        default=Path("/data/options.json"),
        help="Path to Home Assistant / JSON options file (default: /data/options.json)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="Path to .env file (default: .env)",
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="Disable loading settings from a .env file",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("run", help="Run the continuous dual-cycle scheduler")
    sync_once_parser = subparsers.add_parser("sync-once", help="Run a single Instagram sync cycle")
    sync_once_parser.add_argument(
        "--reset-backfill",
        action="store_true",
        help="Reset persisted backfill cursor before running sync-once",
    )
    subparsers.add_parser("process-once", help="Run a single recipe processing cycle")

    login_parser = subparsers.add_parser(
        "login",
        help="Authenticate with Instagram and save session.json",
    )
    login_parser.add_argument("--username", default=None, help="Instagram username")
    login_parser.add_argument("--password", default=None, help="Instagram password")
    login_parser.add_argument(
        "--verification-code",
        default="",
        help="Optional two-factor authentication code",
    )
    login_parser.add_argument(
        "--session-file",
        type=Path,
        default=None,
        help="Destination path for saved Instagram session JSON",
    )
    login_parser.add_argument(
        "--session-id",
        default=None,
        help="Instagram sessionid browser cookie value (alternative to username/password)",
    )

    reset_failed_parser = subparsers.add_parser(
        "reset-failed",
        help="Reset all FAILED_PERMANENT posts back to PENDING",
    )
    reset_failed_parser.add_argument(
        "--sqlite-path",
        type=Path,
        default=None,
        help="Path to the SQLite state database (defaults to configured sqlite_path)",
    )

    web_parser = subparsers.add_parser(
        "web",
        help="Run the standalone Web UI dashboard HTTP server",
    )
    web_parser.add_argument(
        "--host",
        default=None,
        help="Host interface to bind (defaults to configured web_ui_host)",
    )
    web_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port to bind (defaults to configured web_ui_port)",
    )
    return parser


def _load_settings_or_report(options_path: Path, env_file: Path | None) -> AppSettings | None:
    """Load settings and print configuration errors to stderr on failure."""
    try:
        return load_settings(options_path=options_path, env_file=env_file)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return None


def _load_and_configure(options_path: Path, env_file: Path | None) -> AppSettings | None:
    """Load settings and initialize secret-redacting logging."""
    settings = _load_settings_or_report(options_path, env_file)
    if settings is None:
        return None

    configure_logging(
        level=settings.log_level,
        log_format=settings.log_format,
        secrets=_collect_secrets(settings),
    )
    return settings


@contextmanager
def _shutdown_signal_event() -> Iterator[threading.Event]:
    """Yield an event set on SIGINT/SIGTERM when running on the main thread."""
    stop_event = threading.Event()
    if threading.current_thread() is not threading.main_thread():
        yield stop_event
        return

    def _on_signal(_signum: int, _frame: FrameType | None) -> None:
        stop_event.set()

    installed: list[tuple[signal.Signals, _SignalHandler]] = []
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            prev_handler = signal.getsignal(sig)
            signal.signal(sig, _on_signal)
            installed.append((sig, prev_handler))
        yield stop_event
    finally:
        for sig, prev_handler in reversed(installed):
            signal.signal(sig, prev_handler)


@contextmanager
def _running_web_server(server: WebUiServer) -> Iterator[WebUiServer]:
    """Start a WebUiServer, log its bound URL, and always stop it on exit."""
    server.start()
    try:
        logger.info("Web UI listening at %s", server.url)
        yield server
    finally:
        server.stop()


def _resolve_web_bind_target(
    args: argparse.Namespace,
    settings: AppSettings,
) -> tuple[str, int] | None:
    """Resolve and validate the host and TCP port for the Web UI server."""
    host: str = args.host if args.host is not None else settings.web_ui_host
    port: int = args.port if args.port is not None else settings.web_ui_port
    cleaned_host = host.strip()
    if not cleaned_host:
        logger.error("Web UI host must not be empty")
        return None
    if isinstance(port, bool) or not (1 <= port <= 65535):
        logger.error("Web UI port must be between 1 and 65535, got %s", port)
        return None
    return cleaned_host, port


def _run_with_runtime(
    settings: AppSettings,
    runtime_factory: Callable[[AppSettings], AppRuntime],
    action: Callable[[AppRuntime], int],
    *,
    action_label: str,
    catch_unexpected: bool = False,
) -> int:
    """Construct runtime, execute `action`, handle errors, and always close runtime."""
    try:
        runtime = runtime_factory(settings)
    except AppError as exc:
        logger.error("Failed to initialize runtime: %s", exc)
        return 1

    try:
        return action(runtime)
    except AppError as exc:
        logger.error("%s failed: %s", action_label, exc)
        return 1
    except Exception:
        if not catch_unexpected:
            raise
        logger.exception("Unexpected fatal error in %s", action_label.lower())
        return 1
    finally:
        runtime.close()


def _handle_run(
    settings: AppSettings,
    runtime_factory: Callable[[AppSettings], AppRuntime],
) -> int:
    """Run the continuous dual-cycle scheduler until signaled to stop."""
    logger.info(
        "Starting instagram-to-mealie v%s scheduler with config: %s",
        __version__,
        json.dumps(settings.safe_summary(), ensure_ascii=False),
    )

    def _run(runtime: AppRuntime) -> int:
        with ExitStack() as stack:
            if settings.web_ui_enabled:
                try:
                    stack.enter_context(_running_web_server(create_web_server(settings)))
                except OSError as exc:
                    logger.error("Failed to start Web UI server: %s", exc)
                    return 1
            scheduler = DualCycleScheduler(
                runtime.source,
                runtime.store,
                runtime.extractor,
                runtime.exporter,
                sync_interval_s=float(settings.ig_sync_interval_hours * 3600),
                process_interval_s=float(settings.process_interval_seconds),
                fetch_limit=settings.ig_fetch_limit_per_sync,
                max_retries=settings.max_retries,
                retry_backoff_minutes=settings.retry_backoff_minutes,
                rate_limit_backoff_minutes=settings.rate_limit_backoff_minutes,
                backfill_enabled=settings.ig_backfill_enabled,
                backfill_key=settings.ig_collection_name,
            )
            with _shutdown_signal_event() as stop_event:
                scheduler.run_forever(stop_event=stop_event)
                if stop_event.is_set():
                    logger.info("Shutdown signal received; stopped cleanly")
        return 0

    return _run_with_runtime(
        settings,
        runtime_factory,
        _run,
        action_label="Scheduler",
        catch_unexpected=True,
    )


def _handle_sync_once(
    settings: AppSettings,
    runtime_factory: Callable[[AppSettings], AppRuntime],
    *,
    reset_backfill: bool = False,
) -> int:
    """Run a single Instagram sync cycle."""

    def _run(runtime: AppRuntime) -> int:
        if reset_backfill:
            if isinstance(runtime.store, BackfillStateStore):
                runtime.store.reset_backfill_state(settings.ig_collection_name)
                logger.info("Reset backfill state for collection '%s'", settings.ig_collection_name)
            else:
                logger.warning(
                    "State store does not support backfill reset; ignoring --reset-backfill"
                )
        run_sync_cycle(
            runtime.source,
            runtime.store,
            fetch_limit=settings.ig_fetch_limit_per_sync,
            backfill_enabled=settings.ig_backfill_enabled,
            backfill_key=settings.ig_collection_name,
        )
        return 0

    return _run_with_runtime(settings, runtime_factory, _run, action_label="Sync cycle")


def _handle_process_once(
    settings: AppSettings,
    runtime_factory: Callable[[AppSettings], AppRuntime],
) -> int:
    """Recover interrupted posts and run a single recipe processing cycle."""

    def _run(runtime: AppRuntime) -> int:
        runtime.store.recover_interrupted()
        result = run_process_cycle(
            runtime.store,
            runtime.extractor,
            runtime.exporter,
            max_retries=settings.max_retries,
            retry_backoff_minutes=settings.retry_backoff_minutes,
            rate_limit_backoff_minutes=settings.rate_limit_backoff_minutes,
        )
        if result.outcome in (ProcessOutcome.FAILED, ProcessOutcome.FAILED_PERMANENT):
            return 1
        return 0

    return _run_with_runtime(settings, runtime_factory, _run, action_label="Process cycle")


def _resolve_login_target(
    args: argparse.Namespace,
    options_path: Path,
    env_file: Path | None,
) -> tuple[str, Path, AppSettings | None] | None:
    """Resolve Instagram username, session path, and optional settings for login."""
    cli_username: str | None = args.username
    cli_session_file: Path | None = args.session_file
    if cli_username is not None and cli_session_file is not None:
        return cli_username, cli_session_file, None

    settings = _load_settings_or_report(options_path, env_file)
    if settings is None:
        return None
    username = cli_username if cli_username is not None else settings.ig_username
    session_file = (
        cli_session_file if cli_session_file is not None else settings.resolved_session_file
    )
    return username, session_file, settings


def _resolve_session_id_target(
    args: argparse.Namespace,
    options_path: Path,
    env_file: Path | None,
) -> tuple[Path, AppSettings | None] | None:
    """Resolve destination session path and optional settings for --session-id login."""
    cli_session_file: Path | None = args.session_file
    if cli_session_file is not None:
        return cli_session_file, None

    settings = _load_settings_or_report(options_path, env_file)
    if settings is None:
        return None
    return settings.resolved_session_file, settings


def _execute_login(
    settings: AppSettings | None,
    extra_secrets: tuple[str, ...],
    login_action: Callable[[], Path],
) -> int:
    """Configure secret-redacting logging, run a login action, and report outcome."""
    secrets = (_collect_secrets(settings) if settings is not None else ()) + extra_secrets
    configure_logging(
        level=settings.log_level if settings is not None else "INFO",
        log_format=settings.log_format if settings is not None else "text",
        secrets=secrets,
    )

    try:
        saved_path = login_action()
    except (AppError, ValueError) as exc:
        logger.error("Instagram login failed: %s", redact_secrets(str(exc), secrets))
        return 1

    logger.info("Saved Instagram session to %s", saved_path)
    return 0


def _handle_login(
    args: argparse.Namespace,
    options_path: Path,
    env_file: Path | None,
    login_fn: Callable[..., Path],
    session_id_login_fn: Callable[[str, Path], Path],
) -> int:
    """Authenticate with Instagram and persist the resulting session file."""
    if args.session_id is not None:
        resolved_sid = _resolve_session_id_target(args, options_path, env_file)
        if resolved_sid is None:
            return 1
        session_file, settings = resolved_sid
        raw_session_id: str = args.session_id
        stripped_session_id = raw_session_id.strip()
        return _execute_login(
            settings,
            (raw_session_id, stripped_session_id, unquote(stripped_session_id)),
            lambda: session_id_login_fn(raw_session_id, session_file),
        )

    resolved = _resolve_login_target(args, options_path, env_file)
    if resolved is None:
        return 1
    username, session_file, settings = resolved

    password: str = (
        args.password
        if args.password is not None
        else getpass.getpass(f"Instagram password for {username}: ")
    )
    return _execute_login(
        settings,
        (password,),
        lambda: login_fn(
            username,
            password,
            session_file,
            verification_code=args.verification_code,
        ),
    )


def _handle_reset_failed(
    args: argparse.Namespace,
    options_path: Path,
    env_file: Path | None,
) -> int:
    """Reset FAILED_PERMANENT posts back to PENDING in the SQLite state store."""
    sqlite_path: Path | None = args.sqlite_path
    if sqlite_path is None:
        settings = _load_settings_or_report(options_path, env_file)
        if settings is None:
            return 1
        sqlite_path = settings.resolved_sqlite_path

    if not sqlite_path.exists():
        print(f"SQLite state database does not exist: {sqlite_path}", file=sys.stderr)
        return 1
    if not sqlite_path.is_file():
        print(f"SQLite state path is not a file: {sqlite_path}", file=sys.stderr)
        return 1

    try:
        with SqliteStateStore(sqlite_path) as store:
            count = store.reset_failed_permanent()
    except StateError as exc:
        print(f"Failed to reset permanently failed posts: {exc}", file=sys.stderr)
        return 1

    print(f"Reset {count} FAILED_PERMANENT post(s) to PENDING.")
    return 0


def _handle_web(args: argparse.Namespace, settings: AppSettings) -> int:
    """Run the standalone Web UI HTTP server until SIGINT or SIGTERM."""
    target = _resolve_web_bind_target(args, settings)
    if target is None:
        return 1
    cleaned_host, port = target

    server = create_web_server(settings, host=cleaned_host, port=port)
    with _shutdown_signal_event() as stop_event:
        try:
            with _running_web_server(server):
                stop_event.wait()
                if stop_event.is_set():
                    logger.info("Shutdown signal received; stopped Web UI cleanly")
        except OSError as exc:
            logger.error("Failed to start Web UI server: %s", exc)
            return 1
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime_factory: Callable[[AppSettings], AppRuntime] = build_runtime,
    login_fn: Callable[..., Path] = login_and_save_session,
    session_id_login_fn: Callable[[str, Path], Path] = login_by_session_id_and_save_session,
) -> int:
    """CLI entrypoint for run, sync-once, process-once, login, reset-failed, and web."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    options_path: Path = args.options_path
    env_file: Path | None = None if args.no_env_file else args.env_file

    if args.command == "login":
        return _handle_login(args, options_path, env_file, login_fn, session_id_login_fn)
    if args.command == "reset-failed":
        return _handle_reset_failed(args, options_path, env_file)

    settings = _load_and_configure(options_path, env_file)
    if settings is None:
        return 1

    if args.command == "web":
        return _handle_web(args, settings)
    if args.command == "sync-once":
        return _handle_sync_once(
            settings,
            runtime_factory,
            reset_backfill=bool(args.reset_backfill),
        )

    handlers: dict[str, Callable[[AppSettings, Callable[[AppSettings], AppRuntime]], int]] = {
        "run": _handle_run,
        "process-once": _handle_process_once,
    }
    handler = handlers.get(args.command)
    if handler is None:
        parser.error(f"Unknown command: {args.command}")
        return 2
    return handler(settings, runtime_factory)
