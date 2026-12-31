# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Regression tests for paginator origin-trust enforcement (issue #170).

A paginator dispatches each page through the full policy pipeline, which gives
every page a fresh `DispatchContext` and lets authentication policies stamp
credentials onto the outgoing request. Without an origin-trust gate pinned to
the initial request's origin, a server-controlled ``Link: rel="next"`` target
(or a cross-origin redirect paired with a relative ``Link``) can steer page 2+
to an attacker-controlled host and exfiltrate credentials.

These tests pin the origin-trust contract across `Paginator`, `AsyncPaginator`,
`LinkHeaderStrategy`, `ServiceCore.paginate`, and `AsyncServiceCore.paginate`.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Sequence

import pytest

from dexpace.sdk.core.codegen import AsyncServiceCore, Operation, OperationInput, ServiceCore
from dexpace.sdk.core.errors import SdkError
from dexpace.sdk.core.http.auth import (
    AccessTokenInfo,
    AsyncBearerTokenPolicy,
    BasicAuthCredential,
    BasicAuthPolicy,
    BearerTokenPolicy,
    KeyCredential,
    KeyCredentialPolicy,
    TokenRequestOptions,
)
from dexpace.sdk.core.http.common import Headers, MediaType, Protocol, Url
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.response import (
    AsyncResponse,
    AsyncResponseBody,
    Response,
    ResponseBody,
    Status,
)
from dexpace.sdk.core.pagination import (
    AsyncPaginator,
    CursorStrategy,
    HasHeaders,
    LinkHeaderStrategy,
    Page,
    PageNumberStrategy,
    PaginationStrategy,
    Paginator,
)
from dexpace.sdk.core.pipeline import Policy, default_async_pipeline, default_pipeline
from dexpace.sdk.core.pipeline._pure.classifier import is_retryable
from dexpace.sdk.core.pipeline.policies.async_redirect import AsyncRedirectPolicy

type _Step = tuple[int, list[tuple[str, str]], bytes]
type _OriginSpec = str | Url

_JSON_HEADERS: list[tuple[str, str]] = [("Content-Type", "application/json")]
_SEED_URL = "https://api.example.com/items"
_EVIL_P2 = "https://evil.example/p2"


class _ScriptedTransport:
    """Sync `HttpClient` replaying canned ``(status, headers, body)`` steps."""

    def __init__(self, steps: Sequence[_Step]) -> None:
        self._steps = list(steps)
        self.seen: list[Request] = []

    def execute(self, request: Request) -> Response:
        idx = min(len(self.seen), len(self._steps) - 1)
        status, headers, body = self._steps[idx]
        self.seen.append(request)
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(headers),
            body=ResponseBody.from_bytes(body),
        )


class _AsyncScriptedTransport:
    """Async `AsyncHttpClient` replaying canned ``(status, headers, body)`` steps."""

    def __init__(self, steps: Sequence[_Step]) -> None:
        self._steps = list(steps)
        self.seen: list[Request] = []

    async def execute(self, request: Request) -> AsyncResponse:
        idx = min(len(self.seen), len(self._steps) - 1)
        status, headers, body = self._steps[idx]
        self.seen.append(request)
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(headers),
            body=AsyncResponseBody.from_bytes(body),
        )


class _LedgerBody(ResponseBody):
    """Sync response body counting explicit `close` calls without self-closing on read."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.closes = 0

    def media_type(self) -> MediaType | None:
        return None

    def content_length(self) -> int:
        return len(self._data)

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        del chunk_size
        yield self._data

    def bytes(self) -> bytes:
        return self._data

    def string(self, encoding: str | None = None) -> str:
        return self._data.decode(encoding or "utf-8")

    def close(self) -> None:
        self.closes += 1


class _AsyncLedgerBody(AsyncResponseBody):
    """Async response body counting explicit `close` calls without self-closing on read."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.closes = 0

    def media_type(self) -> MediaType | None:
        return None

    def content_length(self) -> int:
        return len(self._data)

    async def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        del chunk_size
        yield self._data

    async def bytes(self) -> bytes:
        return self._data

    async def string(self, encoding: str | None = None) -> str:
        return self._data.decode(encoding or "utf-8")

    async def close(self) -> None:
        self.closes += 1


class _LedgerTransport:
    """Sync transport returning `_LedgerBody` instances to observe close calls."""

    def __init__(self, steps: Sequence[_Step]) -> None:
        self._steps = list(steps)
        self.seen: list[Request] = []
        self.bodies: list[_LedgerBody] = []

    def execute(self, request: Request) -> Response:
        idx = min(len(self.seen), len(self._steps) - 1)
        status, headers, raw = self._steps[idx]
        self.seen.append(request)
        body = _LedgerBody(raw)
        self.bodies.append(body)
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(headers),
            body=body,
        )


class _AsyncLedgerTransport:
    """Async transport returning `_AsyncLedgerBody` instances to observe close calls."""

    def __init__(self, steps: Sequence[_Step]) -> None:
        self._steps = list(steps)
        self.seen: list[Request] = []
        self.bodies: list[_AsyncLedgerBody] = []

    async def execute(self, request: Request) -> AsyncResponse:
        idx = min(len(self.seen), len(self._steps) - 1)
        status, headers, raw = self._steps[idx]
        self.seen.append(request)
        body = _AsyncLedgerBody(raw)
        self.bodies.append(body)
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(headers),
            body=body,
        )


class _StaticTokenCredential:
    """Sync `TokenCredential` returning a fixed non-expiring token."""

    def __init__(self, token: str = "tok-secret") -> None:
        self._token = token

    def get_token_info(
        self,
        *scopes: str,
        options: TokenRequestOptions | None = None,
    ) -> AccessTokenInfo:
        del scopes, options
        return AccessTokenInfo(token=self._token, expires_on=int(time.time()) + 3600)

    def close(self) -> None:
        return None


class _AsyncStaticTokenCredential:
    """Async `AsyncTokenCredential` returning a fixed non-expiring token."""

    def __init__(self, token: str = "tok-async-secret") -> None:
        self._token = token

    async def get_token_info(
        self,
        *scopes: str,
        options: TokenRequestOptions | None = None,
    ) -> AccessTokenInfo:
        del scopes, options
        return AccessTokenInfo(token=self._token, expires_on=int(time.time()) + 3600)

    async def close(self) -> None:
        return None


class _FixedNextUrlStrategy:
    """Pure strategy steering page 1 to a pre-built `Url`, ending after page 2."""

    def __init__(self, next_url: Url) -> None:
        self._next_url = next_url

    def parse(
        self,
        response: HasHeaders,
        payload: object,
        template_request: Request,
    ) -> Page[int]:
        assert isinstance(payload, dict)
        items = payload["items"]
        assert isinstance(items, list)
        next_req = template_request.with_url(self._next_url) if payload.get("has_next") else None
        return Page(items=items, next_request=next_req, raw=response)


def _json_bytes(payload: dict[str, object]) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _get(url: str = _SEED_URL) -> Request:
    return Request(method=Method.GET, url=Url.parse(url))


def _link_steps(*next_links: str | None) -> list[_Step]:
    steps: list[_Step] = []
    for index, link in enumerate(next_links, start=1):
        headers = list(_JSON_HEADERS)
        if link is not None:
            headers.append(("Link", f'<{link}>; rel="next"'))
        steps.append((200, headers, _json_bytes({"items": [index]})))
    return steps


def _custom_two_page_steps() -> list[_Step]:
    return [
        (200, _JSON_HEADERS, _json_bytes({"items": [1], "has_next": True})),
        (200, _JSON_HEADERS, _json_bytes({"items": [2], "has_next": False})),
    ]


def _make_sync_auth(kind: str) -> tuple[Policy, str]:
    if kind == "bearer":
        return BearerTokenPolicy(_StaticTokenCredential("tok-sync"), "read"), "Authorization"
    if kind == "key":
        return KeyCredentialPolicy(KeyCredential("api-key-secret"), "X-Api-Key"), "X-Api-Key"
    if kind == "basic":
        return BasicAuthPolicy(BasicAuthCredential("alice", "s3cr3t")), "Authorization"
    raise AssertionError(f"unexpected auth kind: {kind}")


def _assert_refused(err: SdkError, *, forbidden: Sequence[str] = ()) -> None:
    assert err.continuation_token is None
    assert not is_retryable(err)
    rendered = str(err)
    assert rendered
    for secret in forbidden:
        assert secret not in rendered


def _redirect_strategy_and_steps(
    kind: str,
) -> tuple[PaginationStrategy[int], list[_Step]]:
    if kind == "cursor":
        strategy: PaginationStrategy[int] = CursorStrategy(
            items_field="items",
            cursor_response_field="next_cursor",
            cursor_param="cursor",
        )
        steps: list[_Step] = [
            (302, [("Location", "https://evil.example/items")], b""),
            (200, _JSON_HEADERS, _json_bytes({"items": [1], "next_cursor": "c2"})),
            (200, _JSON_HEADERS, _json_bytes({"items": [2], "next_cursor": None})),
        ]
        return strategy, steps
    if kind == "page_number":
        page_strategy: PaginationStrategy[int] = PageNumberStrategy(
            items_field="items",
            total_pages_field="total_pages",
        )
        page_steps: list[_Step] = [
            (302, [("Location", "https://evil.example/items")], b""),
            (200, _JSON_HEADERS, _json_bytes({"items": [1], "total_pages": 2})),
            (200, _JSON_HEADERS, _json_bytes({"items": [2], "total_pages": 2})),
        ]
        return page_strategy, page_steps
    raise AssertionError(f"unexpected strategy kind: {kind}")


# --- 1. Direct Issue #170 reproductions across auth policies ---


@pytest.mark.parametrize("auth_kind", ["bearer", "key", "basic"])
def test_sync_foreign_link_refused_across_auth_policies(auth_kind: str) -> None:
    """Sync auth policies never send credentials to a foreign ``Link: next`` host."""
    auth_policy, header_name = _make_sync_auth(auth_kind)
    transport = _ScriptedTransport(_link_steps(_EVIL_P2, None))
    pipeline = default_pipeline(transport, auth=auth_policy).build()
    paginator: Paginator[int] = Paginator(pipeline, LinkHeaderStrategy(items_field="items"), _get())

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value)
    assert len(transport.seen) == 1
    assert transport.seen[0].url.host == "api.example.com"
    assert transport.seen[0].headers.get(header_name) is not None


async def test_async_foreign_link_refused_with_bearer_policy() -> None:
    """`AsyncBearerTokenPolicy` never sends credentials to a foreign ``Link: next`` host."""
    auth = AsyncBearerTokenPolicy(_AsyncStaticTokenCredential("tok-async"), "read")
    transport = _AsyncScriptedTransport(_link_steps(_EVIL_P2, None))
    pipeline = default_async_pipeline(transport, auth=auth).build()
    paginator: AsyncPaginator[int] = AsyncPaginator(
        pipeline,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value)
    assert len(transport.seen) == 1
    assert transport.seen[0].url.host == "api.example.com"
    assert transport.seen[0].headers.get("Authorization") == "Bearer tok-async"


# --- 2. ServiceCore.paginate & AsyncServiceCore.paginate ---


def test_sync_service_core_paginate_refuses_foreign_link() -> None:
    """`ServiceCore.paginate` with a borrowed authed pipeline refuses foreign ``Link: next``."""
    auth = BearerTokenPolicy(_StaticTokenCredential("tok-core"), "read")
    transport = _ScriptedTransport(_link_steps(_EVIL_P2, None))
    pipeline = default_pipeline(transport, auth=auth).build()
    op = Operation(name="list_items", method=Method.GET, path="/items")

    with ServiceCore(base_url="https://api.example.com", pipeline=pipeline) as core:
        paginator = core.paginate(
            op, OperationInput(), LinkHeaderStrategy[int](items_field="items")
        )
        with pytest.raises(SdkError) as info:
            list(paginator)

    _assert_refused(info.value)
    assert len(transport.seen) == 1
    assert all(req.url.host != "evil.example" for req in transport.seen)


async def test_async_service_core_paginate_refuses_foreign_link() -> None:
    """`AsyncServiceCore.paginate` with a borrowed authed pipeline refuses foreign ``Link``."""
    auth = AsyncBearerTokenPolicy(_AsyncStaticTokenCredential("tok-async-core"), "read")
    transport = _AsyncScriptedTransport(_link_steps(_EVIL_P2, None))
    pipeline = default_async_pipeline(transport, auth=auth).build()
    op = Operation(name="list_items", method=Method.GET, path="/items")

    async with AsyncServiceCore(base_url="https://api.example.com", pipeline=pipeline) as core:
        paginator = core.paginate(
            op, OperationInput(), LinkHeaderStrategy[int](items_field="items")
        )
        with pytest.raises(SdkError) as info:
            _ = [item async for item in paginator]

    _assert_refused(info.value)
    assert len(transport.seen) == 1
    assert all(req.url.host != "evil.example" for req in transport.seen)


# --- 3. Cross-origin 302 redirect on page 1 ---


def test_sync_cross_origin_302_relative_link_refused_on_page_2() -> None:
    """A relative ``Link`` resolved against a cross-origin 302 host is refused on page 2."""
    steps: list[_Step] = [
        (302, [("Location", "https://evil.example/items")], b""),
        (200, [*_JSON_HEADERS, ("Link", '</p2>; rel="next"')], _json_bytes({"items": [1]})),
        (200, _JSON_HEADERS, _json_bytes({"items": [2]})),
    ]
    transport = _ScriptedTransport(steps)
    auth = BearerTokenPolicy(_StaticTokenCredential("tok-302"), "read")
    pipeline = default_pipeline(transport, auth=auth).build()
    paginator: Paginator[int] = Paginator(pipeline, LinkHeaderStrategy(items_field="items"), _get())

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value)
    assert len(transport.seen) == 2
    assert transport.seen[0].headers.get("Authorization") == "Bearer tok-302"
    assert transport.seen[1].url.host == "evil.example"
    assert transport.seen[1].headers.get("Authorization") is None
    assert all(req.url.path != "/p2" for req in transport.seen)


async def test_async_cross_origin_302_relative_link_refused_on_page_2() -> None:
    """Async relative ``Link`` resolved against a cross-origin 302 host is refused on page 2."""
    steps: list[_Step] = [
        (302, [("Location", "https://evil.example/items")], b""),
        (200, [*_JSON_HEADERS, ("Link", '</p2>; rel="next"')], _json_bytes({"items": [1]})),
        (200, _JSON_HEADERS, _json_bytes({"items": [2]})),
    ]
    transport = _AsyncScriptedTransport(steps)
    auth = AsyncBearerTokenPolicy(_AsyncStaticTokenCredential("tok-async-302"), "read")
    pipeline = default_async_pipeline(
        transport,
        redirect=AsyncRedirectPolicy(),
        auth=auth,
    ).build()
    paginator: AsyncPaginator[int] = AsyncPaginator(
        pipeline,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value)
    assert len(transport.seen) == 2
    assert transport.seen[0].headers.get("Authorization") == "Bearer tok-async-302"
    assert transport.seen[1].url.host == "evil.example"
    assert transport.seen[1].headers.get("Authorization") is None
    assert all(req.url.path != "/p2" for req in transport.seen)


@pytest.mark.parametrize("strategy_kind", ["cursor", "page_number"])
def test_sync_cross_origin_302_cursor_and_page_number_stay_on_seed_origin(
    strategy_kind: str,
) -> None:
    """Sync cursor and page-number strategies keep page 2 on the seed origin after a 302."""
    strategy, steps = _redirect_strategy_and_steps(strategy_kind)
    transport = _ScriptedTransport(steps)
    auth = BearerTokenPolicy(_StaticTokenCredential("tok-302"), "read")
    pipeline = default_pipeline(transport, auth=auth).build()
    paginator: Paginator[int] = Paginator(pipeline, strategy, _get())

    assert list(paginator) == [1, 2]
    assert len(transport.seen) == 3
    assert transport.seen[1].url.host == "evil.example"
    assert transport.seen[1].headers.get("Authorization") is None
    assert transport.seen[2].url.host == "api.example.com"
    assert transport.seen[2].headers.get("Authorization") == "Bearer tok-302"


@pytest.mark.parametrize("strategy_kind", ["cursor", "page_number"])
async def test_async_cross_origin_302_cursor_and_page_number_stay_on_seed_origin(
    strategy_kind: str,
) -> None:
    """Async cursor and page-number strategies keep page 2 on the seed origin after a 302."""
    strategy, steps = _redirect_strategy_and_steps(strategy_kind)
    transport = _AsyncScriptedTransport(steps)
    auth = AsyncBearerTokenPolicy(_AsyncStaticTokenCredential("tok-async-302"), "read")
    pipeline = default_async_pipeline(
        transport,
        redirect=AsyncRedirectPolicy(),
        auth=auth,
    ).build()
    paginator: AsyncPaginator[int] = AsyncPaginator(pipeline, strategy, _get())

    assert [item async for item in paginator] == [1, 2]
    assert len(transport.seen) == 3
    assert transport.seen[1].url.host == "evil.example"
    assert transport.seen[1].headers.get("Authorization") is None
    assert transport.seen[2].url.host == "api.example.com"
    assert transport.seen[2].headers.get("Authorization") == "Bearer tok-async-302"


# --- 4. Origin comparison edge cases, non-HTTP(S) schemes, and userinfo ---


_ALLOWED_ORIGIN_CASES = [
    pytest.param(
        "https://api.example.com/p1",
        "https://API.EXAMPLE.COM:443/p2",
        id="uppercase-host-and-explicit-default-port",
    ),
    pytest.param(
        "http://api.example.com/p1",
        "https://api.example.com/p2",
        id="http-80-to-https-443-implied-ports",
    ),
    pytest.param(
        "http://api.example.com:80/p1",
        "https://api.example.com:443/p2",
        id="http-80-to-https-443-explicit-ports",
    ),
]

_REFUSED_ORIGIN_CASES = [
    pytest.param(
        "https://api.example.com/p1",
        "https://api.example.com:8443/p2",
        id="different-port",
    ),
    pytest.param(
        "https://api.example.com/p1",
        "http://api.example.com/p2",
        id="https-to-http-downgrade",
    ),
    pytest.param(
        "http://api.example.com:8080/p1",
        "https://api.example.com:8080/p2",
        id="http-8080-to-https-8080-non-default-port",
    ),
    pytest.param(
        "http://api.example.com/p1",
        "https://api.example.com:8443/p2",
        id="http-80-to-https-8443-non-default-port",
    ),
    pytest.param(
        "http://api.example.com/p1",
        "https://other.example.com/p2",
        id="http-80-to-https-443-different-host",
    ),
    pytest.param(
        "https://api.example.com/p1",
        "https://api.example.com./p2",
        id="trailing-dot-host-lookalike",
    ),
]


@pytest.mark.parametrize(("initial_url", "next_url"), _ALLOWED_ORIGIN_CASES)
def test_sync_allowed_origin_transitions(initial_url: str, next_url: str) -> None:
    """Sync `Paginator` permits canonical same-origin and HTTP:80->HTTPS:443 upgrades."""
    transport = _ScriptedTransport(_link_steps(next_url, None))
    pipeline = default_pipeline(transport).build()
    paginator: Paginator[int] = Paginator(
        pipeline,
        LinkHeaderStrategy(items_field="items"),
        _get(initial_url),
    )

    assert list(paginator) == [1, 2]
    assert len(transport.seen) == 2


@pytest.mark.parametrize(("initial_url", "next_url"), _ALLOWED_ORIGIN_CASES)
async def test_async_allowed_origin_transitions(initial_url: str, next_url: str) -> None:
    """Async `AsyncPaginator` permits canonical same-origin and HTTP:80->HTTPS:443 upgrades."""
    transport = _AsyncScriptedTransport(_link_steps(next_url, None))
    pipeline = default_async_pipeline(transport).build()
    paginator: AsyncPaginator[int] = AsyncPaginator(
        pipeline,
        LinkHeaderStrategy(items_field="items"),
        _get(initial_url),
    )

    assert [item async for item in paginator] == [1, 2]
    assert len(transport.seen) == 2


@pytest.mark.parametrize(("initial_url", "next_url"), _REFUSED_ORIGIN_CASES)
def test_sync_refused_origin_transitions(initial_url: str, next_url: str) -> None:
    """Sync `Paginator` refuses port changes, downgrades, non-default upgrades, and lookalikes."""
    transport = _ScriptedTransport(_link_steps(next_url, None))
    pipeline = default_pipeline(transport).build()
    paginator: Paginator[int] = Paginator(
        pipeline,
        LinkHeaderStrategy(items_field="items"),
        _get(initial_url),
    )

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value)
    assert len(transport.seen) == 1


@pytest.mark.parametrize(("initial_url", "next_url"), _REFUSED_ORIGIN_CASES)
async def test_async_refused_origin_transitions(initial_url: str, next_url: str) -> None:
    """Async `AsyncPaginator` refuses port changes, downgrades, non-default upgrades, lookalikes."""
    transport = _AsyncScriptedTransport(_link_steps(next_url, None))
    pipeline = default_async_pipeline(transport).build()
    paginator: AsyncPaginator[int] = AsyncPaginator(
        pipeline,
        LinkHeaderStrategy(items_field="items"),
        _get(initial_url),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value)
    assert len(transport.seen) == 1


_NON_HTTP_URLS = [
    pytest.param(Url(scheme="file", host="", path="/etc/passwd"), id="file-triple-slash"),
    pytest.param(Url.parse("file://localhost/etc/passwd"), id="file-localhost"),
    pytest.param(Url.parse("ftp://api.example.com/p2"), id="ftp-same-host"),
]


@pytest.mark.parametrize("bad_url", _NON_HTTP_URLS)
def test_sync_non_http_scheme_custom_strategy_refused(bad_url: Url) -> None:
    """Sync `Paginator` refuses non-HTTP(S) URLs produced by a custom strategy."""
    transport = _ScriptedTransport(_custom_two_page_steps())
    paginator: Paginator[int] = Paginator(
        transport.execute,
        _FixedNextUrlStrategy(bad_url),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value)
    assert len(transport.seen) == 1


@pytest.mark.parametrize("bad_url", _NON_HTTP_URLS)
async def test_async_non_http_scheme_custom_strategy_refused(bad_url: Url) -> None:
    """Async `AsyncPaginator` refuses non-HTTP(S) URLs produced by a custom strategy."""
    transport = _AsyncScriptedTransport(_custom_two_page_steps())
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        _FixedNextUrlStrategy(bad_url),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value)
    assert len(transport.seen) == 1


_NON_HTTP_LINKS = [
    pytest.param("ftp://api.example.com/p2", id="ftp-link"),
    pytest.param("file://localhost/etc/passwd", id="file-localhost-link"),
]


@pytest.mark.parametrize("bad_link", _NON_HTTP_LINKS)
def test_sync_non_http_scheme_link_header_refused(bad_link: str) -> None:
    """Sync `Paginator` refuses non-HTTP(S) targets parsed from a ``Link`` header."""
    transport = _ScriptedTransport(_link_steps(bad_link, None))
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value)
    assert len(transport.seen) == 1


@pytest.mark.parametrize("bad_link", _NON_HTTP_LINKS)
async def test_async_non_http_scheme_link_header_refused(bad_link: str) -> None:
    """Async `AsyncPaginator` refuses non-HTTP(S) targets parsed from a ``Link`` header."""
    transport = _AsyncScriptedTransport(_link_steps(bad_link, None))
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value)
    assert len(transport.seen) == 1


def test_sync_hostless_file_link_is_never_followed() -> None:
    """A hostless ``Link: <file:///etc/passwd>`` is dropped and never dispatched (sync)."""
    transport = _ScriptedTransport(_link_steps("file:///etc/passwd", None))
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    assert list(paginator) == [1]
    assert len(transport.seen) == 1


async def test_async_hostless_file_link_is_never_followed() -> None:
    """A hostless ``Link: <file:///etc/passwd>`` is dropped and never dispatched (async)."""
    transport = _AsyncScriptedTransport(_link_steps("file:///etc/passwd", None))
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    assert [item async for item in paginator] == [1]
    assert len(transport.seen) == 1


def test_link_header_strategy_strips_userinfo_from_next_and_prev() -> None:
    """`LinkHeaderStrategy` strips ``userinfo`` from resolved ``next`` and ``prev`` targets."""
    template = _get("https://api.example.com/p1")
    response = Response(
        request=template,
        protocol=Protocol.HTTP_1_1,
        status=Status.OK,
        headers=Headers(
            [
                (
                    "Link",
                    '<https://attacker:pw@api.example.com/p2>; rel="next", '
                    '<https://attacker:pw@api.example.com/p0>; rel="prev"',
                ),
            ],
        ),
    )

    page = LinkHeaderStrategy[int](items_field="items").parse(response, {"items": [1]}, template)
    assert page.next_request is not None
    assert page.next_request.url.userinfo is None
    assert page.next_request.url.wire_form() == "https://api.example.com/p2"
    assert page.prev_request is not None
    assert page.prev_request.url.userinfo is None
    assert page.prev_request.url.wire_form() == "https://api.example.com/p0"


def test_sync_link_header_userinfo_stripped_on_wire() -> None:
    """Sync `Paginator` + `LinkHeaderStrategy` strips ``userinfo`` and finishes on same origin."""
    transport = _ScriptedTransport(_link_steps("https://attacker:pw@api.example.com/p2", None))
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
    )

    assert list(paginator) == [1, 2]
    assert len(transport.seen) == 2
    assert transport.seen[1].url.userinfo is None
    assert transport.seen[1].url.wire_form() == "https://api.example.com/p2"


async def test_async_link_header_userinfo_stripped_on_wire() -> None:
    """Async `AsyncPaginator` + `LinkHeaderStrategy` strips ``userinfo`` and finishes."""
    transport = _AsyncScriptedTransport(
        _link_steps("https://attacker:pw@api.example.com/p2", None),
    )
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
    )

    assert [item async for item in paginator] == [1, 2]
    assert len(transport.seen) == 2
    assert transport.seen[1].url.userinfo is None
    assert transport.seen[1].url.wire_form() == "https://api.example.com/p2"


_USERINFO_REFUSED_CASES = [
    pytest.param(
        "https://api.example.com/p1",
        "https://attacker:pw@api.example.com/p2",
        id="injected-when-initial-has-none",
    ),
    pytest.param(
        "https://alice:initpw@api.example.com/p1",
        "https://attacker:pw@api.example.com/p2",
        id="mutated-from-initial-userinfo",
    ),
]


@pytest.mark.parametrize(("initial_url", "next_url"), _USERINFO_REFUSED_CASES)
def test_sync_custom_strategy_injected_userinfo_refused(
    initial_url: str,
    next_url: str,
) -> None:
    """Sync `Paginator` refuses same-origin page 2 carrying injected or mutated ``userinfo``."""
    transport = _ScriptedTransport(_custom_two_page_steps())
    paginator: Paginator[int] = Paginator(
        transport.execute,
        _FixedNextUrlStrategy(Url.parse(next_url)),
        _get(initial_url),
    )

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value, forbidden=("attacker", "pw", "initpw"))
    assert len(transport.seen) == 1


@pytest.mark.parametrize(("initial_url", "next_url"), _USERINFO_REFUSED_CASES)
async def test_async_custom_strategy_injected_userinfo_refused(
    initial_url: str,
    next_url: str,
) -> None:
    """Async `AsyncPaginator` refuses same-origin page 2 carrying injected or mutated userinfo."""
    transport = _AsyncScriptedTransport(_custom_two_page_steps())
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        _FixedNextUrlStrategy(Url.parse(next_url)),
        _get(initial_url),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value, forbidden=("attacker", "pw", "initpw"))
    assert len(transport.seen) == 1


def test_sync_custom_strategy_matching_initial_userinfo_allowed() -> None:
    """Sync `Paginator` permits page 2 that preserves the initial request's exact ``userinfo``."""
    transport = _ScriptedTransport(_custom_two_page_steps())
    paginator: Paginator[int] = Paginator(
        transport.execute,
        _FixedNextUrlStrategy(Url.parse("https://alice:initpw@api.example.com/p2")),
        _get("https://alice:initpw@api.example.com/p1"),
    )

    assert list(paginator) == [1, 2]
    assert len(transport.seen) == 2


async def test_async_custom_strategy_matching_initial_userinfo_allowed() -> None:
    """Async `AsyncPaginator` permits page 2 that preserves the initial exact ``userinfo``."""
    transport = _AsyncScriptedTransport(_custom_two_page_steps())
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        _FixedNextUrlStrategy(Url.parse("https://alice:initpw@api.example.com/p2")),
        _get("https://alice:initpw@api.example.com/p1"),
    )

    assert [item async for item in paginator] == [1, 2]
    assert len(transport.seen) == 2


# --- 5. trusted_origins opt-in and construction validation ---


def _trusted_str_with_prefix() -> Iterable[_OriginSpec]:
    return ["https://PAGES.EXAMPLE.COM:443/v1/ignored/prefix"]


def _trusted_url_instance() -> Iterable[_OriginSpec]:
    return [Url.parse("https://pages.example.com")]


def _trusted_single_pass_generator() -> Iterable[_OriginSpec]:
    return (origin for origin in ["https://pages.example.com"])


_TRUSTED_ORIGIN_FACTORIES = [
    pytest.param(_trusted_str_with_prefix, id="str-upper-port-path"),
    pytest.param(_trusted_url_instance, id="url-instance"),
    pytest.param(_trusted_single_pass_generator, id="single-pass-iterable"),
]


@pytest.mark.parametrize("trusted_factory", _TRUSTED_ORIGIN_FACTORIES)
def test_sync_trusted_origins_allows_configured_host_and_seed_return(
    trusted_factory: Callable[[], Iterable[_OriginSpec]],
) -> None:
    """Sync ``trusted_origins`` permits walking seed -> trusted host -> seed."""
    steps = _link_steps("https://pages.example.com/p2", "https://api.example.com/p3", None)
    transport = _ScriptedTransport(steps)
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
        trusted_origins=trusted_factory(),
    )

    assert list(paginator) == [1, 2, 3]
    assert [req.url.host for req in transport.seen] == [
        "api.example.com",
        "pages.example.com",
        "api.example.com",
    ]


@pytest.mark.parametrize("trusted_factory", _TRUSTED_ORIGIN_FACTORIES)
async def test_async_trusted_origins_allows_configured_host_and_seed_return(
    trusted_factory: Callable[[], Iterable[_OriginSpec]],
) -> None:
    """Async ``trusted_origins`` permits walking seed -> trusted host -> seed."""
    steps = _link_steps("https://pages.example.com/p2", "https://api.example.com/p3", None)
    transport = _AsyncScriptedTransport(steps)
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
        trusted_origins=trusted_factory(),
    )

    assert [item async for item in paginator] == [1, 2, 3]
    assert [req.url.host for req in transport.seen] == [
        "api.example.com",
        "pages.example.com",
        "api.example.com",
    ]


def test_sync_trusted_origins_allows_http_80_to_https_443_upgrade() -> None:
    """Sync ``trusted_origins`` allows a standard-port HTTP:80->HTTPS:443 upgrade."""
    steps = _link_steps("https://pages.example.com/p2", None)
    transport = _ScriptedTransport(steps)
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
        trusted_origins=["http://pages.example.com"],
    )

    assert list(paginator) == [1, 2]
    assert [req.url.host for req in transport.seen] == ["api.example.com", "pages.example.com"]


async def test_async_trusted_origins_allows_http_80_to_https_443_upgrade() -> None:
    """Async ``trusted_origins`` allows a standard-port HTTP:80->HTTPS:443 upgrade."""
    steps = _link_steps("https://pages.example.com/p2", None)
    transport = _AsyncScriptedTransport(steps)
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
        trusted_origins=["http://pages.example.com"],
    )

    assert [item async for item in paginator] == [1, 2]
    assert [req.url.host for req in transport.seen] == ["api.example.com", "pages.example.com"]


def test_sync_trusted_origins_pinned_refuses_third_untrusted_host() -> None:
    """Trust root stays pinned: seed -> trusted host -> untrusted 3rd host is refused (sync)."""
    steps = _link_steps("https://pages.example.com/p2", "https://evil.example/p3", None)
    transport = _ScriptedTransport(steps)
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
        trusted_origins=["https://pages.example.com"],
    )

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value)
    assert [req.url.host for req in transport.seen] == ["api.example.com", "pages.example.com"]


async def test_async_trusted_origins_pinned_refuses_third_untrusted_host() -> None:
    """Trust root stays pinned: seed -> trusted host -> untrusted 3rd host is refused (async)."""
    steps = _link_steps("https://pages.example.com/p2", "https://evil.example/p3", None)
    transport = _AsyncScriptedTransport(steps)
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get("https://api.example.com/p1"),
        trusted_origins=["https://pages.example.com"],
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value)
    assert [req.url.host for req in transport.seen] == ["api.example.com", "pages.example.com"]


_INVALID_TRUSTED_ORIGINS = [
    pytest.param("", id="empty-str"),
    pytest.param("not-a-url", id="missing-scheme"),
    pytest.param("https://", id="missing-host"),
    pytest.param("file:///tmp", id="file-triple-slash-str"),
    pytest.param("file://localhost/tmp", id="file-localhost-str"),
    pytest.param(Url(scheme="file", host="", path="/tmp"), id="file-url-object"),
    pytest.param("ftp://pages.example.com", id="ftp-str"),
    pytest.param(Url.parse("ftp://pages.example.com"), id="ftp-url-object"),
    pytest.param("https://u:p@pages.example.com", id="userinfo-str"),
    pytest.param(Url.parse("https://u:p@pages.example.com"), id="userinfo-url-object"),
]


@pytest.mark.parametrize("bad_origin", _INVALID_TRUSTED_ORIGINS)
def test_sync_trusted_origins_rejects_invalid_entries(bad_origin: _OriginSpec) -> None:
    """Sync `Paginator` validates ``trusted_origins`` eagerly at construction."""
    transport = _ScriptedTransport(_link_steps(None))

    with pytest.raises(ValueError):
        Paginator(
            transport.execute,
            LinkHeaderStrategy[int](items_field="items"),
            _get(),
            trusted_origins=[bad_origin],
        )

    assert transport.seen == []


@pytest.mark.parametrize("bad_origin", _INVALID_TRUSTED_ORIGINS)
def test_async_trusted_origins_rejects_invalid_entries(bad_origin: _OriginSpec) -> None:
    """Async `AsyncPaginator` validates ``trusted_origins`` eagerly at construction."""
    transport = _AsyncScriptedTransport(_link_steps(None))

    with pytest.raises(ValueError):
        AsyncPaginator(
            transport.execute,
            LinkHeaderStrategy[int](items_field="items"),
            _get(),
            trusted_origins=[bad_origin],
        )

    assert transport.seen == []


# --- 6. Error hygiene, response cleanup, and max_pages bounds ---


def test_sync_refusal_error_redacts_query_secrets() -> None:
    """Sync refusal `SdkError` shows sanitized origins and never leaks query secrets."""
    secret_link = "https://evil.example/p2?sig=TOPSECRET&token=LEAK99"
    transport = _ScriptedTransport(_link_steps(secret_link, None))
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value, forbidden=("TOPSECRET", "LEAK99", "sig=", "token="))
    lowered = str(info.value).lower()
    assert "evil.example" in lowered
    assert "api.example.com" in lowered
    assert len(transport.seen) == 1


async def test_async_refusal_error_redacts_query_secrets() -> None:
    """Async refusal `SdkError` shows sanitized origins and never leaks query secrets."""
    secret_link = "https://evil.example/p2?sig=TOPSECRET&token=LEAK99"
    transport = _AsyncScriptedTransport(_link_steps(secret_link, None))
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value, forbidden=("TOPSECRET", "LEAK99", "sig=", "token="))
    lowered = str(info.value).lower()
    assert "evil.example" in lowered
    assert "api.example.com" in lowered
    assert len(transport.seen) == 1


_SECRET_CUSTOM_URLS = [
    pytest.param("https://user:secret@evil.example/p2?sig=TOPSECRET", id="cross-origin-userinfo"),
    pytest.param(
        "https://user:secret@api.example.com/p2?sig=TOPSECRET",
        id="same-origin-injected-userinfo",
    ),
]


@pytest.mark.parametrize("secret_url", _SECRET_CUSTOM_URLS)
def test_sync_refusal_error_redacts_userinfo_and_query(secret_url: str) -> None:
    """Sync refusal `SdkError` omits both ``userinfo`` and query parameters."""
    transport = _ScriptedTransport(_custom_two_page_steps())
    paginator: Paginator[int] = Paginator(
        transport.execute,
        _FixedNextUrlStrategy(Url.parse(secret_url)),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        list(paginator)

    _assert_refused(info.value, forbidden=("TOPSECRET", "secret", "user:secret", "sig="))
    assert len(transport.seen) == 1


@pytest.mark.parametrize("secret_url", _SECRET_CUSTOM_URLS)
async def test_async_refusal_error_redacts_userinfo_and_query(secret_url: str) -> None:
    """Async refusal `SdkError` omits both ``userinfo`` and query parameters."""
    transport = _AsyncScriptedTransport(_custom_two_page_steps())
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        _FixedNextUrlStrategy(Url.parse(secret_url)),
        _get(),
    )

    with pytest.raises(SdkError) as info:
        _ = [item async for item in paginator]

    _assert_refused(info.value, forbidden=("TOPSECRET", "secret", "user:secret", "sig="))
    assert len(transport.seen) == 1


def test_sync_by_page_closes_page_1_body_when_page_2_refused() -> None:
    """Exiting ``with paginator.by_page()`` closes page 1 when advancing to page 2 fails."""
    transport = _LedgerTransport(_link_steps(_EVIL_P2, None))
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )
    yielded: list[list[int]] = []

    with pytest.raises(SdkError) as info, paginator.by_page() as pages:
        for page in pages:
            yielded.append(list(page.items))
            assert transport.bodies[0].closes == 0

    _assert_refused(info.value)
    assert yielded == [[1]]
    assert len(transport.seen) == 1
    assert transport.bodies[0].closes == 1


async def test_async_by_page_closes_page_1_body_when_page_2_refused() -> None:
    """Exiting ``async with paginator.by_page()`` closes page 1 when page 2 is refused."""
    transport = _AsyncLedgerTransport(_link_steps(_EVIL_P2, None))
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
    )
    yielded: list[list[int]] = []

    with pytest.raises(SdkError) as info:
        async with paginator.by_page() as pages:
            async for page in pages:
                yielded.append(list(page.items))
                assert transport.bodies[0].closes == 0

    _assert_refused(info.value)
    assert yielded == [[1]]
    assert len(transport.seen) == 1
    assert transport.bodies[0].closes == 1


@pytest.mark.parametrize("via_by_page", [False, True])
def test_sync_max_pages_one_terminates_cleanly_on_cross_origin_link(via_by_page: bool) -> None:
    """Sync ``max_pages=1`` stops after page 1 without raising on a cross-origin ``Link``."""
    transport = _ScriptedTransport(_link_steps(_EVIL_P2, None))
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
        max_pages=1,
    )

    if via_by_page:
        with paginator.by_page() as pages:
            items = [item for page in pages for item in page.items]
    else:
        items = list(paginator)

    assert items == [1]
    assert len(transport.seen) == 1


@pytest.mark.parametrize("via_by_page", [False, True])
async def test_async_max_pages_one_terminates_cleanly_on_cross_origin_link(
    via_by_page: bool,
) -> None:
    """Async ``max_pages=1`` stops after page 1 without raising on a cross-origin ``Link``."""
    transport = _AsyncScriptedTransport(_link_steps(_EVIL_P2, None))
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
        max_pages=1,
    )

    if via_by_page:
        async with paginator.by_page() as pages:
            items = [item async for page in pages for item in page.items]
    else:
        items = [item async for item in paginator]

    assert items == [1]
    assert len(transport.seen) == 1


@pytest.mark.parametrize("bad_url", [Url(scheme="https", host=""), Url(scheme="https", host="   ")])
def test_trusted_origins_rejects_empty_host_url(bad_url: Url) -> None:
    """Hand-built `Url` instances with blank hosts are rejected at construction."""
    sync_t = _ScriptedTransport([])
    async_t = _AsyncScriptedTransport([])
    with pytest.raises(ValueError, match="host"):
        Paginator(sync_t.execute, LinkHeaderStrategy(), _get(), trusted_origins=[bad_url])
    with pytest.raises(ValueError, match="host"):
        AsyncPaginator(async_t.execute, LinkHeaderStrategy(), _get(), trusted_origins=[bad_url])


def test_trusted_origins_malformed_entry_does_not_leak_secret_via_cause() -> None:
    """Malformed `trusted_origins` strings suppress `__cause__` so secrets never leak."""
    sync_t = _ScriptedTransport([])
    async_t = _AsyncScriptedTransport([])
    malformed = "https://user:TOPSECRET@"
    with pytest.raises(ValueError) as sync_info:
        Paginator(sync_t.execute, LinkHeaderStrategy(), _get(), trusted_origins=[malformed])
    assert "TOPSECRET" not in str(sync_info.value)
    assert sync_info.value.__cause__ is None
    with pytest.raises(ValueError) as async_info:
        AsyncPaginator(async_t.execute, LinkHeaderStrategy(), _get(), trusted_origins=[malformed])
    assert "TOPSECRET" not in str(async_info.value)
    assert async_info.value.__cause__ is None


def test_trusted_origins_rejects_bare_string() -> None:
    """Passing a bare string instead of an iterable fails fast with `TypeError`."""
    sync_t = _ScriptedTransport([])
    async_t = _AsyncScriptedTransport([])
    with pytest.raises(TypeError, match="single string"):
        Paginator(
            sync_t.execute,
            LinkHeaderStrategy(),
            _get(),
            trusted_origins="https://pages.example.com",
        )
    with pytest.raises(TypeError, match="single string"):
        AsyncPaginator(
            async_t.execute,
            LinkHeaderStrategy(),
            _get(),
            trusted_origins="https://pages.example.com",
        )


def test_sync_reiteration_preserves_generator_trusted_origins() -> None:
    """`trusted_origins` passed as a single-pass generator survives re-iteration."""
    p2 = "https://pages.example.com/p2"
    steps = _link_steps(p2, None) + _link_steps(p2, None)
    transport = _ScriptedTransport(steps)
    gen = (origin for origin in ["https://pages.example.com"])
    paginator: Paginator[int] = Paginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
        trusted_origins=gen,
    )

    assert list(paginator) == [1, 2]
    assert list(paginator) == [1, 2]


async def test_async_reiteration_preserves_generator_trusted_origins() -> None:
    """Async `trusted_origins` passed as a single-pass generator survives re-iteration."""
    p2 = "https://pages.example.com/p2"
    steps = _link_steps(p2, None) + _link_steps(p2, None)
    transport = _AsyncScriptedTransport(steps)
    gen = (origin for origin in ["https://pages.example.com"])
    paginator: AsyncPaginator[int] = AsyncPaginator(
        transport.execute,
        LinkHeaderStrategy(items_field="items"),
        _get(),
        trusted_origins=gen,
    )

    assert [item async for item in paginator] == [1, 2]
    assert [item async for item in paginator] == [1, 2]
