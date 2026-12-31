# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Payload of an HTTP request — typed body abstractions + factories."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Final
from urllib.parse import quote

from .._once_guard import _OnceGuard
from ..common import common_media_types
from ..common.media_type import MediaType

if TYPE_CHECKING:
    from .multipart import MultipartField

_STREAM_SINGLE_USE_MSG: Final[str] = (
    "RequestBody.iter_bytes() was already called — this single-use body backed "
    "by a stream is exhausted (consuming it also exhausts the caller's "
    "underlying stream). Call to_replayable() BEFORE the first iter_bytes() if "
    "the body may need to be sent more than once (for example, on retry)."
)
_ITER_SINGLE_USE_MSG: Final[str] = (
    "RequestBody.iter_bytes() was already called — this single-use body backed "
    "by an iterable is exhausted. Call to_replayable() BEFORE the first "
    "iter_bytes() if the body may need to be sent more than once (for example, "
    "on retry)."
)


def _check_chunk_size(chunk_size: int) -> None:
    """Reject non-positive ``chunk_size`` values.

    Args:
        chunk_size: Suggested chunk size passed by the caller.

    Raises:
        ValueError: If ``chunk_size`` is zero or negative.
    """
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")


def _exact_length(chunks: Iterable[bytes], declared: int) -> Iterator[bytes]:
    """Verify that ``chunks`` yields exactly ``declared`` bytes.

    An overflowing chunk raises ``ValueError`` before being yielded so extra
    bytes never reach the wire (preventing keep-alive connection corruption).
    Once ``declared`` bytes have been read, any remaining items in ``chunks``
    are checked for non-empty trailing data before the final chunk is yielded,
    so a boundary-split overflow cannot commit a truncated body or race an
    async server response.

    Args:
        chunks: Source iterable of ``bytes`` chunks.
        declared: Non-negative expected total byte count.

    Yields:
        Non-empty chunks from ``chunks`` totalling ``declared`` bytes.

    Raises:
        ValueError: If ``chunks`` produces more or fewer than ``declared`` bytes.
    """
    sent = 0
    it = iter(chunks)
    try:
        for chunk in it:
            if not chunk:
                continue
            sent += len(chunk)
            if sent > declared:
                raise ValueError(f"body produced more than the declared {declared} bytes")
            if sent == declared:
                for extra in it:
                    if extra:
                        raise ValueError(f"body produced more than the declared {declared} bytes")
                yield chunk
                return
            yield chunk
    finally:
        close = getattr(it, "close", None)
        if callable(close):
            close()
    if sent != declared:
        raise ValueError(f"body ended after {sent} of {declared} bytes")


def _iter_body_chunks(body: RequestBody, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
    """Iterate ``body``, enforcing ``body.content_length()`` when known.

    Args:
        body: The outgoing request body.
        chunk_size: Suggested chunk size forwarded to ``body.iter_bytes``.

    Returns:
        An iterator yielding the body's chunks, guarded by `_exact_length`
        whenever ``body.content_length() >= 0``.
    """
    chunks = body.iter_bytes(chunk_size)
    declared = body.content_length()
    if declared >= 0:
        return _exact_length(chunks, declared)
    return chunks


def _verify_empty_body(body: RequestBody, chunk_size: int = 64 * 1024) -> None:
    """Drain a body declaring zero length and raise if it yields any bytes.

    Args:
        body: Request body whose ``content_length()`` is ``0``.
        chunk_size: Suggested chunk size forwarded to ``body.iter_bytes``.

    Raises:
        ValueError: If ``body`` yields any non-empty chunk.
    """
    for _ in _exact_length(body.iter_bytes(chunk_size), 0):
        pass


def _form_urlencode(fields: Mapping[str, str], encoding: str) -> str:
    """Encode form fields as ``application/x-www-form-urlencoded`` (strict).

    Every key and value is percent-encoded with an empty ``safe`` set, so
    spaces become ``%20`` (never ``+``) and every reserved character —
    ``&``, ``=``, ``+``, ``/``, ``?``, ``#``, ``@``, ``:`` and friends — is
    escaped. This deliberately avoids ``urllib.parse.urlencode`` /
    ``quote_plus``, whose ``+``-for-space convention is ambiguous with a
    literal ``+`` and round-trips inconsistently across decoders.

    Note:
        Minimal in-module strict codec. If a shared query-codec helper lands
        (the ``QueryParams`` serialiser already uses ``quote_via=quote``),
        reconcile this against it rather than keeping two encoders.

    Args:
        fields: Form fields keyed by name.
        encoding: Text encoding applied before percent-encoding.

    Returns:
        The encoded body as a ``str`` (no leading ``?``).
    """
    return "&".join(
        f"{quote(k, safe='', encoding=encoding)}={quote(v, safe='', encoding=encoding)}"
        for k, v in fields.items()
    )


class RequestBody(ABC):
    """Payload of an HTTP request.

    A body produces bytes on demand via ``iter_bytes``; the transport drives
    the iteration. Concrete implementations differ on whether they can be
    replayed (see ``is_replayable``) — retry logic queries that before
    deciding whether to buffer the body in memory.

    Use the classmethod factories (``from_bytes``, ``from_string``,
    ``from_form``, ``from_stream``, ``from_iter``, ``from_file``,
    ``from_multipart``) rather than subclassing for the common cases.
    ``FileRequestBody`` covers the file-on-disk case as its own concrete
    subclass.

    Concurrent ``iter_bytes`` on a single instance is undefined; built-in
    stream-backed bodies guard with a consumed-flag and fail loudly.
    """

    @abstractmethod
    def media_type(self) -> MediaType | None:
        """Return the media type of the payload, or ``None`` when unspecified."""

    def content_length(self) -> int:
        """Return the number of bytes ``iter_bytes`` will produce.

        Returns:
            The byte count, or ``-1`` if unknown.
        """
        return -1

    @abstractmethod
    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        """Yield the body's bytes in chunks.

        Called once per send attempt; replayable bodies may have this method
        invoked multiple times across retries (a fresh iterator is returned).

        ``chunk_size`` is a hint, not a hard cap: bytes- and file-backed
        bodies honour it as a suggested upper bound, but the iterable-backed
        body (``from_iter``) passes its source chunks through unchanged and so
        may yield chunks larger than ``chunk_size``.

        Args:
            chunk_size: Suggested chunk size. Implementations may yield smaller
                chunks at end-of-stream, and ``from_iter`` ignores it entirely.

        Yields:
            Successive ``bytes`` chunks until the body is exhausted.
        """

    def write_to(self, stream: BinaryIO, chunk_size: int = 64 * 1024) -> int:
        """Drain the body into ``stream``.

        Convenience over ``iter_bytes`` for transports that prefer a
        ``BinaryIO`` sink. Does not close ``stream``.

        Args:
            stream: Target stream. Caller owns lifecycle.
            chunk_size: Suggested chunk size passed to ``iter_bytes``.

        Returns:
            The number of bytes written.
        """
        total = 0
        for chunk in _iter_body_chunks(self, chunk_size):
            stream.write(chunk)
            total += len(chunk)
        return total

    def is_replayable(self) -> bool:
        """Return ``True`` when ``iter_bytes`` can be invoked more than once.

        Used by retry and body-logging to decide whether the body needs to be
        buffered before sending. Defaults to ``False``.
        """
        return False

    def to_replayable(self) -> RequestBody:
        """Return a replayable equivalent of this body.

        If ``is_replayable`` is already ``True``, returns ``self``. Otherwise
        drains ``iter_bytes`` once into an in-memory ``bytes`` buffer.

        Note:
            The original body must be considered consumed after this method
            returns.

        Returns:
            A body whose ``iter_bytes`` can be called repeatedly.
        """
        if self.is_replayable():
            return self
        return _BytesBody(b"".join(_iter_body_chunks(self)), self.media_type())

    # ----- Factories ------------------------------------------------------

    @classmethod
    def from_bytes(cls, data: bytes, media_type: MediaType | None = None) -> RequestBody:
        """Build a replayable body backed by an immutable ``bytes`` object.

        Args:
            data: Body content.
            media_type: Optional content type.

        Returns:
            A replayable ``RequestBody``.
        """
        return _BytesBody(data, media_type)

    @classmethod
    def from_string(
        cls,
        content: str,
        media_type: MediaType | None = None,
        encoding: str = "utf-8",
    ) -> RequestBody:
        """Build a replayable body backed by an encoded string.

        Args:
            content: String to encode.
            media_type: Optional content type.
            encoding: Text encoding (default UTF-8).

        Returns:
            A replayable ``RequestBody``.
        """
        return _BytesBody(content.encode(encoding), media_type)

    @classmethod
    def from_form(
        cls,
        fields: Mapping[str, str],
        encoding: str = "utf-8",
    ) -> RequestBody:
        """Build a replayable ``application/x-www-form-urlencoded`` body.

        Args:
            fields: Form fields keyed by name.
            encoding: Text encoding for the URL-encoded payload.

        Returns:
            A replayable form body carrying the standard media type.
        """
        encoded = _form_urlencode(fields, encoding)
        return _BytesBody(
            encoded.encode(encoding),
            common_media_types.APPLICATION_FORM_URLENCODED,
        )

    @classmethod
    def from_stream(
        cls,
        stream: BinaryIO,
        media_type: MediaType | None = None,
        content_length: int = -1,
    ) -> RequestBody:
        """Build a single-use body backed by a ``BinaryIO`` stream.

        ``iter_bytes`` consumes and closes ``stream`` on first call, exhausting
        the caller's underlying stream in the process; a second call raises
        ``RuntimeError``. Call ``to_replayable`` BEFORE ``iter_bytes`` to obtain
        a buffered copy for retries.

        Args:
            stream: Source stream. Ownership transfers to the body; iterating
                the body drains and closes it.
            media_type: Optional content type.
            content_length: Byte count if known, else ``-1``.

        Returns:
            A single-use ``RequestBody``.
        """
        return _StreamBody(stream, media_type, content_length)

    @classmethod
    def from_iter(
        cls,
        chunks: Iterable[bytes],
        media_type: MediaType | None = None,
        content_length: int = -1,
    ) -> RequestBody:
        """Build a single-use body backed by an iterable of ``bytes`` chunks.

        Args:
            chunks: Iterable to consume on first ``iter_bytes`` call.
            media_type: Optional content type.
            content_length: Byte count if known, else ``-1``.

        Returns:
            A single-use ``RequestBody``. Subsequent calls raise
            ``RuntimeError`` unless ``to_replayable`` was invoked first.
        """
        return _IterBody(chunks, media_type, content_length)

    @classmethod
    def from_file(
        cls,
        path: Path,
        media_type: MediaType | None = None,
        offset: int = 0,
        count: int = -1,
    ) -> RequestBody:
        """Build a replayable body that streams from a file on disk.

        The file is re-opened on every ``iter_bytes`` call, so retries are
        safe. Transports may fast-path with ``os.sendfile`` by isinstance-
        checking the returned ``FileRequestBody``.

        Args:
            path: File on disk to stream.
            media_type: Optional content type.
            offset: Byte offset from the start of the file.
            count: Number of bytes to read, or ``-1`` for read-to-EOF.

        Returns:
            A replayable ``RequestBody`` backed by the given file.

        Raises:
            ValueError: If ``offset`` is negative; if ``count`` is ``0`` or less
                than ``-1``; if ``path`` does not exist or is not a regular file;
                or if ``offset`` (or ``offset + count``) exceeds the file's size
                captured at construction.
        """
        from .file_request_body import FileRequestBody

        return FileRequestBody(path, media_type, offset, count)

    @classmethod
    def from_multipart(
        cls,
        fields: Sequence[MultipartField],
        *,
        boundary: str | None = None,
    ) -> RequestBody:
        """Build a replayable ``multipart/form-data`` body.

        The boundary is generated once at construction so retries see
        identical bytes (and so loggable wrappers can capture the payload
        deterministically).

        Args:
            fields: Non-empty sequence of multipart fields.
            boundary: Optional explicit boundary; a random one is generated
                when omitted.

        Returns:
            A replayable ``RequestBody`` carrying a
            ``multipart/form-data`` media type with the chosen boundary.

        Raises:
            ValueError: If ``fields`` is empty.
        """
        from .multipart import MultipartRequestBody

        return MultipartRequestBody(fields, boundary=boundary)


class _BytesBody(RequestBody):
    """Replayable body backed by an immutable ``bytes`` object."""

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

    def to_replayable(self) -> RequestBody:
        return self

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        _check_chunk_size(chunk_size)
        return self._iter(chunk_size)

    def _iter(self, chunk_size: int) -> Iterator[bytes]:
        view = memoryview(self._data)
        for start in range(0, len(view), chunk_size):
            yield bytes(view[start : start + chunk_size])


class _StreamBody(RequestBody):
    """Single-use body backed by a ``BinaryIO``.

    Consumption exhausts the caller's underlying stream and closes it. The
    single-use guarantee is enforced by a lock-protected once-guard claimed
    eagerly at ``iter_bytes`` call time, so a second call raises even if the
    first returned iterator was never advanced.
    """

    __slots__ = ("_length", "_media_type", "_once", "_stream")

    def __init__(
        self,
        stream: BinaryIO,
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

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        _check_chunk_size(chunk_size)
        self._once.claim(_STREAM_SINGLE_USE_MSG)
        chunks = self._iter(chunk_size)
        if self._length >= 0:
            return _exact_length(chunks, self._length)
        return chunks

    def _iter(self, chunk_size: int) -> Iterator[bytes]:
        try:
            while True:
                chunk = self._stream.read(chunk_size)
                if not chunk:
                    return
                yield chunk
        finally:
            self._stream.close()


class _IterBody(RequestBody):
    """Single-use body backed by an iterable of ``bytes`` chunks.

    The single-use guarantee is enforced by a lock-protected once-guard
    claimed eagerly at ``iter_bytes`` call time, so a second call raises even
    if the first returned iterator was never advanced.
    """

    __slots__ = ("_chunks", "_length", "_media_type", "_once")

    def __init__(
        self,
        chunks: Iterable[bytes],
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

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        _check_chunk_size(chunk_size)
        del chunk_size  # caller-supplied chunk size is ignored; iterator chooses its own
        self._once.claim(_ITER_SINGLE_USE_MSG)
        chunks = self._iter()
        if self._length >= 0:
            return _exact_length(chunks, self._length)
        return chunks

    def _iter(self) -> Iterator[bytes]:
        yield from self._chunks


__all__ = ["RequestBody"]
