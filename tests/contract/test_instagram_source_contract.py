"""Contract tests for Slice 5 Instagram collection source and package exports."""

from __future__ import annotations

import inspect
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
import pytest

from instagram_to_mealie.exceptions import (
    AppError,
    SourceAuthError,
    SourceError,
    SourceRateLimitError,
)
from instagram_to_mealie.models import RawPost
from instagram_to_mealie.sources.base import PostSource


def _import_sources_package() -> Any:
    import instagram_to_mealie.sources as sources_pkg

    return sources_pkg


def _import_instagrapi_module() -> Any:
    import instagram_to_mealie.sources.instagrapi_source as instagrapi_source

    return instagrapi_source


def _import_instagrapi_source() -> type[Any]:
    from instagram_to_mealie.sources import InstagrapiCollectionSource

    return InstagrapiCollectionSource


def _import_login_helper() -> Any:
    from instagram_to_mealie.sources import login_and_save_session

    return login_and_save_session


@dataclass
class _FakeUser:
    username: str | None = "synthetic_chef"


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


class _ContractFakeClient:
    def __init__(
        self,
        *,
        collections: Sequence[Any] = (),
        medias: Sequence[Any] = (),
        login_exc: Exception | None = None,
    ) -> None:
        self._collections = list(collections)
        self._medias = list(medias)
        self._login_exc = login_exc
        self.loaded_paths: list[Path] = []
        self.dumped_paths: list[Path] = []
        self.login_calls: list[tuple[str, str, str]] = []

    def load_settings(self, path: Path) -> dict[str, Any]:
        self.loaded_paths.append(path)
        return {"uuids": {"phone_id": "synthetic-phone-id"}}

    def dump_settings(self, path: Path) -> bool:
        self.dumped_paths.append(path)
        path.write_text(json.dumps({"saved": True}), encoding="utf-8")
        return True

    def login(self, username: str, password: str, verification_code: str = "") -> bool:
        self.login_calls.append((username, password, verification_code))
        if self._login_exc is not None:
            raise self._login_exc
        return True

    def collections(self) -> Sequence[Any]:
        return list(self._collections)

    def collection_medias(
        self,
        collection_pk: str,
        amount: int = 21,
        last_media_pk: int = 0,
    ) -> Sequence[Any]:
        return list(self._medias)


def test_sources_package_exports_and_all() -> None:
    """instagram_to_mealie.sources exports the documented Slice 5 public API."""
    sources_pkg = _import_sources_package()
    instagrapi_mod = _import_instagrapi_module()

    expected = {"PostSource", "InstagrapiCollectionSource", "login_and_save_session"}
    assert expected.issubset(set(sources_pkg.__all__))
    assert sources_pkg.PostSource is PostSource
    assert sources_pkg.InstagrapiCollectionSource is instagrapi_mod.InstagrapiCollectionSource
    assert sources_pkg.login_and_save_session is instagrapi_mod.login_and_save_session


def test_instagrapi_client_protocol_contract() -> None:
    """InstagrapiClientProtocol defines the documented client structural contract."""
    instagrapi_mod = _import_instagrapi_module()
    proto = instagrapi_mod.InstagrapiClientProtocol
    assert issubclass(proto, Protocol)  # type: ignore[arg-type]

    expected_signatures = {
        "load_settings": ["self", "path"],
        "dump_settings": ["self", "path"],
        "login": ["self", "username", "password", "verification_code"],
        "collections": ["self"],
        "collection_medias": ["self", "collection_pk", "amount", "last_media_pk"],
    }
    for method_name, expected_params in expected_signatures.items():
        method = getattr(proto, method_name)
        sig = inspect.signature(method)
        assert list(sig.parameters.keys()) == expected_params

    assert inspect.signature(proto.login).parameters["verification_code"].default == ""
    assert inspect.signature(proto.collection_medias).parameters["amount"].default == 21
    assert inspect.signature(proto.collection_medias).parameters["last_media_pk"].default == 0


def test_instagrapi_source_protocol_and_constructor_signature(tmp_path: Path) -> None:
    """InstagrapiCollectionSource conforms to PostSource and matches constructor contract."""
    source_cls = _import_instagrapi_source()
    sig = inspect.signature(source_cls.__init__)
    params = sig.parameters

    assert list(params.keys()) == [
        "self",
        "username",
        "collection_name",
        "session_file",
        "media_cache_dir",
        "image_timeout_s",
        "client",
        "http_client",
    ]
    for pos_param in ("username", "collection_name", "session_file", "media_cache_dir"):
        assert params[pos_param].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.POSITIONAL_ONLY,
        )
    assert params["image_timeout_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["image_timeout_s"].default == 30.0
    assert params["client"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["client"].default is None
    assert params["http_client"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["http_client"].default is None

    fake_client = _ContractFakeClient()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"img"))
    with httpx.Client(transport=transport) as http_client:
        source = source_cls(
            username="synthetic_user",
            collection_name="Saved Recipes",
            session_file=tmp_path / "session.json",
            media_cache_dir=tmp_path / "cache",
            client=fake_client,
            http_client=http_client,
        )
        assert isinstance(source, PostSource)

        proto_sig = inspect.signature(PostSource.fetch_new_posts)
        impl_sig = inspect.signature(source_cls.fetch_new_posts)
        assert list(impl_sig.parameters.keys()) == list(proto_sig.parameters.keys())


def test_login_and_save_session_signature_contract() -> None:
    """login_and_save_session exposes the documented parameters and defaults."""
    fn = _import_login_helper()
    sig = inspect.signature(fn)
    params = sig.parameters

    assert list(params.keys()) == [
        "username",
        "password",
        "session_file",
        "verification_code",
        "client",
    ]
    for pos_param in ("username", "password", "session_file"):
        assert params[pos_param].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.POSITIONAL_ONLY,
        )
    assert params["verification_code"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["verification_code"].default == ""
    assert params["client"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["client"].default is None


def test_source_exception_hierarchy_contract() -> None:
    """SourceAuthError and SourceRateLimitError inherit from SourceError -> AppError."""
    assert issubclass(SourceError, AppError)
    assert issubclass(SourceAuthError, SourceError)
    assert issubclass(SourceRateLimitError, SourceError)


def test_instagrapi_source_end_to_end_contract(tmp_path: Path) -> None:
    """End-to-end fetch loads session, stops on known id, caches images, and dumps session."""
    source_cls = _import_instagrapi_source()
    session_file = tmp_path / "ig_session.json"
    session_file.write_text("{}", encoding="utf-8")
    media_cache_dir = tmp_path / "media_cache"

    fake_client = _ContractFakeClient(
        collections=[_FakeCollection(id="col-42", name="Saved Recipes")],
        medias=[
            _FakeMedia(
                pk=3003,
                code="SYNTH003",
                caption_text="Garlic pasta recipe",
                user=_FakeUser(username="pasta_chef"),
                thumbnail_url="https://cdn.example.test/synth003.jpg",
            ),
            _FakeMedia(
                pk=3002,
                code="SYNTH002",
                caption_text="Tomato soup recipe",
                user=_FakeUser(username="soup_chef"),
                thumbnail_url="https://cdn.example.test/synth002.png",
            ),
            _FakeMedia(
                pk=3001,
                code="SYNTH001",
                caption_text="Already ingested",
                user=_FakeUser(username="old_chef"),
                thumbnail_url="https://cdn.example.test/synth001.jpg",
            ),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("synth003.jpg"):
            return httpx.Response(
                200,
                content=b"\xff\xd8\xff\xe0jpeg-bytes",
                headers={"content-type": "image/jpeg"},
            )
        if request.url.path.endswith("synth002.png"):
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\npng-bytes",
                headers={"content-type": "image/png"},
            )
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
        source_cls(
            username="synthetic_user",
            collection_name="Saved Recipes",
            session_file=session_file,
            media_cache_dir=media_cache_dir,
            client=fake_client,
            http_client=http_client,
        ) as source,
    ):
        posts = source.fetch_new_posts(known_media_ids={"3001"}, limit=10)

    assert len(posts) == 2
    assert all(isinstance(post, RawPost) for post in posts)
    assert [post.media_id for post in posts] == ["3003", "3002"]
    assert posts[0].url == "https://www.instagram.com/p/SYNTH003/"
    assert posts[0].image_path == media_cache_dir / "SYNTH003.jpg"
    assert posts[1].image_path == media_cache_dir / "SYNTH002.png"
    assert posts[0].image_path is not None and posts[0].image_path.is_file()
    assert posts[1].image_path is not None and posts[1].image_path.is_file()
    assert fake_client.loaded_paths == [session_file]
    assert fake_client.dumped_paths == [session_file]


def test_login_and_save_session_contract_and_password_redaction(tmp_path: Path) -> None:
    """login_and_save_session persists session and never exposes password in errors."""
    from instagrapi.exceptions import LoginRequired

    login_fn = _import_login_helper()
    session_file = tmp_path / "nested" / "session.json"
    fake_client = _ContractFakeClient()

    result = login_fn(
        "synthetic_user",
        "synthetic-pass-123",
        session_file,
        verification_code="654321",
        client=fake_client,
    )
    assert result == session_file
    assert session_file.is_file()
    assert fake_client.login_calls == [("synthetic_user", "synthetic-pass-123", "654321")]

    secret_password = "super-secret-password-999"
    failing_client = _ContractFakeClient(
        login_exc=LoginRequired(f"Auth rejected for password {secret_password}"),
    )
    with pytest.raises(SourceAuthError) as exc_info:
        login_fn(
            "synthetic_user",
            secret_password,
            tmp_path / "failed_session.json",
            client=failing_client,
        )

    assert secret_password not in str(exc_info.value)
    assert secret_password not in repr(exc_info.value)
