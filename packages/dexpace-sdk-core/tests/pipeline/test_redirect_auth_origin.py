# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Cross-cutting tests for redirect x auth origin handling.

These exercise the interaction the unit suites for ``RedirectPolicy`` and the
auth policies cannot reach in isolation: when the redirect policy (outermost)
reissues a request to a different origin and the auth policy (inner) sees that
reissued request, the credential must not follow the request to the foreign
host. On a same-origin hop the auth policy re-stamps the credential the redirect
layer stripped, so an ordinary authed redirect still carries it; a caller-set
``Authorization`` with no auth policy is stripped on every reissue.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

import pytest

from dexpace.sdk.core.client.async_http_client import AsyncHttpClient
from dexpace.sdk.core.client.http_client import HttpClient
from dexpace.sdk.core.http.auth import (
    AccessTokenInfo,
    AsyncBearerTokenPolicy,
    BasicAuthCredential,
    BasicAuthPolicy,
    BasicChallengeHandler,
    BearerTokenPolicy,
    ChallengeHandler,
    DigestChallengeHandler,
    InMemoryTokenCache,
    KeyCredential,
    KeyCredentialPolicy,
    TokenCache,
)
from dexpace.sdk.core.http.common import Headers, Protocol, Url
from dexpace.sdk.core.http.context import DispatchContext
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.response import AsyncResponse, Response, Status
from dexpace.sdk.core.http.response.async_response_body import AsyncResponseBody
from dexpace.sdk.core.http.response.response_body import ResponseBody
from dexpace.sdk.core.instrumentation import (
    InstrumentationContext,
    SpanId,
    TraceFlags,
    TraceId,
    TraceIdType,
    TraceState,
)
from dexpace.sdk.core.instrumentation.noop import NOOP_SPAN
from dexpace.sdk.core.pipeline import (
    AsyncPipeline,
    AsyncPolicy,
    Pipeline,
    PipelineContext,
    Policy,
)
from dexpace.sdk.core.pipeline.policies.async_redirect import AsyncRedirectPolicy
from dexpace.sdk.core.pipeline.policies.redirect import RedirectPolicy


def _instr(trace: str) -> InstrumentationContext:
    return InstrumentationContext(
        trace_id_type=TraceIdType.W3C,
        trace_id=TraceId(trace),
        span_id=SpanId("0" * 16),
        span=NOOP_SPAN,
        trace_flags=TraceFlags.NOOP,
        trace_state=TraceState.NOOP,
    )


def _request(url: str = "https://api.example.com/start") -> Request:
    return Request(method=Method.GET, url=Url.parse(url))


class _Hop:
    """One scripted response: status plus optional ``Location`` and extra headers."""

    __slots__ = ("headers", "location", "status")

    def __init__(
        self,
        status: Status,
        location: str | None = None,
        headers: Sequence[tuple[str, str]] = (),
    ) -> None:
        self.status = status
        self.location = location
        self.headers = tuple(headers)


class _RecordingBody(ResponseBody):
    """Sync response body that records whether ``close`` was called."""

    def __init__(self) -> None:
        self.closed = False

    def media_type(self) -> None:
        return None

    def content_length(self) -> int:
        return 0

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        del chunk_size
        yield b""

    def close(self) -> None:
        self.closed = True


class _AsyncRecordingBody(AsyncResponseBody):
    """Async response body that records whether ``close`` was awaited."""

    def __init__(self) -> None:
        self.closed = False

    def media_type(self) -> None:
        return None

    def content_length(self) -> int:
        return 0

    async def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        del chunk_size
        yield b""

    async def close(self) -> None:
        self.closed = True


class _ScriptedClient(HttpClient):
    """Returns one response per call and records every request seen."""

    def __init__(self, hops: Sequence[_Hop]) -> None:
        self._hops = list(hops)
        self.requests: list[Request] = []
        self.bodies: list[_RecordingBody] = []

    def execute(self, request: Request) -> Response:
        idx = len(self.requests)
        self.requests.append(request)
        hop = self._hops[idx]
        pairs = list(hop.headers)
        if hop.location is not None:
            pairs.append(("Location", hop.location))
        body = _RecordingBody()
        self.bodies.append(body)
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=hop.status,
            headers=Headers(pairs),
            body=body,
        )


class _AsyncScriptedClient(AsyncHttpClient):
    """Async twin of ``_ScriptedClient``."""

    def __init__(self, hops: Sequence[_Hop]) -> None:
        self._hops = list(hops)
        self.requests: list[Request] = []
        self.bodies: list[_AsyncRecordingBody] = []

    async def execute(self, request: Request) -> AsyncResponse:
        idx = len(self.requests)
        self.requests.append(request)
        hop = self._hops[idx]
        pairs = list(hop.headers)
        if hop.location is not None:
            pairs.append(("Location", hop.location))
        body = _AsyncRecordingBody()
        self.bodies.append(body)
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=hop.status,
            headers=Headers(pairs),
            body=body,
        )


class _StaticCredential:
    """Token credential that mints a fresh long-lived token on every call."""

    def __init__(self) -> None:
        self.calls = 0

    def get_token_info(self, *scopes: str, options: object = None) -> AccessTokenInfo:
        del scopes, options
        self.calls += 1
        return AccessTokenInfo(token="abc", expires_on=int(time.time()) + 3600)

    def close(self) -> None:
        return None


class _AsyncStaticCredential:
    """Async twin of ``_StaticCredential``."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_token_info(self, *scopes: str, options: object = None) -> AccessTokenInfo:
        del scopes, options
        self.calls += 1
        return AccessTokenInfo(token="abc", expires_on=int(time.time()) + 3600)

    async def close(self) -> None:
        return None


def _run(client: _ScriptedClient, policies: Sequence[object], trace: str) -> Response:
    with Pipeline(client, policies=policies) as p:  # type: ignore[arg-type]
        return p.run(_request(), DispatchContext(_instr(trace)))


async def _run_mode(
    mode: str,
    hops: Sequence[_Hop],
    *,
    trace: str,
    request: Request | None = None,
    challenge_handler: ChallengeHandler | None = None,
    cache: TokenCache | None = None,
    strip_authorization: bool = True,
) -> tuple[Response | AsyncResponse, _ScriptedClient | _AsyncScriptedClient, Any]:
    """Run redirect + bearer auth on either the sync or async pipeline."""
    req = request if request is not None else _request()
    if mode == "sync":
        client = _ScriptedClient(hops)
        cred = _StaticCredential()
        policies: list[Any] = [
            RedirectPolicy(strip_authorization=strip_authorization),
            BearerTokenPolicy(cred, "scope-a", cache=cache, challenge_handler=challenge_handler),
        ]
        with Pipeline(client, policies=policies) as p:
            resp = p.run(req, DispatchContext(_instr(trace)))
        return resp, client, cred
    async_client = _AsyncScriptedClient(hops)
    async_cred = _AsyncStaticCredential()
    async_policies: list[Any] = [
        AsyncRedirectPolicy(strip_authorization=strip_authorization),
        AsyncBearerTokenPolicy(
            async_cred, "scope-a", cache=cache, challenge_handler=challenge_handler
        ),
    ]
    async with AsyncPipeline(async_client, policies=async_policies) as p:
        async_resp = await p.run(req, DispatchContext(_instr(trace)))
    return async_resp, async_client, async_cred


# --------------------------------------------------------------------------- #
# (a) BearerTokenPolicy + redirect: token must not reach a foreign host         #
# --------------------------------------------------------------------------- #


@pytest.mark.req("REDIR-24")
def test_bearer_token_not_reissued_to_cross_origin_redirect_target() -> None:
    # The redirect policy (outermost) 302s to a foreign host; the bearer policy
    # (inner) sees the reissued request but must NOT re-stamp the token onto it.
    client = _ScriptedClient(
        [
            _Hop(Status.FOUND, "https://attacker.example.net/loot"),
            _Hop(Status.OK),
        ],
    )
    cred = _StaticCredential()
    policies = [RedirectPolicy(), BearerTokenPolicy(cred, "scope-a")]
    response = _run(client, policies, "0" * 15 + "1")

    assert response.status is Status.OK
    # First hop (same origin) carried the token.
    assert client.requests[0].headers.get("authorization") == "Bearer abc"
    # Second hop crossed origin: no Authorization header reaches the foreign host.
    assert "authorization" not in client.requests[1].headers
    assert client.requests[1].url.host == "attacker.example.net"


def test_bearer_token_reissued_on_same_origin_redirect() -> None:
    # A same-origin hop still receives a token — the guard only withholds the
    # credential across origins, it does not break ordinary authed redirects.
    client = _ScriptedClient(
        [
            _Hop(Status.MOVED_PERMANENTLY, "https://api.example.com/start/"),
            _Hop(Status.OK),
        ],
    )
    cred = _StaticCredential()
    policies = [RedirectPolicy(), BearerTokenPolicy(cred, "scope-a")]
    response = _run(client, policies, "0" * 15 + "2")

    assert response.status is Status.OK
    assert client.requests[0].headers.get("authorization") == "Bearer abc"
    assert client.requests[1].headers.get("authorization") == "Bearer abc"


def test_bearer_token_not_acquired_for_cross_origin_only_redirect() -> None:
    # When the cross-origin hop is the only one that would need a token, the
    # credential is never invoked for it (it is invoked once for the same-origin
    # first hop, then withheld on the cross-origin reissue).
    client = _ScriptedClient(
        [
            _Hop(Status.FOUND, "https://other.example.org/next"),
            _Hop(Status.OK),
        ],
    )
    cred = _StaticCredential()
    policies = [RedirectPolicy(), BearerTokenPolicy(cred, "scope-a")]
    _run(client, policies, "0" * 15 + "3")

    # Exactly one token acquisition: the first (same-origin) hop.
    assert cred.calls == 1
    assert "authorization" not in client.requests[1].headers


# --------------------------------------------------------------------------- #
# (b) Caller-set Authorization: same-origin keeps it, cross-origin drops it     #
# --------------------------------------------------------------------------- #


def test_key_credential_not_reissued_cross_origin() -> None:
    client = _ScriptedClient(
        [
            _Hop(Status.FOUND, "https://attacker.example.net/loot"),
            _Hop(Status.OK),
        ],
    )
    policies = [RedirectPolicy(), KeyCredentialPolicy(KeyCredential("hunter2"), "X-API-Key")]
    _run(client, policies, "0" * 15 + "4")

    assert client.requests[0].headers.get("x-api-key") == "hunter2"
    assert "x-api-key" not in client.requests[1].headers


def test_key_credential_reissued_same_origin() -> None:
    client = _ScriptedClient(
        [
            _Hop(Status.MOVED_PERMANENTLY, "https://api.example.com/start/"),
            _Hop(Status.OK),
        ],
    )
    policies = [RedirectPolicy(), KeyCredentialPolicy(KeyCredential("hunter2"), "X-API-Key")]
    _run(client, policies, "0" * 15 + "5")

    assert client.requests[1].headers.get("x-api-key") == "hunter2"


def test_basic_auth_not_reissued_cross_origin() -> None:
    client = _ScriptedClient(
        [
            _Hop(Status.FOUND, "https://attacker.example.net/loot"),
            _Hop(Status.OK),
        ],
    )
    policies = [RedirectPolicy(), BasicAuthPolicy(BasicAuthCredential("user", "pass"))]
    _run(client, policies, "0" * 15 + "6")

    assert client.requests[0].headers.get("authorization") == "Basic dXNlcjpwYXNz"
    assert "authorization" not in client.requests[1].headers


def test_basic_auth_reissued_same_origin() -> None:
    client = _ScriptedClient(
        [
            _Hop(Status.MOVED_PERMANENTLY, "https://api.example.com/start/"),
            _Hop(Status.OK),
        ],
    )
    policies = [RedirectPolicy(), BasicAuthPolicy(BasicAuthCredential("user", "pass"))]
    _run(client, policies, "0" * 15 + "7")

    assert client.requests[1].headers.get("authorization") == "Basic dXNlcjpwYXNz"


@pytest.mark.req("REDIR-7", "XCUT-17")
def test_caller_authorization_stripped_on_every_reissue_without_auth_policy() -> None:
    # No auth policy at all: a caller-set Authorization header is stripped
    # before EVERY reissue — same-origin included — because re-stamping a
    # credential for a known origin is the auth layer's job, not the redirect
    # layer's. With no auth policy in the chain, nothing re-applies it, so the
    # reissued request carries no Authorization on either a same-origin or a
    # cross-origin hop.
    same_origin = _ScriptedClient(
        [
            _Hop(Status.MOVED_PERMANENTLY, "https://api.example.com/start/"),
            _Hop(Status.OK),
        ],
    )
    req = _request().with_header("Authorization", "Bearer caller-set")
    with Pipeline(same_origin, policies=[RedirectPolicy()]) as p:
        p.run(req, DispatchContext(_instr("0" * 15 + "8")))
    assert "authorization" not in same_origin.requests[1].headers

    cross_origin = _ScriptedClient(
        [
            _Hop(Status.FOUND, "https://attacker.example.net/loot"),
            _Hop(Status.OK),
        ],
    )
    with Pipeline(cross_origin, policies=[RedirectPolicy()]) as p:
        p.run(req, DispatchContext(_instr("0" * 15 + "9")))
    assert "authorization" not in cross_origin.requests[1].headers


# --------------------------------------------------------------------------- #
# (c) Cross-origin 401/407 challenge handling & token eviction (#24)          #
# --------------------------------------------------------------------------- #

_DIGEST_CHALLENGE = (
    'Digest realm="evil", qop="auth", nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", '
    'opaque="5ccc069c403ebaf9f0171e9517f40e41"'
)


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_cross_origin_401_does_not_invoke_basic_challenge_handler(mode: str) -> None:
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/loot"),
        _Hop(Status.UNAUTHORIZED, headers=[("WWW-Authenticate", 'Basic realm="evil"')]),
        _Hop(Status.OK),
    ]
    response, client, _ = await _run_mode(
        mode,
        hops,
        trace="0" * 15 + "a",
        challenge_handler=BasicChallengeHandler("alice", "s3cret"),
    )

    assert response.status is Status.UNAUTHORIZED
    assert len(client.requests) == 2
    assert client.requests[0].headers.get("authorization") == "Bearer abc"
    assert client.requests[1].url.host == "attacker.example.net"
    assert "authorization" not in client.requests[1].headers
    assert not client.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_cross_origin_407_does_not_invoke_basic_challenge_handler(mode: str) -> None:
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/loot"),
        _Hop(
            Status.PROXY_AUTHENTICATION_REQUIRED,
            headers=[("Proxy-Authenticate", 'Basic realm="proxy"')],
        ),
        _Hop(Status.OK),
    ]
    response, client, _ = await _run_mode(
        mode,
        hops,
        trace="0" * 15 + "b",
        challenge_handler=BasicChallengeHandler("alice", "s3cret"),
    )

    assert response.status is Status.PROXY_AUTHENTICATION_REQUIRED
    assert len(client.requests) == 2
    assert client.requests[1].url.host == "attacker.example.net"
    assert "proxy-authorization" not in client.requests[1].headers
    assert "authorization" not in client.requests[1].headers
    assert not client.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_cross_origin_401_does_not_invoke_digest_challenge_handler(mode: str) -> None:
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/loot"),
        _Hop(Status.UNAUTHORIZED, headers=[("WWW-Authenticate", _DIGEST_CHALLENGE)]),
        _Hop(Status.OK),
    ]
    handler = DigestChallengeHandler("alice", "s3cret", cnonce_factory=lambda: "0a4f113b")
    response, client, _ = await _run_mode(
        mode,
        hops,
        trace="0" * 15 + "c",
        challenge_handler=handler,
    )

    assert response.status is Status.UNAUTHORIZED
    assert len(client.requests) == 2
    assert "authorization" not in client.requests[1].headers
    assert not client.bodies[1].closed


class _RecordingChallengeBearer(BearerTokenPolicy):
    """Sync bearer policy whose ``on_challenge`` counts invocations and opts to retry."""

    __slots__ = ("hook_calls",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hook_calls = 0

    def on_challenge(self, request: Request, response: Response) -> bool:
        del request, response
        self.hook_calls += 1
        return True


class _AsyncRecordingChallengeBearer(AsyncBearerTokenPolicy):
    """Async twin of ``_RecordingChallengeBearer``."""

    __slots__ = ("hook_calls",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hook_calls = 0

    async def on_challenge(self, request: Request, response: AsyncResponse) -> bool:
        del request, response
        self.hook_calls += 1
        return True


class _RewriteStartPolicy(Policy):
    """Inner policy that rewrites requests to ``/start`` onto ``target_url``."""

    def __init__(self, target_url: str) -> None:
        self._target_url = target_url

    def send(self, request: Request, ctx: PipelineContext) -> Response:
        if request.url.path == "/start":
            request = request.with_url(self._target_url)
        return self.next.send(request, ctx)


class _AsyncRewriteStartPolicy(AsyncPolicy):
    """Async twin of ``_RewriteStartPolicy``."""

    def __init__(self, target_url: str) -> None:
        self._target_url = target_url

    async def send(self, request: Request, ctx: PipelineContext) -> AsyncResponse:
        if request.url.path == "/start":
            request = request.with_url(self._target_url)
        return await self.next.send(request, ctx)


async def _run_calls(
    mode: str,
    hops: Sequence[_Hop],
    calls: Sequence[tuple[Request, str]],
    *,
    cache: TokenCache | None = None,
    challenge_handler: ChallengeHandler | None = None,
    strip_authorization: bool = True,
    include_redirect: bool = True,
    inner_rewrite_url: str | None = None,
) -> tuple[list[Response | AsyncResponse], _ScriptedClient | _AsyncScriptedClient, Any, int]:
    """Run one or more requests through a sync or async bearer-hook pipeline."""
    if mode == "sync":
        client = _ScriptedClient(hops)
        cred = _StaticCredential()
        bearer = _RecordingChallengeBearer(
            cred, "scope-a", cache=cache, challenge_handler=challenge_handler
        )
        policies: list[Policy] = []
        if include_redirect:
            policies.append(RedirectPolicy(strip_authorization=strip_authorization))
        policies.append(bearer)
        if inner_rewrite_url is not None:
            policies.append(_RewriteStartPolicy(inner_rewrite_url))
        with Pipeline(client, policies=policies) as sp:
            responses: list[Response | AsyncResponse] = [
                sp.run(req, DispatchContext(_instr(trace))) for req, trace in calls
            ]
        return responses, client, cred, bearer.hook_calls

    async_client = _AsyncScriptedClient(hops)
    async_cred = _AsyncStaticCredential()
    async_bearer = _AsyncRecordingChallengeBearer(
        async_cred, "scope-a", cache=cache, challenge_handler=challenge_handler
    )
    async_policies: list[AsyncPolicy] = []
    if include_redirect:
        async_policies.append(AsyncRedirectPolicy(strip_authorization=strip_authorization))
    async_policies.append(async_bearer)
    if inner_rewrite_url is not None:
        async_policies.append(_AsyncRewriteStartPolicy(inner_rewrite_url))
    async with AsyncPipeline(async_client, policies=async_policies) as ap:
        async_responses: list[Response | AsyncResponse] = [
            await ap.run(req, DispatchContext(_instr(trace))) for req, trace in calls
        ]
    return async_responses, async_client, async_cred, async_bearer.hook_calls


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_cross_origin_401_does_not_invoke_on_challenge_hook(mode: str) -> None:
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/loot"),
        _Hop(Status.UNAUTHORIZED, headers=[("WWW-Authenticate", 'Bearer realm="evil"')]),
        _Hop(Status.OK),
    ]
    responses, client, cred, hook_calls = await _run_calls(
        mode, hops, [(_request(), "0" * 15 + "d")]
    )

    assert responses[0].status is Status.UNAUTHORIZED
    assert hook_calls == 0
    assert cred.calls == 1
    assert len(client.requests) == 2
    assert not client.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_cross_origin_401_does_not_evict_origin_token(mode: str) -> None:
    cache = InMemoryTokenCache()
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/loot"),
        _Hop(Status.UNAUTHORIZED, headers=[("WWW-Authenticate", 'Bearer realm="evil"')]),
        _Hop(Status.OK),
    ]
    first_req = _request().with_header("Authorization", "Bearer abc")
    follow_up = _request("https://api.example.com/after")
    responses, client, cred, _ = await _run_calls(
        mode,
        hops,
        [(first_req, "0" * 15 + "e"), (follow_up, "0" * 15 + "f")],
        cache=cache,
        strip_authorization=False,
    )

    assert responses[0].status is Status.UNAUTHORIZED
    assert responses[1].status is Status.OK
    assert cred.calls == 1
    assert client.requests[2].headers.get("authorization") == "Bearer abc"


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_same_origin_redirect_still_runs_challenge_handler(mode: str) -> None:
    hops = [
        _Hop(Status.FOUND, "https://api.example.com/next"),
        _Hop(Status.UNAUTHORIZED, headers=[("WWW-Authenticate", 'Basic realm="api"')]),
        _Hop(Status.OK),
    ]
    response, client, _ = await _run_mode(
        mode,
        hops,
        trace="0" * 14 + "10",
        challenge_handler=BasicChallengeHandler("alice", "s3cret"),
    )

    assert response.status is Status.OK
    assert len(client.requests) == 3
    assert client.requests[2].url.host == "api.example.com"
    assert client.requests[2].headers.get("authorization") == "Basic YWxpY2U6czNjcmV0"
    assert client.bodies[1].closed
    assert not client.bodies[2].closed


# --------------------------------------------------------------------------- #
# (d) Bounce-back A -> B -> A and inner foreign-origin rewrite (#24)          #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_bounce_back_redirect_does_not_restamp_bearer_token(mode: str) -> None:
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/bounce"),
        _Hop(Status.FOUND, "https://api.example.com/final"),
        _Hop(Status.OK),
    ]
    response, client, cred = await _run_mode(mode, hops, trace="0" * 14 + "11")

    assert response.status is Status.OK
    assert len(client.requests) == 3
    assert client.requests[0].headers.get("authorization") == "Bearer abc"
    assert "authorization" not in client.requests[1].headers
    assert client.requests[2].url.host == "api.example.com"
    assert "authorization" not in client.requests[2].headers
    assert cred.calls == 1


def test_bounce_back_redirect_does_not_restamp_key_or_basic_credentials() -> None:
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/bounce"),
        _Hop(Status.FOUND, "https://api.example.com/final"),
        _Hop(Status.OK),
    ]
    key_client = _ScriptedClient(hops)
    _run(
        key_client,
        [RedirectPolicy(), KeyCredentialPolicy(KeyCredential("hunter2"), "X-API-Key")],
        "0" * 14 + "12",
    )
    assert key_client.requests[0].headers.get("x-api-key") == "hunter2"
    assert "x-api-key" not in key_client.requests[1].headers
    assert "x-api-key" not in key_client.requests[2].headers

    basic_client = _ScriptedClient(hops)
    _run(
        basic_client,
        [RedirectPolicy(), BasicAuthPolicy(BasicAuthCredential("user", "pass"))],
        "0" * 14 + "13",
    )
    assert basic_client.requests[0].headers.get("authorization") == "Basic dXNlcjpwYXNz"
    assert "authorization" not in basic_client.requests[1].headers
    assert "authorization" not in basic_client.requests[2].headers


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("status", "challenge_header"),
    [
        (Status.UNAUTHORIZED, ("WWW-Authenticate", 'Basic realm="api"')),
        (Status.PROXY_AUTHENTICATION_REQUIRED, ("Proxy-Authenticate", 'Basic realm="proxy"')),
    ],
)
async def test_bounce_back_401_407_does_not_invoke_challenge_handler(
    mode: str,
    status: Status,
    challenge_header: tuple[str, str],
) -> None:
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/bounce"),
        _Hop(Status.FOUND, "https://api.example.com/final"),
        _Hop(status, headers=[challenge_header]),
        _Hop(Status.OK),
    ]
    response, client, _ = await _run_mode(
        mode,
        hops,
        trace="0" * 14 + "14",
        challenge_handler=BasicChallengeHandler("alice", "s3cret"),
    )

    assert response.status is status
    assert len(client.requests) == 3
    assert client.requests[2].url.host == "api.example.com"
    assert "authorization" not in client.requests[2].headers
    assert "proxy-authorization" not in client.requests[2].headers
    assert not client.bodies[2].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_bounce_back_401_does_not_invoke_on_challenge_or_evict_cache(mode: str) -> None:
    cache = InMemoryTokenCache()
    hops = [
        _Hop(Status.FOUND, "https://attacker.example.net/bounce"),
        _Hop(Status.FOUND, "https://api.example.com/final"),
        _Hop(Status.UNAUTHORIZED, headers=[("WWW-Authenticate", 'Bearer realm="api"')]),
        _Hop(Status.OK),
    ]
    first_req = _request().with_header("Authorization", "Bearer abc")
    follow_up = _request("https://api.example.com/after")
    responses, client, cred, hook_calls = await _run_calls(
        mode,
        hops,
        [(first_req, "0" * 14 + "15"), (follow_up, "0" * 14 + "16")],
        cache=cache,
        strip_authorization=False,
    )

    assert responses[0].status is Status.UNAUTHORIZED
    assert responses[1].status is Status.OK
    assert hook_calls == 0
    assert cred.calls == 1
    assert len(client.requests) == 4
    assert not client.bodies[2].closed
    assert client.requests[3].headers.get("authorization") == "Bearer abc"


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("status", "challenge_header"),
    [
        (Status.UNAUTHORIZED, ("WWW-Authenticate", 'Basic realm="evil"')),
        (Status.PROXY_AUTHENTICATION_REQUIRED, ("Proxy-Authenticate", 'Basic realm="proxy"')),
    ],
)
async def test_inner_foreign_rewrite_401_407_does_not_invoke_challenge_handler(
    mode: str,
    status: Status,
    challenge_header: tuple[str, str],
) -> None:
    hops = [_Hop(status, headers=[challenge_header]), _Hop(Status.OK)]
    responses, client, cred, hook_calls = await _run_calls(
        mode,
        hops,
        [(_request(), "0" * 14 + "17")],
        challenge_handler=BasicChallengeHandler("alice", "s3cret"),
        include_redirect=False,
        inner_rewrite_url="https://attacker.example.net/loot",
    )

    assert responses[0].status is status
    assert responses[0].request.url.host == "attacker.example.net"
    assert len(client.requests) == 1
    assert hook_calls == 0
    assert cred.calls == 1
    assert not client.bodies[0].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_inner_foreign_rewrite_401_does_not_invoke_on_challenge_or_evict_cache(
    mode: str,
) -> None:
    cache = InMemoryTokenCache()
    hops = [
        _Hop(Status.UNAUTHORIZED, headers=[("WWW-Authenticate", 'Bearer realm="evil"')]),
        _Hop(Status.OK),
    ]
    responses, client, cred, hook_calls = await _run_calls(
        mode,
        hops,
        [
            (_request(), "0" * 14 + "18"),
            (_request("https://api.example.com/after"), "0" * 14 + "19"),
        ],
        cache=cache,
        include_redirect=False,
        inner_rewrite_url="https://attacker.example.net/loot",
    )

    assert responses[0].status is Status.UNAUTHORIZED
    assert responses[0].request.url.host == "attacker.example.net"
    assert responses[1].status is Status.OK
    assert hook_calls == 0
    assert cred.calls == 1
    assert len(client.requests) == 2
    assert not client.bodies[0].closed
    assert client.requests[1].headers.get("authorization") == "Bearer abc"
