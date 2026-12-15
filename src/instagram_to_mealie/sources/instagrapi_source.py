"""Instagram saved collection post source backed by instagrapi."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol, Self, cast, runtime_checkable
from urllib.parse import unquote, urlparse

import httpx
from instagrapi import Client as InstagrapiClient  # type: ignore[import-untyped]
from instagrapi.exceptions import (  # type: ignore[import-untyped]
    ChallengeRequired,
    ClientError,
    ClientThrottledError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
    TwoFactorRequired,
)

from instagram_to_mealie._validation import (
    normalize_optional_str,
    strip_non_empty,
    validate_http_url,
    validate_positive_timeout,
)
from instagram_to_mealie.exceptions import (
    SourceAuthError,
    SourceError,
    SourceRateLimitError,
)
from instagram_to_mealie.logging_utils import redact_secrets
from instagram_to_mealie.models import BackfillChunkResult, RawPost

logger = logging.getLogger(__name__)

_AUTH_EXCEPTIONS: tuple[type[Exception], ...] = (
    LoginRequired,
    ChallengeRequired,
    TwoFactorRequired,
)

_SESSION_ID_AUTH_EXCEPTIONS: tuple[type[Exception], ...] = (
    *_AUTH_EXCEPTIONS,
    AssertionError,
)

_RATE_LIMIT_EXCEPTIONS: tuple[type[Exception], ...] = (
    PleaseWaitFewMinutes,
    ClientThrottledError,
    RateLimitError,
    FeedbackRequired,
)

_CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

_URL_EXT_TO_EXT: dict[str, str] = {
    "jpg": "jpg",
    "jpeg": "jpg",
    "png": "png",
    "webp": "webp",
}


@runtime_checkable
class InstagrapiClientProtocol(Protocol):
    """Structural protocol wrapping the instagrapi.Client surface used by this package."""

    def load_settings(self, path: Path) -> dict[str, Any]:
        """Load serialized Instagram client settings from `path`."""
        ...

    def dump_settings(self, path: Path) -> bool:
        """Persist current Instagram client settings to `path`."""
        ...

    def login(self, username: str, password: str, verification_code: str = "") -> bool:
        """Authenticate against Instagram using credentials and optional 2FA code."""
        ...

    def collections(self) -> Sequence[Any]:
        """Return the authenticated user's saved Instagram collections."""
        ...

    def collection_medias(
        self,
        collection_pk: str,
        amount: int = 21,
        last_media_pk: int = 0,
    ) -> Sequence[Any]:
        """Return media items from the given collection in newest-first order."""
        ...


@runtime_checkable
class ChunkedCollectionClientProtocol(Protocol):
    """Structural protocol for clients supporting cursor-paginated collection backfill."""

    def collection_medias_v1_chunk(
        self,
        collection_pk: str,
        max_id: str = "",
    ) -> tuple[Sequence[Any], str]:
        """Return one page of collection media and the next cursor string."""
        ...


@runtime_checkable
class SessionIdLoginClientProtocol(Protocol):
    """Structural protocol wrapping the instagrapi.Client sessionid login surface."""

    def login_by_sessionid(self, sessionid: str) -> bool:
        """Authenticate against Instagram using a browser sessionid cookie."""
        ...

    def dump_settings(self, path: Path) -> bool:
        """Persist current Instagram client settings to `path`."""
        ...


def _resolve_client(client: InstagrapiClientProtocol | None) -> InstagrapiClientProtocol:
    """Return an explicit client instance or instantiate a default instagrapi Client."""
    if client is not None:
        return client
    return cast(InstagrapiClientProtocol, InstagrapiClient())


def _resolve_session_id_client(
    client: SessionIdLoginClientProtocol | None,
) -> SessionIdLoginClientProtocol:
    """Return an explicit sessionid client or instantiate a default instagrapi Client."""
    if client is not None:
        return client
    return cast(SessionIdLoginClientProtocol, InstagrapiClient())


def _map_instagrapi_exception(
    exc: Exception,
    *,
    action: str,
    secrets: Iterable[str] = (),
    auth_exceptions: tuple[type[Exception], ...] = _AUTH_EXCEPTIONS,
) -> SourceError:
    """Map an instagrapi or unexpected API error to a domain SourceError with secret redaction."""
    detail = redact_secrets(str(exc), secrets)
    message = (
        f"Instagram API error while {action}: {detail}"
        if detail
        else f"Instagram API error while {action}"
    )
    if isinstance(exc, auth_exceptions):
        return SourceAuthError(message)
    if isinstance(exc, _RATE_LIMIT_EXCEPTIONS):
        return SourceRateLimitError(message)
    return SourceError(message)


def _call_instagrapi[T](
    operation: Callable[[], T],
    *,
    action: str,
    secrets: tuple[str, ...] = (),
    log_error: bool = False,
    auth_exceptions: tuple[type[Exception], ...] = _AUTH_EXCEPTIONS,
    hint_for_exc: Callable[[Exception], str | None] | None = None,
) -> T:
    """Execute an instagrapi operation and translate failures into redacted SourceErrors."""
    mapped_without_chain: SourceError
    try:
        return operation()
    except Exception as exc:
        mapped = _map_instagrapi_exception(
            exc,
            action=action,
            secrets=secrets,
            auth_exceptions=auth_exceptions,
        )
        if hint_for_exc is not None:
            hint = hint_for_exc(exc)
            if hint:
                mapped = type(mapped)(f"{mapped}. {hint}")
        if log_error:
            logger.error("%s", mapped)
        if not secrets:
            raise mapped from exc
        mapped_without_chain = mapped

    # Raise outside the except block so __cause__/__context__ cannot retain raw secrets.
    raise mapped_without_chain from None


def _find_collection(collections: Sequence[Any], collection_name: str) -> Any:
    """Resolve a collection by exact name first, then case-insensitive stripped match."""
    for collection in collections:
        name = getattr(collection, "name", None)
        if name == collection_name:
            return collection

    target = collection_name.casefold()
    for collection in collections:
        name = getattr(collection, "name", None)
        if isinstance(name, str) and name.strip().casefold() == target:
            return collection

    raise SourceError(f"Collection not found: {collection_name}")


def _normalize_http_url(raw_url: Any) -> str | None:
    """Return a stripped HTTP(S) URL string if valid, logging and returning None if malformed."""
    if raw_url is None:
        return None
    candidate = str(raw_url).strip()
    if not candidate:
        return None
    try:
        return validate_http_url(candidate, "cover_url")
    except ValueError:
        logger.warning("Ignoring invalid non-HTTP cover image URL: %s", candidate)
        return None


def _iter_cover_url_candidates(media: Any) -> Iterator[Any]:
    """Yield raw cover URL candidates in priority order from media metadata."""
    yield getattr(media, "thumbnail_url", None)

    resources = getattr(media, "resources", None)
    if isinstance(resources, Iterable) and not isinstance(resources, str | bytes | dict):
        for resource in resources:
            yield getattr(resource, "thumbnail_url", None)

    image_versions2 = getattr(media, "image_versions2", None)
    if not isinstance(image_versions2, dict):
        return
    candidates = image_versions2.get("candidates")
    if (
        not isinstance(candidates, Sequence)
        or isinstance(candidates, str | bytes)
        or not candidates
    ):
        return
    first_candidate = candidates[0]
    if isinstance(first_candidate, dict):
        yield first_candidate.get("url")


def _extract_cover_url(media: Any) -> str | None:
    """Resolve cover image URL from thumbnail_url, carousel resources, or image_versions2."""
    for raw_url in _iter_cover_url_candidates(media):
        normalized = _normalize_http_url(raw_url)
        if normalized is not None:
            return normalized
    return None


def _resolve_image_extension(content_type: str, image_url: str) -> str:
    """Derive a normalized image extension from Content-Type header or URL suffix."""
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in _CONTENT_TYPE_TO_EXT:
        return _CONTENT_TYPE_TO_EXT[media_type]

    suffix = Path(urlparse(image_url).path).suffix.lstrip(".").lower()
    return _URL_EXT_TO_EXT.get(suffix, "jpg")


def _extract_author(media: Any) -> str:
    """Extract normalized post author username with 'unknown' fallback."""
    user = getattr(media, "user", None)
    raw_username = getattr(user, "username", None) if user is not None else None
    if isinstance(raw_username, str):
        cleaned = raw_username.strip()
        if cleaned:
            return cleaned
    return "unknown"


class InstagrapiCollectionSource:
    """PostSource reading new saved posts from an Instagram collection via instagrapi."""

    def __init__(
        self,
        username: str,
        collection_name: str,
        session_file: Path,
        media_cache_dir: Path,
        *,
        image_timeout_s: float = 30.0,
        client: InstagrapiClientProtocol | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        """Initialize the Instagram collection source and HTTP image cache client."""
        self._username = strip_non_empty(username, "username")
        self._collection_name = strip_non_empty(collection_name, "collection_name")
        self._session_file = session_file
        self._media_cache_dir = media_cache_dir
        self._image_timeout_s = validate_positive_timeout(image_timeout_s, "image_timeout_s")

        self._ig_client: InstagrapiClientProtocol | None = client
        self._owns_http_client = http_client is None
        self._http_client: httpx.Client = (
            http_client
            if http_client is not None
            else httpx.Client(timeout=self._image_timeout_s, follow_redirects=True)
        )

    def _get_ig_client(self) -> InstagrapiClientProtocol:
        """Lazily resolve or instantiate the instagrapi client."""
        if self._ig_client is None:
            self._ig_client = _resolve_client(None)
        return self._ig_client

    def __enter__(self) -> Self:
        """Enter runtime context and return this source instance."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit runtime context and close owned HTTP resources."""
        self.close()

    def close(self) -> None:
        """Close the owned HTTP client if it was created by this instance."""
        if self._owns_http_client and not self._http_client.is_closed:
            self._http_client.close()

    def _load_session(self, ig_client: InstagrapiClientProtocol) -> None:
        """Verify the session file exists and load settings into `ig_client`."""
        if not self._session_file.is_file():
            raise SourceAuthError(
                f"Instagram session file does not exist or is not a file: {self._session_file}"
            )
        try:
            ig_client.load_settings(self._session_file)
        except (OSError, ValueError, ClientError) as exc:
            raise SourceAuthError(
                f"Failed to load Instagram session file {self._session_file}: {exc}"
            ) from exc

    def _download_cover_image(self, shortcode: str, image_url: str) -> Path | None:
        """Download and cache a cover image, returning None with a warning on failure."""
        if self._http_client.is_closed:
            logger.warning(
                "Skipping cover image download for post %s: HTTP client is already closed",
                shortcode,
            )
            return None

        normalized_url = _normalize_http_url(image_url)
        if normalized_url is None:
            return None

        try:
            response = self._http_client.get(normalized_url)
            response.raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            logger.warning(
                "Failed to download cover image for post %s from %s: %s",
                shortcode,
                normalized_url,
                exc,
            )
            return None

        content = response.content
        if not content:
            logger.warning(
                "Downloaded cover image for post %s from %s was empty",
                shortcode,
                normalized_url,
            )
            return None

        ext = _resolve_image_extension(response.headers.get("content-type", ""), normalized_url)
        target_path = self._media_cache_dir / f"{shortcode}.{ext}"
        try:
            self._media_cache_dir.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(content)
        except OSError as exc:
            logger.warning(
                "Failed to cache cover image for post %s at %s: %s",
                shortcode,
                target_path,
                exc,
            )
            return None

        return target_path

    def _build_raw_post(self, media: Any, media_id: str) -> RawPost | None:
        """Convert an instagrapi media item into a RawPost, or None if missing shortcode."""
        raw_code = getattr(media, "code", None)
        shortcode = str(raw_code).strip() if raw_code is not None else ""
        if not shortcode:
            logger.warning("Skipping media item %s with missing or empty shortcode", media_id)
            return None

        raw_caption = getattr(media, "caption_text", None)
        caption = raw_caption if isinstance(raw_caption, str) else ""
        cover_url = _extract_cover_url(media)
        image_path = (
            self._download_cover_image(shortcode, cover_url) if cover_url is not None else None
        )

        return RawPost(
            media_id=media_id,
            shortcode=shortcode,
            url=f"https://www.instagram.com/p/{shortcode}/",
            author=_extract_author(media),
            caption=caption,
            image_path=image_path,
        )

    def _persist_session(self, ig_client: InstagrapiClientProtocol) -> None:
        """Best-effort persistence of refreshed Instagram session settings."""
        try:
            ig_client.dump_settings(self._session_file)
        except OSError as exc:
            logger.warning(
                "Failed to persist updated Instagram session to %s: %s",
                self._session_file,
                exc,
            )

    def _resolve_collection_pk(self, ig_client: InstagrapiClientProtocol) -> str:
        """Resolve and validate the target saved collection primary key."""
        collections = _call_instagrapi(ig_client.collections, action="listing collections")
        target_collection = _find_collection(collections, self._collection_name)
        raw_collection_id = getattr(target_collection, "id", None)
        collection_pk = str(raw_collection_id).strip() if raw_collection_id is not None else ""
        if not collection_pk:
            raise SourceError(f"Collection '{self._collection_name}' is missing an id")
        return collection_pk

    def _prepare_collection_client(self) -> tuple[InstagrapiClientProtocol, str]:
        """Load session settings into the IG client and resolve the target collection pk."""
        ig_client = self._get_ig_client()
        self._load_session(ig_client)
        collection_pk = self._resolve_collection_pk(ig_client)
        return ig_client, collection_pk

    def _collect_raw_posts(
        self,
        medias: Sequence[Any],
        *,
        known_media_ids: set[str] | None,
        stop_on_known: bool,
        limit: int | None = None,
    ) -> list[RawPost]:
        """Convert instagrapi media items into RawPosts, honoring known-ID and limit rules."""
        posts: list[RawPost] = []
        for media in medias:
            if limit is not None and len(posts) >= limit:
                break

            raw_pk = getattr(media, "pk", None)
            media_id = str(raw_pk).strip() if raw_pk is not None else ""
            if not media_id:
                logger.warning("Skipping media item with missing or empty pk")
                continue
            if known_media_ids is not None and media_id in known_media_ids:
                if stop_on_known:
                    break
                continue

            post = self._build_raw_post(media, media_id)
            if post is not None:
                posts.append(post)
        return posts

    def fetch_new_posts(self, known_media_ids: set[str], limit: int) -> list[RawPost]:
        """Fetch up to `limit` unseen posts from the configured collection with early-stop."""
        if limit < 1:
            raise ValueError("limit must be at least 1")

        ig_client, collection_pk = self._prepare_collection_client()
        medias = _call_instagrapi(
            lambda: ig_client.collection_medias(collection_pk, amount=limit),
            action=f"fetching media for collection '{self._collection_name}'",
        )
        results = self._collect_raw_posts(
            medias,
            known_media_ids=known_media_ids,
            stop_on_known=True,
            limit=limit,
        )
        self._persist_session(ig_client)
        return results

    def fetch_backfill_chunk(
        self,
        *,
        cursor: str | None = None,
        known_media_ids: set[str] | None = None,
    ) -> BackfillChunkResult:
        """Fetch one cursor-paginated backfill chunk without early-stop on known items."""
        ig_client, collection_pk = self._prepare_collection_client()
        if not isinstance(ig_client, ChunkedCollectionClientProtocol):
            raise SourceError(
                "Configured Instagram client does not support chunked collection backfill"
            )

        request_cursor = normalize_optional_str(cursor) or ""
        medias, raw_next_cursor = _call_instagrapi(
            lambda: ig_client.collection_medias_v1_chunk(collection_pk, max_id=request_cursor),
            action=f"fetching backfill chunk for collection '{self._collection_name}'",
        )
        posts = self._collect_raw_posts(
            medias,
            known_media_ids=known_media_ids,
            stop_on_known=False,
        )
        next_cursor = (
            normalize_optional_str(raw_next_cursor) if isinstance(raw_next_cursor, str) else None
        )
        self._persist_session(ig_client)
        return BackfillChunkResult(posts=posts, next_cursor=next_cursor)


def _password_login_hint(exc: Exception) -> str | None:
    """Return a --session-id workaround hint when password encryption fails with NoneType."""
    if isinstance(exc, TypeError) and "NoneType" in str(exc):
        return (
            "Hint: Instagram's password encryption handshake failed; try logging in with "
            "your browser cookie using `instagram-to-mealie login --session-id <sessionid>`."
        )
    return None


def login_and_save_session(
    username: str,
    password: str,
    session_file: Path,
    *,
    verification_code: str = "",
    client: InstagrapiClientProtocol | None = None,
) -> Path:
    """Authenticate with Instagram and persist the resulting session settings to disk."""
    cleaned_username = strip_non_empty(username, "username")
    if not password:
        raise ValueError("password must not be empty")

    session_file.parent.mkdir(parents=True, exist_ok=True)
    ig_client = _resolve_client(client)

    logged_in = _call_instagrapi(
        lambda: ig_client.login(
            cleaned_username,
            password,
            verification_code=verification_code,
        ),
        action=f"logging in user '{cleaned_username}'",
        secrets=(password,),
        log_error=True,
        hint_for_exc=_password_login_hint,
    )
    if logged_in is False:
        raise SourceAuthError(f"Instagram login failed for user '{cleaned_username}'")

    _call_instagrapi(
        lambda: ig_client.dump_settings(session_file),
        action=f"saving session for user '{cleaned_username}'",
        secrets=(password,),
        log_error=True,
    )
    return session_file


def login_by_session_id_and_save_session(
    session_id: str,
    session_file: Path,
    *,
    client: SessionIdLoginClientProtocol | None = None,
) -> Path:
    """Authenticate using a browser sessionid cookie and persist session settings to disk."""
    cleaned_raw = strip_non_empty(session_id, "session_id")
    unquoted = unquote(cleaned_raw)
    decoded_session_id = strip_non_empty(unquoted, "session_id")
    secrets = (session_id, cleaned_raw, unquoted, decoded_session_id)

    session_file.parent.mkdir(parents=True, exist_ok=True)
    ig_client = _resolve_session_id_client(client)

    logged_in = _call_instagrapi(
        lambda: ig_client.login_by_sessionid(decoded_session_id),
        action="logging in with Instagram sessionid",
        secrets=secrets,
        log_error=True,
        auth_exceptions=_SESSION_ID_AUTH_EXCEPTIONS,
    )
    if logged_in is False:
        raise SourceAuthError("Instagram sessionid login failed")

    _call_instagrapi(
        lambda: ig_client.dump_settings(session_file),
        action="saving Instagram session",
        secrets=secrets,
        log_error=True,
        auth_exceptions=_SESSION_ID_AUTH_EXCEPTIONS,
    )
    return session_file
