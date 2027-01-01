# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for percent-encoding the asyncio request target."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from dexpace.sdk.core.http.common import Url
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.http.stdlib import AsyncioHttpClient

_Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def _serve(handler: _Handler) -> AsyncIterator[str]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    socks = server.sockets
    assert socks
    port = int(socks[0].getsockname()[1])
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


async def test_request_target_percent_encodes_path() -> None:
    # The path is written into the request line raw, so space, non-ASCII and
    # delimiters must be percent-encoded; existing escapes stay untouched.
    seen: list[str] = []

    async def record(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            line = await reader.readline()
            if not line or line == b"\r\n":
                break
            seen.append(line.decode("latin-1").rstrip("\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    gen = _serve(record)
    base = await anext(gen)
    try:
        url = Url.parse(f"{base}/").with_path("/reports/a b/caf\u00e9/%2F?x=1")
        async with AsyncioHttpClient(timeout=5.0) as client:
            await client.execute(Request(method=Method.GET, url=url))
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
    assert seen[0] == "GET /reports/a%20b/caf%C3%A9/%2F%3Fx=1 HTTP/1.1"
