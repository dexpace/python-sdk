# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Regression tests ensuring paginators pass unstamped template requests (issue #100).

Each page fetch runs through the full policy pipeline, which stamps headers such
as ``Idempotency-Key``, ``User-Agent``, ``Date``, and ``Authorization`` onto the
wire request. Strategies must build ``next_request`` from the unstamped request
the paginator sent — never from ``response.request`` — while ``LinkHeaderStrategy``
still resolves relative ``Link`` targets against the answering post-redirect URL.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence

import pytest

from dexpace.sdk.core.errors import DeserializationError
from dexpace.sdk.core.http.auth import (
    AccessTokenInfo,
    AsyncBearerTokenPolicy,
    BearerTokenPolicy,
    TokenRequestOptions,
)
from dexpace.sdk.core.http.common import Headers, Protocol, Url
from dexpace.sdk.core.http.request import Method, Request, RequestBody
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
    Paginator,
)
from dexpace.sdk.core.pipeline import default_async_pipeline, default_pipeline
from dexpace.sdk.core.pipeline.policies.async_redirect import AsyncRedirectPolicy
from dexpace.sdk.core.pipeline.policies.client_identity import default_user_agent

type _Step = tuple[int, list[tuple[str, str]], bytes]

_JSON_HEADERS: list[tuple[str, str]] = [("Content-Type", "application/json")]


class _ScriptedTransport:
    """Sync ``HttpClient`` replaying canned ``(status, headers, body)`` steps."""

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
    """Async ``AsyncHttpClient`` replaying canned ``(status, headers, body)`` steps."""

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


class _StaticTokenCredential:
    """Sync ``TokenCredential`` returning a fixed non-expiring token."""

    def __init__(self, token: str = "tok-1") -> None:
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
    """Async ``AsyncTokenCredential`` returning a fixed non-expiring token."""

    def __init__(self, token: str = "tok-1") -> None:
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


class _RecordingStrategy[T]:
    """Wrapper recording every ``template_request`` received by an inner strategy."""

    def __init__(self, inner: PageNumberStrategy[T]) -> None:
        self._inner = inner
        self.templates: list[Request] = []

    def parse(
        self,
        response: HasHeaders,
        payload: object,
        template_request: Request,
    ) -> Page[T]:
        self.templates.append(template_request)
        return self._inner.parse(response, payload, template_request)


def _json_bytes(payload: dict[str, object]) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _cursor_steps() -> list[_Step]:
    return [
        (200, _JSON_HEADERS, _json_bytes({"items": [1], "next_cursor": "c1"})),
        (200, _JSON_HEADERS, _json_bytes({"items": [2], "next_cursor": "c2"})),
        (200, _JSON_HEADERS, _json_bytes({"items": [3], "next_cursor": None})),
    ]


def _page_number_steps() -> list[_Step]:
    return [
        (200, _JSON_HEADERS, _json_bytes({"items": [1], "total_pages": 3})),
        (200, _JSON_HEADERS, _json_bytes({"items": [2], "total_pages": 3})),
        (200, _JSON_HEADERS, _json_bytes({"items": [3], "total_pages": 3})),
    ]


def _link_redirect_steps() -> list[_Step]:
    return [
        (302, [("Location", "https://api.example.com/v2/catalog/items")], b""),
        (
            200,
            [*_JSON_HEADERS, ("Link", '<?page=2>; rel="next"')],
            _json_bytes({"items": [1]}),
        ),
        (
            200,
            [*_JSON_HEADERS, ("Link", '<sub/page3>; rel="next", <?page=1>; rel="prev"')],
            _json_bytes({"items": [2]}),
        ),
        (200, _JSON_HEADERS, _json_bytes({"items": [3]})),
    ]


def _post_request(*, user_agent: str | None = None) -> Request:
    pairs: list[tuple[str, str]] = [("X-Trace", "caller-1")]
    if user_agent is not None:
        pairs.append(("User-Agent", user_agent))
    return Request(
        method=Method.POST,
        url=Url.parse("https://api.example.com/search"),
        headers=Headers(pairs),
        body=RequestBody.from_bytes(b'{"filter":"active"}'),
    )


def _body_bytes(request: Request) -> bytes:
    assert request.body is not None
    return b"".join(request.body.iter_bytes())


def _assert_unstamped_next(next_request: Request, *, expected_ua: str | None = None) -> None:
    assert next_request.headers.get("Idempotency-Key") is None
    assert next_request.headers.get("Authorization") is None
    assert next_request.headers.get("Date") is None
    assert next_request.headers.get("User-Agent") == expected_ua


# --- CursorStrategy (POST) through default_pipeline / default_async_pipeline ---


@pytest.mark.parametrize("caller_ua", [None, "my-app/1.0"])
def test_sync_post_cursor_distinct_idempotency_keys_and_constant_user_agent(
    caller_ua: str | None,
) -> None:
    transport = _ScriptedTransport(_cursor_steps())
    pipeline = default_pipeline(transport).build()
    strategy: CursorStrategy[int] = CursorStrategy(
        items_field="items",
        cursor_response_field="next_cursor",
        cursor_param="cursor",
    )
    paginator: Paginator[int] = Paginator(
        pipeline,
        strategy,
        _post_request(user_agent=caller_ua),
    )

    items: list[int] = []
    with paginator.by_page() as pages:
        for page in pages:
            with page:
                items.extend(page.items)
                if page.next_request is not None:
                    _assert_unstamped_next(page.next_request, expected_ua=caller_ua)

    assert items == [1, 2, 3]
    assert len(transport.seen) == 3
    keys = [req.headers.get("Idempotency-Key") for req in transport.seen]
    assert all(key is not None for key in keys)
    assert len(set(keys)) == 3
    expected_wire_ua = (
        default_user_agent() if caller_ua is None else f"{caller_ua} {default_user_agent()}"
    )
    assert [req.headers.get("User-Agent") for req in transport.seen] == [expected_wire_ua] * 3
    assert all(req.headers.get("X-Trace") == "caller-1" for req in transport.seen)
    assert all(req.method is Method.POST for req in transport.seen)
    assert all(_body_bytes(req) == b'{"filter":"active"}' for req in transport.seen)


@pytest.mark.parametrize("caller_ua", [None, "my-app/1.0"])
async def test_async_post_cursor_distinct_idempotency_keys_and_constant_user_agent(
    caller_ua: str | None,
) -> None:
    transport = _AsyncScriptedTransport(_cursor_steps())
    pipeline = default_async_pipeline(transport).build()
    strategy: CursorStrategy[int] = CursorStrategy(
        items_field="items",
        cursor_response_field="next_cursor",
        cursor_param="cursor",
    )
    paginator: AsyncPaginator[int] = AsyncPaginator(
        pipeline,
        strategy,
        _post_request(user_agent=caller_ua),
    )

    items: list[int] = []
    async with paginator.by_page() as pages:
        async for page in pages:
            async with page:
                items.extend(page.items)
                if page.next_request is not None:
                    _assert_unstamped_next(page.next_request, expected_ua=caller_ua)

    assert items == [1, 2, 3]
    assert len(transport.seen) == 3
    keys = [req.headers.get("Idempotency-Key") for req in transport.seen]
    assert all(key is not None for key in keys)
    assert len(set(keys)) == 3
    expected_wire_ua = (
        default_user_agent() if caller_ua is None else f"{caller_ua} {default_user_agent()}"
    )
    assert [req.headers.get("User-Agent") for req in transport.seen] == [expected_wire_ua] * 3
    assert all(req.headers.get("X-Trace") == "caller-1" for req in transport.seen)
    assert all(req.method is Method.POST for req in transport.seen)
    assert all(_body_bytes(req) == b'{"filter":"active"}' for req in transport.seen)


# --- LinkHeaderStrategy with redirect + auth + constant User-Agent ---


def _assert_link_redirect_result(
    collected_pages: list[Page[int]],
    seen: list[Request],
    expected_token: str,
) -> None:
    assert [list(page.items) for page in collected_pages] == [[1], [2], [3]]
    p0_next = collected_pages[0].next_request
    assert p0_next is not None
    assert str(p0_next.url) == "https://api.example.com/v2/catalog/items?page=2"
    _assert_unstamped_next(p0_next)
    assert p0_next.headers.get("X-Custom") == "keep"

    p1_next, p1_prev = collected_pages[1].next_request, collected_pages[1].prev_request
    assert p1_next is not None
    assert str(p1_next.url) == "https://api.example.com/v2/catalog/sub/page3"
    _assert_unstamped_next(p1_next)
    assert p1_prev is not None
    assert str(p1_prev.url) == "https://api.example.com/v2/catalog/items?page=1"
    _assert_unstamped_next(p1_prev)

    assert collected_pages[2].next_request is None
    assert len(seen) == 4
    assert [req.headers.get("User-Agent") for req in seen] == [default_user_agent()] * 4
    assert all(req.headers.get("Authorization") == f"Bearer {expected_token}" for req in seen)
    assert all(req.headers.get("X-Custom") == "keep" for req in seen)


def test_sync_link_header_resolves_post_redirect_relative_target() -> None:
    transport = _ScriptedTransport(_link_redirect_steps())
    auth = BearerTokenPolicy(_StaticTokenCredential("tok-sync"), "read")
    pipeline = default_pipeline(transport, auth=auth).build()
    initial = Request(
        method=Method.GET,
        url=Url.parse("https://api.example.com/v1/items"),
        headers=Headers([("X-Custom", "keep")]),
    )
    paginator: Paginator[int] = Paginator(
        pipeline, LinkHeaderStrategy(items_field="items"), initial
    )

    collected_pages: list[Page[int]] = []
    with paginator.by_page() as pages:
        for page in pages:
            with page:
                collected_pages.append(page)

    _assert_link_redirect_result(collected_pages, transport.seen, "tok-sync")


async def test_async_link_header_resolves_post_redirect_relative_target() -> None:
    transport = _AsyncScriptedTransport(_link_redirect_steps())
    auth = AsyncBearerTokenPolicy(_AsyncStaticTokenCredential("tok-async"), "read")
    pipeline = default_async_pipeline(
        transport,
        redirect=AsyncRedirectPolicy(),
        auth=auth,
    ).build()
    initial = Request(
        method=Method.GET,
        url=Url.parse("https://api.example.com/v1/items"),
        headers=Headers([("X-Custom", "keep")]),
    )
    paginator: AsyncPaginator[int] = AsyncPaginator(
        pipeline,
        LinkHeaderStrategy(items_field="items"),
        initial,
    )

    collected_pages: list[Page[int]] = []
    async with paginator.by_page() as pages:
        async for page in pages:
            async with page:
                collected_pages.append(page)

    _assert_link_redirect_result(collected_pages, transport.seen, "tok-async")


# --- PageNumberStrategy receives unstamped template request (sync & async) ---


def test_sync_page_number_strategy_receives_unstamped_template_request() -> None:
    transport = _ScriptedTransport(_page_number_steps())
    auth = BearerTokenPolicy(_StaticTokenCredential("tok-page"), "read")
    pipeline = default_pipeline(transport, auth=auth).build()
    strategy = _RecordingStrategy(
        PageNumberStrategy[int](items_field="items", total_pages_field="total_pages"),
    )
    paginator: Paginator[int] = Paginator(pipeline, strategy, _post_request())

    assert list(paginator) == [1, 2, 3]
    assert len(strategy.templates) == 3
    for template in strategy.templates:
        _assert_unstamped_next(template)
        assert template.headers.get("X-Trace") == "caller-1"
    keys = [req.headers.get("Idempotency-Key") for req in transport.seen]
    assert len(set(keys)) == 3
    assert [req.headers.get("User-Agent") for req in transport.seen] == [default_user_agent()] * 3


async def test_async_page_number_strategy_receives_unstamped_template_request() -> None:
    transport = _AsyncScriptedTransport(_page_number_steps())
    auth = AsyncBearerTokenPolicy(_AsyncStaticTokenCredential("tok-page"), "read")
    pipeline = default_async_pipeline(transport, auth=auth).build()
    strategy = _RecordingStrategy(
        PageNumberStrategy[int](items_field="items", total_pages_field="total_pages"),
    )
    paginator: AsyncPaginator[int] = AsyncPaginator(pipeline, strategy, _post_request())

    items = [item async for item in paginator]
    assert items == [1, 2, 3]
    assert len(strategy.templates) == 3
    for template in strategy.templates:
        _assert_unstamped_next(template)
        assert template.headers.get("X-Trace") == "caller-1"
    keys = [req.headers.get("Idempotency-Key") for req in transport.seen]
    assert len(set(keys)) == 3
    assert [req.headers.get("User-Agent") for req in transport.seen] == [default_user_agent()] * 3


# --- LinkHeaderStrategy unit checks: response.request.url + HasHeaders fallback ---


def test_link_header_strategy_uses_response_url_but_template_headers_method_and_body() -> None:
    template = Request(
        method=Method.POST,
        url=Url.parse("https://api.example.com/v1/items"),
        headers=Headers([("X-Caller", "yes")]),
        body=RequestBody.from_bytes(b"payload"),
    )
    stamped_redirected = Request(
        method=Method.GET,
        url=Url.parse("https://api.example.com/v2/catalog/items"),
        headers=Headers(
            [
                ("X-Caller", "yes"),
                ("Authorization", "Bearer secret"),
                ("User-Agent", "dexpace-sdk/0.1.0"),
                ("Idempotency-Key", "k-1"),
            ],
        ),
    )
    response = Response(
        request=stamped_redirected,
        protocol=Protocol.HTTP_1_1,
        status=Status.OK,
        headers=Headers([("Link", '<?page=2>; rel="next", <prev>; rel="prev"')]),
    )

    page = LinkHeaderStrategy[int](items_field="items").parse(response, {"items": [1]}, template)
    assert page.next_request is not None
    assert str(page.next_request.url) == "https://api.example.com/v2/catalog/items?page=2"
    assert page.next_request.method is Method.POST
    assert page.next_request.headers.get("X-Caller") == "yes"
    _assert_unstamped_next(page.next_request)
    assert page.next_request.body is template.body

    assert page.prev_request is not None
    assert str(page.prev_request.url) == "https://api.example.com/v2/catalog/prev"
    _assert_unstamped_next(page.prev_request)


def test_link_header_strategy_falls_back_to_template_url_for_header_only_response() -> None:
    class _HeaderOnlyResponse:
        def __init__(self, headers: Headers) -> None:
            self._headers = headers

        @property
        def headers(self) -> Headers:
            return self._headers

    template = Request(
        method=Method.GET,
        url=Url.parse("https://api.example.com/v1/items"),
        headers=Headers([("X-Caller", "yes")]),
    )
    response = _HeaderOnlyResponse(Headers([("Link", '<?page=2>; rel="next"')]))

    page = LinkHeaderStrategy[int](items_field="items").parse(response, {"items": [1]}, template)
    assert page.next_request is not None
    assert str(page.next_request.url) == "https://api.example.com/v1/items?page=2"
    assert page.next_request.headers.get("X-Caller") == "yes"


# --- Decode failure stamps the sent request URL ---


def test_sync_decode_failure_stamps_sent_request_url() -> None:
    steps: list[_Step] = [
        (302, [("Location", "https://api.example.com/v2/items")], b""),
        (200, _JSON_HEADERS, b"<html>not-json</html>"),
    ]
    transport = _ScriptedTransport(steps)
    pipeline = default_pipeline(transport).build()
    initial = Request(method=Method.GET, url=Url.parse("https://api.example.com/v1/items"))
    paginator: Paginator[int] = Paginator(pipeline, CursorStrategy(items_field="items"), initial)

    with pytest.raises(DeserializationError) as info:
        list(paginator)
    assert info.value.continuation_token == "https://api.example.com/v1/items"


async def test_async_decode_failure_stamps_sent_request_url() -> None:
    steps: list[_Step] = [
        (302, [("Location", "https://api.example.com/v2/items")], b""),
        (200, _JSON_HEADERS, b"<html>not-json</html>"),
    ]
    transport = _AsyncScriptedTransport(steps)
    pipeline = default_async_pipeline(transport, redirect=AsyncRedirectPolicy()).build()
    initial = Request(method=Method.GET, url=Url.parse("https://api.example.com/v1/items"))
    paginator: AsyncPaginator[int] = AsyncPaginator(
        pipeline,
        CursorStrategy(items_field="items"),
        initial,
    )

    with pytest.raises(DeserializationError) as info:
        _ = [item async for item in paginator]
    assert info.value.continuation_token == "https://api.example.com/v1/items"
