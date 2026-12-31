# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Server-Sent Events client built on the sans-io parser.

``SseConnection`` / ``AsyncSseConnection`` drive an SSE stream through the
pipeline. With ``reconnect=True`` (the default), they follow browser
``EventSource`` semantics: reconnecting on both a transient transport error and
a clean end-of-stream, replaying ``Last-Event-ID``, honouring ``retry:`` with
jittered backoff, and stopping permanently on HTTP ``204 No Content``. With
``reconnect=False``, a single request runs to EOF and propagates transient
errors unless the connection is closed.

Non-success HTTP statuses fail permanently with ``HttpResponseError``; non-204
success responses whose ``Content-Type`` is missing or not
``text/event-stream`` fail permanently with ``StreamingError``. Parsing is
delegated to the sans-io parser; this layer owns only the connection lifecycle.
"""

from __future__ import annotations

import logging
import random
import threading
from typing import TYPE_CHECKING, cast

from ...errors import (
    HttpResponseError,
    ServiceRequestError,
    ServiceResponseError,
    StreamingError,
)
from ...pipeline.dispatch import (
    AsyncPipelineLike,
    SendAsync,
    SendSync,
    SyncPipelineLike,
)
from ...util.clock import ASYNC_SYSTEM_CLOCK, SYSTEM_CLOCK, AsyncClock, Clock
from ..context.dispatch_context import DispatchContext
from ..response.async_response_body import _shielded_cleanup
from ..response.status import Status
from .parser import SseParser, parse_async_events

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Generator, Iterator
    from types import TracebackType
    from typing import Self

    from ..request.request import Request
    from ..response.async_response import AsyncResponse
    from ..response.response import Response
    from .parser import SseEvent

_LOGGER = logging.getLogger(__name__)

_LAST_EVENT_ID: str = "Last-Event-ID"
_DEFAULT_RETRY_SECONDS: float = 3.0
_DEFAULT_MAX_BACKOFF: float = 30.0
_DEFAULT_JITTER: float = 0.1
_SSE_MEDIA_TYPE: str = "text/event-stream"

#: Transient failures that trigger a reconnect rather than propagating. A
#: clean end-of-stream reconnects too (handled separately); anything outside
#: this set — including ``CancelledError``, ``HttpResponseError``, and
#: ``StreamingError`` — is fatal.
_TRANSIENT: tuple[type[BaseException], ...] = (
    ServiceRequestError,
    ServiceResponseError,
    OSError,
)


def _validate_event_stream_content_type(response: Response | AsyncResponse) -> None:
    """Reject a non-204 success response whose media type is not ``text/event-stream``.

    Inspects every ``Content-Type`` header value when present so duplicate
    conflicting headers are rejected alongside single non-SSE headers. Falls
    back to ``response.body.media_type()`` when no ``Content-Type`` header is
    set, and rejects responses where both are absent per WHATWG EventSource
    §9.2.

    Args:
        response: A successful non-204 HTTP response to validate.

    Raises:
        StreamingError: If ``Content-Type`` is absent or any declared media
            type essence is not ``text/event-stream``.
    """
    headers = response.headers.values("Content-Type")
    if headers:
        for header in headers:
            essence = header.split(";", 1)[0].strip().lower()
            if essence != _SSE_MEDIA_TYPE:
                raise StreamingError(
                    f"Expected Content-Type '{_SSE_MEDIA_TYPE}' for SSE response, got {header!r}"
                )
        return
    body = response.body
    media_type = body.media_type() if body is not None else None
    if media_type is None:
        raise StreamingError(
            f"Expected Content-Type '{_SSE_MEDIA_TYPE}' for SSE response, got missing Content-Type"
        )
    actual = f"{media_type.type}/{media_type.subtype}".lower()
    if actual != _SSE_MEDIA_TYPE:
        raise StreamingError(
            f"Expected Content-Type '{_SSE_MEDIA_TYPE}' for SSE response, got '{actual}'"
        )


def _resume_request(initial: Request, last_event_id: str | None) -> Request:
    """Return ``initial``, stamping ``Last-Event-ID`` when an id is known."""
    if last_event_id:
        return initial.with_header(_LAST_EVENT_ID, last_event_id)
    return initial


def _last_event_id_of(event: SseEvent, current: str | None) -> str | None:
    """Return the id to resume from after ``event``.

    An explicit empty id clears the stored id (per the SSE spec), so the next
    reconnect omits the ``Last-Event-ID`` header.
    """
    if event.id is not None:
        return event.id or None
    return current


def _next_backoff(
    retry_base: float, failures: int, max_backoff: float, jitter: float, rand: random.Random
) -> float:
    """Exponential backoff with an upward-only jitter, capped at ``max_backoff``.

    Jitter only lengthens the wait, so a fleet de-synchronises without any
    client reconnecting sooner than the computed delay.
    """
    bounded = min(max_backoff, retry_base * (2**failures))
    # cast required: random.Random.uniform is typed as returning Any in typeshed,
    # so mypy raises [no-any-return] without it.
    return cast(float, bounded * rand.uniform(1.0, 1.0 + jitter))


class SseConnection:
    """Synchronous reconnecting SSE stream.

    Iterate it (directly or via ``with``) to receive ``SseEvent``s across
    reconnections. Each (re)connection is dispatched through ``source`` — a
    ``Pipeline`` (run with a fresh dispatch context per connection) or a bare
    ``Request -> Response`` callable — so retry, auth, and tracing apply per
    connection.

    Args:
        source: A sync pipeline or a send-callable.
        initial_request: The request opening the stream; reused for every
            reconnection with an updated ``Last-Event-ID``.
        last_event_id: Seed id to resume a previously-interrupted stream.
        default_retry: Backoff base (seconds) used until the server sends a
            ``retry:`` value.
        max_backoff: Ceiling on any single reconnect delay.
        max_reconnects: Maximum consecutive failed reconnections before
            iteration raises. ``None`` reconnects indefinitely.
        jitter: Upward jitter fraction applied to the backoff.
        clock: Time source for backoff sleeps (injected for tests).
        rand: RNG for jitter (injected for tests).
        dispatch_factory: Builds the dispatch context per connection when
            ``source`` is a pipeline. Defaults to ``DispatchContext.noop``.
        reconnect: When ``True`` (default), automatically reconnect on clean
            EOF and transient transport errors per EventSource semantics
            (stopping permanently on HTTP 204). When ``False``, run a single
            request that ends cleanly on EOF and propagates transient errors
            unless closed.
    """

    __slots__ = (
        "_clock",
        "_closed",
        "_dispatch_factory",
        "_initial",
        "_iterated",
        "_jitter",
        "_last_event_id",
        "_lock",
        "_max_backoff",
        "_max_reconnects",
        "_rand",
        "_reconnect",
        "_response",
        "_retry_base",
        "_send",
    )

    def __init__(
        self,
        source: SyncPipelineLike | SendSync,
        initial_request: Request,
        *,
        last_event_id: str | None = None,
        default_retry: float = _DEFAULT_RETRY_SECONDS,
        max_backoff: float = _DEFAULT_MAX_BACKOFF,
        max_reconnects: int | None = None,
        jitter: float = _DEFAULT_JITTER,
        clock: Clock = SYSTEM_CLOCK,
        rand: random.Random | None = None,
        dispatch_factory: Callable[[], DispatchContext] | None = None,
        reconnect: bool = True,
    ) -> None:
        self._initial = initial_request
        self._last_event_id = last_event_id
        self._retry_base = default_retry
        self._max_backoff = max_backoff
        self._max_reconnects = max_reconnects
        self._jitter = jitter
        self._clock = clock
        self._rand = rand if rand is not None else random.Random()
        self._dispatch_factory = dispatch_factory or DispatchContext.noop
        self._reconnect = reconnect
        self._response: Response | None = None
        # The close-once flag is guarded by an explicit lock rather than relying
        # on the GIL, so cross-thread ``close`` stays race-free on free-threaded
        # CPython (PEP 703).
        self._lock = threading.Lock()
        self._closed = False
        self._iterated = False
        self._send = self._normalise(source)

    def _normalise(self, source: SyncPipelineLike | SendSync) -> SendSync:
        if isinstance(source, SyncPipelineLike):
            pipeline = source

            def send(request: Request) -> Response:
                return pipeline.run(request, self._dispatch_factory())

            return send
        return source

    def _release(self) -> None:
        """Release the currently-owned response exactly once.

        The read-and-clear of the response slot happens under ``_lock``, so two
        callers racing (for example ``close`` invoked from another thread while
        iteration parks in the transport) can never both observe the same
        response: only the caller that atomically takes the slot goes on to
        close it. The close itself runs outside the lock so a slow transport
        teardown never blocks a racing caller.
        """
        with self._lock:
            response = self._response
            self._response = None
        if response is not None:
            response.close()

    def _release_suppressing(self, primary: BaseException) -> None:
        """Release the response while ``primary`` is propagating.

        A failure raised by the release is demoted onto ``primary.__context__``
        instead of replacing ``primary``: the mid-stream failure the caller
        needs to see must never be masked by a secondary teardown error.
        """
        try:
            self._release()
        except BaseException as close_error:
            # Demoted, not swallowed: the primary exception re-raised by the
            # caller carries this teardown error on its ``__context__``.
            primary.__context__ = close_error

    def _release_reporting(self) -> None:
        """Release the finished response between reconnects, cleanly.

        This runs on an automatic clean-terminal rollover (a natural
        end-of-stream or an absorbed transient drop, with no error surfacing to
        the caller). A release failure here must not be turned into a thrown
        result that discards the events already delivered, so it is reported
        out-of-band and swallowed. An explicit `close` still propagates its
        release failure.
        """
        try:
            self._release()
        except Exception:
            _LOGGER.warning(
                "SSE response release failed on a clean reconnect rollover; "
                "swallowed to preserve already-delivered events",
                exc_info=True,
            )

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        """Close the connection: release the response and stop reconnecting.

        Idempotent and safe to call from any thread, including while another
        thread iterates. A second call is a no-op rather than a double-release.
        """
        with self._lock:
            self._closed = True
        self._release()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def __iter__(self) -> Iterator[SseEvent]:
        """Return the single-pass event iterator.

        Raises:
            RuntimeError: If the connection is already closed or was iterated
                before. An SSE stream cannot be restarted by re-iterating the
                facade; open a fresh connection instead.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("SseConnection is closed")
            if self._iterated:
                raise RuntimeError("SseConnection supports a single iteration")
            self._iterated = True
        return self._run()

    def _run(self) -> Iterator[SseEvent]:
        failures = 0
        last_error: BaseException | None = None
        try:
            while True:
                response = self._connect(_resume_request(self._initial, self._last_event_id))
                if response.status == Status.NO_CONTENT:
                    self._release_reporting()
                    return
                progressed, error = yield from self._stream(response)
                if not self._reconnect:
                    if self._is_closed():
                        self._release_reporting()
                        return
                    if error is not None:
                        raise error
                    self._release_reporting()
                    return
                if error is not None:
                    last_error = error
                self._release_reporting()
                if self._is_closed():
                    return
                if progressed:
                    failures = 0
                if self._max_reconnects is not None and failures >= self._max_reconnects:
                    raise ServiceResponseError("SSE reconnect budget exhausted") from last_error
                self._clock.sleep(
                    _next_backoff(
                        self._retry_base, failures, self._max_backoff, self._jitter, self._rand
                    )
                )
                failures += 1
        except BaseException as primary:
            # The loop only ever exits by raising — a mid-stream failure, an
            # exhausted reconnect budget, or ``GeneratorExit`` when the caller
            # stops early — so releasing here covers every termination path and
            # runs before the exception reaches the caller.
            self._release_suppressing(primary)
            raise

    def _connect(self, request: Request) -> Response:
        response = self._send(request)
        with self._lock:
            self._response = response
        if not response.status.is_success:
            self._release()
            raise HttpResponseError(response=response)
        if response.status != Status.NO_CONTENT:
            if response.body is None:
                self._release()
                raise ServiceResponseError("SSE response has no body")
            try:
                _validate_event_stream_content_type(response)
            except StreamingError as exc:
                self._release_suppressing(exc)
                raise
        return response

    def _stream(
        self, response: Response
    ) -> Generator[SseEvent, None, tuple[bool, BaseException | None]]:
        """Yield one connection's events; return (progressed, transient_error).

        A transient transport error mid-stream ends the generator normally (so
        the caller reconnects) and is returned so the caller can chain it as the
        cause if the reconnect budget is later exhausted; other exceptions
        propagate. A ``retry:`` hint that arrived without a data event is picked
        up from the parser's sticky state after iteration.

        Raises:
            ServiceResponseError: If the (successful) response carries no body.
                An SSE stream opened over a body-less response is a protocol
                violation and fails loudly rather than being treated as an
                immediately-empty stream.
        """
        progressed = False
        error: BaseException | None = None
        body = response.body
        if body is None:
            raise ServiceResponseError("SSE response has no body")
        parser = SseParser()
        try:
            for chunk in body.iter_bytes():
                parser.feed(chunk)
                for event in parser.drain():
                    self._last_event_id = _last_event_id_of(event, self._last_event_id)
                    progressed = True
                    yield event
            for event in parser.end():
                self._last_event_id = _last_event_id_of(event, self._last_event_id)
                progressed = True
                yield event
        except _TRANSIENT as exc:
            error = exc
        if parser.retry is not None:
            self._retry_base = parser.retry / 1000.0
        return progressed, error


class AsyncSseConnection:
    """Asynchronous twin of `SseConnection`.

    Mirrors the sync client exactly with ``async`` iteration semantics. Each
    (re)connection is dispatched through ``source`` — an ``AsyncPipeline`` (run
    with a fresh dispatch context per connection) or an async
    ``Request -> AsyncResponse`` callable. The response is closed through the
    shielded-cleanup convention, so a cancelled consumer still releases the
    transport handle before the cancellation continues to propagate.

    Args:
        source: An async pipeline or an async send-callable.
        initial_request: The request opening the stream; reused for every
            reconnection with an updated ``Last-Event-ID``.
        last_event_id: Seed id to resume a previously-interrupted stream.
        default_retry: Backoff base (seconds) used until the server sends a
            ``retry:`` value.
        max_backoff: Ceiling on any single reconnect delay.
        max_reconnects: Maximum consecutive failed reconnections before
            iteration raises. ``None`` reconnects indefinitely.
        jitter: Upward jitter fraction applied to the backoff.
        clock: Async time source for backoff sleeps (injected for tests).
        rand: RNG for jitter (injected for tests).
        dispatch_factory: Builds the dispatch context per connection when
            ``source`` is a pipeline. Defaults to ``DispatchContext.noop``.
        reconnect: When ``True`` (default), automatically reconnect on clean
            EOF and transient transport errors per EventSource semantics
            (stopping permanently on HTTP 204). When ``False``, run a single
            request that ends cleanly on EOF and propagates transient errors
            unless closed.
    """

    __slots__ = (
        "_clock",
        "_closed",
        "_dispatch_factory",
        "_initial",
        "_iterated",
        "_jitter",
        "_last_event_id",
        "_lock",
        "_max_backoff",
        "_max_reconnects",
        "_rand",
        "_reconnect",
        "_response",
        "_retry_base",
        "_send",
    )

    def __init__(
        self,
        source: AsyncPipelineLike | SendAsync,
        initial_request: Request,
        *,
        last_event_id: str | None = None,
        default_retry: float = _DEFAULT_RETRY_SECONDS,
        max_backoff: float = _DEFAULT_MAX_BACKOFF,
        max_reconnects: int | None = None,
        jitter: float = _DEFAULT_JITTER,
        clock: AsyncClock = ASYNC_SYSTEM_CLOCK,
        rand: random.Random | None = None,
        dispatch_factory: Callable[[], DispatchContext] | None = None,
        reconnect: bool = True,
    ) -> None:
        self._initial = initial_request
        self._last_event_id = last_event_id
        self._retry_base = default_retry
        self._max_backoff = max_backoff
        self._max_reconnects = max_reconnects
        self._jitter = jitter
        self._clock = clock
        self._rand = rand if rand is not None else random.Random()
        self._dispatch_factory = dispatch_factory or DispatchContext.noop
        self._reconnect = reconnect
        self._response: AsyncResponse | None = None
        # The close-once flag is guarded by an explicit lock, not the GIL, so
        # the slot read-and-clear stays race-free on free-threaded CPython even
        # when ``aclose`` is driven from a different thread's loop.
        self._lock = threading.Lock()
        self._closed = False
        self._iterated = False
        self._send = self._normalise(source)

    def _normalise(self, source: AsyncPipelineLike | SendAsync) -> SendAsync:
        if isinstance(source, AsyncPipelineLike):
            pipeline = source

            async def send(request: Request) -> AsyncResponse:
                return await pipeline.run(request, self._dispatch_factory())

            return send
        return source

    async def _arelease(self) -> None:
        """Release the currently-owned response exactly once, cancel-safely.

        The slot is taken under ``_lock`` so a racing releaser never closes the
        same response twice; the ``await`` runs outside the lock. The close is
        routed through ``_shielded_cleanup`` so a cancelled consumer still
        releases the transport handle before the cancellation continues.
        """
        with self._lock:
            response = self._response
            self._response = None
        if response is not None:
            await _shielded_cleanup(response.close())

    async def _arelease_suppressing(self, primary: BaseException) -> None:
        """Release the response while ``primary`` is propagating.

        A teardown failure is demoted onto ``primary.__context__`` rather than
        masking the primary exception the caller must see.
        """
        try:
            await self._arelease()
        except BaseException as close_error:
            # Demoted, not swallowed: the primary exception re-raised by the
            # caller carries this teardown error on its ``__context__``.
            primary.__context__ = close_error

    async def _arelease_reporting(self) -> None:
        """Release the finished response between reconnects, cleanly.

        Async twin of `SseConnection._release_reporting`: on an automatic
        clean-terminal rollover a release failure is reported out-of-band and
        swallowed so it cannot discard already-delivered events. An explicit
        `aclose` still propagates its release failure.
        """
        try:
            await self._arelease()
        except Exception:
            _LOGGER.warning(
                "SSE response release failed on a clean reconnect rollover; "
                "swallowed to preserve already-delivered events",
                exc_info=True,
            )

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed

    async def aclose(self) -> None:
        """Close the connection: release the response and stop reconnecting.

        Idempotent and cancel-safe; a second call is a no-op rather than a
        double-release.
        """
        with self._lock:
            self._closed = True
        await self._arelease()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __aiter__(self) -> AsyncIterator[SseEvent]:
        """Return the single-pass async event iterator.

        Raises:
            RuntimeError: If the connection is already closed or was iterated
                before. An SSE stream cannot be restarted by re-iterating the
                facade; open a fresh connection instead.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("AsyncSseConnection is closed")
            if self._iterated:
                raise RuntimeError("AsyncSseConnection supports a single iteration")
            self._iterated = True
        return self._events()

    def _backoff_delay(self, failures: int) -> float:
        return _next_backoff(
            self._retry_base, failures, self._max_backoff, self._jitter, self._rand
        )

    async def _events(self) -> AsyncIterator[SseEvent]:
        failures = 0
        last_error: BaseException | None = None
        try:
            while True:
                response = await self._connect(_resume_request(self._initial, self._last_event_id))
                if response.status == Status.NO_CONTENT:
                    await self._arelease_reporting()
                    return
                progressed = False
                body = response.body
                if body is None:
                    raise ServiceResponseError("SSE response has no body")
                stream = parse_async_events(body.aiter_bytes())
                try:
                    async with stream:
                        async for event in stream:
                            self._last_event_id = _last_event_id_of(event, self._last_event_id)
                            progressed = True
                            yield event
                except _TRANSIENT as exc:
                    if not self._reconnect:
                        if self._is_closed():
                            await self._arelease_reporting()
                            return
                        raise
                    last_error = exc
                if stream.retry is not None:
                    self._retry_base = stream.retry / 1000.0
                await self._arelease_reporting()
                if not self._reconnect or self._is_closed():
                    return
                if progressed:
                    failures = 0
                if self._max_reconnects is not None and failures >= self._max_reconnects:
                    raise ServiceResponseError("SSE reconnect budget exhausted") from last_error
                await self._clock.sleep(self._backoff_delay(failures))
                failures += 1
        except BaseException as primary:
            # Every loop exit is an exception (mid-stream failure, exhausted
            # budget, or the cancellation/close thrown into the generator), so
            # releasing here releases before propagating on all of them.
            await self._arelease_suppressing(primary)
            raise

    async def _connect(self, request: Request) -> AsyncResponse:
        response = await self._send(request)
        with self._lock:
            self._response = response
        if not response.status.is_success:
            await self._arelease()
            raise HttpResponseError(response=response)
        if response.status != Status.NO_CONTENT:
            if response.body is None:
                await self._arelease()
                raise ServiceResponseError("SSE response has no body")
            try:
                _validate_event_stream_content_type(response)
            except StreamingError as exc:
                await self._arelease_suppressing(exc)
                raise
        return response


__all__ = ["AsyncSseConnection", "SseConnection"]
