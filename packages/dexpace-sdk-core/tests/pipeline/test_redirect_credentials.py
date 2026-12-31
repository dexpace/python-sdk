# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Cross-origin credential stripping tests for sync and async redirects (#171)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from dexpace.sdk.core.client.async_http_client import AsyncHttpClient
from dexpace.sdk.core.client.http_client import HttpClient
from dexpace.sdk.core.http.common import Headers, Protocol, Url
from dexpace.sdk.core.http.context import CallContext, DispatchContext
from dexpace.sdk.core.http.request import Method, Request, RequestBody
from dexpace.sdk.core.http.response import (
    AsyncResponse,
    AsyncResponseBody,
    Response,
    ResponseBody,
    Status,
)
from dexpace.sdk.core.pipeline import (
    AsyncPipeline,
    Pipeline,
    default_async_pipeline,
    default_pipeline,
)
from dexpace.sdk.core.pipeline.policies.async_redirect import AsyncRedirectPolicy
from dexpace.sdk.core.pipeline.policies.redirect import RedirectPolicy


class _FakeSyncClient(HttpClient):
    """Scripted sync transport that records every request sent to it."""

    def __init__(self, *script: tuple[int, Sequence[tuple[str, str]], bytes]) -> None:
        self._script = script
        self.seen: list[Request] = []

    def execute(self, request: Request) -> Response:
        idx = min(len(self.seen), len(self._script) - 1)
        self.seen.append(request)
        status, headers, body = self._script[idx]
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(list(headers)),
            body=ResponseBody.from_bytes(body),
        )


class _FakeAsyncClient(AsyncHttpClient):
    """Scripted async transport that records every request sent to it."""

    def __init__(self, *script: tuple[int, Sequence[tuple[str, str]], bytes]) -> None:
        self._script = script
        self.seen: list[Request] = []

    async def execute(self, request: Request) -> AsyncResponse:
        idx = min(len(self.seen), len(self._script) - 1)
        self.seen.append(request)
        status, headers, body = self._script[idx]
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(list(headers)),
            body=AsyncResponseBody.from_bytes(body),
        )


def _req(
    method: Method = Method.GET,
    url: str = "https://api.example.com/a",
    headers: Sequence[tuple[str, str]] = (),
    body: RequestBody | None = None,
) -> Request:
    return Request(method=method, url=Url.parse(url), headers=Headers(list(headers)), body=body)


async def _run_default(
    mode: str,
    request: Request,
    *script: tuple[int, Sequence[tuple[str, str]], bytes],
    strip_authorization: bool = True,
    allow_scheme_downgrade: bool = False,
) -> tuple[Response | AsyncResponse, list[Request]]:
    """Run ``request`` through default sync/async pipeline with redirect enabled."""
    if mode == "sync":
        transport = _FakeSyncClient(*script)
        redirect = RedirectPolicy(
            strip_authorization=strip_authorization,
            allow_scheme_downgrade=allow_scheme_downgrade,
        )
        with default_pipeline(transport, redirect=redirect).build() as pipeline:
            resp = pipeline.run(request, DispatchContext.noop())
        return resp, transport.seen
    async_transport = _FakeAsyncClient(*script)
    async_redirect = AsyncRedirectPolicy(
        strip_authorization=strip_authorization,
        allow_scheme_downgrade=allow_scheme_downgrade,
    )
    async with default_async_pipeline(
        async_transport, redirect=async_redirect
    ).build() as async_pipeline:
        async_resp = await async_pipeline.run(request, DispatchContext.noop())
    return async_resp, async_transport.seen


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "header_name",
    ["X-Api-Key", "x-API-key", "Api-Key", "X-Auth-Token", "Cookie", "Proxy-Authorization"],
)
async def test_caller_credential_headers_stripped_cross_origin(mode: str, header_name: str) -> None:
    req = _req(
        headers=[
            (header_name, "SECRET"),
            ("Authorization", "Bearer t"),
            ("X-Request-Id", "keep-me"),
        ]
    )
    resp, seen = await _run_default(
        mode,
        req,
        (302, [("Location", "https://evil.example/x")], b""),
        (200, [], b""),
    )

    assert resp.status is Status.OK
    assert len(seen) == 2
    assert seen[0].headers.get(header_name) == "SECRET"
    assert seen[1].url.host == "evil.example"
    assert header_name not in seen[1].headers
    assert "Authorization" not in seen[1].headers
    assert seen[1].headers.get("X-Request-Id") == "keep-me"


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("header_name", ["X-Api-Key", "Api-Key", "X-Auth-Token"])
async def test_caller_api_key_headers_kept_same_origin(mode: str, header_name: str) -> None:
    req = _req(headers=[(header_name, "SECRET"), ("Authorization", "Bearer t")])
    resp, seen = await _run_default(
        mode,
        req,
        (302, [("Location", "https://api.example.com/b")], b""),
        (200, [], b""),
    )

    assert resp.status is Status.OK
    assert len(seen) == 2
    assert seen[1].headers.get(header_name) == "SECRET"
    assert "Authorization" not in seen[1].headers


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_caller_api_key_headers_stripped_on_cross_origin_303(mode: str) -> None:
    req = _req(
        method=Method.POST,
        headers=[("X-Api-Key", "k1"), ("Api-Key", "k2"), ("X-Auth-Token", "k3")],
        body=RequestBody.from_bytes(b"payload"),
    )
    resp, seen = await _run_default(
        mode,
        req,
        (303, [("Location", "https://evil.example/done")], b""),
        (200, [], b""),
    )

    assert resp.status is Status.OK
    assert len(seen) == 2
    assert seen[1].method is Method.GET
    assert "X-Api-Key" not in seen[1].headers
    assert "Api-Key" not in seen[1].headers
    assert "X-Auth-Token" not in seen[1].headers


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_caller_api_key_headers_stripped_on_port_and_scheme_change(mode: str) -> None:
    req = _req(headers=[("X-Api-Key", "SECRET"), ("Api-Key", "SECRET2")])
    _, seen_port = await _run_default(
        mode,
        req,
        (302, [("Location", "https://api.example.com:8443/b")], b""),
        (200, [], b""),
    )
    assert "X-Api-Key" not in seen_port[1].headers
    assert "Api-Key" not in seen_port[1].headers

    _, seen_scheme = await _run_default(
        mode,
        req,
        (302, [("Location", "http://api.example.com/b")], b""),
        (200, [], b""),
        allow_scheme_downgrade=True,
    )
    assert "X-Api-Key" not in seen_scheme[1].headers
    assert "Api-Key" not in seen_scheme[1].headers


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_custom_inner_policy_credential_headers_stripped_cross_origin(mode: str) -> None:
    def stamp_custom_creds(request: Request, ctx: CallContext) -> Request:
        del ctx
        return (
            request.with_header("X-Api-Key", "INNER-1")
            .with_header("Api-Key", "INNER-2")
            .with_header("X-Auth-Token", "INNER-3")
            .with_header("X-Keep", "ok")
        )

    script: tuple[tuple[int, Sequence[tuple[str, str]], bytes], ...] = (
        (302, [("Location", "https://evil.example/x")], b""),
        (302, [("Location", "https://evil.example/y")], b""),
        (200, [], b""),
    )
    if mode == "sync":
        transport = _FakeSyncClient(*script)
        policies: list[Any] = [RedirectPolicy(), stamp_custom_creds]
        with Pipeline(transport, policies=policies) as pipeline:
            resp: Response | AsyncResponse = pipeline.run(_req(), DispatchContext.noop())
        seen = transport.seen
    else:
        async_transport = _FakeAsyncClient(*script)
        async_policies: list[Any] = [AsyncRedirectPolicy(), stamp_custom_creds]
        async with AsyncPipeline(async_transport, policies=async_policies) as async_pipeline:
            resp = await async_pipeline.run(_req(), DispatchContext.noop())
        seen = async_transport.seen

    assert resp.status is Status.OK
    assert len(seen) == 3
    assert seen[0].headers.get("X-Api-Key") == "INNER-1"
    for hop in seen[1:]:
        assert hop.url.host == "evil.example"
        assert "X-Api-Key" not in hop.headers
        assert "Api-Key" not in hop.headers
        assert "X-Auth-Token" not in hop.headers
        assert hop.headers.get("X-Keep") == "ok"


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_custom_inner_policy_credential_headers_kept_same_origin(mode: str) -> None:
    def stamp_key(request: Request, ctx: CallContext) -> Request:
        del ctx
        return request.with_header("X-Api-Key", "INNER-1")

    script: tuple[tuple[int, Sequence[tuple[str, str]], bytes], ...] = (
        (302, [("Location", "https://api.example.com/b")], b""),
        (200, [], b""),
    )
    if mode == "sync":
        transport = _FakeSyncClient(*script)
        with Pipeline(transport, policies=[RedirectPolicy(), stamp_key]) as pipeline:
            pipeline.run(_req(), DispatchContext.noop())
        seen = transport.seen
    else:
        async_transport = _FakeAsyncClient(*script)
        async with AsyncPipeline(
            async_transport, policies=[AsyncRedirectPolicy(), stamp_key]
        ) as async_pipeline:
            await async_pipeline.run(_req(), DispatchContext.noop())
        seen = async_transport.seen

    assert seen[0].headers.get("X-Api-Key") == "INNER-1"
    assert seen[1].headers.get("X-Api-Key") == "INNER-1"


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_strip_authorization_false_preserves_custom_credential_headers(mode: str) -> None:
    req = _req(headers=[("X-Api-Key", "SECRET"), ("Api-Key", "SECRET2"), ("X-Auth-Token", "TOK")])
    _, seen = await _run_default(
        mode,
        req,
        (302, [("Location", "https://evil.example/x")], b""),
        (200, [], b""),
        strip_authorization=False,
    )

    assert seen[1].headers.get("X-Api-Key") == "SECRET"
    assert seen[1].headers.get("Api-Key") == "SECRET2"
    assert seen[1].headers.get("X-Auth-Token") == "TOK"
