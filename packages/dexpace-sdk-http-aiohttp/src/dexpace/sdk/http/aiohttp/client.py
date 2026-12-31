# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""``AsyncHttpClient`` implementation backed by `aiohttp`.

``aiohttp`` exposes only an async API; this package therefore ships an
async transport without a sync twin. The adapter is a thin pass-through:

- Request bodies are forwarded to ``aiohttp`` via an async-iterable shim
  over `RequestBody.iter_bytes`, so uploads stream without buffering
  the full payload into memory. Each sync chunk read is pumped on a worker
  thread (``asyncio.to_thread``) so file/stream-backed bodies never block
  the event loop. When the body reports a known length and no
  ``Content-Length`` header is already present, the adapter sets one so
  ``aiohttp`` frames the request by length instead of falling back to
  ``Transfer-Encoding: chunked``.
- Response content streams through ``aiohttp.StreamReader``; we wrap it as
  an `AsyncResponseBody` so the SDK's body lifecycle (deferred
  read, deterministic close) is preserved.
- Transport exceptions are mapped to the SDK's typed error hierarchy.

For sync callers, use ``dexpace-sdk-http-stdlib``'s ``UrllibHttpClient`` or
``dexpace-sdk-http-requests``'s ``RequestsHttpClient``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from types import TracebackType
from typing import TYPE_CHECKING, Final, Self

import aiohttp
from dexpace.sdk.core.errors import (
    ServiceRequestError,
    ServiceRequestTimeoutError,
    ServiceResponseError,
    ServiceResponseTimeoutError,
)
from dexpace.sdk.core.http.common import http_header_name
from dexpace.sdk.core.http.common.headers import Headers
from dexpace.sdk.core.http.common.protocol import Protocol
from dexpace.sdk.core.http.request.request_body import _iter_body_chunks, _verify_empty_body
from dexpace.sdk.core.http.response.async_response import AsyncResponse
from dexpace.sdk.core.http.response.async_response_body import AsyncResponseBody
from dexpace.sdk.core.http.response.status import Status

if TYPE_CHECKING:
    from dexpace.sdk.core.http.request.request import Request
    from dexpace.sdk.core.http.request.request_body import RequestBody

_LOGGER: Final = logging.getLogger("dexpace.sdk.http.aiohttp")
_DEFAULT_TIMEOUT: Final[float] = 30.0
_UPLOAD_CHUNK: Final[int] = 8192
#: Methods whose semantics call for an explicit zero-length body substitution
#: when the caller supplies no payload (RFC 9110 §8.6).
_ZERO_LENGTH_METHODS: Final[frozenset[str]] = frozenset({"POST", "PUT", "PATCH"})


class AiohttpHttpClient:
    """Async ``HttpClient`` over an `aiohttp.ClientSession`.

    The client owns the session by default and releases it on ``aclose``.
    Pass an existing ``session`` to share connection pooling with other
    components; the caller is then responsible for closing it.

    Attributes:
        timeout: Per-phase request timeout in seconds, applied to both the
            connect and the socket-read phases via
            ``aiohttp.ClientTimeout(sock_connect=..., sock_read=...)`` so the
            two phases raise distinguishable exceptions. ``None`` disables the
            timeout entirely (not recommended).
    """

    __slots__ = ("_closed", "_owns_session", "_session", "timeout")

    def __init__(
        self,
        *,
        timeout: float | None = _DEFAULT_TIMEOUT,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        if timeout is not None and timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout}")
        self.timeout = timeout
        self._session = session
        self._owns_session = session is None
        self._closed = False

    async def execute(self, request: Request) -> AsyncResponse:
        if self._closed:
            raise ServiceRequestError("AiohttpHttpClient is closed")
        session = await self._ensure_session()
        timeout_cfg = _timeout_config(self.timeout)
        body_errors: list[ValueError] = []
        data = await _prepare_payload(request.body, body_errors)
        headers = _request_headers(_with_content_type(_frame_length(request), request.body))
        try:
            aio_response = await session.request(
                method=str(request.method),
                url=request.url.wire_form(),
                headers=headers,
                data=data,
                timeout=timeout_cfg,
                allow_redirects=False,
            )
        except aiohttp.ClientConnectorError as err:
            raise ServiceRequestError(f"Connect failed: {err}", error=err) from err
        except aiohttp.ConnectionTimeoutError as err:
            raise ServiceRequestTimeoutError(
                f"Connection to {request.url} timed out", error=err
            ) from err
        except TimeoutError as err:
            raise ServiceResponseTimeoutError(
                f"Request to {request.url} timed out", error=err
            ) from err
        except aiohttp.ClientResponseError as err:
            raise ServiceResponseError(f"Response error: {err}", error=err) from err
        except aiohttp.ClientError as err:
            body_err = _unwrap_body_error(err, body_errors)
            if body_err is not None:
                raise body_err from None
            raise ServiceRequestError(f"Transport error: {err}", error=err) from err
        return _adapt_response(request, aio_response)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._session is not None and self._owns_session:
            await self._session.close()
            self._session = None

    async def __aenter__(self) -> Self:
        await self._ensure_session()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            # Construct lazily so the session binds the running event loop.
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session


def _frame_length(request: Request) -> Headers:
    """Stamp ``Content-Length`` for a known-length body that lacks one.

    aiohttp frames a request by ``Content-Length`` when the header is present
    and otherwise falls back to ``Transfer-Encoding: chunked`` for any
    async-iterable payload — including a fully buffered, known-length body.
    Setting the length up front keeps known-length uploads (bytes, file)
    length-framed and wire-consistent with the other transports. A
    body-bearing method with no body at all gets an explicit
    ``Content-Length: 0`` per RFC 9110 §8.6, rather than leaving the request
    unframed.

    Args:
        request: The outgoing request.

    Returns:
        The request headers, with ``Content-Length`` added when the body
        reports a non-negative length, the method calls for a zero-length
        default, and no such header is already set.
    """
    body = request.body
    if body is None:
        if str(request.method) in _ZERO_LENGTH_METHODS:
            return request.headers.with_set(http_header_name.CONTENT_LENGTH, "0")
        return request.headers
    length = body.content_length()
    if length < 0 or http_header_name.CONTENT_LENGTH in request.headers:
        return request.headers
    return request.headers.with_set(http_header_name.CONTENT_LENGTH, str(length))


def _with_content_type(headers: Headers, body: RequestBody | None) -> Headers:
    """Keep a caller-supplied content-type; else derive one from the body.

    Args:
        headers: The headers computed so far (post-framing).
        body: The outgoing request body, if any.

    Returns:
        ``headers`` unchanged if a ``Content-Type`` is already present or
        there is no body to derive one from; otherwise ``headers`` with the
        body's `MediaType` set.
    """
    if headers.get(http_header_name.CONTENT_TYPE) is not None or body is None:
        return headers
    media = body.media_type()
    if media is None:
        return headers
    return headers.with_set(http_header_name.CONTENT_TYPE, str(media))


def _request_headers(headers: Headers) -> list[tuple[str, str]]:
    """Flatten ``Headers`` to a list of ``(name, value)`` pairs.

    aiohttp accepts the multi-pair form natively, which preserves repeated
    header names (``Set-Cookie``, ``Via``).
    """
    out: list[tuple[str, str]] = []
    for name, values in headers.items():
        for value in values:
            out.append((name, value))
    return out


async def _prepare_payload(
    body: RequestBody | None,
    body_errors: list[ValueError],
) -> AsyncIterator[bytes] | None:
    """Adapt a sync ``RequestBody`` to an async iterator for aiohttp.

    aiohttp accepts async iterables for streaming uploads. We wrap
    ``_iter_body_chunks`` so chunks are yielded one at a time without
    pre-buffering the full payload while verifying the byte count matches
    ``body.content_length()``. A body declaring zero length is verified
    eagerly before headers hit the wire so an early server response cannot
    race the length check.

    Args:
        body: The outgoing request body, or ``None``.
        body_errors: Single-element collector capturing any length-mismatch
            ``ValueError`` so ``execute`` can re-raise it directly if aiohttp
            wraps it in ``ClientConnectionError``.

    Returns:
        An async chunk iterator, or ``None`` for a body-less or verified
        zero-length request.
    """
    if body is None:
        return None
    if body.content_length() == 0:
        await asyncio.to_thread(_verify_empty_body, body, _UPLOAD_CHUNK)
        return None
    return _aiter_body(body, body_errors)


async def _aiter_body(
    body: RequestBody,
    body_errors: list[ValueError],
) -> AsyncIterator[bytes]:
    """Yield a sync body's chunks without blocking the event loop.

    ``RequestBody.iter_bytes`` is synchronous, and for file/stream-backed
    bodies each ``next`` is a blocking disk or socket read. Pulling chunks
    via ``asyncio.to_thread`` keeps those reads off the loop thread.

    Args:
        body: The request body to stream.
        body_errors: Collector receiving any length-mismatch ``ValueError``.

    Yields:
        Successive non-empty payload chunks.
    """
    try:
        iterator = await asyncio.to_thread(_iter_body_chunks, body, _UPLOAD_CHUNK)
        while True:
            chunk = await asyncio.to_thread(_next_chunk, iterator)
            if chunk is None:
                return
            if chunk:
                yield chunk
    except ValueError as err:
        body_errors.append(err)
        raise


def _next_chunk(iterator: Iterator[bytes]) -> bytes | None:
    """Advance a sync byte iterator by one step.

    Args:
        iterator: The iterator to advance.

    Returns:
        The next chunk, or ``None`` once the iterator is exhausted.
    """
    return next(iterator, None)


def _timeout_config(timeout: float | None) -> aiohttp.ClientTimeout | None:
    """Build per-phase aiohttp timeout budgets.

    Per-phase budgets (not a single ``total=``) ensure aiohttp raises the
    distinguishable ``ConnectionTimeoutError`` for a connect-phase stall
    and ``SocketTimeoutError`` for a read-phase stall, keeping the
    connect -> request-error / read -> response-error split consistent
    with the other transports.
    """
    if timeout is None:
        return None
    return aiohttp.ClientTimeout(sock_connect=timeout, sock_read=timeout)


def _unwrap_body_error(err: BaseException, body_errors: list[ValueError]) -> ValueError | None:
    """Return a recorded body-length ``ValueError`` found anywhere in ``err``'s chain."""
    if not body_errors:
        return None
    target = body_errors[0]
    seen: set[int] = set()
    stack: list[BaseException | None] = [err]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        if current is target:
            return target
        seen.add(id(current))
        stack.append(current.__cause__)
        stack.append(current.__context__)
    return None


def _adapt_response(request: Request, aio_response: aiohttp.ClientResponse) -> AsyncResponse:
    """Wrap ``aio_response``, releasing the connection if adaptation fails."""
    try:
        return _wrap_response(request, aio_response)
    except (ValueError, TypeError) as err:
        # A live response was received but could not be adapted (for
        # example a non-numeric status line surfaced by a nonconformant
        # peer). The native response must still be released — it is never
        # reachable again once this call raises, so leaving it open would
        # leak the underlying connection.
        aio_response.release()
        raise ServiceResponseError(f"Response adaptation failed: {err}", error=err) from err


def _wrap_response(request: Request, aio_response: aiohttp.ClientResponse) -> AsyncResponse:
    """Build an `AsyncResponse` from an `aiohttp.ClientResponse`.

    Status is total over integers (TRANSPORT-24): any HTTP status, in or out
    of the registered 100..599 band, named or not, is preserved on a live
    response so the body still reaches retry/error-map policies.

    Args:
        request: The originating request.
        aio_response: The aiohttp response to adapt.

    Returns:
        The wrapped async response.
    """
    status = Status(aio_response.status)
    headers = _inbound_headers(aio_response)
    reason = aio_response.reason
    content_length = _content_length(aio_response, headers)
    body = AsyncResponseBody.from_async_stream(
        _StreamReaderAdapter(aio_response), content_length=content_length
    )
    return AsyncResponse(
        request=request,
        protocol=_protocol(aio_response),
        status=status,
        headers=headers,
        reason=reason,
        body=body,
    )


def _inbound_headers(aio_response: aiohttp.ClientResponse) -> Headers:
    """Build response headers, dropping malformed lines, preserving obs-text.

    ``aio_response.headers`` is aiohttp's own already-parsed multidict; a name
    that fails the SDK's RFC 7230 token check (a stray space, for example)
    must not fail the whole response, so each pair is added individually and a
    rejected one is logged and skipped rather than propagated.

    Args:
        aio_response: The aiohttp response carrying the raw headers.

    Returns:
        The parsed, defensively-filtered response headers.
    """
    headers = Headers()
    for name, value in aio_response.headers.items():
        try:
            headers = headers.with_added(name, value)
        except ValueError:
            _LOGGER.warning("dropping malformed inbound response header: %r", name)
    return headers


def _protocol(aio_response: aiohttp.ClientResponse) -> Protocol:
    """Map aiohttp's reported HTTP version onto core's `Protocol`.

    Args:
        aio_response: The aiohttp response carrying a ``version`` namedtuple.

    Returns:
        The matching `Protocol`, defaulting to ``HTTP_1_1`` when the version
        is absent or unrecognised.
    """
    version = aio_response.version
    if version is None:
        return Protocol.HTTP_1_1
    pair = (version.major, version.minor)
    if pair == (1, 0):
        return Protocol.HTTP_1_0
    if pair[0] == 2:
        return Protocol.HTTP_2
    return Protocol.HTTP_1_1


class _StreamReaderAdapter:
    """``SupportsAsyncRead`` adapter over an `aiohttp.ClientResponse`.

    Owns the response handle; closing the adapter releases the connection
    back to the pool.
    """

    __slots__ = ("_closed", "_response")

    def __init__(self, response: aiohttp.ClientResponse) -> None:
        self._response = response
        self._closed = False

    async def read(self, size: int = -1) -> bytes:
        if self._closed:
            return b""
        try:
            if size < 0:
                return await self._response.content.read()
            return await self._response.content.read(size)
        except TimeoutError as err:
            raise ServiceResponseTimeoutError("Response body read timed out", error=err) from err
        except aiohttp.ClientError as err:
            raise ServiceResponseError(f"Response body read failed: {err}", error=err) from err

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._response.release()


def _content_length(aio_response: aiohttp.ClientResponse, headers: Headers) -> int:
    """Resolve the decoded body length for the constructed response body.

    aiohttp transparently decodes ``Content-Encoding`` (gzip/deflate/br), so
    the stream yields decompressed bytes whose count no longer matches the
    upstream ``Content-Length``. In that case the header is dropped to avoid
    advertising a length the body does not produce.

    Args:
        aio_response: The aiohttp response carrying the raw headers.
        headers: The parsed response headers.

    Returns:
        The non-negative ``Content-Length``, or ``-1`` when absent, invalid,
        or rendered inaccurate by a ``Content-Encoding``.
    """
    if http_header_name.CONTENT_ENCODING in headers:
        return -1
    raw = aio_response.headers.get("Content-Length")
    if raw is None:
        return -1
    try:
        return max(0, int(raw))
    except ValueError:
        return -1


__all__ = ["AiohttpHttpClient"]
