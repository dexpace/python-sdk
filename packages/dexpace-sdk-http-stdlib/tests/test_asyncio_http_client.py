# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for ``AsyncioHttpClient`` against an in-loop asyncio server."""

from __future__ import annotations

import asyncio
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from dexpace.sdk.core.errors import (
    ServiceRequestError,
    ServiceRequestTimeoutError,
    ServiceResponseError,
    ServiceResponseTimeoutError,
)
from dexpace.sdk.core.http.common import Url
from dexpace.sdk.core.http.common.headers import Headers
from dexpace.sdk.core.http.common.media_type import MediaType
from dexpace.sdk.core.http.common.protocol import Protocol
from dexpace.sdk.core.http.request import Method, Request, RequestBody
from dexpace.sdk.core.http.response import Status
from dexpace.sdk.http.stdlib import AsyncioHttpClient
from dexpace.sdk.http.stdlib import asyncio_http_client as _asyncio_mod

_Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def _handle_ok(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Minimal HTTP/1.1 server: reads until headers end, writes a fixed response."""
    while True:
        line = await reader.readline()
        if not line or line == b"\r\n":
            break
    body = b'{"ok":true}'
    writer.write(
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"Connection: close\r\n"
        b"\r\n" + body
    )
    await writer.drain()
    writer.close()


@pytest.fixture
async def server() -> AsyncIterator[str]:
    """Start an asyncio HTTP server on a random port; yield its base URL."""
    srv = await asyncio.start_server(_handle_ok, "127.0.0.1", 0)
    socks = srv.sockets
    assert socks, "server has no listening sockets"
    port = int(socks[0].getsockname()[1])
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.close()
        await srv.wait_closed()


async def test_get_round_trip(server: str) -> None:
    async with AsyncioHttpClient(timeout=5.0) as client:
        response = await client.execute(Request(method=Method.GET, url=Url.parse(f"{server}/")))
    assert response.status is Status.OK
    assert response.headers.get("content-type") == "application/json"
    body = response.body
    assert body is not None
    text = await body.string()
    assert text == '{"ok":true}'


async def test_connect_failure() -> None:
    client = AsyncioHttpClient(timeout=1.0)
    with pytest.raises(ServiceRequestError):
        await client.execute(Request(method=Method.GET, url=Url.parse("http://127.0.0.1:1/")))


def test_invalid_timeout_raises() -> None:
    with pytest.raises(ValueError):
        AsyncioHttpClient(timeout=0)


async def _serve(handler: _Handler) -> AsyncIterator[str]:
    srv = await asyncio.start_server(handler, "127.0.0.1", 0)
    socks = srv.sockets
    assert socks, "server has no listening sockets"
    port = int(socks[0].getsockname()[1])
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.close()
        await srv.wait_closed()


async def _read_request_head(reader: asyncio.StreamReader) -> list[str]:
    """Drain the request line and headers, returning the decoded lines."""
    lines: list[str] = []
    while True:
        line = await reader.readline()
        if not line or line == b"\r\n":
            break
        lines.append(line.decode("latin-1").rstrip("\r\n"))
    return lines


async def test_caller_host_header_is_preserved() -> None:
    # A caller-supplied Host must survive (virtual hosting); the transport
    # must not overwrite it with the bare URL host.
    seen: dict[str, str] = {}

    async def echo_host(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        for header in await _read_request_head(reader):
            name, _, value = header.partition(":")
            if name.strip().lower() == "host":
                seen["host"] = value.strip()
        body = b'{"ok":true}'
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
        await writer.drain()
        writer.close()

    gen = _serve(echo_host)
    base = await anext(gen)
    try:
        request = Request(method=Method.GET, url=Url.parse(f"{base}/"))
        request = request.with_header("Host", "virtual.example.com")
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(request),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert seen.get("host") == "virtual.example.com"


async def test_partial_body_maps_to_service_response_error() -> None:
    # Server promises more bytes than it sends, then drops the connection.
    async def short_body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\nonly-a-few-bytes"
        )
        await writer.drain()
        writer.close()

    gen = _serve(short_body)
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/"))) as response,
        ):
            assert response.body is not None
            with pytest.raises(ServiceResponseError):
                await response.body.bytes()
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_oversized_header_maps_to_service_response_error() -> None:
    # A header line longer than the reader limit makes readline raise a bare
    # ValueError; it must surface as a ServiceResponseError, not leak.
    async def oversized(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        giant = b"X-Big: " + b"a" * (128 * 1024)
        writer.write(b"HTTP/1.1 200 OK\r\n" + giant + b"\r\n\r\n")
        await writer.drain()
        writer.close()

    gen = _serve(oversized)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            with pytest.raises(ServiceResponseError):
                await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_read_timeout_maps_to_service_response_timeout() -> None:
    # Server accepts and reads the request, then stalls before replying.
    async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        await asyncio.sleep(5.0)
        writer.close()

    gen = _serve(stall)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=0.3) as client:
            with pytest.raises(ServiceResponseTimeoutError):
                await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


def _ok_response() -> bytes:
    body = b'{"ok":true}'
    return (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
    )


async def _collect_head(handler_sink: dict[str, list[str]]) -> _Handler:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handler_sink["head"] = await _read_request_head(reader)
        writer.write(_ok_response())
        await writer.drain()
        writer.close()

    return handler


def _header_value(head: list[str], name: str) -> str | None:
    for line in head:
        key, _, value = line.partition(":")
        if key.strip().lower() == name.lower():
            return value.strip()
    return None


@pytest.mark.req("TRANSPORT-11")
async def test_host_header_includes_non_default_port() -> None:
    # A non-default port must appear in the Host header (RFC 9112 §3.2).
    sink: dict[str, list[str]] = {}
    gen = _serve(await _collect_head(sink))
    base = await anext(gen)
    port = base.rsplit(":", 1)[1]
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/"))),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert _header_value(sink["head"], "host") == f"127.0.0.1:{port}"


@pytest.mark.req("TRANSPORT-26")
async def test_empty_post_body_sends_content_length_zero() -> None:
    # A body-bearing method with no payload must advertise
    # Content-Length: 0 (RFC 9110 §8.6).
    sink: dict[str, list[str]] = {}
    gen = _serve(await _collect_head(sink))
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(Request(method=Method.POST, url=Url.parse(f"{base}/"))),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert _header_value(sink["head"], "content-length") == "0"


@pytest.mark.req("TRANSPORT-26")
async def test_empty_get_omits_content_length() -> None:
    # A GET with no body must not gain a spurious Content-Length: 0.
    sink: dict[str, list[str]] = {}
    gen = _serve(await _collect_head(sink))
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/"))),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert _header_value(sink["head"], "content-length") is None


async def test_post_with_body_sets_content_length() -> None:
    sink: dict[str, list[str]] = {}
    gen = _serve(await _collect_head(sink))
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(
                Request(
                    method=Method.POST,
                    url=Url.parse(f"{base}/"),
                    body=RequestBody.from_string("hello"),
                )
            ),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert _header_value(sink["head"], "content-length") == "5"


async def test_plain_http_ignores_supplied_ssl_context() -> None:
    # A caller-supplied ssl_context must not trigger a TLS handshake on
    # a plain http:// URL — the request must still succeed over plaintext.
    async def ok(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(_ok_response())
        await writer.drain()
        writer.close()

    gen = _serve(ok)
    base = await anext(gen)
    ctx = ssl.create_default_context()
    try:
        async with (
            AsyncioHttpClient(timeout=5.0, ssl_context=ctx) as client,
            await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/"))) as response,
        ):
            assert response.status is Status.OK
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_chunked_response_raises_service_response_error() -> None:
    # A chunked response cannot be dechunked by this reference client, so
    # it must fail loudly rather than silently return an empty body.
    async def chunked(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
        )
        await writer.drain()
        writer.close()

    gen = _serve(chunked)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            with pytest.raises(ServiceResponseError):
                await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_multiline_transfer_encoding_with_chunked_not_first_raises() -> None:
    # Transfer-Encoding may be split across lines with ``chunked`` NOT
    # first (alongside a misleading Content-Length). The client must still
    # detect chunked framing and refuse to read the bytes as a fixed-length
    # body, rather than parsing chunk framing as the payload — the exact
    # message-framing ambiguity that enables request smuggling.
    async def multiline_te(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Transfer-Encoding: gzip\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Content-Length: 5\r\n"
            b"Connection: close\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
        )
        await writer.drain()
        writer.close()

    gen = _serve(multiline_te)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            with pytest.raises(ServiceResponseError):
                await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


def test_is_chunked_matches_coding_token_not_substring() -> None:
    # The chunked check matches the coding token exactly: a real ``chunked``
    # coding (alone, after other codings, or with parameters) trips it, but a
    # coding name that merely contains the substring ``chunked`` (``x-chunked``)
    # does not — so a benign coding is never mistaken for chunked framing.
    assert _asyncio_mod._is_chunked(Headers([("Transfer-Encoding", "chunked")]))
    assert _asyncio_mod._is_chunked(Headers([("Transfer-Encoding", "gzip, chunked")]))
    assert _asyncio_mod._is_chunked(
        Headers([("Transfer-Encoding", "gzip"), ("Transfer-Encoding", "chunked")])
    )
    assert _asyncio_mod._is_chunked(Headers([("Transfer-Encoding", "chunked ; foo=bar")]))
    assert not _asyncio_mod._is_chunked(Headers([("Transfer-Encoding", "x-chunked")]))
    assert not _asyncio_mod._is_chunked(Headers([("Transfer-Encoding", "gzip")]))


async def test_connection_close_framed_body_read_to_eof() -> None:
    # A response without Content-Length is connection-close framed; the
    # body must be read to EOF, not fabricated as empty.
    async def close_framed(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nstreamed-to-eof")
        await writer.drain()
        writer.close()

    gen = _serve(close_framed)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            response = await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
            body = response.body
            assert body is not None
            assert await body.string() == "streamed-to-eof"
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_in_range_unregistered_status_is_preserved() -> None:
    # IMP1: an in-range but unregistered status (218) must be carried through
    # to the pipeline with a readable body, not discarded.
    async def odd_status(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        body = b"this is fine"
        writer.write(
            b"HTTP/1.1 218 This Is Fine\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    gen = _serve(odd_status)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            response = await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
            assert int(response.status) == 218
            body = response.body
            assert body is not None
            assert await body.string() == "this is fine"
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


@pytest.mark.req("TRANSPORT-24")
async def test_out_of_range_status_surfaces_with_readable_body() -> None:
    # TRANSPORT-24: an out-of-range status (999) is total over integers now —
    # Status synthesizes a member rather than raising, so the response
    # surfaces intact instead of being discarded.
    async def weird_status(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(b"HTTP/1.1 999 Nope\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    gen = _serve(weird_status)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            response = await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
            assert int(response.status) == 999
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_non_numeric_status_token_raises_service_response_error() -> None:
    # A malformed status line (non-numeric token) is still a real parse
    # failure, distinct from Status's totality over valid integers.
    async def malformed_status(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(b"HTTP/1.1 OK Nope\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    gen = _serve(malformed_status)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            with pytest.raises(ServiceResponseError):
                await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_protocol_version_reported_from_status_line() -> None:
    # IMP7: report the actual HTTP version from the status line.
    async def http10(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    gen = _serve(http10)
    base = await anext(gen)
    try:
        async with AsyncioHttpClient(timeout=5.0) as client:
            response = await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
            assert response.protocol is Protocol.HTTP_1_0
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


async def test_content_type_derived_from_body_media_type() -> None:
    # A body with a declared media type but no caller-set Content-Type must
    # surface that type on the wire.
    sink: dict[str, list[str]] = {}
    gen = _serve(await _collect_head(sink))
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(
                Request(
                    method=Method.POST,
                    url=Url.parse(f"{base}/"),
                    body=RequestBody.from_bytes(b"{}", MediaType.of("application", "json")),
                )
            ),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert _header_value(sink["head"], "content-type") == "application/json"


async def test_explicit_content_type_is_authoritative() -> None:
    sink: dict[str, list[str]] = {}
    gen = _serve(await _collect_head(sink))
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(
                Request(
                    method=Method.POST,
                    url=Url.parse(f"{base}/"),
                    headers=Headers([("Content-Type", "text/plain")]),
                    body=RequestBody.from_bytes(b"{}", MediaType.of("application", "json")),
                )
            ),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert _header_value(sink["head"], "content-type") == "text/plain"


async def test_stale_content_length_header_is_recomputed() -> None:
    # A caller-supplied Content-Length that disagrees with the real body must
    # never reach the wire: trusting it would make the peer wait for bytes
    # that never arrive.
    sink: dict[str, list[str]] = {}
    gen = _serve(await _collect_head(sink))
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(
                Request(
                    method=Method.POST,
                    url=Url.parse(f"{base}/"),
                    headers=Headers([("Content-Length", "999")]),
                    body=RequestBody.from_bytes(b"hello world"),
                )
            ),
        ):
            pass
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert _header_value(sink["head"], "content-length") == "11"


@pytest.mark.req("ASYNC-19")
async def test_per_call_timeout_overrides_client_default() -> None:
    # A per-request timeout must reach the connect wait_for call, not just
    # the client's own constructor default. Proven by racing a *short*
    # per-call timeout against a blackhole address and a *long* constructor
    # default: if the override were ignored, this would hang for the full
    # 30s default instead of failing in well under a second.
    start = time.monotonic()
    async with AsyncioHttpClient(timeout=30.0) as client:
        with pytest.raises(ServiceRequestTimeoutError):
            await asyncio.wait_for(
                client.execute(
                    Request(
                        method=Method.GET,
                        url=Url.parse("http://10.255.255.1:81/"),
                        timeout=0.3,
                    )
                ),
                timeout=5.0,
            )
    assert time.monotonic() - start < 5.0


async def test_response_content_type_is_parsed() -> None:
    # The response body must expose the declared Content-Type, not always
    # None.
    async def json_response(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        body = b"{}"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    gen = _serve(json_response)
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/"))) as response,
        ):
            body = response.body
            assert body is not None
            assert body.media_type() == MediaType.of("application", "json")
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


@pytest.mark.req("ASYNC-7", "TRANSPORT-7")
async def test_cancelled_task_propagates_natively_and_closes_connection() -> None:
    # Cancelling the task running execute() must propagate asyncio.CancelledError
    # unmodified (not swallowed, not converted to an SdkError) and must still
    # tear down the underlying connection.
    accepted = asyncio.Event()

    async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        accepted.set()
        await asyncio.sleep(30.0)
        writer.close()

    gen = _serve(stall)
    base = await anext(gen)
    try:
        client = AsyncioHttpClient(timeout=30.0)
        task = asyncio.create_task(
            client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/")))
        )
        await accepted.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


@pytest.mark.req("TRANSPORT-14")
async def test_malformed_inbound_header_dropped_others_preserved() -> None:
    # A single malformed header name (one `Headers` rejects, e.g. containing
    # a space) must be dropped without losing the good headers before *or*
    # after it, and without aborting the exchange. `Headers`' bulk
    # constructor raises on the first invalid entry rather than skipping it,
    # so this exercises the per-entry lenient construction in
    # `_read_headers`.
    async def malformed(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        body = b"hi"
        writer.write(
            b"HTTP/1.1 200 OK\r\nX-Good: ok\r\nBad Name: x\r\nX-After: yes\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    gen = _serve(malformed)
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=5.0) as client,
            await client.execute(Request(method=Method.GET, url=Url.parse(f"{base}/"))) as response,
        ):
            assert response.headers.get("x-good") == "ok"
            assert response.headers.get("x-after") == "yes"
            assert "bad name" not in response.headers.names()
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


@pytest.mark.parametrize("with_length", [False, True])
async def test_sse_events_arrive_incrementally(with_length: bool) -> None:
    """SSE events arrive before EOF for AsyncioHttpClient (#151)."""
    from dexpace.sdk.core.http.sse import AsyncSseConnection

    ack = asyncio.Event()

    async def sse_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        payloads = [b"data: 0\n\n", b"data: 1\n\n"]
        head = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        if with_length:
            head += f"Content-Length: {sum(len(p) for p in payloads)}\r\n".encode()
        head += b"Connection: close\r\n\r\n"
        writer.write(head)
        await writer.drain()
        for idx, chunk in enumerate(payloads):
            if idx > 0:
                try:
                    await asyncio.wait_for(ack.wait(), timeout=2.0)
                except TimeoutError:
                    writer.close()
                    return
            writer.write(chunk)
            await writer.drain()
        writer.close()

    gen = _serve(sse_server)
    base = await anext(gen)
    try:
        request = Request(method=Method.GET, url=Url.parse(f"{base}/"))
        received: list[str] = []
        async with (
            AsyncioHttpClient(timeout=2.0) as client,
            AsyncSseConnection(
                client.execute, request, default_retry=0.01, max_reconnects=0
            ) as events,
        ):
            async for event in events:
                received.append(event.data)
                if len(received) == 1:
                    ack.set()
                elif len(received) == 2:
                    break
        assert received == ["0", "1"]
    finally:
        ack.set()
        with pytest.raises(StopAsyncIteration):
            await anext(gen)


@pytest.mark.parametrize(
    ("method", "status_line"),
    [
        (Method.HEAD, b"HTTP/1.1 200 OK"),
        (Method.GET, b"HTTP/1.1 204 No Content"),
        (Method.GET, b"HTTP/1.1 304 Not Modified"),
    ],
)
async def test_bodyless_responses_with_content_length_return_empty_body(
    method: Method,
    status_line: bytes,
) -> None:
    """HEAD, 204, and 304 responses carry no wire body even with Content-Length."""

    async def bodyless(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request_head(reader)
        writer.write(status_line + b"\r\nContent-Length: 1000\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    gen = _serve(bodyless)
    base = await anext(gen)
    try:
        async with (
            AsyncioHttpClient(timeout=2.0) as client,
            await client.execute(Request(method=method, url=Url.parse(f"{base}/"))) as response,
        ):
            assert response.headers.get("content-length") == "1000"
            assert response.body is not None
            assert await response.body.bytes() == b""
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
