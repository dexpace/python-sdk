# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for ``RequestBody`` factories and the ``LoggableRequestBody`` / ``FileRequestBody`` wrappers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path

import pytest

from dexpace.sdk.core.http.common import common_media_types
from dexpace.sdk.core.http.request import (
    FileRequestBody,
    LoggableRequestBody,
    RequestBody,
)


def _drain(body: RequestBody) -> bytes:
    return b"".join(body.iter_bytes())


class TestFactories:
    @pytest.mark.req("BODY-1", "HTTP-36")
    def test_from_bytes(self) -> None:
        body = RequestBody.from_bytes(b"payload")
        assert body.is_replayable()
        assert body.content_length() == 7
        assert _drain(body) == b"payload"
        # Replayable — can be drained twice.
        assert _drain(body) == b"payload"

    def test_from_string(self) -> None:
        body = RequestBody.from_string("hello")
        assert _drain(body) == b"hello"

    def test_from_form(self) -> None:
        body = RequestBody.from_form({"a": "1", "b": "two words"})
        text = _drain(body).decode()
        assert "a=1" in text and "b=two%20words" in text
        assert body.media_type() == common_media_types.APPLICATION_FORM_URLENCODED

    def test_from_form_encoding_changes_percent_encoding(self) -> None:
        # A non-ASCII field must percent-encode through the requested charset,
        # so latin-1 and utf-8 produce different bytes (one byte vs two for é).
        fields = {"name": "é"}
        latin1 = _drain(RequestBody.from_form(fields, encoding="latin-1"))
        utf8 = _drain(RequestBody.from_form(fields, encoding="utf-8"))
        assert latin1 == b"name=%E9"
        assert utf8 == b"name=%C3%A9"
        assert latin1 != utf8

    @pytest.mark.req("BODY-6")
    def test_from_stream_single_use(self) -> None:
        body = RequestBody.from_stream(BytesIO(b"once"), content_length=4)
        assert not body.is_replayable()
        assert _drain(body) == b"once"
        with pytest.raises(RuntimeError):
            _drain(body)

    @pytest.mark.req("BODY-6")
    def test_from_iter_single_use(self) -> None:
        body = RequestBody.from_iter([b"a", b"bc"], content_length=3)
        assert _drain(body) == b"abc"
        with pytest.raises(RuntimeError):
            _drain(body)

    def test_to_replayable_buffers_stream(self) -> None:
        body = RequestBody.from_stream(BytesIO(b"data")).to_replayable()
        assert body.is_replayable()
        assert _drain(body) == b"data"
        assert _drain(body) == b"data"


class TestWriteTo:
    @pytest.mark.req("HTTP-36")
    def test_write_to_returns_total(self) -> None:
        body = RequestBody.from_bytes(b"abcdefg")
        sink = BytesIO()
        total = body.write_to(sink)
        assert total == 7
        assert sink.getvalue() == b"abcdefg"


class TestLoggableRequestBody:
    def test_passes_through_to_primary(self) -> None:
        logged = LoggableRequestBody(RequestBody.from_bytes(b"hello world"))
        sink = BytesIO()
        logged.write_to(sink)
        assert sink.getvalue() == b"hello world"

    def test_captures_to_snapshot(self) -> None:
        logged = LoggableRequestBody(RequestBody.from_bytes(b"capture me"))
        list(logged.iter_bytes())
        assert logged.snapshot() == b"capture me"

    def test_invalid_cap_raises(self) -> None:
        with pytest.raises(ValueError):
            LoggableRequestBody(RequestBody.from_bytes(b""), max_capture_bytes=0)

    @pytest.mark.req("BODY-17", "BODY-19")
    def test_cap_truncates_capture_not_primary(self) -> None:
        logged = LoggableRequestBody(
            RequestBody.from_bytes(b"abcdefghij"),
            max_capture_bytes=4,
        )
        sink = BytesIO()
        logged.write_to(sink)
        # Primary still receives the full payload.
        assert sink.getvalue() == b"abcdefghij"
        # Capture is capped.
        assert len(logged.snapshot()) <= 4


class TestFileRequestBody:
    @pytest.mark.req("BODY-11")
    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "payload.bin"
        path.write_bytes(b"file contents")
        body = FileRequestBody(path)
        assert body.is_replayable()
        assert body.content_length() == 13
        assert _drain(body) == b"file contents"
        # Replayable — re-opens the file.
        assert _drain(body) == b"file contents"

    def test_offset_and_count(self, tmp_path: Path) -> None:
        path = tmp_path / "payload.bin"
        path.write_bytes(b"0123456789")
        body = FileRequestBody(path, offset=2, count=5)
        assert body.content_length() == 5
        assert _drain(body) == b"23456"

    @pytest.mark.req("HTTP-40")
    def test_content_length_reports_exact_upload_size(self, tmp_path: Path) -> None:
        # content_length is the exact number of bytes the body will upload,
        # derived from the size captured at construction.
        path = tmp_path / "payload.bin"
        path.write_bytes(b"0123456789")  # 10 bytes
        assert FileRequestBody(path).content_length() == 10
        assert FileRequestBody(path, offset=4).content_length() == 6
        assert FileRequestBody(path, offset=4, count=3).content_length() == 3

    @pytest.mark.req("HTTP-40")
    def test_count_past_eof_is_rejected_at_construction(self, tmp_path: Path) -> None:
        # offset+count beyond the captured file size is refused fail-fast rather
        # than silently clamped at read time.
        path = tmp_path / "short.bin"
        path.write_bytes(b"0123456789")  # 10 bytes
        with pytest.raises(ValueError, match="exceeds the file size"):
            FileRequestBody(path, offset=4, count=1000)

    @pytest.mark.req("HTTP-40")
    def test_offset_past_eof_is_rejected_at_construction(self, tmp_path: Path) -> None:
        path = tmp_path / "short.bin"
        path.write_bytes(b"0123456789")  # 10 bytes
        with pytest.raises(ValueError, match="past the file size"):
            FileRequestBody(path, offset=11)

    @pytest.mark.req("HTTP-40")
    def test_offset_at_eof_is_allowed(self, tmp_path: Path) -> None:
        # offset == size is an empty-but-valid window (count must be -1 here).
        path = tmp_path / "short.bin"
        path.write_bytes(b"0123456789")  # 10 bytes
        body = FileRequestBody(path, offset=10)
        assert body.content_length() == 0
        assert _drain(body) == b""

    @pytest.mark.req("HTTP-40")
    def test_missing_file_is_rejected_at_construction(self, tmp_path: Path) -> None:
        # The file must exist at construction — no lazy stat, no deferred error.
        with pytest.raises(ValueError, match="does not exist or is not accessible"):
            FileRequestBody(tmp_path / "missing.bin", count=7)

    @pytest.mark.req("HTTP-40")
    def test_directory_is_rejected_at_construction(self, tmp_path: Path) -> None:
        # A directory (or any non-regular file) is refused fail-fast.
        with pytest.raises(ValueError, match="not a regular file"):
            FileRequestBody(tmp_path)

    @pytest.mark.req("BODY-12")
    def test_from_file_factory(self, tmp_path: Path) -> None:
        path = tmp_path / "x.bin"
        path.write_bytes(b"abc")
        body = RequestBody.from_file(path)
        assert isinstance(body, FileRequestBody)
        assert _drain(body) == b"abc"

    @pytest.mark.req("HTTP-40")
    def test_negative_offset_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "x"
        path.write_bytes(b"data")
        with pytest.raises(ValueError, match="offset must be non-negative"):
            FileRequestBody(path, offset=-1)

    @pytest.mark.req("HTTP-40")
    def test_zero_count_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "x"
        path.write_bytes(b"data")
        with pytest.raises(ValueError, match="count must be -1"):
            FileRequestBody(path, count=0)

    @pytest.mark.req("BODY-11")
    def test_concurrent_replays_are_independent(self, tmp_path: Path) -> None:
        # Each iter_bytes opens its own file handle, so two interleaved
        # iterators must not share a read cursor — both read the full content.
        path = tmp_path / "payload.bin"
        path.write_bytes(b"0123456789")
        body = FileRequestBody(path)
        it_a = body.iter_bytes(3)
        it_b = body.iter_bytes(3)
        # Interleave the two iterators; independent handles mean neither steals
        # bytes from the other.
        got_a = next(it_a)
        got_b = next(it_b)
        assert got_a == got_b == b"012"
        rest_a = got_a + b"".join(it_a)
        rest_b = got_b + b"".join(it_b)
        assert rest_a == rest_b == b"0123456789"

    @pytest.mark.req("BODY-11")
    def test_construction_fail_fast_contract(self, tmp_path: Path) -> None:
        # The full BODY-11 construction contract: the path must exist and be a
        # regular file, offset must be non-negative, count must be -1 or
        # positive, and offset+count must not exceed the captured file size.
        path = tmp_path / "payload.bin"
        path.write_bytes(b"0123456789")  # 10 bytes
        with pytest.raises(ValueError, match="offset must be non-negative"):
            FileRequestBody(path, offset=-1)
        with pytest.raises(ValueError, match="count must be -1"):
            FileRequestBody(path, count=0)
        with pytest.raises(ValueError, match="does not exist or is not accessible"):
            FileRequestBody(tmp_path / "missing.bin")
        with pytest.raises(ValueError, match="not a regular file"):
            FileRequestBody(tmp_path)
        with pytest.raises(ValueError, match="exceeds the file size"):
            FileRequestBody(path, offset=6, count=8)
        # The 'rest of file' sentinel and an in-window explicit count are valid.
        assert FileRequestBody(path).content_length() == 10
        assert FileRequestBody(path, offset=6, count=4).content_length() == 4

    @pytest.mark.req("BODY-13")
    def test_short_read_raises_naming_transferred_of_total(self, tmp_path: Path) -> None:
        # A file truncated AFTER construction (TOCTOU) would deliver fewer bytes
        # than the declared content length; the transfer must not complete
        # silently with a truncated body — it raises naming transferred-of-total.
        path = tmp_path / "payload.bin"
        path.write_bytes(b"0123456789")  # 10 bytes at construction
        body = FileRequestBody(path)
        assert body.content_length() == 10  # declared to the transport
        path.write_bytes(b"012")  # shrink to 3 bytes before the transfer
        with pytest.raises(OSError, match="transferred 3 of 10 bytes"):
            _drain(body)

    @pytest.mark.req("BODY-13")
    def test_short_read_with_explicit_count_names_transferred_of_total(
        self, tmp_path: Path
    ) -> None:
        # The same short-write detection applies to an explicit-count window.
        path = tmp_path / "payload.bin"
        path.write_bytes(b"0123456789")  # 10 bytes
        body = FileRequestBody(path, offset=2, count=6)  # declares 6 bytes
        assert body.content_length() == 6
        path.write_bytes(b"0123")  # shrink so only 2 bytes remain past offset 2
        with pytest.raises(OSError, match="transferred 2 of 6 bytes"):
            _drain(body)


def _make_file_body(tmp_path: Path) -> RequestBody:
    path = tmp_path / "payload.bin"
    path.write_bytes(b"hi")
    return FileRequestBody(path)


@pytest.mark.parametrize(
    "factory",
    [
        lambda _tmp: RequestBody.from_bytes(b"hi"),
        lambda _tmp: RequestBody.from_string("hi"),
        lambda _tmp: RequestBody.from_form({"a": "1"}),
        lambda _tmp: RequestBody.from_iter([b"hi"]),
        lambda _tmp: RequestBody.from_stream(BytesIO(b"hi")),
        _make_file_body,
    ],
)
@pytest.mark.parametrize("size", [0, -1])
def test_iter_bytes_rejects_invalid_chunk_size(
    factory: Callable[[Path], RequestBody],
    size: int,
    tmp_path: Path,
) -> None:
    body = factory(tmp_path)
    with pytest.raises(ValueError, match="chunk_size"):
        list(body.iter_bytes(size))


class TestEagerIterBytesValidation:
    """``iter_bytes`` must validate at call time, not on first ``next()``.

    A generator-function ``iter_bytes`` defers its argument checks and the
    consumed-flag flip to the first iteration step, so the documented
    ``ValueError`` / ``RuntimeError`` only surfaces once the caller starts
    pulling chunks. The fix wraps each body's generator behind a thin
    validating function so the errors fire as soon as ``iter_bytes`` is
    called.
    """

    @pytest.mark.parametrize(
        "factory",
        [
            lambda _tmp: RequestBody.from_bytes(b"hi"),
            lambda _tmp: RequestBody.from_string("hi"),
            lambda _tmp: RequestBody.from_form({"a": "1"}),
            lambda _tmp: RequestBody.from_iter([b"hi"]),
            lambda _tmp: RequestBody.from_stream(BytesIO(b"hi")),
            _make_file_body,
        ],
    )
    @pytest.mark.parametrize("size", [0, -1])
    def test_invalid_chunk_size_raises_before_iteration(
        self,
        factory: Callable[[Path], RequestBody],
        size: int,
        tmp_path: Path,
    ) -> None:
        # Calling iter_bytes() must raise immediately — without ever calling
        # next() on the returned iterator.
        body = factory(tmp_path)
        with pytest.raises(ValueError, match="chunk_size"):
            body.iter_bytes(size)

    @pytest.mark.parametrize(
        "factory",
        [
            lambda: RequestBody.from_iter([b"hi"]),
            lambda: RequestBody.from_stream(BytesIO(b"hi")),
        ],
    )
    def test_consumed_flag_flips_eagerly_on_call(
        self,
        factory: Callable[[], RequestBody],
    ) -> None:
        # Two un-iterated generators must not both believe the body is fresh:
        # the second iter_bytes() call must raise RuntimeError at call time,
        # even though neither iterator has been advanced. This closes the race
        # where two undrained generators share the consumed flag.
        body = factory()
        first = body.iter_bytes()
        with pytest.raises(RuntimeError, match="already called"):
            body.iter_bytes()
        # The first (valid) iterator still works end to end.
        assert b"".join(first) == b"hi"

    def test_stream_not_consumed_when_chunk_size_invalid(self) -> None:
        # An eager ValueError must not flip the single-use consumed flag, so a
        # follow-up valid call still works.
        body = RequestBody.from_stream(BytesIO(b"payload"))
        with pytest.raises(ValueError, match="chunk_size"):
            body.iter_bytes(0)
        assert b"".join(body.iter_bytes()) == b"payload"


class TestDeclaredContentLengthEnforcement:
    """``from_stream`` and ``from_iter`` enforce ``content_length`` when non-negative."""

    def test_stream_longer_than_declared_raises_before_yielding_overflow_and_closes(self) -> None:
        stream = BytesIO(b"hello")
        body = RequestBody.from_stream(stream, content_length=3)
        yielded: list[bytes] = []
        with pytest.raises(ValueError, match="declared 3 bytes"):
            for chunk in body.iter_bytes(chunk_size=2):
                yielded.append(chunk)
        # First chunk (2 bytes) was within budget; the overflowing chunk was
        # rejected before being yielded, and the stream was closed immediately.
        assert yielded == [b"he"]
        assert stream.closed

    def test_stream_single_chunk_overflow_yields_nothing(self) -> None:
        stream = BytesIO(b"hello")
        body = RequestBody.from_stream(stream, content_length=3)
        yielded: list[bytes] = []
        with pytest.raises(ValueError, match="declared 3 bytes"):
            for chunk in body.iter_bytes():
                yielded.append(chunk)
        assert yielded == []
        assert stream.closed

    def test_iter_boundary_split_overflow_yields_nothing(self) -> None:
        body = RequestBody.from_iter([b"hel", b"lo"], content_length=3)
        yielded: list[bytes] = []
        with pytest.raises(ValueError, match="declared 3 bytes"):
            for chunk in body.iter_bytes():
                yielded.append(chunk)
        assert yielded == []

    def test_stream_shorter_than_declared_raises_at_eof_and_closes(self) -> None:
        stream = BytesIO(b"hi")
        body = RequestBody.from_stream(stream, content_length=5)
        with pytest.raises(ValueError, match="2 of 5 bytes"):
            _drain(body)
        assert stream.closed

    def test_iter_shorter_than_declared_raises_at_eof(self) -> None:
        body = RequestBody.from_iter([b"a", b"b"], content_length=5)
        with pytest.raises(ValueError, match="2 of 5 bytes"):
            _drain(body)

    def test_zero_declared_length_accepts_empty_and_rejects_nonempty(self) -> None:
        assert _drain(RequestBody.from_iter([b"", b""], content_length=0)) == b""
        assert _drain(RequestBody.from_stream(BytesIO(b""), content_length=0)) == b""
        with pytest.raises(ValueError, match="declared 0 bytes"):
            _drain(RequestBody.from_iter([b"x"], content_length=0))

    def test_exact_match_with_trailing_empty_chunks_succeeds(self) -> None:
        body = RequestBody.from_iter([b"he", b"", b"l", b""], content_length=3)
        assert _drain(body) == b"hel"

    def test_custom_subclass_enforces_declared_length_in_to_replayable_and_write_to(self) -> None:
        class _CustomBody(RequestBody):
            def __init__(self, chunks: list[bytes], declared: int) -> None:
                self._chunks = chunks
                self._declared = declared

            def media_type(self) -> None:
                return None

            def content_length(self) -> int:
                return self._declared

            def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
                del chunk_size
                yield from self._chunks

        with pytest.raises(ValueError, match="declared 3 bytes"):
            _CustomBody([b"he", b"llo"], declared=3).to_replayable()
        with pytest.raises(ValueError, match="2 of 5 bytes"):
            _CustomBody([b"hi"], declared=5).to_replayable()
        with pytest.raises(ValueError, match="declared 3 bytes"):
            _CustomBody([b"he", b"llo"], declared=3).write_to(BytesIO())
        with pytest.raises(ValueError, match="2 of 5 bytes"):
            _CustomBody([b"hi"], declared=5).write_to(BytesIO())
        sink = BytesIO()
        assert _CustomBody([b"he", b"l"], declared=3).write_to(sink) == 3
        assert sink.getvalue() == b"hel"
