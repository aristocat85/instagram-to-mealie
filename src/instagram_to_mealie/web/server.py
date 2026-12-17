"""Threaded standard-library HTTP server for the Web UI dashboard and JSON API."""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from enum import StrEnum
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any, Self, cast
from urllib.parse import parse_qs, unquote, urlsplit

from instagram_to_mealie import __version__
from instagram_to_mealie.config import AppSettings
from instagram_to_mealie.exceptions import PostNotFoundError, StateError
from instagram_to_mealie.models import PostSortField, PostStatus, SortOrder
from instagram_to_mealie.state.sqlite_store import SqliteStateStore
from instagram_to_mealie.web.ui import render_dashboard_html

logger = logging.getLogger(__name__)

_RESET_SINGLE_PATTERN = re.compile(r"^/api/posts/([^/]+)/reset$")
_MAX_JSON_BODY_BYTES = 5 * 1024 * 1024


class _ApiValidationError(ValueError):
    """Raised when an HTTP query parameter or JSON request payload is invalid."""


class _WebThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying typed dependencies for request handlers."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        store_factory: Callable[[], SqliteStateStore],
        mealie_base_url: str,
    ) -> None:
        self.store_factory = store_factory
        self.mealie_base_url = mealie_base_url
        super().__init__(server_address, request_handler_class)


def _parse_single_query_param(query: dict[str, list[str]], key: str) -> str | None:
    """Return the first value for a query parameter or None if absent/empty."""
    values = query.get(key)
    if not values:
        return None
    raw = values[0]
    return raw if raw != "" else None


def _parse_enum_value[EnumT: StrEnum](raw: str, enum_cls: type[EnumT], key: str) -> EnumT:
    """Parse a StrEnum value or raise _ApiValidationError with field context."""
    try:
        return enum_cls(raw)
    except ValueError as exc:
        raise _ApiValidationError(f"Invalid {key}: {raw}") from exc


def _parse_posts_query(
    raw_query: str,
) -> tuple[PostStatus | None, str | None, PostSortField, SortOrder]:
    """Parse and validate GET /api/posts query parameters."""
    query = parse_qs(raw_query, keep_blank_values=True)

    raw_status = _parse_single_query_param(query, "status")
    status_filter = (
        _parse_enum_value(raw_status, PostStatus, "status") if raw_status is not None else None
    )

    search = _parse_single_query_param(query, "search")

    raw_sort_by = _parse_single_query_param(query, "sort_by")
    sort_by = (
        _parse_enum_value(raw_sort_by, PostSortField, "sort_by")
        if raw_sort_by is not None
        else PostSortField.FETCHED_AT
    )

    raw_sort_order = _parse_single_query_param(query, "sort_order")
    sort_order = (
        _parse_enum_value(raw_sort_order, SortOrder, "sort_order")
        if raw_sort_order is not None
        else SortOrder.DESC
    )

    return status_filter, search, sort_by, sort_order


def _parse_bulk_reset_payload(raw_body: bytes) -> list[str]:
    """Validate POST /api/posts/reset-bulk JSON body and return media_ids."""
    try:
        decoded = raw_body.decode("utf-8")
        payload = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _ApiValidationError("Invalid JSON request body") from exc

    if not isinstance(payload, dict):
        raise _ApiValidationError("JSON body must be an object")

    media_ids = payload.get("media_ids")
    if not isinstance(media_ids, list) or not all(isinstance(item, str) for item in media_ids):
        raise _ApiValidationError("Field 'media_ids' must be a list of strings")

    return media_ids


class _WebUiRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler serving the dashboard HTML and JSON state-store endpoints."""

    def log_message(self, format: str, *args: object) -> None:
        """Route stdlib HTTP request logs to Python debug logging."""
        logger.debug("Web UI HTTP %s - " + format, self.address_string(), *args)

    @property
    def _typed_server(self) -> _WebThreadingHTTPServer:
        return cast(_WebThreadingHTTPServer, self.server)

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", encoded)

    def _read_body(self) -> bytes:
        raw_lengths = self.headers.get_all("Content-Length")
        if not raw_lengths:
            raise _ApiValidationError("Missing Content-Length header")
        if len(raw_lengths) > 1:
            raise _ApiValidationError("Multiple Content-Length headers are not allowed")
        cleaned_length = raw_lengths[0].strip()
        if not cleaned_length or not cleaned_length.isascii() or not cleaned_length.isdigit():
            raise _ApiValidationError("Invalid Content-Length header")
        length = int(cleaned_length)
        if length > _MAX_JSON_BODY_BYTES:
            raise _ApiValidationError("Invalid request body size")
        body = self.rfile.read(length)
        if len(body) != length:
            raise _ApiValidationError("Incomplete request body")
        return body

    def _split_request_target(self) -> tuple[str, str] | None:
        try:
            parsed = urlsplit(self.path)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid request URL"})
            return None
        return parsed.path, parsed.query

    def _with_store[T](self, action: Callable[[SqliteStateStore], T]) -> T:
        with self._typed_server.store_factory() as store:
            return action(store)

    def _run_json_endpoint(self, action: Callable[[], dict[str, Any]]) -> None:
        try:
            payload = action()
        except _ApiValidationError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except PostNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except StateError as exc:
            logger.exception("State store error while handling %s %s", self.command, self.path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        else:
            self._send_json(HTTPStatus.OK, payload)

    def _get_posts_payload(self, raw_query: str) -> dict[str, Any]:
        status_filter, search, sort_by, sort_order = _parse_posts_query(raw_query)

        def _query(store: SqliteStateStore) -> tuple[list[Any], dict[PostStatus, int]]:
            posts = store.list_posts(
                status=status_filter,
                search=search,
                sort_by=sort_by,
                sort_order=sort_order,
            )
            counts_by_enum = store.count_by_status()
            return posts, counts_by_enum

        posts, counts_by_enum = self._with_store(_query)
        counts = {member.value: counts_by_enum.get(member, 0) for member in PostStatus}
        return {
            "posts": [post.model_dump(mode="json") for post in posts],
            "counts": counts,
            "total": sum(counts.values()),
            "mealie_base_url": self._typed_server.mealie_base_url,
            "version": __version__,
        }

    def _post_reset_bulk_payload(self) -> dict[str, Any]:
        media_ids = _parse_bulk_reset_payload(self._read_body())
        reset_count = self._with_store(lambda store: store.reset_posts(media_ids))
        return {"reset": reset_count}

    def _post_reset_failed_permanent_payload(self) -> dict[str, Any]:
        reset_count = self._with_store(lambda store: store.reset_failed_permanent())
        return {"reset": reset_count}

    def _post_reset_single_payload(self, raw_media_id: str) -> dict[str, Any]:
        media_id = unquote(raw_media_id)
        if not media_id.strip():
            raise _ApiValidationError("media_id must be non-empty")
        self._with_store(lambda store: store.reset_post(media_id))
        return {"reset": 1, "media_id": media_id}

    def do_GET(self) -> None:
        """Serve the HTML dashboard, health check, and post listing endpoints."""
        target = self._split_request_target()
        if target is None:
            return
        path, raw_query = target

        if path in ("/", "/index.html"):
            html_bytes = render_dashboard_html().encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "version": __version__})
            return

        if path == "/api/posts":
            self._run_json_endpoint(lambda: self._get_posts_payload(raw_query))
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        """Handle single, bulk, and FAILED_PERMANENT post reset actions."""
        target = self._split_request_target()
        if target is None:
            return
        path, _ = target

        if path == "/api/posts/reset-bulk":
            self._run_json_endpoint(self._post_reset_bulk_payload)
            return

        if path == "/api/posts/reset-failed-permanent":
            self._run_json_endpoint(self._post_reset_failed_permanent_payload)
            return

        single_match = _RESET_SINGLE_PATTERN.fullmatch(path)
        if single_match is not None:
            raw_media_id = single_match.group(1)
            self._run_json_endpoint(lambda: self._post_reset_single_payload(raw_media_id))
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


class WebUiServer:
    """Managed threaded HTTP server exposing the Web UI dashboard and JSON API."""

    def __init__(
        self,
        store_factory: Callable[[], SqliteStateStore],
        *,
        host: str = "0.0.0.0",
        port: int = 8099,
        mealie_base_url: str = "",
    ) -> None:
        self._store_factory = store_factory
        self._host = host
        self._port = port
        self._mealie_base_url = mealie_base_url.rstrip("/")
        self._bound_address: tuple[str, int] = (host, port)
        self._lock = threading.Lock()
        self._httpd: _WebThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def server_address(self) -> tuple[str, int]:
        """Return the bound (host, port) tuple, reflecting ephemeral ports after start()."""
        with self._lock:
            return self._bound_address

    @property
    def url(self) -> str:
        """Return the base HTTP URL for the server."""
        host, port = self.server_address
        formatted_host = f"[{host}]" if ":" in host else host
        return f"http://{formatted_host}:{port}"

    def start(self) -> None:
        """Bind the listening socket and start serving in a background daemon thread."""
        with self._lock:
            if self._httpd is not None:
                return
            httpd = _WebThreadingHTTPServer(
                (self._host, self._port),
                _WebUiRequestHandler,
                store_factory=self._store_factory,
                mealie_base_url=self._mealie_base_url,
            )
            bound_host = str(httpd.server_address[0])
            bound_port = int(httpd.server_address[1])
            thread = threading.Thread(
                target=httpd.serve_forever,
                name="instagram-to-mealie-web-ui",
                daemon=True,
            )
            self._httpd = httpd
            self._thread = thread
            self._bound_address = (bound_host, bound_port)
            thread.start()

    def stop(self) -> None:
        """Shut down the HTTP server and join its worker thread idempotently."""
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None

        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> Self:
        """Start the server upon entering a context manager."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop the server upon exiting a context manager."""
        self.stop()


def create_web_server(
    settings: AppSettings,
    *,
    host: str | None = None,
    port: int | None = None,
) -> WebUiServer:
    """Create a WebUiServer configured from AppSettings with optional host/port overrides."""
    sqlite_path = settings.resolved_sqlite_path
    return WebUiServer(
        lambda: SqliteStateStore(sqlite_path),
        host=host if host is not None else settings.web_ui_host,
        port=port if port is not None else settings.web_ui_port,
        mealie_base_url=settings.mealie_base_url,
    )
