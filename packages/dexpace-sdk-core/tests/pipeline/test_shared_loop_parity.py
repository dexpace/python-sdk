# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Sync/async behaviour parity tests for the three shared sans-I/O loops.

Drives `Pipeline` and `AsyncPipeline` through a small parametrised harness to
verify identical semantics across retry, redirect, and 401/407 auth exchange,
including Trap #2 cleanup guarantees when `response.close()` fails alongside a
primary error or cancellation.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import random
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import pytest

from dexpace.sdk.core.client.async_http_client import AsyncHttpClient
from dexpace.sdk.core.client.http_client import HttpClient
from dexpace.sdk.core.errors import (
    ClientAuthenticationError,
    RequestCancelledError,
    SdkError,
    ServiceRequestError,
)
from dexpace.sdk.core.http.auth import (
    AccessTokenInfo,
    AsyncBearerTokenPolicy,
    BasicChallengeHandler,
    BearerTokenPolicy,
    ChallengeHandler,
    InMemoryTokenCache,
    TokenRequestOptions,
)
from dexpace.sdk.core.http.common import Headers, Protocol, Url
from dexpace.sdk.core.http.context import DispatchContext
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.request.request_body import RequestBody
from dexpace.sdk.core.http.response import AsyncResponse, Response, Status
from dexpace.sdk.core.http.response.async_response_body import AsyncResponseBody
from dexpace.sdk.core.http.response.response_body import ResponseBody
from dexpace.sdk.core.instrumentation import (
    HttpTracer,
    InstrumentationContext,
    SpanId,
    TraceFlags,
    TraceId,
    TraceIdType,
    TraceState,
)
from dexpace.sdk.core.instrumentation.noop import NOOP_SPAN
from dexpace.sdk.core.pipeline import AsyncPipeline, AsyncPolicy, Pipeline, PipelineContext, Policy
from dexpace.sdk.core.pipeline.policies import (
    AsyncRedirectPolicy,
    AsyncRetryPolicy,
    RedirectPolicy,
    RetryPolicy,
)
from dexpace.sdk.core.pipeline.policies.redirect import RedirectCondition
from dexpace.sdk.core.util.clock import CancellationToken

from ..conftest import FakeClock

type _Mode = Literal["sync", "async"]
_TRACE_SEQ = itertools.count(1)


# --------------------------------------------------------------------------- #
# Shared sync/async test harness                                              #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _ResponseSpec:
    """Scripted HTTP response returned by the harness transport."""

    status: Status
    headers: tuple[tuple[str, str], ...] = ()
    close_error: Exception | None = None


class _TrackingBody(ResponseBody):
    """Sync response body tracking closure and optional close failures."""

    def __init__(self, close_error: Exception | None = None) -> None:
        self.closed = False
        self.close_attempts = 0
        self._close_error = close_error

    def media_type(self) -> None:
        return None

    def content_length(self) -> int:
        return 0

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        del chunk_size
        yield b""

    def close(self) -> None:
        self.close_attempts += 1
        if self._close_error is not None:
            raise self._close_error
        self.closed = True


class _AsyncTrackingBody(AsyncResponseBody):
    """Async response body tracking closure and optional close failures."""

    def __init__(self, close_error: Exception | None = None) -> None:
        self.closed = False
        self.close_attempts = 0
        self._close_error = close_error

    def media_type(self) -> None:
        return None

    def content_length(self) -> int:
        return 0

    async def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        del chunk_size
        yield b""

    async def close(self) -> None:
        self.close_attempts += 1
        if self._close_error is not None:
            raise self._close_error
        self.closed = True


class _ScriptedTransport(HttpClient):
    """Sync transport replaying scripted `_ResponseSpec`s or exceptions."""

    def __init__(
        self,
        steps: Sequence[_ResponseSpec | BaseException],
        *,
        on_send: Callable[[Request], None] | None = None,
    ) -> None:
        self._steps = list(steps)
        self._on_send = on_send
        self.requests: list[Request] = []
        self.bodies: list[_TrackingBody] = []

    def execute(self, request: Request) -> Response:
        if self._on_send is not None:
            self._on_send(request)
        step = self._steps[len(self.requests)]
        self.requests.append(request)
        if isinstance(step, BaseException):
            raise step
        body = _TrackingBody(close_error=step.close_error)
        self.bodies.append(body)
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=step.status,
            headers=Headers(step.headers),
            body=body,
        )


class _AsyncScriptedTransport(AsyncHttpClient):
    """Async twin of `_ScriptedTransport`."""

    def __init__(
        self,
        steps: Sequence[_ResponseSpec | BaseException],
        *,
        on_send: Callable[[Request], None] | None = None,
    ) -> None:
        self._steps = list(steps)
        self._on_send = on_send
        self.requests: list[Request] = []
        self.bodies: list[_AsyncTrackingBody] = []

    async def execute(self, request: Request) -> AsyncResponse:
        if self._on_send is not None:
            self._on_send(request)
        step = self._steps[len(self.requests)]
        self.requests.append(request)
        if isinstance(step, BaseException):
            raise step
        body = _AsyncTrackingBody(close_error=step.close_error)
        self.bodies.append(body)
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=step.status,
            headers=Headers(step.headers),
            body=body,
        )


class _ContextSpy(Policy):
    """Outer sync policy that captures `ctx.data` after downstream completes."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def send(self, request: Request, ctx: PipelineContext) -> Response:
        try:
            return self.next.send(request, ctx)
        finally:
            self.data = dict(ctx.data)


class _AsyncContextSpy(AsyncPolicy):
    """Async twin of `_ContextSpy`."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def send(self, request: Request, ctx: PipelineContext) -> AsyncResponse:
        try:
            return await self.next.send(request, ctx)
        finally:
            self.data = dict(ctx.data)


class _RecordingFakeClock(FakeClock):
    """`FakeClock` subclass recording every sleep duration requested."""

    __slots__ = ("sleeps",)

    def __init__(self, start: float = 0.0) -> None:
        super().__init__(start=start)
        self.sleeps: list[float] = []

    def sleep(self, duration: float) -> None:
        self.sleeps.append(duration)
        super().sleep(duration)


class _AsyncRecordingFakeClock:
    """Deterministic `AsyncClock` twin of `_RecordingFakeClock`."""

    __slots__ = ("_monotonic", "_wall", "sleeps")

    def __init__(self, start: float = 0.0) -> None:
        self._wall = start
        self._monotonic = start
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self._wall

    def monotonic(self) -> float:
        return self._monotonic

    async def sleep(self, duration: float) -> None:
        self.sleeps.append(duration)
        delta = max(0.0, duration)
        self._wall += delta
        self._monotonic += delta


class _BoomNowClock(FakeClock):
    """Sync clock whose `now()` raises during delay calculation."""

    def __init__(self, error: Exception) -> None:
        super().__init__(start=0.0)
        self._error = error

    def now(self) -> float:
        raise self._error


class _AsyncBoomNowClock(_AsyncRecordingFakeClock):
    """Async clock whose `now()` raises during delay calculation."""

    def __init__(self, error: Exception) -> None:
        super().__init__(start=0.0)
        self._error = error

    def now(self) -> float:
        raise self._error


class _RecordingHttpTracer(HttpTracer):
    """Records `attempt_started` and `request_url_resolved` callbacks."""

    def __init__(self, shared_log: list[tuple[str, object]] | None = None) -> None:
        self.events: list[tuple[str, object]] = shared_log if shared_log is not None else []

    def attempt_started(self, attempt: int) -> None:
        self.events.append(("attempt_started", attempt))

    def request_url_resolved(self, url: str) -> None:
        self.events.append(("resolved", url))


class _TracerFactory:
    """`HttpTracerFactory` returning a fixed `_RecordingHttpTracer`."""

    def __init__(self, tracer: HttpTracer) -> None:
        self._tracer = tracer

    def create(self) -> HttpTracer:
        return self._tracer


class _ScriptedCredential:
    """Sync `TokenCredential` replaying tokens or exceptions."""

    def __init__(self, steps: Sequence[str | BaseException], *, expires_on: int = 10_000) -> None:
        self._steps = list(steps)
        self._expires_on = expires_on
        self.calls = 0

    def get_token_info(
        self,
        *scopes: str,
        options: TokenRequestOptions | None = None,
    ) -> AccessTokenInfo:
        del scopes, options
        step = self._steps[self.calls]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        return AccessTokenInfo(token=step, expires_on=self._expires_on)

    def close(self) -> None:
        return None


class _AsyncScriptedCredential:
    """Async `AsyncTokenCredential` replaying tokens or exceptions."""

    def __init__(self, steps: Sequence[str | BaseException], *, expires_on: int = 10_000) -> None:
        self._steps = list(steps)
        self._expires_on = expires_on
        self.calls = 0

    async def get_token_info(
        self,
        *scopes: str,
        options: TokenRequestOptions | None = None,
    ) -> AccessTokenInfo:
        del scopes, options
        step = self._steps[self.calls]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        return AccessTokenInfo(token=step, expires_on=self._expires_on)

    async def close(self) -> None:
        return None


@dataclass(slots=True)
class _RunOutcome:
    """Aggregated outcome from driving a sync or async pipeline."""

    response: Response | AsyncResponse
    requests: list[Request]
    bodies: list[_TrackingBody] | list[_AsyncTrackingBody]
    ctx_data: dict[str, Any]


def _dispatch(tracer: HttpTracer | None = None) -> DispatchContext:
    """Build a `DispatchContext` with a fresh W3C trace id."""
    trace_id = f"{next(_TRACE_SEQ):032x}"
    kwargs: dict[str, Any] = {}
    if tracer is not None:
        kwargs["http_tracer_factory"] = _TracerFactory(tracer)
    instr = InstrumentationContext(
        trace_id_type=TraceIdType.W3C,
        trace_id=TraceId(trace_id),
        span_id=SpanId("0" * 15 + "1"),
        span=NOOP_SPAN,
        trace_flags=TraceFlags.NOOP,
        trace_state=TraceState.NOOP,
        **kwargs,
    )
    return DispatchContext(instr)


def _get(url: str = "https://example.com/resource") -> Request:
    """Build a GET request for `url`."""
    return Request(method=Method.GET, url=Url.parse(url))


def _make_transport(
    mode: _Mode,
    steps: Sequence[_ResponseSpec | BaseException],
    *,
    on_send: Callable[[Request], None] | None = None,
) -> _ScriptedTransport | _AsyncScriptedTransport:
    """Build a sync or async scripted transport matching `mode`."""
    if mode == "sync":
        return _ScriptedTransport(steps, on_send=on_send)
    return _AsyncScriptedTransport(steps, on_send=on_send)


async def _run_pipeline(
    mode: _Mode,
    transport: _ScriptedTransport | _AsyncScriptedTransport,
    policy: Policy | AsyncPolicy,
    request: Request,
    *,
    tracer: HttpTracer | None = None,
    options: dict[str, Any] | None = None,
) -> _RunOutcome:
    """Execute `request` through `Pipeline` or `AsyncPipeline` with a context spy."""
    opts = options or {}
    if mode == "sync":
        assert isinstance(transport, _ScriptedTransport)
        assert isinstance(policy, Policy)
        spy = _ContextSpy()
        with Pipeline(transport, policies=[spy, policy]) as pipe:
            resp: Response | AsyncResponse = pipe.run(request, _dispatch(tracer), **opts)
        return _RunOutcome(resp, transport.requests, transport.bodies, spy.data)
    assert isinstance(transport, _AsyncScriptedTransport)
    assert isinstance(policy, AsyncPolicy)
    async_spy = _AsyncContextSpy()
    async with AsyncPipeline(transport, policies=[async_spy, policy]) as pipe:
        resp = await pipe.run(request, _dispatch(tracer), **opts)
    return _RunOutcome(resp, transport.requests, transport.bodies, async_spy.data)


def _make_retry_policy(
    mode: _Mode,
    *,
    start: float = 0.0,
    seed: int = 42,
    **kwargs: Any,
) -> tuple[RetryPolicy | AsyncRetryPolicy, _RecordingFakeClock | _AsyncRecordingFakeClock]:
    """Build a sync or async retry policy paired with a deterministic recording clock."""
    rand = random.Random(seed)
    if mode == "sync":
        clock: _RecordingFakeClock | _AsyncRecordingFakeClock = _RecordingFakeClock(start=start)
        assert isinstance(clock, _RecordingFakeClock)
        return RetryPolicy(clock=clock, rand=rand, **kwargs), clock
    async_clock = _AsyncRecordingFakeClock(start=start)
    return AsyncRetryPolicy(clock=async_clock, rand=rand, **kwargs), async_clock


def _make_redirect_policy(mode: _Mode, **kwargs: Any) -> RedirectPolicy | AsyncRedirectPolicy:
    """Build a sync or async redirect policy matching `mode`."""
    if mode == "sync":
        return RedirectPolicy(**kwargs)
    return AsyncRedirectPolicy(**kwargs)


def _make_sync_bearer_policy(
    tokens: Sequence[str | BaseException],
    *,
    cache: InMemoryTokenCache | None = None,
    challenge_handler: ChallengeHandler | None = None,
    on_challenge_fn: Callable[[Request, Response | AsyncResponse], bool] | None = None,
) -> tuple[BearerTokenPolicy, _ScriptedCredential]:
    """Build a sync `BearerTokenPolicy` with an optional `on_challenge` hook."""
    cred = _ScriptedCredential(tokens)
    clock = _RecordingFakeClock(start=100.0)
    if on_challenge_fn is None:
        policy = BearerTokenPolicy(
            cred, "scope-a", cache=cache, clock=clock, challenge_handler=challenge_handler
        )
        return policy, cred

    hook = on_challenge_fn

    class _SyncSub(BearerTokenPolicy):
        def on_challenge(self, request: Request, response: Response) -> bool:
            return hook(request, response)

    return (
        _SyncSub(cred, "scope-a", cache=cache, clock=clock, challenge_handler=challenge_handler),
        cred,
    )


def _make_async_bearer_policy(
    tokens: Sequence[str | BaseException],
    *,
    cache: InMemoryTokenCache | None = None,
    challenge_handler: ChallengeHandler | None = None,
    on_challenge_fn: Callable[[Request, Response | AsyncResponse], bool] | None = None,
    async_on_challenge_fn: Callable[[Request, AsyncResponse], Any] | None = None,
) -> tuple[AsyncBearerTokenPolicy, _AsyncScriptedCredential]:
    """Build an `AsyncBearerTokenPolicy` with an optional sync or async hook."""
    cred = _AsyncScriptedCredential(tokens)
    clock = _AsyncRecordingFakeClock(start=100.0)
    if async_on_challenge_fn is not None:
        async_hook = async_on_challenge_fn

        class _AsyncSub(AsyncBearerTokenPolicy):
            async def on_challenge(self, request: Request, response: AsyncResponse) -> bool:
                return bool(await async_hook(request, response))

        policy: AsyncBearerTokenPolicy = _AsyncSub(
            cred, "scope-a", cache=cache, clock=clock, challenge_handler=challenge_handler
        )
    elif on_challenge_fn is not None:
        sync_hook = on_challenge_fn

        class _AsyncWrapSub(AsyncBearerTokenPolicy):
            async def on_challenge(self, request: Request, response: AsyncResponse) -> bool:
                return sync_hook(request, response)

        policy = _AsyncWrapSub(
            cred, "scope-a", cache=cache, clock=clock, challenge_handler=challenge_handler
        )
    else:
        policy = AsyncBearerTokenPolicy(
            cred, "scope-a", cache=cache, clock=clock, challenge_handler=challenge_handler
        )
    return policy, cred


def _make_bearer_policy(
    mode: _Mode,
    tokens: Sequence[str | BaseException],
    *,
    cache: InMemoryTokenCache | None = None,
    challenge_handler: ChallengeHandler | None = None,
    on_challenge_fn: Callable[[Request, Response | AsyncResponse], bool] | None = None,
    async_on_challenge_fn: Callable[[Request, AsyncResponse], Any] | None = None,
) -> tuple[
    BearerTokenPolicy | AsyncBearerTokenPolicy,
    _ScriptedCredential | _AsyncScriptedCredential,
]:
    """Build a sync or async bearer policy with optional `on_challenge` override."""
    if mode == "sync":
        return _make_sync_bearer_policy(
            tokens,
            cache=cache,
            challenge_handler=challenge_handler,
            on_challenge_fn=on_challenge_fn,
        )
    return _make_async_bearer_policy(
        tokens,
        cache=cache,
        challenge_handler=challenge_handler,
        on_challenge_fn=on_challenge_fn,
        async_on_challenge_fn=async_on_challenge_fn,
    )


# --------------------------------------------------------------------------- #
# 1. Default parity                                                           #
# --------------------------------------------------------------------------- #


def test_retry_policy_defaults_match_async_twin() -> None:
    """`RetryPolicy()` and `AsyncRetryPolicy().config` share identical defaults."""
    sync_cfg = RetryPolicy()
    async_cfg = AsyncRetryPolicy().config
    attrs = (
        "total_retries",
        "connect_retries",
        "read_retries",
        "status_retries",
        "backoff_factor",
        "backoff_max",
        "retry_mode",
        "timeout",
        "method_allowlist",
        "retry_on_status_codes",
        "respect_retry_after",
        "retry_after_max",
        "_full_jitter",
        "_jitter",
    )
    for attr in attrs:
        assert getattr(sync_cfg, attr) == getattr(async_cfg, attr), f"mismatch on {attr}"


def test_redirect_policy_defaults_match_async_twin() -> None:
    """`RedirectPolicy()` and `AsyncRedirectPolicy().config` share identical defaults."""
    sync_cfg = RedirectPolicy()
    async_cfg = AsyncRedirectPolicy().config
    attrs = (
        "max_hops",
        "follow_303",
        "allowed_methods",
        "strip_authorization",
        "allow_scheme_downgrade",
        "should_redirect",
    )
    for attr in attrs:
        assert getattr(sync_cfg, attr) == getattr(async_cfg, attr), f"mismatch on {attr}"


# --------------------------------------------------------------------------- #
# 2. Retry parity (sync + async)                                              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_retry_status_503_to_200_closes_intermediate_and_records_history(
    mode: _Mode,
) -> None:
    """503 -> 200 closes intermediate 503, keeps 200 open, and records retry state."""
    transport = _make_transport(
        mode,
        [_ResponseSpec(Status.SERVICE_UNAVAILABLE), _ResponseSpec(Status.OK)],
    )
    policy, _ = _make_retry_policy(mode)

    outcome = await _run_pipeline(mode, transport, policy, _get())
    assert outcome.response.status is Status.OK
    assert len(outcome.requests) == 2
    assert outcome.bodies[0].closed
    assert not outcome.bodies[1].closed
    assert outcome.ctx_data["retry_count"] == 1
    history = outcome.ctx_data["retry_history"]
    assert len(history) == 1
    assert history[0].response.status is Status.SERVICE_UNAVAILABLE


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("header_name", "header_value", "expected_delay"),
    [
        ("Retry-After", "7", 7.0),
        ("retry-after-ms", "2500", 2.5),
        ("x-ms-retry-after-ms", "1750", 1.75),
        ("X-RateLimit-Reset", "1010", 10.0 * random.Random(42).uniform(1.0, 1.2)),
    ],
)
async def test_retry_pacing_headers_parity(
    mode: _Mode,
    header_name: str,
    header_value: str,
    expected_delay: float,
) -> None:
    """All four server pacing headers sleep the exact same duration on sync and async."""
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(Status.TOO_MANY_REQUESTS, headers=((header_name, header_value),)),
            _ResponseSpec(Status.OK),
        ],
    )
    policy, clock = _make_retry_policy(mode, start=1000.0, seed=42)

    outcome = await _run_pipeline(mode, transport, policy, _get())
    assert outcome.response.status is Status.OK
    assert clock.sleeps == [pytest.approx(expected_delay)]


class _CustomRetryableSdkError(SdkError):
    """Custom `SdkError` subclass opting into retry via `retryable = True`."""

    retryable: bool = True


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_retry_custom_retryable_sdk_error(mode: _Mode) -> None:
    """A custom `SdkError` subclass with `retryable = True` is retried on both pillars."""
    transport = _make_transport(
        mode,
        [_CustomRetryableSdkError("transient glitch"), _ResponseSpec(Status.OK)],
    )
    policy, _ = _make_retry_policy(mode)

    outcome = await _run_pipeline(mode, transport, policy, _get())
    assert outcome.response.status is Status.OK
    assert len(outcome.requests) == 2


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_retry_exhausted_attaches_attempts_and_prior_notes(mode: _Mode) -> None:
    """Exhausted retries stamp `attempts` and `prior attempt N:` notes on the error."""
    errors = [
        ServiceRequestError("first drop"),
        ServiceRequestError("second drop"),
        ServiceRequestError("final drop"),
    ]
    transport = _make_transport(mode, errors)
    policy, _ = _make_retry_policy(mode, total_retries=2, connect_retries=2)

    with pytest.raises(ServiceRequestError, match="final drop") as exc_info:
        await _run_pipeline(mode, transport, policy, _get())

    err = exc_info.value
    assert err.__dict__["attempts"] == 3
    notes: Sequence[str] = getattr(err, "__notes__", ())
    assert len(notes) == 2
    assert notes[0].startswith("prior attempt 1:") and "first drop" in notes[0]
    assert notes[1].startswith("prior attempt 2:") and "second drop" in notes[1]
    assert all("final drop" not in note for note in notes)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: ClientAuthenticationError("denied"),
        lambda: MemoryError("out of memory"),
    ],
)
async def test_retry_never_retries_auth_or_non_sdk_errors(
    mode: _Mode,
    exc_factory: Callable[[], BaseException],
) -> None:
    """`ClientAuthenticationError` and non-`SdkError` (`MemoryError`) never retry."""
    sentinel = exc_factory()
    transport = _make_transport(mode, [sentinel, _ResponseSpec(Status.OK)])
    policy, _ = _make_retry_policy(mode, total_retries=3)

    with pytest.raises(type(sentinel)) as exc_info:
        await _run_pipeline(mode, transport, policy, _get())
    assert exc_info.value is sentinel
    assert len(transport.requests) == 1


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_retry_delay_error_with_failing_close_preserves_primary(
    mode: _Mode,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: a close failure after a delay-computation error does not mask it."""
    primary = RuntimeError("broken clock during delay")
    close_err = OSError("close boom during retry")
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(
                Status.SERVICE_UNAVAILABLE,
                headers=(("Retry-After", "Thu, 01 Jan 2099 00:00:00 GMT"),),
                close_error=close_err,
            ),
        ],
    )
    policy: RetryPolicy | AsyncRetryPolicy = (
        RetryPolicy(clock=_BoomNowClock(primary))
        if mode == "sync"
        else AsyncRetryPolicy(clock=_AsyncBoomNowClock(primary))
    )

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as exc_info:
        await _run_pipeline(mode, transport, policy, _get())

    assert exc_info.value is primary
    assert transport.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("close boom during retry" in note for note in notes)


def test_sync_retry_cancellation_token_aborts_backoff() -> None:
    """Sync `CancellationToken` interrupts backoff promptly with `RequestCancelledError`."""
    token = CancellationToken()
    sent_first = threading.Event()

    def _on_send(_: Request) -> None:
        sent_first.set()

    transport = _ScriptedTransport(
        [
            _ResponseSpec(Status.SERVICE_UNAVAILABLE, headers=(("Retry-After", "60"),)),
            _ResponseSpec(Status.OK),
        ],
        on_send=_on_send,
    )
    policy = RetryPolicy(clock=FakeClock())

    def _canceller() -> None:
        sent_first.wait(timeout=2.0)
        time.sleep(0.02)
        token.cancel()

    worker = threading.Thread(target=_canceller, daemon=True)
    worker.start()
    start = time.monotonic()
    try:
        with Pipeline(transport, policies=[policy]) as pipe, pytest.raises(RequestCancelledError):
            pipe.run(_get(), _dispatch(), cancellation=token)
    finally:
        worker.join(timeout=2.0)

    assert time.monotonic() - start < 5.0
    assert len(transport.requests) == 1
    assert transport.bodies[0].closed


def test_sync_retry_pre_attempt_cancel_fires_before_tracer_attempt_started() -> None:
    """A pre-cancelled `CancellationToken` aborts before `tracer.attempt_started`."""
    token = CancellationToken()
    token.cancel()
    tracer = _RecordingHttpTracer()
    transport = _ScriptedTransport([_ResponseSpec(Status.OK)])
    policy = RetryPolicy(clock=FakeClock())

    with Pipeline(transport, policies=[policy]) as pipe, pytest.raises(RequestCancelledError):
        pipe.run(_get(), _dispatch(tracer), cancellation=token)

    assert tracer.events == []
    assert transport.requests == []


async def test_async_retry_task_cancellation_during_backoff_does_not_retry() -> None:
    """Cancelling an async retry task mid-backoff propagates `CancelledError` directly."""
    in_backoff = asyncio.Event()

    class _BlockingAsyncClock(_AsyncRecordingFakeClock):
        async def sleep(self, duration: float) -> None:
            self.sleeps.append(duration)
            in_backoff.set()
            await asyncio.Event().wait()

    transport = _AsyncScriptedTransport(
        [
            _ResponseSpec(Status.SERVICE_UNAVAILABLE, headers=(("Retry-After", "60"),)),
            _ResponseSpec(Status.OK),
        ]
    )
    policy = AsyncRetryPolicy(clock=_BlockingAsyncClock())

    async def _drive_call() -> AsyncResponse:
        async with AsyncPipeline(transport, policies=[policy]) as pipe:
            return await pipe.run(_get(), _dispatch())

    task = asyncio.create_task(_drive_call())
    await asyncio.wait_for(in_backoff.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(transport.requests) == 1
    assert transport.bodies[0].closed


@pytest.mark.parametrize("policy_cls", [RetryPolicy, AsyncRetryPolicy])
@pytest.mark.parametrize(
    "invalid_kwargs",
    [
        {"total_retries": -1},
        {"connect_retries": -1},
        {"read_retries": -1},
        {"status_retries": -1},
        {"backoff_factor": -0.1},
        {"backoff_max": -1.0},
        {"timeout": -1.0},
        {"retry_after_max": -0.5},
        {"backoff_factor": float("nan")},
        {"backoff_max": float("nan")},
        {"timeout": float("nan")},
        {"retry_after_max": float("nan")},
        {"backoff_factor": float("inf")},
        {"backoff_max": float("inf")},
        {"timeout": float("inf")},
        {"retry_after_max": float("inf")},
        {"jitter": -0.01},
        {"jitter": 1.01},
        {"jitter": float("nan")},
    ],
)
def test_retry_validation_rejects_invalid_settings_identically(
    policy_cls: type[RetryPolicy] | type[AsyncRetryPolicy],
    invalid_kwargs: dict[str, Any],
) -> None:
    """Both `RetryPolicy` and `AsyncRetryPolicy` reject invalid settings with `ValueError`."""
    with pytest.raises(ValueError):
        policy_cls(**invalid_kwargs)


# --------------------------------------------------------------------------- #
# 3. Redirect parity (sync + async)                                           #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "status",
    [
        Status.MOVED_PERMANENTLY,
        Status.FOUND,
        Status.TEMPORARY_REDIRECT,
        Status.PERMANENT_REDIRECT,
    ],
)
async def test_redirect_follows_301_302_307_308(mode: _Mode, status: Status) -> None:
    """301/302/307/308 follow `Location`, close 3xx, and leave the final response open."""
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(status, headers=(("Location", "/dest"),)),
            _ResponseSpec(Status.OK),
        ],
    )
    policy = _make_redirect_policy(mode)

    outcome = await _run_pipeline(mode, transport, policy, _get("https://example.com/start"))
    assert outcome.response.status is Status.OK
    assert len(outcome.requests) == 2
    assert outcome.requests[1].method is Method.GET
    assert str(outcome.requests[1].url) == "https://example.com/dest"
    assert outcome.bodies[0].closed
    assert not outcome.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redirect_303_after_streamed_upload_rewrites_to_get(mode: _Mode) -> None:
    """303 after a single-use streamed upload drops body and `Content-*` headers."""
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(Status.SEE_OTHER, headers=(("Location", "/result"),)),
            _ResponseSpec(Status.OK),
        ],
    )
    policy = _make_redirect_policy(mode)
    stream_body = RequestBody.from_iter(iter([b"chunk-1", b"chunk-2"]))
    request = Request(
        method=Method.POST,
        url=Url.parse("https://example.com/upload"),
        headers=Headers(
            [
                ("Content-Type", "application/octet-stream"),
                ("Content-Length", "14"),
                ("X-Trace", "keep-me"),
            ]
        ),
        body=stream_body,
    )

    outcome = await _run_pipeline(mode, transport, policy, request)
    assert outcome.response.status is Status.OK
    assert len(outcome.requests) == 2
    reissued = outcome.requests[1]
    assert reissued.method is Method.GET
    assert str(reissued.url) == "https://example.com/result"
    assert reissued.body is None
    assert "content-type" not in reissued.headers
    assert "content-length" not in reissued.headers
    assert reissued.headers.get("X-Trace") == "keep-me"
    assert outcome.bodies[0].closed
    assert not outcome.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status", [Status.TEMPORARY_REDIRECT, Status.PERMANENT_REDIRECT])
async def test_redirect_307_308_non_replayable_body_closes_and_raises(
    mode: _Mode,
    status: Status,
) -> None:
    """307/308 with a single-use body closes the 3xx response and raises `RuntimeError`."""
    transport = _make_transport(
        mode,
        [_ResponseSpec(status, headers=(("Location", "/retry-upload"),))],
    )
    policy = _make_redirect_policy(
        mode,
        allowed_methods=frozenset({Method.GET, Method.HEAD, Method.POST}),
    )
    request = Request(
        method=Method.POST,
        url=Url.parse("https://example.com/upload"),
        body=RequestBody.from_iter(iter([b"single-use"])),
    )

    with pytest.raises(RuntimeError, match="non-replayable"):
        await _run_pipeline(mode, transport, policy, request)
    assert len(transport.requests) == 1
    assert transport.bodies[0].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status", [Status.TEMPORARY_REDIRECT, Status.PERMANENT_REDIRECT])
async def test_redirect_307_308_failing_close_preserves_runtime_error(
    mode: _Mode,
    status: Status,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: failing close on 307/308 non-replayable body keeps `RuntimeError` + note."""
    close_err = OSError("redirect close boom")
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(
                status,
                headers=(("Location", "/retry-upload"),),
                close_error=close_err,
            ),
        ],
    )
    policy = _make_redirect_policy(
        mode,
        allowed_methods=frozenset({Method.GET, Method.HEAD, Method.POST}),
    )
    request = Request(
        method=Method.POST,
        url=Url.parse("https://example.com/upload"),
        body=RequestBody.from_iter(iter([b"single-use"])),
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(RuntimeError, match="non-replayable") as exc_info,
    ):
        await _run_pipeline(mode, transport, policy, request)

    assert transport.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("redirect close boom" in note for note in notes)


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redirect_custom_predicate_receives_accurate_condition(mode: _Mode) -> None:
    """`should_redirect` sees accurate `redirect_count` and `visited_uris` on every hop."""
    seen: list[tuple[int, tuple[str, ...], Status]] = []

    def _predicate(cond: RedirectCondition) -> bool:
        seen.append((cond.redirect_count, cond.visited_uris, cond.response.status))
        return cond.redirect_count < 2 and cond.response.status is Status.FOUND

    transport = _make_transport(
        mode,
        [
            _ResponseSpec(Status.FOUND, headers=(("Location", "/b"),)),
            _ResponseSpec(Status.FOUND, headers=(("Location", "/c"),)),
            _ResponseSpec(Status.OK),
        ],
    )
    policy = _make_redirect_policy(mode, should_redirect=_predicate)

    outcome = await _run_pipeline(mode, transport, policy, _get("https://example.com/a"))
    assert outcome.response.status is Status.OK
    assert seen == [
        (0, ("https://example.com/a",), Status.FOUND),
        (1, ("https://example.com/a", "https://example.com/b"), Status.FOUND),
        (
            2,
            ("https://example.com/a", "https://example.com/b", "https://example.com/c"),
            Status.OK,
        ),
    ]
    assert outcome.bodies[0].closed
    assert outcome.bodies[1].closed
    assert not outcome.bodies[2].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redirect_loop_detection_stops_and_returns_response_open(mode: _Mode) -> None:
    """A redirect cycle returns the looping 3xx response open without raising."""
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(Status.FOUND, headers=(("Location", "/b"),)),
            _ResponseSpec(Status.FOUND, headers=(("Location", "/a"),)),
        ],
    )
    policy = _make_redirect_policy(mode)

    outcome = await _run_pipeline(mode, transport, policy, _get("https://example.com/a"))
    assert outcome.response.status is Status.FOUND
    assert len(outcome.requests) == 2
    assert outcome.bodies[0].closed
    assert not outcome.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redirect_max_hops_stops_and_returns_response_open(mode: _Mode) -> None:
    """Reaching `max_hops` stops following and hands the 3xx response back open."""
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(Status.FOUND, headers=(("Location", "/b"),)),
            _ResponseSpec(Status.FOUND, headers=(("Location", "/c"),)),
            _ResponseSpec(Status.FOUND, headers=(("Location", "/d"),)),
        ],
    )
    policy = _make_redirect_policy(mode, max_hops=2)

    outcome = await _run_pipeline(mode, transport, policy, _get("https://example.com/a"))
    assert outcome.response.status is Status.FOUND
    assert len(outcome.requests) == 3
    assert outcome.bodies[0].closed
    assert outcome.bodies[1].closed
    assert not outcome.bodies[2].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redirect_tracer_emits_request_url_resolved_before_first_and_each_hop(
    mode: _Mode,
) -> None:
    """`HttpTracer.request_url_resolved` fires before initial send and every redirect hop."""
    events: list[tuple[str, object]] = []
    tracer = _RecordingHttpTracer(shared_log=events)
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(Status.FOUND, headers=(("Location", "/b"),)),
            _ResponseSpec(Status.FOUND, headers=(("Location", "/c"),)),
            _ResponseSpec(Status.OK),
        ],
        on_send=lambda req: events.append(("send", str(req.url))),
    )
    policy = _make_redirect_policy(mode)

    outcome = await _run_pipeline(
        mode, transport, policy, _get("https://example.com/a"), tracer=tracer
    )
    assert outcome.response.status is Status.OK
    assert events == [
        ("resolved", "https://example.com/a"),
        ("send", "https://example.com/a"),
        ("resolved", "https://example.com/b"),
        ("send", "https://example.com/b"),
        ("resolved", "https://example.com/c"),
        ("send", "https://example.com/c"),
    ]


# --------------------------------------------------------------------------- #
# 4. 401/407 auth exchange parity (sync + async)                              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("replay_status", [Status.OK, Status.UNAUTHORIZED])
async def test_auth_401_on_challenge_evicts_refreshes_closes_and_replays_once(
    mode: _Mode,
    replay_status: Status,
) -> None:
    """401 + `on_challenge -> True` evicts cache, refreshes once, and replays at most once."""
    cache = InMemoryTokenCache()
    observed_cached: list[AccessTokenInfo | None] = []

    def _on_challenge(req: Request, resp: Response | AsyncResponse) -> bool:
        del req, resp
        observed_cached.append(cache.get(("scope-a",)))
        return True

    policy, cred = _make_bearer_policy(
        mode,
        ["tok-1", "tok-2", "tok-3"],
        cache=cache,
        on_challenge_fn=_on_challenge,
    )
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(Status.UNAUTHORIZED, headers=(("WWW-Authenticate", 'Bearer realm="x"'),)),
            _ResponseSpec(
                replay_status,
                headers=(("WWW-Authenticate", 'Bearer realm="x"'),)
                if replay_status is Status.UNAUTHORIZED
                else (),
            ),
        ],
    )

    outcome = await _run_pipeline(mode, transport, policy, _get())
    assert outcome.response.status is replay_status
    assert len(outcome.requests) == 2
    assert outcome.requests[0].headers.get("Authorization") == "Bearer tok-1"
    assert outcome.requests[1].headers.get("Authorization") == "Bearer tok-2"
    assert cred.calls == 2
    assert len(observed_cached) == 1
    assert observed_cached[0] is not None
    assert observed_cached[0].token == ""
    assert observed_cached[0].expires_on == 0
    assert outcome.bodies[0].closed
    assert not outcome.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("case", ["no_header", "non_replayable"])
async def test_auth_401_without_challenge_or_with_non_replayable_body_skips_hook(
    mode: _Mode,
    case: Literal["no_header", "non_replayable"],
) -> None:
    """401 without `WWW-Authenticate` or with single-use body surfaces open without hook."""
    hook_calls = 0

    def _on_challenge(req: Request, resp: Response | AsyncResponse) -> bool:
        nonlocal hook_calls
        del req, resp
        hook_calls += 1
        return True

    policy, cred = _make_bearer_policy(mode, ["tok-1", "tok-2"], on_challenge_fn=_on_challenge)
    if case == "no_header":
        req = _get()
        headers: tuple[tuple[str, str], ...] = ()
    else:
        req = Request(
            method=Method.POST,
            url=Url.parse("https://example.com/upload"),
            body=RequestBody.from_iter(iter([b"stream"])),
        )
        headers = (("WWW-Authenticate", 'Bearer realm="x"'),)

    transport = _make_transport(mode, [_ResponseSpec(Status.UNAUTHORIZED, headers=headers)])
    outcome = await _run_pipeline(mode, transport, policy, req)

    assert outcome.response.status is Status.UNAUTHORIZED
    assert not outcome.bodies[0].closed
    assert hook_calls == 0
    assert cred.calls == 1
    assert len(outcome.requests) == 1


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("challenge_status", "challenge_header", "auth_header"),
    [
        (Status.UNAUTHORIZED, "WWW-Authenticate", "Authorization"),
        (Status.PROXY_AUTHENTICATION_REQUIRED, "Proxy-Authenticate", "Proxy-Authorization"),
    ],
)
async def test_auth_challenge_handler_success_and_cache_eviction_rules(
    mode: _Mode,
    challenge_status: Status,
    challenge_header: str,
    auth_header: str,
) -> None:
    """`ChallengeHandler` closes 401/407, replays once; 401 evicts cache, 407 keeps it."""
    cache = InMemoryTokenCache()
    policy, _ = _make_bearer_policy(
        mode,
        ["tok-1"],
        cache=cache,
        challenge_handler=BasicChallengeHandler("alice", "secret"),
    )
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(challenge_status, headers=((challenge_header, 'Basic realm="api"'),)),
            _ResponseSpec(Status.OK),
        ],
    )

    outcome = await _run_pipeline(mode, transport, policy, _get())
    assert outcome.response.status is Status.OK
    assert len(outcome.requests) == 2
    assert (outcome.requests[1].headers.get(auth_header) or "").startswith("Basic ")
    assert outcome.bodies[0].closed
    assert not outcome.bodies[1].closed

    cached = cache.get(("scope-a",))
    assert cached is not None
    if challenge_status is Status.UNAUTHORIZED:
        assert cached.token == ""
    else:
        assert cached.token == "tok-1"


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("challenge_status", "challenge_header"),
    [
        (Status.UNAUTHORIZED, "WWW-Authenticate"),
        (Status.PROXY_AUTHENTICATION_REQUIRED, "Proxy-Authenticate"),
    ],
)
async def test_auth_challenge_handler_repeat_failure_raises_client_auth_error(
    mode: _Mode,
    challenge_status: Status,
    challenge_header: str,
) -> None:
    """Repeated 401/407 after `ChallengeHandler` retry raises `ClientAuthenticationError`."""
    cache = InMemoryTokenCache()
    policy, _ = _make_bearer_policy(
        mode,
        ["tok-1"],
        cache=cache,
        challenge_handler=BasicChallengeHandler("alice", "secret"),
    )
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(challenge_status, headers=((challenge_header, 'Basic realm="api"'),)),
            _ResponseSpec(challenge_status, headers=((challenge_header, 'Basic realm="api"'),)),
        ],
    )

    with pytest.raises(ClientAuthenticationError) as exc_info:
        await _run_pipeline(mode, transport, policy, _get())

    assert exc_info.value.response is not None
    assert len(transport.requests) == 2
    assert transport.bodies[0].closed
    assert not transport.bodies[1].closed
    cached = cache.get(("scope-a",))
    assert cached is not None
    if challenge_status is Status.UNAUTHORIZED:
        assert cached.token == ""
    else:
        assert cached.token == "tok-1"


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_auth_throwing_on_challenge_with_failing_close_preserves_error(
    mode: _Mode,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: throwing `on_challenge` closes 401 and keeps primary error when close fails."""
    primary = RuntimeError("challenge hook boom")
    close_err = OSError("401 close boom")

    def _boom(req: Request, resp: Response | AsyncResponse) -> bool:
        del req, resp
        raise primary

    policy, _ = _make_bearer_policy(mode, ["tok-1"], on_challenge_fn=_boom)
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(
                Status.UNAUTHORIZED,
                headers=(("WWW-Authenticate", 'Bearer realm="x"'),),
                close_error=close_err,
            ),
        ],
    )

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as exc_info:
        await _run_pipeline(mode, transport, policy, _get())

    assert exc_info.value is primary
    assert transport.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("401 close boom" in note for note in notes)


async def test_async_auth_sync_throwing_on_challenge_with_failing_close_preserves_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: async `on_challenge` throwing synchronously keeps primary error + note."""
    primary = RuntimeError("sync throw before coroutine")
    close_err = OSError("sync-throw 401 close boom")

    class _SyncThrowPolicy(AsyncBearerTokenPolicy):
        def on_challenge(  # type: ignore[override]
            self, request: Request, response: AsyncResponse
        ) -> bool:
            del request, response
            raise primary

    policy = _SyncThrowPolicy(
        _AsyncScriptedCredential(["tok-1"]),
        "scope-a",
        clock=_AsyncRecordingFakeClock(start=100.0),
    )
    transport = _AsyncScriptedTransport(
        [
            _ResponseSpec(
                Status.UNAUTHORIZED,
                headers=(("WWW-Authenticate", 'Bearer realm="x"'),),
                close_error=close_err,
            ),
        ]
    )

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as exc_info:
        await _run_pipeline("async", transport, policy, _get())

    assert exc_info.value is primary
    assert transport.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("sync-throw 401 close boom" in note for note in notes)


def test_sync_auth_cancelled_on_challenge_with_failing_close_preserves_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: `RequestCancelledError` in sync `on_challenge` is not masked by close error."""
    primary = RequestCancelledError("sync challenge cancelled")
    close_err = OSError("sync cancel 401 close boom")

    def _cancel_hook(req: Request, resp: Response | AsyncResponse) -> bool:
        del req, resp
        raise primary

    policy, _ = _make_sync_bearer_policy(["tok-1"], on_challenge_fn=_cancel_hook)
    transport = _ScriptedTransport(
        [
            _ResponseSpec(
                Status.UNAUTHORIZED,
                headers=(("WWW-Authenticate", 'Bearer realm="x"'),),
                close_error=close_err,
            ),
        ]
    )

    with (
        caplog.at_level(logging.WARNING),
        Pipeline(transport, policies=[policy]) as pipe,
        pytest.raises(RequestCancelledError) as exc_info,
    ):
        pipe.run(_get(), _dispatch())

    assert exc_info.value is primary
    assert transport.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("sync cancel 401 close boom" in note for note in notes)


async def test_async_auth_cancelled_on_challenge_with_failing_close_preserves_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: task cancellation in async `on_challenge` is not masked by failing close."""
    hook_entered = asyncio.Event()
    close_err = OSError("401 cancel close boom")

    async def _hanging_hook(req: Request, resp: AsyncResponse) -> bool:
        del req, resp
        hook_entered.set()
        await asyncio.Event().wait()
        return False

    policy, _ = _make_async_bearer_policy(["tok-1"], async_on_challenge_fn=_hanging_hook)
    transport = _AsyncScriptedTransport(
        [
            _ResponseSpec(
                Status.UNAUTHORIZED,
                headers=(("WWW-Authenticate", 'Bearer realm="x"'),),
                close_error=close_err,
            ),
        ]
    )

    async def _drive_call() -> AsyncResponse:
        async with AsyncPipeline(transport, policies=[policy]) as pipe:
            return await pipe.run(_get(), _dispatch())

    with caplog.at_level(logging.WARNING):
        task = asyncio.create_task(_drive_call())
        await asyncio.wait_for(hook_entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task

    assert transport.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("401 cancel close boom" in note for note in notes)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("close_err", [None, OSError("refresh close boom")])
async def test_auth_forced_refresh_error_closes_401_without_masking(
    mode: _Mode,
    close_err: OSError | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: error during forced token refresh closes 401 without masking refresh error."""
    refresh_err = ClientAuthenticationError("refresh failed")
    policy, _ = _make_bearer_policy(
        mode,
        ["tok-1", refresh_err],
        on_challenge_fn=lambda _req, _resp: True,
    )
    transport = _make_transport(
        mode,
        [
            _ResponseSpec(
                Status.UNAUTHORIZED,
                headers=(("WWW-Authenticate", 'Bearer realm="x"'),),
                close_error=close_err,
            ),
        ],
    )

    with caplog.at_level(logging.WARNING), pytest.raises(ClientAuthenticationError) as exc_info:
        await _run_pipeline(mode, transport, policy, _get())

    assert exc_info.value is refresh_err
    assert transport.bodies[0].close_attempts == 1
    if close_err is None:
        assert transport.bodies[0].closed
    else:
        notes = getattr(exc_info.value, "__notes__", ())
        assert any("refresh close boom" in note for note in notes)


class _BlockingRefreshCredential:
    """Async credential that blocks on the second `get_token_info` until released."""

    def __init__(self) -> None:
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.done = asyncio.Event()

    async def get_token_info(
        self,
        *scopes: str,
        options: TokenRequestOptions | None = None,
    ) -> AccessTokenInfo:
        del scopes, options
        self.calls += 1
        if self.calls == 1:
            return AccessTokenInfo(token="tok-1", expires_on=10_000)
        self.entered.set()
        await self.release.wait()
        self.done.set()
        return AccessTokenInfo(token="tok-2", expires_on=10_000)

    async def close(self) -> None:
        return None


async def test_async_auth_forced_refresh_cancel_closes_401_without_masking(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: cancellation during forced token refresh closes 401 and keeps cancel."""
    cred = _BlockingRefreshCredential()
    close_err = OSError("refresh cancel close boom")

    class _AlwaysRetry(AsyncBearerTokenPolicy):
        async def on_challenge(self, request: Request, response: AsyncResponse) -> bool:
            del request, response
            return True

    policy = _AlwaysRetry(cred, "scope-a", clock=_AsyncRecordingFakeClock())
    transport = _AsyncScriptedTransport(
        [
            _ResponseSpec(
                Status.UNAUTHORIZED,
                headers=(("WWW-Authenticate", 'Bearer realm="x"'),),
                close_error=close_err,
            ),
        ]
    )

    async def _drive_call() -> AsyncResponse:
        async with AsyncPipeline(transport, policies=[policy]) as pipe:
            return await pipe.run(_get(), _dispatch())

    try:
        with caplog.at_level(logging.WARNING):
            task = asyncio.create_task(_drive_call())
            await asyncio.wait_for(cred.entered.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await task
    finally:
        cred.release.set()
        await asyncio.wait_for(cred.done.wait(), timeout=2.0)

    assert transport.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("refresh cancel close boom" in note for note in notes)
