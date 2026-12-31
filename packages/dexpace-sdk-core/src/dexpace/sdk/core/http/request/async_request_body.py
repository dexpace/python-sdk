# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Async twin of ``RequestBody``."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Mapping
from typing import Final, Protocol, runtime_checkable

from .._once_guard import _OnceGuard
from .._shielded import _shielded_cleanup
from ..common import common_media_types
from ..common.media_type import MediaType
from .request_body import _check_chunk_size, _form_urlencode

_STREAM_SINGLE_USE_MSG: Final[str] = (
    "AsyncRequestBody.aiter_bytes() was already called — this single-use body "
    "backed by a stream is exhausted (consuming it also exhausts the caller's "
    "underlying stream). Call to_replayable() BEFORE the first aiter_bytes() if "
    "the body may need to be sent more than once (for example, on retry)."
)
_ITER_SINGLE_USE_MSG: Final[str] = (
    "AsyncRequestBody.aiter_bytes() was already called — this single-use body "
    "backed by an async iterable is exhausted. Call to_replayable() BEFORE the "
    "first aiter_bytes() if the body may need to be sent more than once (for "
    "example, on retry)."
)


@runtime_checkable
class SupportsAsyncWrite(Protocol):
    """Async stream sink — anything with ``async def write(bytes) -> int | None``."""

    async def write(self, data: bytes) -> object: ...


@runtime_checkable
class SupportsAsyncRead(Protocol):
    """Async stream source — anything with ``async def read(size) -> bytes``."""

    async def read(self, size: int = -1) -> bytes: ...

    async def close(self) -> object: ...


class AsyncRequestBody(ABC):
    """Async twin of ``RequestBody``.

    Produces bytes via ``aiter_bytes``; ``write_to`` is the convenience
    drainer for transports holding a ``SupportsAsyncWrite``. This async
    surface ships a subset of the sync factories: ``from_bytes`` /
    ``from_string`` / ``from_form`` produce replayable bodies, while
    ``from_async_iter`` and ``from_async_stream`` are single-use. The sync
    ``from_file`` / ``from_multipart`` factories have no async twin here.
    """

    @abstractmethod
    def media_type(self) -> MediaType | None:
        """Media type of the payload, or ``None`` when unspecified."""

    def content_length(self) -> int:
        """Number of bytes ``aiter_bytes`` will produce, or ``-1`` if unknown."""
        return -1

    @abstractmethod
    def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        """Yield the body's bytes in chunks."""

    async def write_to(
        self,
        stream: SupportsAsyncWrite,
        chunk_size: int = 64 * 1024,
    ) -> int:
        """Drain the body into ``stream``. Returns total bytes written."""
        total = 0
        async for chunk in _aiter_body_chunks(self, chunk_size):
            await stream.write(chunk)
            total += len(chunk)
        return total

    def is_replayable(self) -> bool:
        """True when ``aiter_bytes`` can be called more than once."""
        return False

    async def to_replayable(self) -> AsyncRequestBody:
        """Return a replayable equivalent (buffering once if needed)."""
        if self.is_replayable():
            return self
        chunks: list[bytes] = []
        async for chunk in _aiter_body_chunks(self):
            chunks.append(chunk)
        return _AsyncBytesBody(b"".join(chunks), self.media_type())

    # ----- Factories ------------------------------------------------------

    @classmethod
    def from_bytes(
        cls,
        data: bytes,
        media_type: MediaType | None = None,
    ) -> AsyncRequestBody:
        return _AsyncBytesBody(data, media_type)

    @classmethod
    def from_string(
        cls,
        content: str,
        media_type: MediaType | None = None,
        encoding: str = "utf-8",
    ) -> AsyncRequestBody:
        return _AsyncBytesBody(content.encode(encoding), media_type)

    @classmethod
    def from_form(
        cls,
        fields: Mapping[str, str],
        encoding: str = "utf-8",
    ) -> AsyncRequestBody:
        encoded = _form_urlencode(fields, encoding)
        return _AsyncBytesBody(
            encoded.encode(encoding),
            common_media_types.APPLICATION_FORM_URLENCODED,
        )

    @classmethod
    def from_async_iter(
        cls,
        chunks: AsyncIterable[bytes],
        media_type: MediaType | None = None,
        content_length: int = -1,
    ) -> AsyncRequestBody:
        return _AsyncIterBody(chunks, media_type, content_length)

    @classmethod
    def from_async_stream(
        cls,
        stream: SupportsAsyncRead,
        media_type: MediaType | None = None,
        content_length: int = -1,
    ) -> AsyncRequestBody:
        return _AsyncStreamBody(stream, media_type, content_length)


class _AsyncBytesBody(AsyncRequestBody):
    """Replayable in-memory body."""

    __slots__ = ("_data", "_media_type")

    def __init__(self, data: bytes, media_type: MediaType | None) -> None:
        self._data = data
        self._media_type = media_type

    def media_type(self) -> MediaType | None:
        return self._media_type

    def content_length(self) -> int:
        return len(self._data)

    def is_replayable(self) -> bool:
        return True

    async def to_replayable(self) -> AsyncRequestBody:
        return self

    def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        _check_chunk_size(chunk_size)
        return self._aiter(chunk_size)

    async def _aiter(self, chunk_size: int) -> AsyncIterator[bytes]:
        view = memoryview(self._data)
        for start in range(0, len(view), chunk_size):
            yield bytes(view[start : start + chunk_size])


class _AsyncIterBody(AsyncRequestBody):
    """Single-use body backed by an ``AsyncIterable[bytes]``.

    The single-use guarantee is enforced by a lock-protected once-guard
    claimed eagerly at ``aiter_bytes`` call time, so a second call raises even
    if the first returned iterator was never advanced.
    """

    __slots__ = ("_chunks", "_length", "_media_type", "_once")

    def __init__(
        self,
        chunks: AsyncIterable[bytes],
        media_type: MediaType | None,
        length: int,
    ) -> None:
        self._chunks = chunks
        self._media_type = media_type
        self._length = length
        self._once = _OnceGuard()

    def media_type(self) -> MediaType | None:
        return self._media_type

    def content_length(self) -> int:
        return self._length

    def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        _check_chunk_size(chunk_size)
        del chunk_size  # the source iterable chooses its own chunk boundaries
        self._once.claim(_ITER_SINGLE_USE_MSG)
        chunks = self._aiter()
        if self._length >= 0:
            return _async_exact_length(chunks, self._length)
        return chunks

    async def _aiter(self) -> AsyncGenerator[bytes, None]:
        async for chunk in self._chunks:
            yield chunk


class _AsyncStreamBody(AsyncRequestBody):
    """Single-use body backed by an async-read stream.

    The single-use guarantee is enforced by a lock-protected once-guard
    claimed eagerly at ``aiter_bytes`` call time, so a second call raises even
    if the first returned iterator was never advanced. Consumption exhausts
    the caller's underlying stream and closes it.

    Note:
        Cancellation contract. The iterator returned by ``aiter_bytes``
        releases the underlying stream from a ``finally`` clause. If the
        producing task is cancelled mid-iteration that clause runs with a
        ``CancelledError`` already in flight, so the close is routed through
        ``_shielded_cleanup`` to run to completion before the cancellation
        continues to propagate — cleanup never swallows it.
    """

    __slots__ = ("_length", "_media_type", "_once", "_stream")

    def __init__(
        self,
        stream: SupportsAsyncRead,
        media_type: MediaType | None,
        length: int,
    ) -> None:
        self._stream = stream
        self._media_type = media_type
        self._length = length
        self._once = _OnceGuard()

    def media_type(self) -> MediaType | None:
        return self._media_type

    def content_length(self) -> int:
        return self._length

    def aiter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        _check_chunk_size(chunk_size)
        self._once.claim(_STREAM_SINGLE_USE_MSG)
        chunks = self._aiter(chunk_size)
        if self._length >= 0:
            return _async_exact_length(chunks, self._length)
        return chunks

    async def _aiter(self, chunk_size: int) -> AsyncGenerator[bytes, None]:
        try:
            while True:
                chunk = await self._stream.read(chunk_size)
                if not chunk:
                    return
                yield chunk
        finally:
            await _shielded_cleanup(self._stream.close())


async def _async_exact_length(
    chunks: AsyncIterator[bytes],
    declared: int,
) -> AsyncIterator[bytes]:
    """Verify that an async iterator yields exactly ``declared`` bytes.

    Async twin of `_exact_length` — rejects overflowing chunks before yielding,
    verifies EOF before yielding the final boundary chunk, and shields
    ``chunks.aclose()`` on exit when present so stream teardown survives
    cancellation.

    Args:
        chunks: Source async iterator of ``bytes`` chunks.
        declared: Non-negative expected total byte count.

    Yields:
        Non-empty chunks totalling ``declared`` bytes.

    Raises:
        ValueError: If ``chunks`` produces more or fewer than ``declared`` bytes.
    """
    sent = 0
    try:
        async for chunk in chunks:
            if not chunk:
                continue
            sent += len(chunk)
            if sent > declared:
                raise ValueError(f"body produced more than the declared {declared} bytes")
            if sent == declared:
                async for extra in chunks:
                    if extra:
                        raise ValueError(f"body produced more than the declared {declared} bytes")
                yield chunk
                return
            yield chunk
    finally:
        aclose = getattr(chunks, "aclose", None)
        if callable(aclose):
            await _shielded_cleanup(aclose())
    if sent != declared:
        raise ValueError(f"body ended after {sent} of {declared} bytes")


def _aiter_body_chunks(
    body: AsyncRequestBody,
    chunk_size: int = 64 * 1024,
) -> AsyncIterator[bytes]:
    """Iterate ``body``, enforcing ``body.content_length()`` when known."""
    chunks = body.aiter_bytes(chunk_size)
    declared = body.content_length()
    if declared >= 0:
        return _async_exact_length(chunks, declared)
    return chunks


__all__ = ["AsyncRequestBody", "SupportsAsyncRead", "SupportsAsyncWrite"]
