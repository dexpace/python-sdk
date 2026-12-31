# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Async twin of `RetryPolicy`.

Shares both configuration defaults and the sans-I/O attempt loop with
`RetryPolicy` by driving `self.config._attempts` through `_adrive`. This module
supplies only the awaited transport dispatch, the async bounded sleep helper,
and off-thread body buffering (`asyncio.to_thread`) so blocking drains never
stall the event loop.

Cancellation on the async stack is native: `asyncio.CancelledError` is a
`BaseException`, so the shared loop's `except SdkError` clause cannot catch it
and a cancelled attempt — including one parked in the backoff `await` — unwinds
immediately without a retry.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterable
from typing import TYPE_CHECKING

from ...errors import ServiceResponseTimeoutError
from ...util.clock import ASYNC_SYSTEM_CLOCK, AsyncClock
from .._flow import _adrive, _Flow
from .._pure.classifier import DEFAULT_RETRYABLE_STATUS
from ..async_policy import AsyncPolicy
from ..stage import Stage
from .retry import (
    _DEFAULT_BACKOFF_FACTOR,
    _DEFAULT_BACKOFF_MAX,
    _DEFAULT_CONNECT_RETRIES,
    _DEFAULT_FULL_JITTER,
    _DEFAULT_JITTER,
    _DEFAULT_METHOD_ALLOWLIST,
    _DEFAULT_READ_RETRIES,
    _DEFAULT_RESPECT_RETRY_AFTER,
    _DEFAULT_RETRY_AFTER_MAX,
    _DEFAULT_RETRY_MODE,
    _DEFAULT_STATUS_RETRIES,
    _DEFAULT_TIMEOUT,
    _DEFAULT_TOTAL_RETRIES,
    RetryMode,
    RetryPolicy,
)

if TYPE_CHECKING:
    from ...http.request.request import Request
    from ...http.response.async_response import AsyncResponse
    from ..context import PipelineContext


class _SyncClockView:
    """Expose an `AsyncClock`'s synchronous readings as a sync `Clock`.

    `AsyncClock` already provides synchronous `now` and `monotonic`; only
    `sleep` is awaitable. `AsyncRetryPolicy` drives sleeping through its own
    async `_sleep_bounded`, so the inner `RetryPolicy` config never calls
    `sleep`. This view threads the injected clock's wall-time into that config
    so an HTTP-date `Retry-After` is measured against the same clock on the
    async path as on the sync path.
    """

    __slots__ = ("_clock",)

    def __init__(self, clock: AsyncClock) -> None:
        self._clock = clock

    def now(self) -> float:
        """Return the wrapped clock's wall-clock reading, in seconds."""
        return self._clock.now()

    def monotonic(self) -> float:
        """Return the wrapped clock's monotonic reading, in seconds."""
        return self._clock.monotonic()

    def sleep(self, duration: float) -> None:
        """No-op: the async retry loop sleeps via its own async path."""


class AsyncRetryPolicy(AsyncPolicy):
    """Async retry policy.

    Reuses `RetryPolicy` for configuration and the shared sans-I/O attempt
    loop; transport dispatch, response close, body buffering, and backoff sleep
    run asynchronously via `_adrive`.

    Attributes:
        config: The underlying sync `RetryPolicy` carrying knobs and the shared
            retry attempt generator.
    """

    STAGE = Stage.RETRY

    __slots__ = ("_clock", "config")

    config: RetryPolicy

    def __init__(
        self,
        *,
        total_retries: int = _DEFAULT_TOTAL_RETRIES,
        connect_retries: int = _DEFAULT_CONNECT_RETRIES,
        read_retries: int = _DEFAULT_READ_RETRIES,
        status_retries: int = _DEFAULT_STATUS_RETRIES,
        backoff_factor: float = _DEFAULT_BACKOFF_FACTOR,
        backoff_max: float = _DEFAULT_BACKOFF_MAX,
        retry_mode: RetryMode = _DEFAULT_RETRY_MODE,
        timeout: float = _DEFAULT_TIMEOUT,
        method_allowlist: Iterable[str] | None = _DEFAULT_METHOD_ALLOWLIST,
        retry_on_status_codes: Iterable[int] | None = DEFAULT_RETRYABLE_STATUS,
        respect_retry_after: bool = _DEFAULT_RESPECT_RETRY_AFTER,
        retry_after_max: float | None = _DEFAULT_RETRY_AFTER_MAX,
        full_jitter: bool = _DEFAULT_FULL_JITTER,
        jitter: float = _DEFAULT_JITTER,
        clock: AsyncClock = ASYNC_SYSTEM_CLOCK,
        rand: random.Random | None = None,
    ) -> None:
        self.config = RetryPolicy(
            total_retries=total_retries,
            connect_retries=connect_retries,
            read_retries=read_retries,
            status_retries=status_retries,
            backoff_factor=backoff_factor,
            backoff_max=backoff_max,
            retry_mode=retry_mode,
            timeout=timeout,
            method_allowlist=(
                _DEFAULT_METHOD_ALLOWLIST if method_allowlist is None else method_allowlist
            ),
            retry_on_status_codes=(
                DEFAULT_RETRYABLE_STATUS if retry_on_status_codes is None else retry_on_status_codes
            ),
            respect_retry_after=respect_retry_after,
            retry_after_max=(
                _DEFAULT_RETRY_AFTER_MAX if retry_after_max is None else retry_after_max
            ),
            full_jitter=full_jitter,
            jitter=jitter,
            clock=_SyncClockView(clock),
            rand=rand,
        )
        self._clock = clock

    @classmethod
    def no_retries(cls) -> AsyncRetryPolicy:
        """Build a policy that never retries (`total_retries=0`)."""
        return cls(total_retries=0)

    async def send(self, request: Request, ctx: PipelineContext) -> AsyncResponse:
        """Send `request` downstream asynchronously, retrying transient failures."""
        timeout = float(ctx.options.get("timeout", self.config.timeout))
        absolute_deadline = self._clock.monotonic() + timeout
        flow: _Flow[AsyncResponse] = self.config._attempts(
            request,
            ctx,
            buffer_body=lambda body: asyncio.to_thread(body.to_replayable),
        )
        return await _adrive(
            flow,
            lambda req: self.next.send(req, ctx),
            sleep=lambda delay: self._sleep_bounded(delay, absolute_deadline),
        )

    async def _sleep_bounded(
        self,
        duration: float,
        absolute_deadline: float,
    ) -> None:
        """Sleep up to `duration` seconds, bounded by `absolute_deadline`.

        Raises `ServiceResponseTimeoutError` when the retry budget is exhausted
        — both before sleeping (deadline already past) and after (deadline
        reached during sleep). The "response timeout" framing is the more
        accurate label for "budget exhausted"; the prior split between request-
        and response-timeout was a distinction without a difference at this
        boundary.
        """
        if duration <= 0:
            return
        remaining = absolute_deadline - self._clock.monotonic()
        if remaining <= 0:
            raise ServiceResponseTimeoutError("Retry budget exhausted (timeout reached)")
        actual = min(duration, remaining)
        await self._clock.sleep(actual)
        if self._clock.monotonic() >= absolute_deadline:
            raise ServiceResponseTimeoutError("Retry budget exhausted (timeout reached)")


__all__ = ["AsyncRetryPolicy"]
