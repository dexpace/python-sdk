# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""End-to-end wire-level auth dispatch tests for ServiceCore and AsyncServiceCore (#98)."""

from __future__ import annotations

import time
from collections.abc import Sequence

import pytest

from dexpace.sdk.core.client.async_http_client import AsyncHttpClient
from dexpace.sdk.core.client.http_client import HttpClient
from dexpace.sdk.core.codegen import (
    AsyncServiceCore,
    AuthDescriptor,
    AuthRegistry,
    AuthRequirement,
    AuthScheme,
    Operation,
    OperationInput,
    ServiceCore,
    ServiceDefaults,
    merge_async_config,
    merge_config,
)
from dexpace.sdk.core.http.auth import (
    AccessTokenInfo,
    AsyncBearerTokenPolicy,
    BearerTokenPolicy,
    InMemoryTokenCache,
    KeyCredential,
    KeyCredentialPolicy,
)
from dexpace.sdk.core.http.common import Headers, Protocol, Url
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.response import (
    AsyncResponse,
    AsyncResponseBody,
    Response,
    ResponseBody,
    Status,
)
from dexpace.sdk.core.http.sse import SseSignal
from dexpace.sdk.core.pagination import CursorStrategy
from dexpace.sdk.core.pipeline import AsyncPolicy, PipelineContext, Policy, Stage

_BASE = "https://api.example.com"
_JSON = [("Content-Type", "application/json")]
_SSE = [("Content-Type", "text/event-stream")]


class _FakeSyncTransport(HttpClient):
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


class _FakeAsyncTransport(AsyncHttpClient):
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


class _AsyncKeyPolicy(AsyncPolicy):
    """Minimal async header-stamping auth policy for testing."""

    STAGE = Stage.AUTH
    __slots__ = ("_header", "_value")

    def __init__(self, header: str, value: str) -> None:
        self._header = header
        self._value = value

    async def send(self, request: Request, ctx: PipelineContext) -> AsyncResponse:
        return await self.next.send(request.with_header(self._header, self._value), ctx)


class _CountingCred:
    def __init__(self) -> None:
        self.calls = 0

    def get_token_info(self, *scopes: str, options: object = None) -> AccessTokenInfo:
        del scopes, options
        self.calls += 1
        return AccessTokenInfo(token=f"tok-{self.calls}", expires_on=int(time.time()) + 3600)

    def close(self) -> None:
        return None


class _AsyncCountingCred:
    def __init__(self) -> None:
        self.calls = 0

    async def get_token_info(self, *scopes: str, options: object = None) -> AccessTokenInfo:
        del scopes, options
        self.calls += 1
        return AccessTokenInfo(token=f"tok-{self.calls}", expires_on=int(time.time()) + 3600)

    async def close(self) -> None:
        return None


def _op(path: str = "/items", auth: AuthDescriptor | None = None) -> Operation:
    return Operation(name="op", method=Method.GET, path=path, auth=auth)


def _req(url: str = f"{_BASE}/a") -> Request:
    return Request(method=Method.GET, url=Url.parse(url))


def _sync_registry() -> AuthRegistry[Policy]:
    return AuthRegistry(
        schemes=(
            AuthScheme("apikey", KeyCredentialPolicy(KeyCredential("k-client"), "X-Api-Key")),
            AuthScheme("opkey", KeyCredentialPolicy(KeyCredential("k-op"), "X-Op-Key")),
            AuthScheme("callkey", KeyCredentialPolicy(KeyCredential("k-call"), "X-Call-Key")),
        )
    )


def _async_registry() -> AuthRegistry[AsyncPolicy]:
    return AuthRegistry(
        schemes=(
            AuthScheme("apikey", _AsyncKeyPolicy("X-Api-Key", "k-client")),
            AuthScheme("opkey", _AsyncKeyPolicy("X-Op-Key", "k-op")),
            AuthScheme("callkey", _AsyncKeyPolicy("X-Call-Key", "k-call")),
        )
    )


# --------------------------------------------------------------------------- #
# All auth tiers stamp headers on the wire (sync & async)                     #
# --------------------------------------------------------------------------- #


def _run_sync_tier_matrix(reply: tuple[int, Sequence[tuple[str, str]], bytes]) -> list[Request]:
    t = _FakeSyncTransport(reply)
    core = ServiceCore(
        base_url=_BASE,
        transport=t,
        auth=AuthDescriptor.of(AuthRequirement("apikey")),
        auth_registry=_sync_registry(),
    )
    core.execute_request(_req()).close()
    core.execute(_op(), OperationInput()).close()
    core.execute(_op(auth=AuthDescriptor.of(AuthRequirement("opkey"))), OperationInput()).close()
    core.execute(
        _op(auth=AuthDescriptor.of(AuthRequirement("opkey"))),
        OperationInput(),
        auth=AuthDescriptor.of(AuthRequirement("callkey")),
    ).close()
    core.execute(
        _op(),
        OperationInput(),
        auth=KeyCredentialPolicy(KeyCredential("k-byo"), "X-Byo-Key"),
    ).close()
    ServiceCore(base_url=_BASE, transport=t).execute(_op(), OperationInput()).close()
    return t.seen


async def _run_async_tier_matrix(
    reply: tuple[int, Sequence[tuple[str, str]], bytes],
) -> list[Request]:
    at = _FakeAsyncTransport(reply)
    acore = AsyncServiceCore(
        base_url=_BASE,
        transport=at,
        auth=AuthDescriptor.of(AuthRequirement("apikey")),
        auth_registry=_async_registry(),
    )
    await (await acore.execute_request(_req())).close()
    await (await acore.execute(_op(), OperationInput())).close()
    await (
        await acore.execute(_op(auth=AuthDescriptor.of(AuthRequirement("opkey"))), OperationInput())
    ).close()
    await (
        await acore.execute(
            _op(auth=AuthDescriptor.of(AuthRequirement("opkey"))),
            OperationInput(),
            auth=AuthDescriptor.of(AuthRequirement("callkey")),
        )
    ).close()
    await (
        await acore.execute(_op(), OperationInput(), auth=_AsyncKeyPolicy("X-Byo-Key", "k-byo"))
    ).close()
    await (
        await AsyncServiceCore(base_url=_BASE, transport=at).execute(_op(), OperationInput())
    ).close()
    return at.seen


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_all_auth_tiers_stamp_headers_on_wire(mode: str) -> None:
    reply = (200, _JSON, b'{"ok": true}')
    seen = _run_sync_tier_matrix(reply) if mode == "sync" else await _run_async_tier_matrix(reply)
    assert seen[0].headers.get("X-Api-Key") == "k-client"
    assert seen[1].headers.get("X-Api-Key") == "k-client"
    assert seen[2].headers.get("X-Op-Key") == "k-op"
    assert "X-Api-Key" not in seen[2].headers
    assert seen[3].headers.get("X-Call-Key") == "k-call"
    assert seen[4].headers.get("X-Byo-Key") == "k-byo"
    assert "X-Api-Key" not in seen[5].headers


# --------------------------------------------------------------------------- #
# paginate() and events() entry points stamp headers on the wire              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_paginate_stamps_resolved_auth_on_every_page(mode: str) -> None:
    pages = (
        (200, _JSON, b'{"items": [1], "next": "c2"}'),
        (200, _JSON, b'{"items": [2], "next": null}'),
    )
    strategy: CursorStrategy[int] = CursorStrategy(
        items_field="items", cursor_response_field="next", cursor_param="cursor"
    )
    if mode == "sync":
        t = _FakeSyncTransport(*pages)
        core = ServiceCore(
            base_url=_BASE,
            transport=t,
            auth=AuthDescriptor.of(AuthRequirement("apikey")),
            auth_registry=_sync_registry(),
        )
        items = list(core.paginate(_op(), OperationInput(), strategy))
        seen = t.seen
    else:
        at = _FakeAsyncTransport(*pages)
        acore = AsyncServiceCore(
            base_url=_BASE,
            transport=at,
            auth=AuthDescriptor.of(AuthRequirement("apikey")),
            auth_registry=_async_registry(),
        )
        items = [item async for item in acore.paginate(_op(), OperationInput(), strategy)]
        seen = at.seen

    assert items == [1, 2]
    assert len(seen) == 2
    assert [r.headers.get("X-Api-Key") for r in seen] == ["k-client", "k-client"]


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_events_stamps_resolved_auth_on_wire(mode: str) -> None:
    stream = (200, _SSE, b"data: hello\n\ndata: [DONE]\n\n")

    def mapper(event: str | None, data: str) -> str | SseSignal:
        del event
        return SseSignal.DONE if data == "[DONE]" else data

    if mode == "sync":
        t = _FakeSyncTransport(stream)
        core = ServiceCore(
            base_url=_BASE,
            transport=t,
            auth=AuthDescriptor.of(AuthRequirement("apikey")),
            auth_registry=_sync_registry(),
        )
        with core.events(_op("/stream"), OperationInput(), mapper) as conn:
            received = list(conn)
        seen = t.seen
    else:
        at = _FakeAsyncTransport(stream)
        acore = AsyncServiceCore(
            base_url=_BASE,
            transport=at,
            auth=AuthDescriptor.of(AuthRequirement("apikey")),
            auth_registry=_async_registry(),
        )
        async with acore.events(_op("/stream"), OperationInput(), mapper) as aconn:
            received = [item async for item in aconn]
        seen = at.seen

    assert received == ["hello"]
    assert seen[0].headers.get("X-Api-Key") == "k-client"


# --------------------------------------------------------------------------- #
# BearerTokenPolicy shares cache across calls & does not mutate .next         #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_bearer_policy_shares_token_cache_across_calls(mode: str) -> None:
    cache = InMemoryTokenCache()
    reply = (200, _JSON, b"{}")
    if mode == "sync":
        t = _FakeSyncTransport(reply)
        cred = _CountingCred()
        bearer = BearerTokenPolicy(cred, "scope-a", cache=cache)
        core = ServiceCore(
            base_url=_BASE,
            transport=t,
            auth=AuthDescriptor.of(AuthRequirement("bearer")),
            auth_registry=AuthRegistry((AuthScheme("bearer", bearer),)),
        )
        core.execute_request(_req()).close()
        core.execute_request(_req()).close()
        assert getattr(bearer, "next", None) is None
        seen = t.seen
        calls = cred.calls
    else:
        at = _FakeAsyncTransport(reply)
        acred = _AsyncCountingCred()
        abearer = AsyncBearerTokenPolicy(acred, "scope-a", cache=cache)
        acore = AsyncServiceCore(
            base_url=_BASE,
            transport=at,
            auth=AuthDescriptor.of(AuthRequirement("bearer")),
            auth_registry=AuthRegistry((AuthScheme("bearer", abearer),)),
        )
        await (await acore.execute_request(_req())).close()
        await (await acore.execute_request(_req())).close()
        assert getattr(abearer, "next", None) is None
        seen = at.seen
        calls = acred.calls

    assert calls == 1
    assert [r.headers.get("Authorization") for r in seen] == ["Bearer tok-1", "Bearer tok-1"]


# --------------------------------------------------------------------------- #
# merge_config / merge_async_config also wire auth dispatch                   #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_merge_config_wires_auth_dispatch_when_no_static_auth(mode: str) -> None:
    defaults = ServiceDefaults(base_url=_BASE)
    reply = (200, _JSON, b"{}")
    if mode == "sync":
        t = _FakeSyncTransport(reply)
        kwargs = merge_config(defaults, transport=t)
        core = ServiceCore(
            **kwargs,
            auth=AuthDescriptor.of(AuthRequirement("apikey")),
            auth_registry=_sync_registry(),
        )
        core.execute_request(_req()).close()
        seen = t.seen
    else:
        at = _FakeAsyncTransport(reply)
        akwargs = merge_async_config(defaults, transport=at)
        acore = AsyncServiceCore(
            **akwargs,
            auth=AuthDescriptor.of(AuthRequirement("apikey")),
            auth_registry=_async_registry(),
        )
        await (await acore.execute_request(_req())).close()
        seen = at.seen

    assert seen[0].headers.get("X-Api-Key") == "k-client"


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_merge_config_static_auth_falls_back_and_honors_overrides(mode: str) -> None:
    defaults = ServiceDefaults(base_url=_BASE)
    reply = (200, _JSON, b"{}")
    if mode == "sync":
        t = _FakeSyncTransport(reply)
        static = KeyCredentialPolicy(KeyCredential("k-static"), "X-Static-Key")
        kwargs = merge_config(defaults, transport=t, auth=static)
        core = ServiceCore(**kwargs, auth_registry=_sync_registry())
        core.execute(_op(), OperationInput()).close()
        core.execute(
            _op(auth=AuthDescriptor.of(AuthRequirement("opkey"))), OperationInput()
        ).close()
        core.execute(
            _op(),
            OperationInput(),
            auth=KeyCredentialPolicy(KeyCredential("k-call"), "X-Call-Key"),
        ).close()
        assert getattr(static, "next", None) is None
        seen = t.seen
    else:
        at = _FakeAsyncTransport(reply)
        astatic = _AsyncKeyPolicy("X-Static-Key", "k-static")
        akwargs = merge_async_config(defaults, transport=at, auth=astatic)
        acore = AsyncServiceCore(**akwargs, auth_registry=_async_registry())
        await (await acore.execute(_op(), OperationInput())).close()
        await (
            await acore.execute(
                _op(auth=AuthDescriptor.of(AuthRequirement("opkey"))), OperationInput()
            )
        ).close()
        await (
            await acore.execute(
                _op(), OperationInput(), auth=_AsyncKeyPolicy("X-Call-Key", "k-call")
            )
        ).close()
        assert getattr(astatic, "next", None) is None
        seen = at.seen

    assert seen[0].headers.get("X-Static-Key") == "k-static"
    assert seen[1].headers.get("X-Op-Key") == "k-op"
    assert "X-Static-Key" not in seen[1].headers
    assert seen[2].headers.get("X-Call-Key") == "k-call"
    assert "X-Static-Key" not in seen[2].headers


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_wrong_color_auth_policy_raises_type_error(mode: str) -> None:
    reply = (200, _JSON, b"{}")
    if mode == "sync":
        t = _FakeSyncTransport(reply)
        wrong_async = _AsyncKeyPolicy("X-Key", "v")
        core = ServiceCore(
            base_url=_BASE,
            transport=t,
            auth_registry=AuthRegistry((AuthScheme("bad", wrong_async),)),  # type: ignore[arg-type]
        )
        with pytest.raises(TypeError, match="AuthDescriptor or Policy"):
            core.execute(_op(), OperationInput(), auth=wrong_async)  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="must be a Policy"):
            core.execute(
                _op(auth=AuthDescriptor.of(AuthRequirement("bad"))),
                OperationInput(),
            )
    else:
        at = _FakeAsyncTransport(reply)
        wrong_sync = KeyCredentialPolicy(KeyCredential("v"), "X-Key")
        acore = AsyncServiceCore(
            base_url=_BASE,
            transport=at,
            auth_registry=AuthRegistry((AuthScheme("bad", wrong_sync),)),  # type: ignore[arg-type]
        )
        with pytest.raises(TypeError, match="AuthDescriptor or AsyncPolicy"):
            await acore.execute(  # type: ignore[call-overload]
                _op(), OperationInput(), auth=wrong_sync
            )
        with pytest.raises(TypeError, match="must be an AsyncPolicy"):
            await acore.execute(
                _op(auth=AuthDescriptor.of(AuthRequirement("bad"))),
                OperationInput(),
            )


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_concurrent_calls_share_bearer_cache_without_racing_next(mode: str) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    cache = InMemoryTokenCache()
    reply = (200, _JSON, b"{}")
    if mode == "sync":
        t = _FakeSyncTransport(reply)
        cred = _CountingCred()
        bearer = BearerTokenPolicy(cred, "scope-c", cache=cache)
        core = ServiceCore(
            base_url=_BASE,
            transport=t,
            auth=AuthDescriptor.of(AuthRequirement("bearer")),
            auth_registry=AuthRegistry((AuthScheme("bearer", bearer),)),
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            for resp in pool.map(lambda _: core.execute_request(_req()), range(16)):
                resp.close()
        assert getattr(bearer, "next", None) is None
        seen, calls = t.seen, cred.calls
    else:
        at = _FakeAsyncTransport(reply)
        acred = _AsyncCountingCred()
        abearer = AsyncBearerTokenPolicy(acred, "scope-c", cache=cache)
        acore = AsyncServiceCore(
            base_url=_BASE,
            transport=at,
            auth=AuthDescriptor.of(AuthRequirement("bearer")),
            auth_registry=AuthRegistry((AuthScheme("bearer", abearer),)),
        )
        responses = await asyncio.gather(*(acore.execute_request(_req()) for _ in range(16)))
        for aresp in responses:
            await aresp.close()
        assert getattr(abearer, "next", None) is None
        seen, calls = at.seen, acred.calls

    assert calls == 1
    assert len(seen) == 16
    assert all(r.headers.get("Authorization") == "Bearer tok-1" for r in seen)
