# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for async HTTP error body capture across core, codegen, and SSE (#102)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator, Sequence

import pytest

from dexpace.sdk.core.client.async_http_client import AsyncHttpClient
from dexpace.sdk.core.client.http_client import HttpClient
from dexpace.sdk.core.codegen import (
    AsyncDecodeSuccess,
    AsyncServiceCore,
    ServiceCore,
    StatusErrorMap,
)
from dexpace.sdk.core.errors import (
    ERROR_BODY_MAX_BYTES,
    HttpResponseError,
    ResourceNotFoundError,
    StreamClosedError,
)
from dexpace.sdk.core.http.common import Headers, MediaType, Protocol, Url
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.response import (
    AsyncLoggableResponseBody,
    AsyncResponse,
    AsyncResponseBody,
    Response,
    ResponseBody,
    Status,
)
from dexpace.sdk.core.http.sse import AsyncSseConnection, SseConnection
from dexpace.sdk.core.pipeline import AsyncPipeline, Pipeline
from dexpace.sdk.core.pipeline._async_recovery import afrom_status
from dexpace.sdk.core.pipeline._outcome import Failure


class _TrackingBody(ResponseBody):
    """Sync response body that records close calls and fails if read after close."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._consumed = False
        self.closed = False

    def media_type(self) -> MediaType | None:
        return MediaType.parse("application/json")

    def content_length(self) -> int:
        return len(self._data)

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        if self.closed:
            raise StreamClosedError()
        if self._consumed:
            raise RuntimeError("already consumed")
        self._consumed = True
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i : i + chunk_size]

    def close(self) -> None:
        self.closed = True


class _AsyncTrackingBody(AsyncResponseBody):
    """Async response body that records close calls and fails if read after close."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._consumed = False
        self.closed = False

    def media_type(self) -> MediaType | None:
        return MediaType.parse("application/json")

    def content_length(self) -> int:
        return len(self._data)

    async def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        if self.closed:
            raise StreamClosedError()
        if self._consumed:
            raise RuntimeError("already consumed")
        self._consumed = True
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i : i + chunk_size]

    async def close(self) -> None:
        self.closed = True


class _SyncFakeTransport(HttpClient):
    def __init__(self, status: int, body: bytes, headers: Sequence[tuple[str, str]] = ()) -> None:
        self._status = status
        self._body = body
        self._headers = list(headers)
        self.bodies: list[_TrackingBody] = []

    def execute(self, request: Request) -> Response:
        body = _TrackingBody(self._body)
        self.bodies.append(body)
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(self._status),
            headers=Headers(self._headers),
            body=body,
        )


class _AsyncFakeTransport(AsyncHttpClient):
    def __init__(self, status: int, body: bytes, headers: Sequence[tuple[str, str]] = ()) -> None:
        self._status = status
        self._body = body
        self._headers = list(headers)
        self.bodies: list[_AsyncTrackingBody] = []

    async def execute(self, request: Request) -> AsyncResponse:
        body = _AsyncTrackingBody(self._body)
        self.bodies.append(body)
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(self._status),
            headers=Headers(self._headers),
            body=body,
        )


def _req(url: str = "https://api.example.com/a") -> Request:
    return Request(method=Method.GET, url=Url.parse(url))


def _async_resp(status: Status, body: AsyncResponseBody | None = None) -> AsyncResponse:
    return AsyncResponse(
        request=_req(),
        protocol=Protocol.HTTP_1_1,
        status=status,
        body=body,
    )


# --------------------------------------------------------------------------- #
# HttpResponseError.aread_body                                                #
# --------------------------------------------------------------------------- #


async def test_aread_body_captures_and_caches_for_read_body() -> None:
    payload = b'{"code": "bad_email"}'
    body = _AsyncTrackingBody(payload)
    err = HttpResponseError(response=_async_resp(Status.UNPROCESSABLE_ENTITY, body=body))

    assert await err.aread_body() == payload
    assert await err.aread_body() == payload
    assert err.read_body() == payload
    assert err.read_body(7) == payload[:7]


async def test_aread_body_enforces_cap_and_explicit_limit() -> None:
    large = b"x" * (ERROR_BODY_MAX_BYTES + 4096)
    err = HttpResponseError(
        response=_async_resp(Status.BAD_REQUEST, body=AsyncResponseBody.from_bytes(large))
    )
    first = await err.aread_body()
    assert len(first) == ERROR_BODY_MAX_BYTES
    assert err.read_body() == first

    small_err = HttpResponseError(
        response=_async_resp(Status.BAD_REQUEST, body=AsyncResponseBody.from_bytes(b"0123456789"))
    )
    assert await small_err.aread_body(4) == b"0123"
    assert small_err.read_body() == b"0123"


async def test_aread_body_reads_async_loggable_body_repeatably() -> None:
    loggable = AsyncLoggableResponseBody(
        AsyncResponseBody.from_bytes(b'{"error":"boom"}', MediaType.parse("application/json"))
    )
    err = HttpResponseError(response=_async_resp(Status.BAD_REQUEST, body=loggable))
    assert await err.aread_body() == b'{"error":"boom"}'
    assert err.read_body() == b'{"error":"boom"}'
    assert await loggable.bytes() == b'{"error":"boom"}'


async def test_aread_body_edge_cases() -> None:
    assert await HttpResponseError(response=_async_resp(Status.BAD_REQUEST)).aread_body() == b""
    assert await HttpResponseError("no response").aread_body() == b""
    err = HttpResponseError(
        response=_async_resp(Status.BAD_REQUEST, body=AsyncResponseBody.from_bytes(b"data"))
    )
    with pytest.raises(ValueError, match="max_bytes must be non-negative"):
        await err.aread_body(-1)
    assert await err.aread_body(0) == b""


# --------------------------------------------------------------------------- #
# ServiceCore & AsyncServiceCore end-to-end error body capture                #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_service_core_preserves_error_body_and_closes_response(mode: str) -> None:
    payload = b'{"code": "bad_email"}'
    headers = [("Content-Type", "application/json")]
    if mode == "sync":
        transport = _SyncFakeTransport(422, payload, headers)
        core = ServiceCore(base_url="https://api.example.com", transport=transport)
        with pytest.raises(HttpResponseError) as excinfo:
            core.execute_request(_req(), response_type=dict)
        closed = transport.bodies[0].closed
    else:
        async_transport = _AsyncFakeTransport(422, payload, headers)
        async_core = AsyncServiceCore(base_url="https://api.example.com", transport=async_transport)
        with pytest.raises(HttpResponseError) as excinfo:
            await async_core.execute_request(_req(), response_type=dict)
        closed = async_transport.bodies[0].closed

    assert excinfo.value.read_body() == payload
    assert excinfo.value.read_body() == payload
    assert closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_service_core_preserves_mapped_and_unexpected_status_bodies(mode: str) -> None:
    errors = StatusErrorMap(by_status={404: ResourceNotFoundError})
    payload_404 = b'{"detail": "missing"}'
    payload_302 = b"redirect body"
    if mode == "sync":
        t404 = _SyncFakeTransport(404, payload_404)
        c404 = ServiceCore(base_url="https://api.example.com", transport=t404, errors=errors)
        with pytest.raises(ResourceNotFoundError) as exc404:
            c404.execute_request(_req(), response_type=dict)
        t302 = _SyncFakeTransport(302, payload_302)
        c302 = ServiceCore(base_url="https://api.example.com", pipeline=Pipeline(t302))
        with pytest.raises(HttpResponseError) as exc302:
            c302.execute_request(_req(), response_type=dict)
        closed_404, closed_302 = t404.bodies[0].closed, t302.bodies[0].closed
    else:
        at404 = _AsyncFakeTransport(404, payload_404)
        ac404 = AsyncServiceCore(base_url="https://api.example.com", transport=at404, errors=errors)
        with pytest.raises(ResourceNotFoundError) as exc404:
            await ac404.execute_request(_req(), response_type=dict)
        at302 = _AsyncFakeTransport(302, payload_302)
        ac302 = AsyncServiceCore(base_url="https://api.example.com", pipeline=AsyncPipeline(at302))
        with pytest.raises(HttpResponseError) as exc302:
            await ac302.execute_request(_req(), response_type=dict)
        closed_404, closed_302 = at404.bodies[0].closed, at302.bodies[0].closed

    assert exc404.value.read_body() == payload_404
    assert exc302.value.read_body() == payload_302
    assert closed_404
    assert closed_302


# --------------------------------------------------------------------------- #
# SseConnection & AsyncSseConnection end-to-end error body capture            #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_sse_connection_preserves_error_body_and_closes_response(mode: str) -> None:
    payload = b'{"error": "unauthorized"}'
    if mode == "sync":
        transport = _SyncFakeTransport(401, payload, [("Content-Type", "application/json")])
        with (
            Pipeline(transport) as pipeline,
            SseConnection(pipeline, _req(), max_reconnects=0) as conn,
            pytest.raises(HttpResponseError) as excinfo,
        ):
            list(conn)
        closed = transport.bodies[0].closed
    else:
        async_transport = _AsyncFakeTransport(401, payload, [("Content-Type", "application/json")])
        async with (
            AsyncPipeline(async_transport) as async_pipeline,
            AsyncSseConnection(async_pipeline, _req(), max_reconnects=0) as async_conn,
        ):
            with pytest.raises(HttpResponseError) as excinfo:
                _ = [event async for event in async_conn]
        closed = async_transport.bodies[0].closed

    assert excinfo.value.read_body() == payload
    assert closed


# --------------------------------------------------------------------------- #
# Regression tests: cache poisoning, already-consumed bodies, cancellation    #
# --------------------------------------------------------------------------- #


class _BlockingAsyncBody(AsyncResponseBody):
    """Async response body that pauses mid-stream so a task can be cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.closed = False

    def media_type(self) -> MediaType | None:
        return MediaType.parse("application/json")

    def content_length(self) -> int:
        return -1

    async def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        yield b'{"partial":'
        self.started.set()
        await asyncio.Event().wait()

    async def close(self) -> None:
        self.closed = True


async def test_read_body_before_aread_body_does_not_poison_cache() -> None:
    payload = b'{"code": "bad_request"}'
    err = HttpResponseError(
        response=_async_resp(Status.BAD_REQUEST, body=AsyncResponseBody.from_bytes(payload))
    )

    assert err.read_body() == b""
    assert await err.aread_body() == payload
    assert err.read_body() == payload
    assert err.read_body(8) == payload[:8]
    assert await err.aread_body() == payload


async def test_already_consumed_real_bodies_return_empty_in_read_and_aread_body() -> None:
    sync_body = ResponseBody.from_bytes(b"hello")
    assert sync_body.bytes() == b"hello"
    sync_resp = Response(
        request=_req(),
        protocol=Protocol.HTTP_1_1,
        status=Status.BAD_REQUEST,
        body=sync_body,
    )
    assert HttpResponseError(response=sync_resp).read_body() == b""

    async_body = AsyncResponseBody.from_bytes(b"hello")
    assert await async_body.bytes() == b"hello"
    async_err = HttpResponseError(response=_async_resp(Status.BAD_REQUEST, body=async_body))
    assert await async_err.aread_body() == b""
    assert async_err.read_body() == b""


async def test_already_consumed_real_body_in_async_decode_and_sse() -> None:
    decode_body = AsyncResponseBody.from_bytes(b"hello")
    assert await decode_body.bytes() == b"hello"
    handler = AsyncDecodeSuccess(StatusErrorMap())
    with pytest.raises(HttpResponseError) as decode_exc:
        await handler(_async_resp(Status.BAD_REQUEST, body=decode_body), dict)
    assert decode_exc.value.status is Status.BAD_REQUEST
    assert decode_exc.value.read_body() == b""

    sse_body = AsyncResponseBody.from_bytes(b"hello")
    assert await sse_body.bytes() == b"hello"

    class _PreConsumedSseTransport(AsyncHttpClient):
        async def execute(self, request: Request) -> AsyncResponse:
            return AsyncResponse(
                request=request,
                protocol=Protocol.HTTP_1_1,
                status=Status.UNAUTHORIZED,
                headers=Headers([("Content-Type", "application/json")]),
                body=sse_body,
            )

    async with (
        AsyncPipeline(_PreConsumedSseTransport()) as pipeline,
        AsyncSseConnection(pipeline, _req(), max_reconnects=0) as conn,
    ):
        with pytest.raises(HttpResponseError) as sse_exc:
            _ = [event async for event in conn]
    assert sse_exc.value.status is Status.UNAUTHORIZED
    assert sse_exc.value.read_body() == b""


async def test_cancellation_during_aread_body_and_async_decode_closes_response() -> None:
    direct_body = _BlockingAsyncBody()
    err = HttpResponseError(response=_async_resp(Status.INTERNAL_SERVER_ERROR, body=direct_body))
    direct_task = asyncio.create_task(err.aread_body())
    await direct_body.started.wait()
    direct_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await direct_task
    assert direct_body.closed

    decode_body = _BlockingAsyncBody()
    handler = AsyncDecodeSuccess(StatusErrorMap())
    decode_task = asyncio.create_task(
        handler(_async_resp(Status.INTERNAL_SERVER_ERROR, body=decode_body), dict)
    )
    await decode_body.started.wait()
    decode_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await decode_task
    assert decode_body.closed


async def test_aread_body_delegates_to_sync_response_body() -> None:
    payload = b'{"error": "from_sync"}'
    body = _TrackingBody(payload)
    sync_resp = Response(
        request=_req(),
        protocol=Protocol.HTTP_1_1,
        status=Status.BAD_REQUEST,
        body=body,
    )
    err = HttpResponseError(response=sync_resp)
    assert await err.aread_body() == payload
    assert err.read_body() == payload
    assert body.closed


async def test_afrom_status_populates_captured_body_and_keeps_response_repeatable() -> None:
    response = _async_resp(Status.BAD_REQUEST, body=AsyncResponseBody.from_bytes(b"bad req"))
    outcome = await afrom_status(response)
    assert isinstance(outcome, Failure)
    assert isinstance(outcome.error, HttpResponseError)
    assert outcome.error.read_body() == b"bad req"
    assert await outcome.error.aread_body() == b"bad req"
    assert isinstance(outcome.error.response, AsyncResponse)
    assert outcome.error.response.body is not None
    assert await outcome.error.response.body.bytes() == b"bad req"
