# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Private sans-I/O generator driver shared by sync and async policies.

Stateful pipeline loops (retry, redirect, and the 401/407 auth exchange) are
written once as generators that yield I/O intents rather than calling blocking
or awaited operations directly. Thin sync (`_drive`) and async (`_adrive`)
runners execute those intents against the corresponding transport, clock, and
response-close operations.

Every top-level symbol in this module carries a leading underscore so the
static public-API surface snapshot stays untouched.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from typing import Protocol, cast, overload

from ..http.request.request import Request

_LOGGER = logging.getLogger(__name__)


class _Closable(Protocol):
    """Structural shape of a synchronously closable response."""

    def close(self) -> None: ...


class _AsyncClosable(Protocol):
    """Structural shape of an asynchronously closable response."""

    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _Release[RespT]:
    """Close a response the flow will not hand back.

    Attributes:
        response: The held response to close.
        primary: The error or cancellation currently unwinding, if any. When
            set, an `Exception` raised by `close()` is logged and attached to
            `primary` via `add_note` rather than replacing the error in flight.
    """

    response: RespT
    primary: BaseException | None = None


@dataclass(frozen=True, slots=True)
class _Pause:
    """Sleep before resuming the flow.

    Attributes:
        seconds: Duration to wait, in seconds.
    """

    seconds: float


@dataclass(frozen=True, slots=True)
class _Do:
    """Execute a zero-argument thunk; `_adrive` awaits awaitable results.

    Attributes:
        thunk: Zero-argument callable producing a value or awaitable.
    """

    thunk: Callable[[], object]


type _Step[RespT] = Request | _Release[RespT] | _Pause | _Do
type _Flow[RespT] = Generator[_Step[RespT], object, RespT]


def _send[RespT](request: Request) -> Generator[Request, object, RespT]:
    """Yield a `Request` send intent and return the typed response."""
    result = yield request
    return cast("RespT", result)


def _release[RespT](
    response: RespT,
    *,
    primary: BaseException | None = None,
) -> Generator[_Release[RespT], object, None]:
    """Yield a `_Release` intent to close `response`."""
    yield _Release(response, primary=primary)


def _pause(seconds: float) -> Generator[_Pause, object, None]:
    """Yield a `_Pause` intent to sleep for `seconds`."""
    yield _Pause(seconds)


@overload
def _do[T](thunk: Callable[[], Awaitable[T]]) -> Generator[_Do, object, T]: ...


@overload
def _do[T](thunk: Callable[[], T | Awaitable[T]]) -> Generator[_Do, object, T]: ...


def _do[T](thunk: Callable[[], T | Awaitable[T]]) -> Generator[_Do, object, T]:
    """Yield a `_Do` intent to invoke `thunk` (awaited on async)."""
    result = yield _Do(thunk)
    return cast("T", result)


def _no_sleep(seconds: float) -> None:
    """Default no-op sleep callback for flows that never pause."""
    del seconds


async def _async_no_sleep(seconds: float) -> None:
    """Default async no-op sleep callback for flows that never pause."""
    del seconds


def _release_sync[RespT: _Closable](step: _Release[RespT]) -> None:
    """Close a sync response, preserving any primary error in flight."""
    if step.primary is None:
        step.response.close()
        return
    try:
        step.response.close()
    except Exception as close_err:
        _LOGGER.warning("response close failed while unwinding error: %r", close_err)
        step.primary.add_note(f"response close during error handling failed: {close_err!r}")


async def _release_async[RespT: _AsyncClosable](step: _Release[RespT]) -> None:
    """Close an async response, preserving any primary error in flight."""
    if step.primary is None:
        await step.response.close()
        return
    try:
        await step.response.close()
    except Exception as close_err:
        _LOGGER.warning("response close failed while unwinding error: %r", close_err)
        step.primary.add_note(f"response close during error handling failed: {close_err!r}")


def _execute_sync[RespT: _Closable](
    step: _Step[RespT],
    send: Callable[[Request], RespT],
    sleep: Callable[[float], None],
) -> object:
    """Execute one yielded intent using blocking I/O."""
    if isinstance(step, Request):
        return send(step)
    if isinstance(step, _Release):
        _release_sync(step)
        return None
    if isinstance(step, _Pause):
        sleep(step.seconds)
        return None
    return step.thunk()


async def _execute_async[RespT: _AsyncClosable](
    step: _Step[RespT],
    send: Callable[[Request], Awaitable[RespT]],
    sleep: Callable[[float], Awaitable[None]],
) -> object:
    """Execute one yielded intent using awaited I/O."""
    if isinstance(step, Request):
        return await send(step)
    if isinstance(step, _Release):
        await _release_async(step)
        return None
    if isinstance(step, _Pause):
        await sleep(step.seconds)
        return None
    result = step.thunk()
    if isinstance(result, Awaitable):
        return await result
    return result


def _drive[RespT: _Closable](
    flow: _Flow[RespT],
    send: Callable[[Request], RespT],
    sleep: Callable[[float], None] = _no_sleep,
) -> RespT:
    """Run `flow` to completion using blocking I/O.

    Args:
        flow: Sans-I/O generator yielding `_Step` intents and returning `RespT`.
        send: Blocking callable dispatching one `Request`.
        sleep: Blocking sleep callable for `_Pause` intents.

    Returns:
        The final response returned by `flow`.
    """
    value: object = None
    error: BaseException | None = None
    try:
        while True:
            try:
                step = flow.send(value) if error is None else flow.throw(error)
            except StopIteration as stop:
                return cast("RespT", stop.value)
            value = None
            error = None
            try:
                value = _execute_sync(step, send, sleep)
            except BaseException as raised:
                error = raised
    finally:
        flow.close()


async def _adrive[RespT: _AsyncClosable](
    flow: _Flow[RespT],
    send: Callable[[Request], Awaitable[RespT]],
    sleep: Callable[[float], Awaitable[None]] = _async_no_sleep,
) -> RespT:
    """Run `flow` to completion using awaited I/O.

    Args:
        flow: Sans-I/O generator yielding `_Step` intents and returning `RespT`.
        send: Async callable dispatching one `Request`.
        sleep: Async sleep callable for `_Pause` intents.

    Returns:
        The final response returned by `flow`.
    """
    value: object = None
    error: BaseException | None = None
    try:
        while True:
            try:
                step = flow.send(value) if error is None else flow.throw(error)
            except StopIteration as stop:
                return cast("RespT", stop.value)
            value = None
            error = None
            try:
                value = await _execute_async(step, send, sleep)
            except BaseException as raised:
                error = raised
    finally:
        flow.close()


__all__ = [
    "_AsyncClosable",
    "_Closable",
    "_Do",
    "_Flow",
    "_Pause",
    "_Release",
    "_Step",
    "_adrive",
    "_async_no_sleep",
    "_do",
    "_drive",
    "_no_sleep",
    "_pause",
    "_release",
    "_send",
]
