# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Unit tests for the private sans-I/O generator driver (`pipeline._flow`).

Pins the internal contract shared by the sync and async pipeline loops:

- intent objects (`_Release`, `_Pause`, `_Do`) and yield-from helpers
  (`_send`, `_release`, `_pause`, `_do`);
- `_drive` (sync) and `_adrive` (async) execution parity for multi-step
  flows, including both sync and async `_do` thunks on `_adrive`;
- exception injection into the generator (including synchronous throws from
  `_do` thunks before a coroutine is returned);
- unconverted propagation and deterministic generator close on
  `BaseException` / cancellation;
- Trap #2 protection on `_release(response, primary=exc)`: a failing
  `response.close()` logs a warning, attaches a note to `primary.__notes__`,
  and never masks `primary`, whereas a normal release (`primary=None`)
  propagates the close error into the generator.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from typing import Any, Literal

import pytest

from dexpace.sdk.core.errors import RequestCancelledError
from dexpace.sdk.core.http.common import Protocol, Url
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.response import AsyncResponse, Response, Status
from dexpace.sdk.core.http.response.async_response_body import AsyncResponseBody
from dexpace.sdk.core.http.response.response_body import ResponseBody
from dexpace.sdk.core.pipeline import _flow

type _Mode = Literal["sync", "async"]


class _CustomBaseAbort(BaseException):
    """Non-`Exception` sentinel used to verify `BaseException` propagation."""


class _TrackingBody(ResponseBody):
    """Sync response body tracking close calls and optional close failure."""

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
    """Async response body tracking close calls and optional close failure."""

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


def _req(path: str = "/items") -> Request:
    """Build a GET request against `https://example.com`."""
    return Request(method=Method.GET, url=Url.parse(f"https://example.com{path}"))


def _make_response(
    mode: _Mode,
    request: Request,
    status: Status = Status.OK,
    *,
    close_error: Exception | None = None,
) -> tuple[Response | AsyncResponse, _TrackingBody | _AsyncTrackingBody]:
    """Construct a sync or async response paired with its tracking body."""
    if mode == "sync":
        body = _TrackingBody(close_error=close_error)
        resp: Response | AsyncResponse = Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=status,
            body=body,
        )
        return resp, body
    async_body = _AsyncTrackingBody(close_error=close_error)
    async_resp = AsyncResponse(
        request=request,
        protocol=Protocol.HTTP_1_1,
        status=status,
        body=async_body,
    )
    return async_resp, async_body


class _DriverHarness:
    """Parametrised sync/async driver harness for `_drive` and `_adrive`."""

    def __init__(
        self,
        mode: _Mode,
        outcomes: Sequence[Status | tuple[Status, Exception | None] | BaseException],
        *,
        sleep_error: BaseException | None = None,
    ) -> None:
        self.mode: _Mode = mode
        self._outcomes = list(outcomes)
        self._sleep_error = sleep_error
        self.sent: list[Request] = []
        self.bodies: list[_TrackingBody | _AsyncTrackingBody] = []
        self.sleeps: list[float] = []

    def _next_outcome(self, request: Request) -> Response | AsyncResponse:
        step = self._outcomes[len(self.sent)]
        self.sent.append(request)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, tuple):
            status, close_error = step
        else:
            status, close_error = step, None
        resp, body = _make_response(self.mode, request, status, close_error=close_error)
        self.bodies.append(body)
        return resp

    def _sync_send(self, request: Request) -> Response:
        resp = self._next_outcome(request)
        assert isinstance(resp, Response)
        return resp

    async def _async_send(self, request: Request) -> AsyncResponse:
        resp = self._next_outcome(request)
        assert isinstance(resp, AsyncResponse)
        return resp

    def _sync_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self._sleep_error is not None:
            raise self._sleep_error

    async def _async_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self._sleep_error is not None:
            raise self._sleep_error

    async def run(
        self,
        flow: _flow._Flow[Any],
        *,
        pass_sleep: bool = True,
    ) -> Response | AsyncResponse:
        """Drive `flow` using `_drive` (sync) or `_adrive` (async)."""
        if self.mode == "sync":
            if pass_sleep:
                return _flow._drive(flow, self._sync_send, sleep=self._sync_sleep)
            return _flow._drive(flow, self._sync_send)
        if pass_sleep:
            return await _flow._adrive(flow, self._async_send, sleep=self._async_sleep)
        return await _flow._adrive(flow, self._async_send)


def test_intent_types_preserve_fields() -> None:
    """Intent value objects carry their expected fields and defaults."""
    req = _req("/check")
    resp, _ = _make_response("sync", req)
    primary = RuntimeError("primary")

    def _thunk() -> object:
        return 42

    rel_default = _flow._Release(resp)
    rel_primary = _flow._Release(resp, primary=primary)
    rel_positional = _flow._Release(resp, primary)
    pause = _flow._Pause(1.25)
    do_intent = _flow._Do(_thunk)

    assert rel_default.response is resp
    assert rel_default.primary is None
    assert rel_primary.primary is primary
    assert rel_positional.primary is primary
    assert pause.seconds == 1.25
    assert do_intent.thunk is _thunk


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_single_send_returns_response_left_open(mode: _Mode) -> None:
    """A single `_send` returns the response without closing its body."""
    req = _req("/single")
    harness = _DriverHarness(mode, [Status.OK])

    def _steps() -> _flow._Flow[Any]:
        response: Any = yield from _flow._send(req)
        return response

    result = await harness.run(_steps())
    assert result.status is Status.OK
    assert harness.sent == [req]
    assert len(harness.bodies) == 1
    assert not harness.bodies[0].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_multi_step_flow_exercises_all_intents(mode: _Mode) -> None:
    """Multi-step flow runs `_do`, `_send`, `_release`, and `_pause` in order."""
    harness = _DriverHarness(
        mode,
        [Status.SERVICE_UNAVAILABLE, Status.TOO_MANY_REQUESTS, Status.OK],
    )
    observed: list[object] = []

    def _steps() -> _flow._Flow[Any]:
        token = yield from _flow._do(lambda: "hdr-val")
        observed.append(token)
        first: Any = yield from _flow._send(_req("/step-1").with_header("X-Tag", str(token)))
        yield from _flow._release(first)
        yield from _flow._pause(0.25)
        second: Any = yield from _flow._send(_req("/step-2"))
        yield from _flow._release(second)
        yield from _flow._pause(1.5)
        final: Any = yield from _flow._send(_req("/step-3"))
        return final

    result = await harness.run(_steps())
    assert result.status is Status.OK
    assert observed == ["hdr-val"]
    assert harness.sent[0].headers.get("X-Tag") == "hdr-val"
    assert harness.sleeps == [0.25, 1.5]
    assert harness.bodies[0].closed
    assert harness.bodies[1].closed
    assert not harness.bodies[2].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_default_sleep_is_noop(mode: _Mode) -> None:
    """Omitting `sleep` uses the default no-op sleep without blocking."""
    harness = _DriverHarness(mode, [Status.OK])

    def _steps() -> _flow._Flow[Any]:
        yield from _flow._pause(0.01)
        response: Any = yield from _flow._send(_req("/after-pause"))
        return response

    result = await harness.run(_steps(), pass_sleep=False)
    assert result.status is Status.OK
    assert not harness.bodies[0].closed


async def test_adrive_do_supports_both_sync_and_async_thunks() -> None:
    """`_adrive` resolves synchronous values and awaited coroutines from `_do`."""
    harness = _DriverHarness("async", [Status.OK])
    results: list[object] = []

    async def _async_thunk() -> str:
        await asyncio.sleep(0)
        return "from-async"

    def _steps() -> _flow._Flow[Any]:
        sync_val = yield from _flow._do(lambda: "from-sync")
        async_val = yield from _flow._do(_async_thunk)
        results.extend([sync_val, async_val])
        response: Any = yield from _flow._send(_req("/mixed"))
        return response

    result = await harness.run(_steps())
    assert result.status is Status.OK
    assert results == ["from-sync", "from-async"]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("source", ["send", "sleep", "do"])
async def test_exceptions_from_effects_are_catchable_in_generator(
    mode: _Mode,
    source: Literal["send", "sleep", "do"],
) -> None:
    """Exceptions from `send`, `sleep`, or `_do` are thrown into the generator."""
    boom = RuntimeError(f"{source}-boom")
    outcomes: list[Status | BaseException] = [boom, Status.OK] if source == "send" else [Status.OK]
    harness = _DriverHarness(mode, outcomes, sleep_error=boom if source == "sleep" else None)
    caught: list[BaseException] = []

    def _failing_thunk() -> object:
        raise boom

    def _steps() -> _flow._Flow[Any]:
        try:
            if source == "send":
                yield from _flow._send(_req("/fail"))
            elif source == "sleep":
                yield from _flow._pause(0.1)
            else:
                yield from _flow._do(_failing_thunk)
        except RuntimeError as exc:
            caught.append(exc)
        response: Any = yield from _flow._send(_req("/recover"))
        return response

    result = await harness.run(_steps())
    assert result.status is Status.OK
    assert caught == [boom]
    assert not harness.bodies[-1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("source", ["send", "sleep", "do"])
async def test_uncaught_exceptions_propagate_and_run_finally(
    mode: _Mode,
    source: Literal["send", "sleep", "do"],
) -> None:
    """Uncaught effect exceptions propagate and deterministically run `finally`."""
    boom = RuntimeError(f"uncaught-{source}")
    outcomes: list[Status | BaseException] = [boom] if source == "send" else [Status.OK]
    harness = _DriverHarness(mode, outcomes, sleep_error=boom if source == "sleep" else None)
    finalized = False

    def _failing_thunk() -> object:
        raise boom

    def _steps() -> _flow._Flow[Any]:
        nonlocal finalized
        try:
            if source == "send":
                return (yield from _flow._send(_req("/fail")))
            if source == "sleep":
                yield from _flow._pause(0.1)
            else:
                yield from _flow._do(_failing_thunk)
            return (yield from _flow._send(_req("/unreachable")))
        finally:
            finalized = True

    with pytest.raises(RuntimeError, match=f"uncaught-{source}") as exc_info:
        await harness.run(_steps())
    assert exc_info.value is boom
    assert finalized


@pytest.mark.parametrize("throw_sync", [True, False])
async def test_adrive_do_throws_sync_and_async_errors_into_generator(
    throw_sync: bool,
) -> None:
    """`_adrive` feeds both synchronous and coroutine `_do` errors to `flow.throw`."""
    boom = ValueError("sync-thunk-boom" if throw_sync else "async-thunk-boom")
    harness = _DriverHarness("async", [Status.OK])
    caught: list[BaseException] = []

    def _sync_boom() -> object:
        raise boom

    async def _async_boom() -> object:
        await asyncio.sleep(0)
        raise boom

    thunk: Callable[[], object] = _sync_boom if throw_sync else _async_boom

    def _steps() -> _flow._Flow[Any]:
        try:
            yield from _flow._do(thunk)
        except ValueError as exc:
            caught.append(exc)
        return (yield from _flow._send(_req("/recovered")))

    result = await harness.run(_steps())
    assert result.status is Status.OK
    assert caught == [boom]


@pytest.mark.parametrize("throw_sync", [True, False])
async def test_adrive_do_uncaught_sync_and_async_errors_propagate(
    throw_sync: bool,
) -> None:
    """Uncaught sync or coroutine `_do` throws propagate out of `_adrive` cleanly."""
    boom = ValueError("uncaught-sync-thunk" if throw_sync else "uncaught-async-thunk")
    harness = _DriverHarness("async", [Status.OK])
    finalized = False

    def _sync_boom() -> object:
        raise boom

    async def _async_boom() -> object:
        await asyncio.sleep(0)
        raise boom

    thunk: Callable[[], object] = _sync_boom if throw_sync else _async_boom

    def _steps() -> _flow._Flow[Any]:
        nonlocal finalized
        try:
            yield from _flow._do(thunk)
            return (yield from _flow._send(_req("/unreachable")))
        finally:
            finalized = True

    with pytest.raises(ValueError) as exc_info:
        await harness.run(_steps())
    assert exc_info.value is boom
    assert finalized


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: _CustomBaseAbort("hard-abort"),
        lambda: RequestCancelledError("cooperative-cancel"),
    ],
)
def test_sync_base_exception_and_cancel_propagate_and_close_generator(
    exc_factory: Callable[[], BaseException],
) -> None:
    """Sync `BaseException` and `RequestCancelledError` propagate and run `finally`."""
    sentinel = exc_factory()
    finalized = False

    def _sync_send(request: Request) -> Response:
        del request
        raise sentinel

    def _steps() -> _flow._Flow[Response]:
        nonlocal finalized
        try:
            return (yield from _flow._send(_req("/cancel")))
        finally:
            finalized = True

    with pytest.raises(type(sentinel)) as exc_info:
        _flow._drive(_steps(), _sync_send)
    assert exc_info.value is sentinel
    assert finalized


async def test_async_cancelled_error_propagates_and_closes_generator() -> None:
    """Real task cancellation during `_adrive` propagates and closes the generator."""
    in_sleep = asyncio.Event()
    finalized = False

    async def _async_send(request: Request) -> AsyncResponse:
        resp, _ = _make_response("async", request, Status.SERVICE_UNAVAILABLE)
        assert isinstance(resp, AsyncResponse)
        return resp

    async def _blocking_sleep(seconds: float) -> None:
        del seconds
        in_sleep.set()
        await asyncio.Event().wait()

    def _steps() -> _flow._Flow[AsyncResponse]:
        nonlocal finalized
        try:
            first: AsyncResponse = yield from _flow._send(_req("/first"))
            yield from _flow._release(first)
            yield from _flow._pause(60.0)
            return (yield from _flow._send(_req("/never")))
        finally:
            finalized = True

    task = asyncio.create_task(_flow._adrive(_steps(), _async_send, sleep=_blocking_sleep))
    await asyncio.wait_for(in_sleep.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finalized


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("kind", ["exception", "cancel"])
async def test_release_with_primary_never_masks_primary_when_close_raises(
    mode: _Mode,
    kind: Literal["exception", "cancel"],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Trap #2: `_release(resp, primary=exc)` logs, adds a note, and keeps `primary`."""
    close_err = OSError("close boom")
    primary: BaseException
    if kind == "exception":
        primary = RuntimeError("primary failure")
    elif mode == "sync":
        primary = RequestCancelledError("sync cancelled")
    else:
        primary = asyncio.CancelledError("async cancelled")

    harness = _DriverHarness(mode, [(Status.SERVICE_UNAVAILABLE, close_err)])

    def _boom_thunk() -> object:
        raise primary

    def _steps() -> _flow._Flow[Any]:
        response: Any = yield from _flow._send(_req("/trap2"))
        try:
            yield from _flow._do(_boom_thunk)
        except BaseException as exc:
            yield from _flow._release(response, primary=exc)
            raise
        return response

    with caplog.at_level(logging.WARNING), pytest.raises(type(primary)) as exc_info:
        await harness.run(_steps())

    assert exc_info.value is primary
    assert harness.bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("close boom" in note for note in notes)
    assert any(rec.levelno >= logging.WARNING for rec in caplog.records)


async def test_async_task_cancel_with_failing_release_preserves_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real `Task.cancel()` during `_adrive` is never masked by a failing `_release`."""
    in_sleep = asyncio.Event()
    close_err = OSError("close boom on cancel")
    bodies: list[_AsyncTrackingBody] = []

    async def _async_send(request: Request) -> AsyncResponse:
        resp, body = _make_response(
            "async", request, Status.SERVICE_UNAVAILABLE, close_error=close_err
        )
        assert isinstance(resp, AsyncResponse)
        assert isinstance(body, _AsyncTrackingBody)
        bodies.append(body)
        return resp

    async def _blocking_sleep(seconds: float) -> None:
        del seconds
        in_sleep.set()
        await asyncio.Event().wait()

    def _steps() -> _flow._Flow[AsyncResponse]:
        response: AsyncResponse = yield from _flow._send(_req("/trap2-cancel"))
        try:
            yield from _flow._pause(60.0)
        except BaseException as exc:
            yield from _flow._release(response, primary=exc)
            raise
        return response

    with caplog.at_level(logging.WARNING):
        task = asyncio.create_task(_flow._adrive(_steps(), _async_send, sleep=_blocking_sleep))
        await asyncio.wait_for(in_sleep.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task

    assert bodies[0].close_attempts == 1
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("close boom on cancel" in note for note in notes)
    assert any(rec.levelno >= logging.WARNING for rec in caplog.records)


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_normal_release_close_error_propagates_into_generator(mode: _Mode) -> None:
    """Normal `_release(resp)` (`primary=None`) throws a close error into the flow."""
    close_err = OSError("normal close boom")
    harness = _DriverHarness(mode, [(Status.SERVICE_UNAVAILABLE, close_err), Status.OK])
    caught: list[BaseException] = []

    def _steps() -> _flow._Flow[Any]:
        first: Any = yield from _flow._send(_req("/first"))
        try:
            yield from _flow._release(first)
        except OSError as exc:
            caught.append(exc)
        return (yield from _flow._send(_req("/second")))

    result = await harness.run(_steps())
    assert result.status is Status.OK
    assert caught == [close_err]
    assert harness.bodies[0].close_attempts == 1
    assert not harness.bodies[1].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_normal_release_uncaught_close_error_propagates_out(mode: _Mode) -> None:
    """An uncaught error from `_release(resp)` (`primary=None`) surfaces to caller."""
    close_err = OSError("uncaught close boom")
    harness = _DriverHarness(mode, [(Status.SERVICE_UNAVAILABLE, close_err)])

    def _steps() -> _flow._Flow[Any]:
        first: Any = yield from _flow._send(_req("/first"))
        yield from _flow._release(first)
        return first

    with pytest.raises(OSError, match="uncaught close boom") as exc_info:
        await harness.run(_steps())
    assert exc_info.value is close_err
    assert harness.bodies[0].close_attempts == 1
