# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Regression tests for SSE reconnect defaults, 204 termination, and Content-Type validation (#101)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator, Sequence

import pytest

from dexpace.sdk.core.client.async_http_client import AsyncHttpClient
from dexpace.sdk.core.client.http_client import HttpClient
from dexpace.sdk.core.codegen import AsyncServiceCore, Operation, OperationInput, ServiceCore
from dexpace.sdk.core.errors import ServiceResponseError, StreamingError
from dexpace.sdk.core.http.common import Headers, MediaType, Protocol, Url
from dexpace.sdk.core.http.request import Method, Request, RequestBody
from dexpace.sdk.core.http.response import (
    AsyncResponse,
    AsyncResponseBody,
    Response,
    ResponseBody,
    Status,
)
from dexpace.sdk.core.http.sse import AsyncSseConnection, SseConnection
from dexpace.sdk.core.pipeline import AsyncPipeline, Pipeline

_BASE = "https://api.example.com"
_SSE = [("Content-Type", "text/event-stream")]


class _TrackingBody(ResponseBody):
    def __init__(
        self,
        chunks: Sequence[bytes],
        *,
        error: BaseException | None = None,
        media: MediaType | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._error = error
        self._media = media
        self.closed = False

    def media_type(self) -> MediaType | None:
        return self._media

    def content_length(self) -> int:
        return -1

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        del chunk_size
        yield from self._chunks
        if self._error is not None:
            raise self._error

    def close(self) -> None:
        self.closed = True


class _AsyncTrackingBody(AsyncResponseBody):
    def __init__(
        self,
        chunks: Sequence[bytes],
        *,
        error: BaseException | None = None,
        media: MediaType | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._error = error
        self._media = media
        self.closed = False

    def media_type(self) -> MediaType | None:
        return self._media

    def content_length(self) -> int:
        return -1

    async def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        del chunk_size
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error

    async def close(self) -> None:
        self.closed = True


type _Step = tuple[int, Sequence[tuple[str, str]], Sequence[bytes] | None, BaseException | None]


class _FakeSyncTransport(HttpClient):
    def __init__(self, *script: _Step) -> None:
        self._script = script
        self.seen: list[Request] = []
        self.bodies: list[_TrackingBody | None] = []

    def execute(self, request: Request) -> Response:
        if len(self.seen) >= 5:
            raise AssertionError("unexpected infinite reconnect loop")
        idx = min(len(self.seen), len(self._script) - 1)
        self.seen.append(request)
        status, headers, chunks, err = self._script[idx]
        body = _TrackingBody(chunks, error=err) if chunks is not None else None
        self.bodies.append(body)
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(list(headers)),
            body=body,
        )


class _FakeAsyncTransport(AsyncHttpClient):
    def __init__(self, *script: _Step) -> None:
        self._script = script
        self.seen: list[Request] = []
        self.bodies: list[_AsyncTrackingBody | None] = []

    async def execute(self, request: Request) -> AsyncResponse:
        if len(self.seen) >= 5:
            raise AssertionError("unexpected infinite reconnect loop")
        idx = min(len(self.seen), len(self._script) - 1)
        self.seen.append(request)
        status, headers, chunks, err = self._script[idx]
        body = _AsyncTrackingBody(chunks, error=err) if chunks is not None else None
        self.bodies.append(body)
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=Status(status),
            headers=Headers(list(headers)),
            body=body,
        )


class _NoSleepClock:
    def now(self) -> float:
        return 0.0

    def monotonic(self) -> float:
        return 0.0

    def sleep(self, duration: float) -> None:
        del duration


class _AsyncNoSleepClock:
    def now(self) -> float:
        return 0.0

    def monotonic(self) -> float:
        return 0.0

    async def sleep(self, duration: float) -> None:
        del duration


def _req(url: str = f"{_BASE}/stream") -> Request:
    return Request(method=Method.GET, url=Url.parse(url))


# --------------------------------------------------------------------------- #
# ServiceCore.events() / AsyncServiceCore.events() single-request default     #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_service_core_events_post_ends_cleanly_after_one_request(mode: str) -> None:
    stream_step: _Step = (200, _SSE, [b"retry: 1\ndata: hi\n\n"], None)
    chat = Operation(name="chat", method=Method.POST, path="/chat")
    inp = OperationInput(body=RequestBody.from_bytes(b"{}"))
    if mode == "sync":
        t = _FakeSyncTransport(stream_step, stream_step)
        core = ServiceCore(base_url=_BASE, transport=t)
        with core.events(chat, inp, lambda _ev, data: data) as stream:
            items = list(stream)
        seen = t.seen
    else:
        at = _FakeAsyncTransport(stream_step, stream_step)
        acore = AsyncServiceCore(base_url=_BASE, transport=at)
        async with acore.events(chat, inp, lambda _ev, data: data) as astream:
            items = [item async for item in astream]
        seen = at.seen

    assert items == ["hi"]
    assert len(seen) == 1


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_service_core_events_reconnect_true_rejects_request_with_body(mode: str) -> None:
    chat = Operation(name="chat", method=Method.POST, path="/chat")
    inp = OperationInput(body=RequestBody.from_bytes(b"{}"))
    if mode == "sync":
        core = ServiceCore(base_url=_BASE, transport=_FakeSyncTransport())
        with pytest.raises(ValueError, match="reconnect"):
            core.events(chat, inp, lambda _ev, data: data, reconnect=True)
    else:
        acore = AsyncServiceCore(base_url=_BASE, transport=_FakeAsyncTransport())
        with pytest.raises(ValueError, match="reconnect"):
            acore.events(chat, inp, lambda _ev, data: data, reconnect=True)


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_service_core_events_reconnect_true_follows_eventsource_until_204(
    mode: str,
) -> None:
    op = Operation(name="watch", method=Method.GET, path="/events")
    steps: tuple[_Step, ...] = (
        (200, _SSE, [b"retry: 1\nid: 1\ndata: a\n\n"], None),
        (200, _SSE, [b"id: 2\ndata: b\n\n"], None),
        (204, [], None, None),
    )
    if mode == "sync":
        t = _FakeSyncTransport(*steps)
        core = ServiceCore(base_url=_BASE, transport=t)
        with core.events(op, OperationInput(), lambda _ev, data: data, reconnect=True) as stream:
            items = list(stream)
        seen = t.seen
    else:
        at = _FakeAsyncTransport(*steps)
        acore = AsyncServiceCore(base_url=_BASE, transport=at)
        async with acore.events(
            op, OperationInput(), lambda _ev, data: data, reconnect=True
        ) as astream:
            items = [item async for item in astream]
        seen = at.seen

    assert items == ["a", "b"]
    assert len(seen) == 3
    assert seen[1].headers.get("Last-Event-ID") == "1"
    assert seen[2].headers.get("Last-Event-ID") == "2"


# --------------------------------------------------------------------------- #
# SseConnection / AsyncSseConnection: reconnect=False, 204, wrong Content-Type
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_sse_connection_reconnect_false_ends_on_eof_and_propagates_error(mode: str) -> None:
    clean: _Step = (
        200,
        [("Content-Type", "TEXT/EVENT-STREAM; charset=utf-8")],
        [b"data: ok\n\n"],
        None,
    )
    dropping: _Step = (200, _SSE, [b"data: first\n\n"], ServiceResponseError("dropped"))
    if mode == "sync":
        t_clean = _FakeSyncTransport(clean)
        with Pipeline(t_clean) as p, SseConnection(p, _req(), reconnect=False) as conn:
            events = [ev.data for ev in conn]
        assert events == ["ok"]
        assert len(t_clean.seen) == 1
        assert t_clean.bodies[0] is not None and t_clean.bodies[0].closed

        t_drop = _FakeSyncTransport(dropping)
        with (
            Pipeline(t_drop) as p2,
            SseConnection(p2, _req(), reconnect=False) as conn2,
            pytest.raises(ServiceResponseError, match="dropped"),
        ):
            list(conn2)
        assert len(t_drop.seen) == 1
        assert t_drop.bodies[0] is not None and t_drop.bodies[0].closed
    else:
        at_clean = _FakeAsyncTransport(clean)
        async with (
            AsyncPipeline(at_clean) as ap,
            AsyncSseConnection(ap, _req(), reconnect=False) as aconn,
        ):
            events = [ev.data async for ev in aconn]
        assert events == ["ok"]
        assert len(at_clean.seen) == 1
        assert at_clean.bodies[0] is not None and at_clean.bodies[0].closed

        at_drop = _FakeAsyncTransport(dropping)
        async with (
            AsyncPipeline(at_drop) as ap2,
            AsyncSseConnection(ap2, _req(), reconnect=False) as aconn2,
        ):
            with pytest.raises(ServiceResponseError, match="dropped"):
                _ = [ev async for ev in aconn2]
        assert len(at_drop.seen) == 1
        assert at_drop.bodies[0] is not None and at_drop.bodies[0].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_sse_connection_204_stops_reconnecting_and_closes(mode: str) -> None:
    step_204: _Step = (204, [], [b""], None)
    if mode == "sync":
        t = _FakeSyncTransport(step_204, step_204)
        with (
            Pipeline(t) as p,
            SseConnection(p, _req(), reconnect=True, clock=_NoSleepClock()) as conn,
        ):
            events = list(conn)
        assert events == []
        assert len(t.seen) == 1
        assert t.bodies[0] is not None and t.bodies[0].closed
    else:
        at = _FakeAsyncTransport(step_204, step_204)
        async with (
            AsyncPipeline(at) as ap,
            AsyncSseConnection(ap, _req(), reconnect=True, clock=_AsyncNoSleepClock()) as aconn,
        ):
            events = [ev async for ev in aconn]
        assert events == []
        assert len(at.seen) == 1
        assert at.bodies[0] is not None and at.bodies[0].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("bad_ct", ["text/html; charset=utf-8", "application/json", ""])
async def test_sse_connection_wrong_content_type_fails_permanently(mode: str, bad_ct: str) -> None:
    bad: _Step = (200, [("Content-Type", bad_ct)], [b"<html>login</html>"], None)
    if mode == "sync":
        t = _FakeSyncTransport(bad, bad)
        with (
            Pipeline(t) as p,
            SseConnection(p, _req(), reconnect=True, clock=_NoSleepClock()) as conn,
            pytest.raises(StreamingError, match="text/event-stream"),
        ):
            list(conn)
        assert len(t.seen) == 1
        assert t.bodies[0] is not None and t.bodies[0].closed
    else:
        at = _FakeAsyncTransport(bad, bad)
        async with (
            AsyncPipeline(at) as ap,
            AsyncSseConnection(ap, _req(), reconnect=True, clock=_AsyncNoSleepClock()) as aconn,
        ):
            with pytest.raises(StreamingError, match="text/event-stream"):
                _ = [ev async for ev in aconn]
        assert len(at.seen) == 1
        assert at.bodies[0] is not None and at.bodies[0].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_sse_connection_missing_content_type_raises_and_closes(mode: str) -> None:
    missing: _Step = (200, [], [b"data: hello\n\n"], None)
    if mode == "sync":
        t = _FakeSyncTransport(missing, missing)
        with (
            Pipeline(t) as p,
            SseConnection(p, _req(), reconnect=True, clock=_NoSleepClock()) as conn,
            pytest.raises(StreamingError, match="text/event-stream"),
        ):
            list(conn)
        assert len(t.seen) == 1
        assert t.bodies[0] is not None and t.bodies[0].closed
    else:
        at = _FakeAsyncTransport(missing, missing)
        async with (
            AsyncPipeline(at) as ap,
            AsyncSseConnection(ap, _req(), reconnect=True, clock=_AsyncNoSleepClock()) as aconn,
        ):
            with pytest.raises(StreamingError, match="text/event-stream"):
                _ = [ev async for ev in aconn]
        assert len(at.seen) == 1
        assert at.bodies[0] is not None and at.bodies[0].closed


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "headers",
    [
        [("Content-Type", "text/event-stream"), ("Content-Type", "text/plain")],
        [("Content-Type", "application/json"), ("Content-Type", "text/event-stream")],
    ],
)
async def test_sse_connection_duplicate_conflicting_content_type_raises(
    mode: str, headers: list[tuple[str, str]]
) -> None:
    step: _Step = (200, headers, [b"data: hello\n\n"], None)
    if mode == "sync":
        t = _FakeSyncTransport(step)
        with (
            Pipeline(t) as p,
            SseConnection(p, _req(), reconnect=False) as conn,
            pytest.raises(StreamingError, match="text/event-stream"),
        ):
            list(conn)
        assert len(t.seen) == 1
        assert t.bodies[0] is not None and t.bodies[0].closed
    else:
        at = _FakeAsyncTransport(step)
        async with (
            AsyncPipeline(at) as ap,
            AsyncSseConnection(ap, _req(), reconnect=False) as aconn,
        ):
            with pytest.raises(StreamingError, match="text/event-stream"):
                _ = [ev async for ev in aconn]
        assert len(at.seen) == 1
        assert at.bodies[0] is not None and at.bodies[0].closed


class _CloseInterruptSyncBody(ResponseBody):
    """Sync SSE body that raises OSError when closed mid-stream."""

    def __init__(self) -> None:
        self._closed_ev = threading.Event()
        self.closed = False

    def media_type(self) -> MediaType | None:
        return MediaType.parse("text/event-stream")

    def content_length(self) -> int:
        return -1

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        del chunk_size
        yield b"data: one\n\n"
        self._closed_ev.wait(timeout=5.0)
        raise OSError("socket closed")

    def close(self) -> None:
        self.closed = True
        self._closed_ev.set()


class _CloseInterruptAsyncBody(AsyncResponseBody):
    """Async SSE body that raises OSError when closed mid-stream."""

    def __init__(self) -> None:
        self._closed_ev = asyncio.Event()
        self.closed = False

    def media_type(self) -> MediaType | None:
        return MediaType.parse("text/event-stream")

    def content_length(self) -> int:
        return -1

    async def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        del chunk_size
        yield b"data: one\n\n"
        await self._closed_ev.wait()
        raise OSError("socket closed")

    async def close(self) -> None:
        self.closed = True
        self._closed_ev.set()


def test_sse_connection_concurrent_close_with_reconnect_false_ends_cleanly_sync() -> None:
    body = _CloseInterruptSyncBody()
    got_first = threading.Event()
    received: list[str] = []
    caught: list[BaseException] = []

    def send(req: Request) -> Response:
        return Response(
            request=req,
            protocol=Protocol.HTTP_1_1,
            status=Status.OK,
            headers=Headers(_SSE),
            body=body,
        )

    conn = SseConnection(send, _req(), reconnect=False)

    def consume() -> None:
        try:
            for ev in conn:
                received.append(ev.data)
                got_first.set()
        except BaseException as exc:  # pragma: no cover - asserted empty below
            caught.append(exc)

    thread = threading.Thread(target=consume)
    thread.start()
    assert got_first.wait(timeout=5.0)
    conn.close()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert caught == []
    assert received == ["one"]
    assert body.closed


async def test_sse_connection_concurrent_aclose_with_reconnect_false_ends_cleanly_async() -> None:
    body = _CloseInterruptAsyncBody()
    got_first = asyncio.Event()
    received: list[str] = []

    async def send(req: Request) -> AsyncResponse:
        return AsyncResponse(
            request=req,
            protocol=Protocol.HTTP_1_1,
            status=Status.OK,
            headers=Headers(_SSE),
            body=body,
        )

    conn = AsyncSseConnection(send, _req(), reconnect=False)

    async def consume() -> None:
        async for ev in conn:
            received.append(ev.data)
            got_first.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(got_first.wait(), timeout=5.0)
    await conn.aclose()
    await asyncio.wait_for(task, timeout=5.0)
    assert received == ["one"]
    assert body.closed


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_service_core_events_reconnect_true_rejects_empty_bytes_body(mode: str) -> None:
    chat = Operation(name="chat", method=Method.POST, path="/chat")
    inp = OperationInput(body=RequestBody.from_bytes(b""))
    if mode == "sync":
        core = ServiceCore(base_url=_BASE, transport=_FakeSyncTransport())
        with pytest.raises(ValueError, match="reconnect"):
            core.events(chat, inp, lambda _ev, data: data, reconnect=True)
    else:
        acore = AsyncServiceCore(base_url=_BASE, transport=_FakeAsyncTransport())
        with pytest.raises(ValueError, match="reconnect"):
            acore.events(chat, inp, lambda _ev, data: data, reconnect=True)


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_sse_connection_reconnect_false_with_max_reconnects_zero(mode: str) -> None:
    clean: _Step = (200, _SSE, [b"data: ok\n\n"], None)
    dropping: _Step = (200, _SSE, [b"data: first\n\n"], ServiceResponseError("mid-stream"))
    if mode == "sync":
        t_clean = _FakeSyncTransport(clean)
        with (
            Pipeline(t_clean) as p,
            SseConnection(p, _req(), reconnect=False, max_reconnects=0) as conn,
        ):
            assert [ev.data for ev in conn] == ["ok"]
        assert len(t_clean.seen) == 1
        assert t_clean.bodies[0] is not None and t_clean.bodies[0].closed

        t_drop = _FakeSyncTransport(dropping)
        with (
            Pipeline(t_drop) as p2,
            SseConnection(p2, _req(), reconnect=False, max_reconnects=0) as conn2,
            pytest.raises(ServiceResponseError, match="mid-stream"),
        ):
            list(conn2)
        assert len(t_drop.seen) == 1
        assert t_drop.bodies[0] is not None and t_drop.bodies[0].closed
    else:
        at_clean = _FakeAsyncTransport(clean)
        async with (
            AsyncPipeline(at_clean) as ap,
            AsyncSseConnection(ap, _req(), reconnect=False, max_reconnects=0) as aconn,
        ):
            assert [ev.data async for ev in aconn] == ["ok"]
        assert len(at_clean.seen) == 1
        assert at_clean.bodies[0] is not None and at_clean.bodies[0].closed

        at_drop = _FakeAsyncTransport(dropping)
        async with (
            AsyncPipeline(at_drop) as ap2,
            AsyncSseConnection(ap2, _req(), reconnect=False, max_reconnects=0) as aconn2,
        ):
            with pytest.raises(ServiceResponseError, match="mid-stream"):
                _ = [ev async for ev in aconn2]
        assert len(at_drop.seen) == 1
        assert at_drop.bodies[0] is not None and at_drop.bodies[0].closed
