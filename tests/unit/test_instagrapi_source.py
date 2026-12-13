"""Unit tests for InstagrapiCollectionSource and login_and_save_session."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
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
from pydantic import HttpUrl

from instagram_to_mealie.exceptions import (
    SourceAuthError,
    SourceError,
    SourceRateLimitError,
)
from instagram_to_mealie.sources.base import PostSource


def _import_instagrapi_source() -> type[Any]:
    from instagram_to_mealie.sources.instagrapi_source import InstagrapiCollectionSource

    return InstagrapiCollectionSource


def _import_login_and_save_session() -> Any:
    from instagram_to_mealie.sources.instagrapi_source import login_and_save_session

    return login_and_save_session


@dataclass
class _FakeUser:
    username: str | None = "synthetic_chef"


@dataclass
class _FakeResource:
    thumbnail_url: Any | None = None


@dataclass
class _FakeCollection:
    id: str | int
    name: str


@dataclass
class _FakeMedia:
    pk: int | str
    code: str
    caption_text: str | None = None
    user: _FakeUser | None = field(default_factory=_FakeUser)
    thumbnail_url: Any | None = None
    resources: Sequence[Any] | None = None
    image_versions2: dict[str, Any] | None = None


class _FakeInstagrapiClient:
    """In-memory fake implementing InstagrapiClientProtocol."""

    def __init__(
        self,
        *,
        collections: Sequence[Any] = (),
        medias: Sequence[Any] = (),
        load_exc: Exception | None = None,
        dump_exc: Exception | None = None,
        login_exc: Exception | None = None,
        collections_exc: Exception | None = None,
        medias_exc: Exception | None = None,
    ) -> None:
        self._collections = list(collections)
        self._medias = list(medias)
        self._load_exc = load_exc
        self._dump_exc = dump_exc
        self._login_exc = login_exc
        self._collections_exc = collections_exc
        self._medias_exc = medias_exc

        self.load_calls: list[Path] = []
        self.dump_calls: list[Path] = []
        self.login_calls: list[tuple[str, str, str]] = []
        self.collections_calls: int = 0
        self.collection_medias_calls: list[tuple[str, int, int]] = []

    def load_settings(self, path: Path) -> dict[str, Any]:
        self.load_calls.append(path)
        if self._load_exc is not None:
            raise self._load_exc
        return {"uuids": {"phone_id": "fake-phone"}}

    def dump_settings(self, path: Path) -> bool:
        self.dump_calls.append(path)
        if self._dump_exc is not None:
            raise self._dump_exc
        path.write_text(json.dumps({"dumped": True}), encoding="utf-8")
        return True

    def login(self, username: str, password: str, verification_code: str = "") -> bool:
        self.login_calls.append((username, password, verification_code))
        if self._login_exc is not None:
            raise self._login_exc
        return True

    def collections(self) -> Sequence[Any]:
        self.collections_calls += 1
        if self._collections_exc is not None:
            raise self._collections_exc
        return list(self._collections)

    def collection_medias(
        self,
        collection_pk: str,
        amount: int = 21,
        last_media_pk: int = 0,
    ) -> Sequence[Any]:
        self.collection_medias_calls.append((collection_pk, amount, last_media_pk))
        if self._medias_exc is not None:
            raise self._medias_exc
        return list(self._medias)


class _MemoryLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def joined_messages(self) -> str:
        return "\n".join(self.format(record) for record in self.records)


@contextmanager
def _capture_package_logs(level: int = logging.WARNING) -> Iterator[_MemoryLogHandler]:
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


def _write_session_file(tmp_path: Path, name: str = "ig_session.json") -> Path:
    session_file = tmp_path / name
    session_file.write_text("{}", encoding="utf-8")
    return session_file


class TestConstructorAndLifecycle:
    """Constructor validation and owned vs injected httpx.Client lifecycle."""

    @pytest.mark.parametrize("bad_username", ["", "   ", "\t\n"])
    def test_rejects_empty_username(self, tmp_path: Path, bad_username: str) -> None:
        source_cls = _import_instagrapi_source()
        with pytest.raises(ValueError):
            source_cls(
                username=bad_username,
                collection_name="Saved Recipes",
                session_file=tmp_path / "session.json",
                media_cache_dir=tmp_path / "cache",
                client=_FakeInstagrapiClient(),
            )

    @pytest.mark.parametrize("bad_collection", ["", "   ", "\t\n"])
    def test_rejects_empty_collection_name(self, tmp_path: Path, bad_collection: str) -> None:
        source_cls = _import_instagrapi_source()
        with pytest.raises(ValueError):
            source_cls(
                username="synthetic_user",
                collection_name=bad_collection,
                session_file=tmp_path / "session.json",
                media_cache_dir=tmp_path / "cache",
                client=_FakeInstagrapiClient(),
            )

    @pytest.mark.parametrize(
        "bad_timeout",
        [0, 0.0, -0.1, -30.0, float("nan"), float("inf"), float("-inf"), True, False],
    )
    def test_rejects_invalid_image_timeout(self, tmp_path: Path, bad_timeout: float) -> None:
        source_cls = _import_instagrapi_source()
        with pytest.raises(ValueError):
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=tmp_path / "session.json",
                media_cache_dir=tmp_path / "cache",
                image_timeout_s=bad_timeout,
                client=_FakeInstagrapiClient(),
            )

    def test_strips_username_and_collection_name(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()
        session_file = _write_session_file(tmp_path)
        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="10", name="Saved Recipes")],
            medias=[],
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="  synthetic_user  ",
                collection_name="  Saved Recipes  ",
                session_file=session_file,
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        assert posts == []
        assert fake_client.collection_medias_calls == [("10", 5, 0)]

    def test_context_manager_closes_owned_http_client_and_is_idempotent(
        self,
        tmp_path: Path,
    ) -> None:
        source_cls = _import_instagrapi_source()
        source = source_cls(
            username="synthetic_user",
            collection_name="Saved Recipes",
            session_file=tmp_path / "session.json",
            media_cache_dir=tmp_path / "cache",
            image_timeout_s=15.0,
            client=_FakeInstagrapiClient(),
        )
        assert isinstance(source, PostSource)

        with source as entered:
            assert entered is source

        # Repeated close() must be safe and owned httpx.Client must be closed.
        source.close()
        internal_http = getattr(source, "_http_client", None) or getattr(source, "_client", None)
        if isinstance(internal_http, httpx.Client):
            assert internal_http.is_closed
            assert internal_http.follow_redirects is True

    def test_injected_http_client_is_not_closed_on_close_or_exit(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()
        transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"ok"))
        injected = httpx.Client(transport=transport)
        try:
            with source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=tmp_path / "session.json",
                media_cache_dir=tmp_path / "cache",
                client=_FakeInstagrapiClient(),
                http_client=injected,
            ) as source:
                assert not injected.is_closed
                source.close()
                assert not injected.is_closed
            assert not injected.is_closed
        finally:
            injected.close()


class TestFetchValidationAndSession:
    """Validation of limit and session file loading in fetch_new_posts."""

    @pytest.mark.parametrize("bad_limit", [0, -1, -50])
    def test_rejects_limit_less_than_one(self, tmp_path: Path, bad_limit: int) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient()
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
            pytest.raises(ValueError),
        ):
            source.fetch_new_posts(set(), limit=bad_limit)

        assert fake_client.load_calls == []

    def test_raises_source_auth_error_when_session_file_missing(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient()
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=tmp_path / "missing_session.json",
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
            pytest.raises(SourceAuthError),
        ):
            source.fetch_new_posts(set(), limit=5)

        assert fake_client.load_calls == []

    def test_raises_source_auth_error_when_session_file_is_directory(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()
        session_dir = tmp_path / "session_dir"
        session_dir.mkdir()
        fake_client = _FakeInstagrapiClient()
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=session_dir,
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
            pytest.raises(SourceAuthError),
        ):
            source.fetch_new_posts(set(), limit=5)

        assert fake_client.load_calls == []

    @pytest.mark.parametrize(
        "load_exc",
        [
            OSError("permission denied"),
            ValueError("corrupt session json"),
            json.JSONDecodeError("Expecting value", "{bad", 1),
            ClientError("bad session payload"),
        ],
    )
    def test_raises_source_auth_error_when_load_settings_fails(
        self,
        tmp_path: Path,
        load_exc: Exception,
    ) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient(load_exc=load_exc)
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
            pytest.raises(SourceAuthError),
        ):
            source.fetch_new_posts(set(), limit=5)


class TestCollectionResolutionAndEarlyStop:
    """Collection matching rules, early-stop semantics, and limit enforcement."""

    def test_prefers_exact_collection_name_match_over_case_insensitive(
        self,
        tmp_path: Path,
    ) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient(
            collections=[
                _FakeCollection(id="101", name="saved recipes"),
                _FakeCollection(id="202", name="Saved Recipes"),
            ],
            medias=[],
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            source.fetch_new_posts(set(), limit=10)

        assert fake_client.collection_medias_calls == [("202", 10, 0)]

    def test_falls_back_to_case_insensitive_stripped_collection_match(
        self,
        tmp_path: Path,
    ) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient(
            collections=[
                _FakeCollection(id=777, name="  saved recipes  "),
                _FakeCollection(id=888, name="Travel"),
            ],
            medias=[],
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="SAVED RECIPES",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            source.fetch_new_posts(set(), limit=7)

        assert fake_client.collection_medias_calls == [("777", 7, 0)]

    @pytest.mark.parametrize(
        "collections",
        [
            [],
            [_FakeCollection(id="1", name="Travel"), _FakeCollection(id="2", name="Music")],
        ],
    )
    def test_missing_collection_raises_source_error(
        self,
        tmp_path: Path,
        collections: Sequence[Any],
    ) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient(collections=collections)
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
            pytest.raises(SourceError, match="Collection not found: Saved Recipes"),
        ):
            source.fetch_new_posts(set(), limit=5)

    def test_early_stop_excludes_known_post_and_subsequent_older_posts(
        self,
        tmp_path: Path,
    ) -> None:
        source_cls = _import_instagrapi_source()
        downloaded_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            downloaded_urls.append(str(request.url))
            return httpx.Response(200, content=b"img", headers={"content-type": "image/jpeg"})

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(
                    pk=5004,
                    code="NEW4",
                    caption_text="Post 4",
                    thumbnail_url="https://cdn.example.test/5004.jpg",
                ),
                _FakeMedia(
                    pk=" 5003 ",
                    code="NEW3",
                    caption_text="Post 3",
                    thumbnail_url="https://cdn.example.test/5003.jpg",
                ),
                _FakeMedia(
                    pk=5002,
                    code="KNOWN2",
                    caption_text="Known post",
                    thumbnail_url="https://cdn.example.test/5002.jpg",
                ),
                _FakeMedia(
                    pk=5001,
                    code="OLDER1",
                    caption_text="Older unseen post after known",
                    thumbnail_url="https://cdn.example.test/5001.jpg",
                ),
            ],
        )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(known_media_ids={"5002"}, limit=10)

        assert [post.media_id for post in posts] == ["5004", "5003"]
        assert downloaded_urls == [
            "https://cdn.example.test/5004.jpg",
            "https://cdn.example.test/5003.jpg",
        ]

    def test_early_stop_on_first_item_returns_empty_and_persists_session(
        self,
        tmp_path: Path,
    ) -> None:
        source_cls = _import_instagrapi_source()
        session_file = _write_session_file(tmp_path)
        http_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            http_calls.append(str(request.url))
            return httpx.Response(200, content=b"img")

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(
                    pk=900,
                    code="FIRSTKNOWN",
                    thumbnail_url="https://cdn.example.test/900.jpg",
                ),
            ],
        )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=session_file,
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(known_media_ids={"900"}, limit=5)

        assert posts == []
        assert http_calls == []
        assert fake_client.dump_calls == [session_file]

    def test_limit_caps_results_and_image_downloads(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()
        downloaded_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            downloaded_urls.append(str(request.url))
            return httpx.Response(200, content=b"img", headers={"content-type": "image/jpeg"})

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(pk=1, code="C1", thumbnail_url="https://cdn.example.test/1.jpg"),
                _FakeMedia(pk=2, code="C2", thumbnail_url="https://cdn.example.test/2.jpg"),
                _FakeMedia(pk=3, code="C3", thumbnail_url="https://cdn.example.test/3.jpg"),
            ],
        )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(known_media_ids=set(), limit=2)

        assert [post.media_id for post in posts] == ["1", "2"]
        assert downloaded_urls == [
            "https://cdn.example.test/1.jpg",
            "https://cdn.example.test/2.jpg",
        ]


class TestFieldExtractionAndCoverResolution:
    """Extraction of RawPost fields and cover image URL fallback priority."""

    def test_extracts_normalized_fields_and_url(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(
                    pk=123456789,
                    code="  Bxyz123  ",
                    caption_text="Line 1\nLine 2: 200g flour",
                    user=_FakeUser(username="  italian_kitchen  "),
                ),
            ],
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(404))

        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        assert len(posts) == 1
        post = posts[0]
        assert post.media_id == "123456789"
        assert post.shortcode == "Bxyz123"
        assert post.url == "https://www.instagram.com/p/Bxyz123/"
        assert post.author == "italian_kitchen"
        assert post.caption == "Line 1\nLine 2: 200g flour"
        assert post.image_path is None

    @pytest.mark.parametrize(
        "user_obj",
        [
            None,
            _FakeUser(username=None),
            _FakeUser(username=""),
            _FakeUser(username="   "),
        ],
    )
    def test_author_falls_back_to_unknown_and_caption_none_to_empty(
        self,
        tmp_path: Path,
        user_obj: _FakeUser | None,
    ) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(
                    pk="42",
                    code="CODE42",
                    caption_text=None,
                    user=user_obj,
                ),
            ],
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(404))

        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        assert posts[0].author == "unknown"
        assert posts[0].caption == ""

    def test_cover_url_priority_order(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()
        requested_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            return httpx.Response(200, content=b"img-bytes", headers={"content-type": "image/jpeg"})

        medias = [
            # 1. thumbnail_url (HttpUrl) wins over resources & image_versions2
            _FakeMedia(
                pk=1,
                code="THUMB1",
                thumbnail_url=HttpUrl("https://cdn.example.test/primary.jpg"),
                resources=[_FakeResource(thumbnail_url="https://cdn.example.test/res1.jpg")],
                image_versions2={"candidates": [{"url": "https://cdn.example.test/cand1.jpg"}]},
            ),
            # 2. resources[i].thumbnail_url (skips None) wins over image_versions2
            _FakeMedia(
                pk=2,
                code="CAROUSEL2",
                thumbnail_url=None,
                resources=[
                    _FakeResource(thumbnail_url=None),
                    _FakeResource(thumbnail_url=HttpUrl("https://cdn.example.test/res2.jpg")),
                    _FakeResource(thumbnail_url="https://cdn.example.test/res3.jpg"),
                ],
                image_versions2={"candidates": [{"url": "https://cdn.example.test/cand2.jpg"}]},
            ),
            # 3. image_versions2.candidates[0].url fallback
            _FakeMedia(
                pk=3,
                code="CAND3",
                thumbnail_url=None,
                resources=[_FakeResource(thumbnail_url=None)],
                image_versions2={
                    "candidates": [
                        {"url": "https://cdn.example.test/cand3.jpg"},
                        {"url": "https://cdn.example.test/cand3_small.jpg"},
                    ]
                },
            ),
            # 4. No image URL anywhere -> no HTTP request
            _FakeMedia(
                pk=4,
                code="NOIMG4",
                thumbnail_url=None,
                resources=[],
                image_versions2={"candidates": []},
            ),
        ]

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=medias,
        )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=10)

        assert requested_urls == [
            "https://cdn.example.test/primary.jpg",
            "https://cdn.example.test/res2.jpg",
            "https://cdn.example.test/cand3.jpg",
        ]
        assert posts[0].image_path == tmp_path / "cache" / "THUMB1.jpg"
        assert posts[1].image_path == tmp_path / "cache" / "CAROUSEL2.jpg"
        assert posts[2].image_path == tmp_path / "cache" / "CAND3.jpg"
        assert posts[3].image_path is None


class TestImageCachingAndSessionRefresh:
    """Image download extension logic, graceful fallbacks, and dump_settings behavior."""

    @pytest.mark.parametrize(
        ("content_type", "url", "expected_ext"),
        [
            ("image/jpeg", "https://cdn.example.test/file.bin", "jpg"),
            ("image/jpeg; charset=utf-8", "https://cdn.example.test/file", "jpg"),
            ("Image/PNG", "https://cdn.example.test/file.jpg", "png"),
            ("image/webp; quality=90", "https://cdn.example.test/file", "webp"),
            ("application/octet-stream", "https://cdn.example.test/img/cover.png?size=lg", "png"),
            ("application/octet-stream", "https://cdn.example.test/img/cover.webp", "webp"),
            ("application/octet-stream", "https://cdn.example.test/img/cover.jpg", "jpg"),
            ("", "https://cdn.example.test/img/no_extension", "jpg"),
        ],
    )
    def test_derives_extension_from_content_type_or_url_with_jpg_fallback(
        self,
        tmp_path: Path,
        content_type: str,
        url: str,
        expected_ext: str,
    ) -> None:
        source_cls = _import_instagrapi_source()
        nested_cache_dir = tmp_path / "deep" / "media_cache"
        payload = b"synthetic-image-bytes-123"

        def handler(request: httpx.Request) -> httpx.Response:
            headers = {"content-type": content_type} if content_type else {}
            return httpx.Response(200, content=payload, headers=headers)

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[_FakeMedia(pk=11, code="EXTCODE", thumbnail_url=url)],
        )

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=nested_cache_dir,
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        expected_path = nested_cache_dir / f"EXTCODE.{expected_ext}"
        assert posts[0].image_path == expected_path
        assert expected_path.read_bytes() == payload

    def test_image_download_follows_redirects(self, tmp_path: Path) -> None:
        source_cls = _import_instagrapi_source()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/redirect":
                return httpx.Response(
                    302,
                    headers={"location": "https://cdn.example.test/final.webp"},
                )
            if request.url.path == "/final.webp":
                return httpx.Response(
                    200,
                    content=b"RIFFwebp",
                    headers={"content-type": "image/webp"},
                )
            return httpx.Response(404)

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(
                    pk=22,
                    code="REDIR22",
                    thumbnail_url="https://cdn.example.test/redirect",
                )
            ],
        )

        with (
            httpx.Client(
                transport=httpx.MockTransport(handler),
                follow_redirects=True,
            ) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        expected_path = tmp_path / "cache" / "REDIR22.webp"
        assert posts[0].image_path == expected_path
        assert expected_path.read_bytes() == b"RIFFwebp"

    @pytest.mark.parametrize(
        "failure_mode",
        ["status_404", "status_500", "empty_body", "connect_error", "read_timeout"],
    )
    def test_image_download_failure_falls_back_to_none_and_preserves_batch(
        self,
        tmp_path: Path,
        failure_mode: str,
    ) -> None:
        source_cls = _import_instagrapi_source()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/good.jpg":
                return httpx.Response(
                    200,
                    content=b"good-image-bytes",
                    headers={"content-type": "image/jpeg"},
                )
            if failure_mode == "status_404":
                return httpx.Response(404, text="Not Found")
            if failure_mode == "status_500":
                return httpx.Response(500, text="Server Error")
            if failure_mode == "empty_body":
                return httpx.Response(200, content=b"", headers={"content-type": "image/jpeg"})
            if failure_mode == "connect_error":
                raise httpx.ConnectError("connection reset", request=request)
            raise httpx.ReadTimeout("timed out", request=request)

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(pk=1, code="FAIL1", thumbnail_url="https://cdn.example.test/fail.jpg"),
                _FakeMedia(pk=2, code="GOOD2", thumbnail_url="https://cdn.example.test/good.jpg"),
            ],
        )

        with (
            _capture_package_logs(logging.WARNING) as logs,
            httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        assert [post.media_id for post in posts] == ["1", "2"]
        assert posts[0].image_path is None
        assert posts[1].image_path == tmp_path / "cache" / "GOOD2.jpg"
        assert posts[1].image_path.read_bytes() == b"good-image-bytes"
        assert any(record.levelno >= logging.WARNING for record in logs.records)

    def test_image_cache_write_oserror_falls_back_to_none_and_logs_warning(
        self,
        tmp_path: Path,
    ) -> None:
        source_cls = _import_instagrapi_source()
        # Passing a regular file path as media_cache_dir causes mkdir/write_bytes to raise OSError.
        blocking_file = tmp_path / "not_a_directory"
        blocking_file.write_text("blocker", encoding="utf-8")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"valid-image-bytes",
                headers={"content-type": "image/jpeg"},
            )

        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[
                _FakeMedia(pk=33, code="OSERR33", thumbnail_url="https://cdn.example.test/33.jpg"),
            ],
        )

        with (
            _capture_package_logs(logging.WARNING) as logs,
            httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=blocking_file,
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        assert len(posts) == 1
        assert posts[0].image_path is None
        assert any(record.levelno >= logging.WARNING for record in logs.records)

    def test_dump_settings_oserror_logs_warning_and_returns_fetched_posts(
        self,
        tmp_path: Path,
    ) -> None:
        source_cls = _import_instagrapi_source()
        session_file = _write_session_file(tmp_path)
        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            medias=[_FakeMedia(pk=44, code="SAVE44", caption_text="Soup recipe")],
            dump_exc=OSError("disk full"),
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(404))

        with (
            _capture_package_logs(logging.WARNING) as logs,
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=session_file,
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
        ):
            posts = source.fetch_new_posts(set(), limit=5)

        assert [post.media_id for post in posts] == ["44"]
        assert fake_client.dump_calls == [session_file]
        assert any(record.levelno >= logging.WARNING for record in logs.records)


class TestInstagrapiExceptionMapping:
    """Maps instagrapi exceptions from Instagram API calls to Source* exceptions."""

    @pytest.mark.parametrize(
        ("ig_exc", "expected_exc_type"),
        [
            (LoginRequired("session expired"), SourceAuthError),
            (ChallengeRequired("challenge required"), SourceAuthError),
            (TwoFactorRequired("2fa required"), SourceAuthError),
            (PleaseWaitFewMinutes("wait a few minutes"), SourceRateLimitError),
            (ClientThrottledError("throttled"), SourceRateLimitError),
            (RateLimitError("rate limited"), SourceRateLimitError),
            (FeedbackRequired("feedback required"), SourceRateLimitError),
            (ClientError("generic client error"), SourceError),
            (RuntimeError("unexpected failure"), SourceError),
        ],
    )
    @pytest.mark.parametrize("failure_stage", ["collections", "collection_medias"])
    def test_maps_api_exceptions_to_domain_source_errors(
        self,
        tmp_path: Path,
        ig_exc: Exception,
        expected_exc_type: type[SourceError],
        failure_stage: str,
    ) -> None:
        source_cls = _import_instagrapi_source()
        fake_client = _FakeInstagrapiClient(
            collections=[_FakeCollection(id="col-1", name="Saved Recipes")],
            collections_exc=ig_exc if failure_stage == "collections" else None,
            medias_exc=ig_exc if failure_stage == "collection_medias" else None,
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(404))

        with (
            httpx.Client(transport=transport) as http_client,
            source_cls(
                username="synthetic_user",
                collection_name="Saved Recipes",
                session_file=_write_session_file(tmp_path),
                media_cache_dir=tmp_path / "cache",
                client=fake_client,
                http_client=http_client,
            ) as source,
            pytest.raises(expected_exc_type) as exc_info,
        ):
            source.fetch_new_posts(set(), limit=5)

        assert type(exc_info.value) is expected_exc_type


class TestLoginAndSaveSession:
    """Unit tests for login_and_save_session helper."""

    @pytest.mark.parametrize("bad_username", ["", "   ", "\t\n"])
    def test_rejects_empty_username(self, tmp_path: Path, bad_username: str) -> None:
        login_fn = _import_login_and_save_session()
        fake_client = _FakeInstagrapiClient()
        with pytest.raises(ValueError):
            login_fn(bad_username, "synthetic-pass", tmp_path / "session.json", client=fake_client)
        assert fake_client.login_calls == []

    def test_rejects_empty_password(self, tmp_path: Path) -> None:
        login_fn = _import_login_and_save_session()
        fake_client = _FakeInstagrapiClient()
        with pytest.raises(ValueError):
            login_fn("synthetic_user", "", tmp_path / "session.json", client=fake_client)
        assert fake_client.login_calls == []

    def test_creates_parent_directories_and_saves_session(self, tmp_path: Path) -> None:
        login_fn = _import_login_and_save_session()
        session_file = tmp_path / "deep" / "nested" / "ig_session.json"
        fake_client = _FakeInstagrapiClient()

        returned = login_fn(
            "  synthetic_user  ",
            "synthetic-pass-with-space ",
            session_file,
            verification_code="123456",
            client=fake_client,
        )

        assert returned == session_file
        assert session_file.is_file()
        assert fake_client.login_calls == [
            ("synthetic_user", "synthetic-pass-with-space ", "123456")
        ]
        assert fake_client.dump_calls == [session_file]

    @pytest.mark.parametrize(
        ("ig_exc", "expected_exc_type"),
        [
            (LoginRequired("bad creds"), SourceAuthError),
            (ChallengeRequired("checkpoint"), SourceAuthError),
            (TwoFactorRequired("2fa needed"), SourceAuthError),
            (PleaseWaitFewMinutes("wait"), SourceRateLimitError),
            (ClientThrottledError("throttled"), SourceRateLimitError),
            (RateLimitError("rate limited"), SourceRateLimitError),
            (FeedbackRequired("feedback"), SourceRateLimitError),
            (ClientError("client error"), SourceError),
            (RuntimeError("unexpected"), SourceError),
        ],
    )
    def test_maps_login_exceptions_to_domain_source_errors(
        self,
        tmp_path: Path,
        ig_exc: Exception,
        expected_exc_type: type[SourceError],
    ) -> None:
        login_fn = _import_login_and_save_session()
        fake_client = _FakeInstagrapiClient(login_exc=ig_exc)

        with pytest.raises(expected_exc_type) as exc_info:
            login_fn(
                "synthetic_user",
                "synthetic-pass",
                tmp_path / "session.json",
                client=fake_client,
            )

        assert type(exc_info.value) is expected_exc_type
        assert fake_client.dump_calls == []

    @pytest.mark.parametrize(
        ("exc_factory", "expected_exc_type"),
        [
            (lambda pwd: LoginRequired(f"Login failed with password={pwd}"), SourceAuthError),
            (lambda pwd: RateLimitError(f"Rate limited for {pwd}"), SourceRateLimitError),
            (lambda pwd: ClientError(f"Error echoing {pwd}"), SourceError),
            (lambda pwd: RuntimeError(f"Unexpected error with {pwd}"), SourceError),
        ],
    )
    def test_password_never_leaks_in_exception_or_logs(
        self,
        tmp_path: Path,
        exc_factory: Any,
        expected_exc_type: type[SourceError],
    ) -> None:
        login_fn = _import_login_and_save_session()
        secret_password = "synthetic-ultra-secret-password-42"
        fake_client = _FakeInstagrapiClient(login_exc=exc_factory(secret_password))

        with (
            _capture_package_logs(logging.DEBUG) as logs,
            pytest.raises(expected_exc_type) as exc_info,
        ):
            login_fn(
                "synthetic_user",
                secret_password,
                tmp_path / "session.json",
                client=fake_client,
            )

        assert secret_password not in str(exc_info.value)
        assert secret_password not in repr(exc_info.value)
        assert secret_password not in logs.joined_messages()
