# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for ``Url`` parsing/serialisation and ``QueryParams`` multi-value behaviour."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

from dexpace.sdk.core.http.common import Headers, Protocol, QueryParams, Url
from dexpace.sdk.core.http.context import DispatchContext
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.response import (
    AsyncResponse,
    AsyncResponseBody,
    Response,
    ResponseBody,
    Status,
)
from dexpace.sdk.core.instrumentation.noop import NOOP_INSTRUMENTATION_CONTEXT
from dexpace.sdk.core.pagination import (
    AsyncPaginator,
    CursorStrategy,
    LinkHeaderStrategy,
    Paginator,
)
from dexpace.sdk.core.pipeline import AsyncPipeline, Pipeline
from dexpace.sdk.core.pipeline.policies.async_redirect import AsyncRedirectPolicy
from dexpace.sdk.core.pipeline.policies.redirect import RedirectPolicy


class TestUrl:
    def test_basic_parse(self) -> None:
        u = Url.parse("https://api.example.com/v1/items")
        assert u.scheme == "https"
        assert u.host == "api.example.com"
        assert u.path == "/v1/items"
        assert u.port is None

    def test_explicit_port(self) -> None:
        u = Url.parse("https://api.example.com:8443/")
        assert u.port == 8443

    def test_query_parsed(self) -> None:
        u = Url.parse("https://api.example.com/?foo=1&bar=baz&foo=2")
        assert u.query.values("foo") == ("1", "2")
        assert u.query.get("bar") == "baz"

    def test_fragment_parsed(self) -> None:
        u = Url.parse("https://api.example.com/path#section")
        assert u.fragment == "section"

    def test_userinfo_parsed(self) -> None:
        u = Url.parse("https://user:pass@api.example.com/")
        assert u.userinfo == "user:pass"

    def test_str_round_trip(self) -> None:
        original = "https://api.example.com:8443/v1?a=1&b=2"
        u = Url.parse(original)
        assert str(u) == original

    @pytest.mark.req("HTTP-47")
    def test_empty_url_raises(self) -> None:
        with pytest.raises(ValueError):
            Url.parse("")

    @pytest.mark.req("HTTP-47")
    def test_missing_scheme_raises(self) -> None:
        with pytest.raises(ValueError):
            Url.parse("//api.example.com/path")

    def test_authority_includes_port(self) -> None:
        u = Url.parse("https://api.example.com:8443/")
        assert u.authority(with_userinfo=False) == "api.example.com:8443"

    def test_authority_with_userinfo_includes_credentials(self) -> None:
        u = Url.parse("https://user:pass@api.example.com:8443/")
        assert u.authority(with_userinfo=True) == "user:pass@api.example.com:8443"
        assert u.authority(with_userinfo=False) == "api.example.com:8443"

    def test_url_str_omits_userinfo(self) -> None:
        u = Url(scheme="https", host="example.com", userinfo="user:secret")
        rendered = str(u)
        assert "secret" not in rendered
        assert "user" not in rendered

    def test_url_wire_form_includes_userinfo(self) -> None:
        u = Url(scheme="https", host="example.com", userinfo="user:secret")
        assert "user:secret@example.com" in u.wire_form()

    def test_url_repr_redacts_userinfo(self) -> None:
        u = Url(scheme="https", host="example.com", userinfo="user:secret")
        rendered = repr(u)
        assert "REDACTED" in rendered
        assert "secret" not in rendered

    def test_url_repr_omits_redaction_marker_when_no_userinfo(self) -> None:
        u = Url(scheme="https", host="example.com")
        assert "REDACTED" not in repr(u)

    def test_with_path(self) -> None:
        u = Url.parse("https://example.com/old")
        new = u.with_path("/new")
        assert new.path == "/new"
        assert u.path == "/old"


class TestQueryParams:
    def test_get_first_value(self) -> None:
        q = QueryParams([("a", "1"), ("a", "2"), ("b", "x")])
        assert q.get("a") == "1"
        assert q.get("b") == "x"

    @pytest.mark.req("HTTP-28")
    def test_values_returns_all(self) -> None:
        q = QueryParams([("a", "1"), ("a", "2")])
        assert q.values("a") == ("1", "2")

    def test_with_added_appends(self) -> None:
        q = QueryParams([("a", "1")])
        result = q.with_added("a", "2")
        assert result.values("a") == ("1", "2")
        assert q.values("a") == ("1",)

    def test_with_set_replaces(self) -> None:
        q = QueryParams([("a", "1"), ("a", "2")])
        result = q.with_set("a", "only")
        assert result.values("a") == ("only",)

    @pytest.mark.req("HTTP-30")
    def test_with_set_no_values_removes_param(self) -> None:
        # ``with_set`` with zero values must remove the parameter entirely
        # (mirroring ``Headers.with_set``), not leave a phantom empty entry
        # where ``name in params`` is True but ``get`` returns None.
        q = QueryParams([("a", "1"), ("b", "2")])
        result = q.with_set("a")
        assert "a" not in result
        assert result.get("a") is None
        assert result.values("a") == ()
        assert "b" in result
        assert result.get("b") == "2"

    def test_with_set_no_values_on_absent_param_is_noop(self) -> None:
        q = QueryParams([("a", "1")])
        result = q.with_set("missing")
        assert "missing" not in result
        assert result.get("a") == "1"

    def test_with_set_no_values_removes_all_occurrences(self) -> None:
        q = QueryParams([("a", "1"), ("a", "2"), ("b", "3")])
        result = q.with_set("a")
        assert "a" not in result
        assert result.values("a") == ()

    def test_without(self) -> None:
        q = QueryParams([("a", "1"), ("b", "2")])
        result = q.without("a")
        assert "a" not in result
        assert "b" in result

    @pytest.mark.req("HTTP-28")
    def test_case_sensitive(self) -> None:
        q = QueryParams([("FOO", "1")])
        assert q.get("foo") is None
        assert q.get("FOO") == "1"

    def test_encode_preserves_multi_values(self) -> None:
        q = QueryParams([("a", "1"), ("a", "2")])
        text = q.encode()
        # Either order is fine as long as both pairs appear.
        assert "a=1" in text and "a=2" in text

    def test_parse_round_trips(self) -> None:
        q = QueryParams.parse("a=1&b=hello%20world")
        assert q.get("a") == "1"
        assert q.get("b") == "hello world"

    @pytest.mark.req("HTTP-31")
    def test_parse_leading_question_mark(self) -> None:
        q = QueryParams.parse("?a=1")
        assert q.get("a") == "1"

    def test_immutable(self) -> None:
        q = QueryParams()
        with pytest.raises(AttributeError):
            q.something = "x"


type _ScriptedReply = tuple[Status, Headers, bytes]


class _RecordingTransport:
    """Sync transport that records exact wire URLs and serves scripted replies."""

    def __init__(self, replies: Sequence[_ScriptedReply] | None = None) -> None:
        self._replies = list(replies) if replies is not None else [(Status.OK, Headers(), b"")]
        self.wire_urls: list[str] = []
        self.str_urls: list[str] = []

    def execute(self, request: Request) -> Response:
        self.wire_urls.append(request.url.wire_form())
        self.str_urls.append(str(request.url))
        status, headers, payload = self._replies.pop(0)
        return Response(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=status,
            headers=headers,
            body=ResponseBody.from_bytes(payload),
        )


class _AsyncRecordingTransport:
    """Async transport that records exact wire URLs and serves scripted replies."""

    def __init__(self, replies: Sequence[_ScriptedReply] | None = None) -> None:
        self._replies = list(replies) if replies is not None else [(Status.OK, Headers(), b"")]
        self.wire_urls: list[str] = []
        self.str_urls: list[str] = []

    async def execute(self, request: Request) -> AsyncResponse:
        self.wire_urls.append(request.url.wire_form())
        self.str_urls.append(str(request.url))
        status, headers, payload = self._replies.pop(0)
        return AsyncResponse(
            request=request,
            protocol=Protocol.HTTP_1_1,
            status=status,
            headers=headers,
            body=AsyncResponseBody.from_bytes(payload),
        )


def _json_reply(payload: dict[str, object], *, headers: Headers | None = None) -> _ScriptedReply:
    return (Status.OK, headers or Headers(), json.dumps(payload).encode("utf-8"))


class TestParsedQueryPreservation:
    @pytest.mark.parametrize(
        "raw_url",
        [
            "https://api.example.com/s?q=addClass+user%3Amozilla&page=2",
            "https://api.example.com/s?flag&a=1",
            "https://api.example.com/s?x=1&y=2&x=3",
            "https://api.example.com/s?q=a+b&flag&x=1&y=2&x=3",
            "https://api.example.com/s?q=a+b&flag&x=1&y=2&x=3#frag",
            "https://api.example.com/s?sig=a%2fb+c&fields=a,b",
        ],
    )
    def test_url_parse_preserves_raw_query_verbatim(self, raw_url: str) -> None:
        parsed = Url.parse(raw_url)
        assert str(parsed) == raw_url
        assert parsed.wire_form() == raw_url

    def test_url_parse_wire_form_keeps_userinfo_and_raw_query(self) -> None:
        raw = "https://user:pw@api.example.com/s?q=a+b&flag&x=1&y=2&x=3"
        parsed = Url.parse(raw)
        assert str(parsed) == "https://api.example.com/s?q=a+b&flag&x=1&y=2&x=3"
        assert parsed.wire_form() == raw

    def test_queryparams_parse_strips_leading_question_mark_and_keeps_raw(self) -> None:
        parsed = QueryParams.parse("?q=a+b&flag&x=1&y=2&x=3")
        assert parsed.encode() == "q=a+b&flag&x=1&y=2&x=3"
        assert parsed.get("q") == "a+b"
        assert "flag" in parsed
        assert parsed.get("flag") == ""
        assert parsed.values("x") == ("1", "3")

    def test_parsed_query_equality_and_hash_follow_decoded_pairs(self) -> None:
        from_plus = QueryParams.parse("q=a+b")
        from_pct = QueryParams.parse("q=a%2Bb")
        from_init = QueryParams([("q", "a+b")])
        assert from_plus == from_pct == from_init
        assert hash(from_plus) == hash(from_pct) == hash(from_init)
        assert QueryParams.parse("flag") == QueryParams.parse("flag=")
        assert hash(QueryParams.parse("flag")) == hash(QueryParams.parse("flag="))
        assert QueryParams.parse("x=1&y=2&x=3") == QueryParams.parse("x=1&x=3&y=2")
        assert hash(QueryParams.parse("x=1&y=2&x=3")) == hash(QueryParams.parse("x=1&x=3&y=2"))

    def test_programmatic_and_edited_queries_reencode_plus_as_pct2b(self) -> None:
        assert QueryParams([("q", "a+b")]).encode() == "q=a%2Bb"
        parsed = QueryParams.parse("q=a+b&flag&x=1&y=2&x=3")
        assert parsed.with_added("z", "4").encode() == "q=a%2Bb&flag=&x=1&x=3&y=2&z=4"
        assert parsed.with_set("y", "9").encode() == "q=a%2Bb&flag=&x=1&x=3&y=9"
        assert parsed.with_set("q", "a+b").encode() == "q=a%2Bb&flag=&x=1&x=3&y=2"
        assert parsed.without("flag").encode() == "q=a%2Bb&x=1&x=3&y=2"
        assert parsed.with_set("flag").encode() == "q=a%2Bb&x=1&x=3&y=2"
        assert parsed.without("absent").encode() == "q=a+b&flag&x=1&y=2&x=3"

    def test_empty_parsed_query_and_non_query_url_edits(self) -> None:
        assert QueryParams.parse("").encode() == ""
        assert QueryParams.parse("?").encode() == ""
        url = Url.parse("https://api.example.com/s?q=a+b&flag&x=1&y=2&x=3")
        assert str(url.with_path("/v2")) == "https://api.example.com/v2?q=a+b&flag&x=1&y=2&x=3"
        assert str(url.with_fragment("top")) == (
            "https://api.example.com/s?q=a+b&flag&x=1&y=2&x=3#top"
        )

    def test_url_with_query_edit_reencodes_plus_as_pct2b(self) -> None:
        url = Url.parse("https://api.example.com/s?q=a+b&p=1")
        assert str(url.with_query(url.query.with_set("p", "2"))) == (
            "https://api.example.com/s?q=a%2Bb&p=2"
        )
        assert str(url.with_query(url.query.without("p"))) == "https://api.example.com/s?q=a%2Bb"

    def test_sync_pipeline_sends_parsed_query_verbatim_to_transport(self) -> None:
        raw = "https://api.example.com/s?q=a+b&flag&x=1&y=2&x=3"
        transport = _RecordingTransport()
        with Pipeline(transport) as pipeline:
            pipeline.run(
                Request(method=Method.GET, url=Url.parse(raw)),
                DispatchContext(NOOP_INSTRUMENTATION_CONTEXT),
            )
        assert transport.wire_urls == [raw]
        assert transport.str_urls == [raw]

    async def test_async_pipeline_sends_parsed_query_verbatim_to_transport(self) -> None:
        raw = "https://api.example.com/s?q=a+b&flag&x=1&y=2&x=3"
        transport = _AsyncRecordingTransport()
        async with AsyncPipeline(transport) as pipeline:
            await pipeline.run(
                Request(method=Method.GET, url=Url.parse(raw)),
                DispatchContext(NOOP_INSTRUMENTATION_CONTEXT),
            )
        assert transport.wire_urls == [raw]
        assert transport.str_urls == [raw]

    def test_sync_redirect_preserves_raw_query_on_followed_hop(self) -> None:
        target = "https://api.example.com/s?q=addClass+user%3Amozilla&flag&x=1&y=2&x=3"
        transport = _RecordingTransport(
            [
                (Status.FOUND, Headers([("Location", target)]), b""),
                (Status.OK, Headers(), b"ok"),
            ]
        )
        with Pipeline(transport, policies=[RedirectPolicy()]) as pipeline:
            pipeline.run(
                Request(method=Method.GET, url=Url.parse("https://api.example.com/start")),
                DispatchContext(NOOP_INSTRUMENTATION_CONTEXT),
            )
        assert transport.wire_urls == ["https://api.example.com/start", target]

    async def test_async_redirect_preserves_raw_query_on_followed_hop(self) -> None:
        target = "https://api.example.com/s?q=addClass+user%3Amozilla&flag&x=1&y=2&x=3"
        transport = _AsyncRecordingTransport(
            [
                (Status.FOUND, Headers([("Location", target)]), b""),
                (Status.OK, Headers(), b"ok"),
            ]
        )
        async with AsyncPipeline(transport, policies=[AsyncRedirectPolicy()]) as pipeline:
            await pipeline.run(
                Request(method=Method.GET, url=Url.parse("https://api.example.com/start")),
                DispatchContext(NOOP_INSTRUMENTATION_CONTEXT),
            )
        assert transport.wire_urls == ["https://api.example.com/start", target]

    def test_link_header_pagination_preserves_raw_query_sync(self) -> None:
        first = "https://api.example.com/s?q=addClass+user%3Amozilla&flag&x=1&y=2&x=3"
        second = f"{first}&page=2"
        transport = _RecordingTransport(
            [
                _json_reply({"items": [1]}, headers=Headers([("Link", f'<{second}>; rel="next"')])),
                _json_reply({"items": [2]}),
            ]
        )
        with Pipeline(transport) as pipeline:
            items = list(
                Paginator[int](
                    pipeline,
                    LinkHeaderStrategy(),
                    Request(method=Method.GET, url=Url.parse(first)),
                )
            )
        assert items == [1, 2]
        assert transport.wire_urls == [first, second]

    async def test_link_header_pagination_preserves_raw_query_async(self) -> None:
        first = "https://api.example.com/s?q=addClass+user%3Amozilla&flag&x=1&y=2&x=3"
        second = f"{first}&page=2"
        transport = _AsyncRecordingTransport(
            [
                _json_reply({"items": [1]}, headers=Headers([("Link", f'<{second}>; rel="next"')])),
                _json_reply({"items": [2]}),
            ]
        )
        async with AsyncPipeline(transport) as pipeline:
            paginator = AsyncPaginator[int](
                pipeline,
                LinkHeaderStrategy(),
                Request(method=Method.GET, url=Url.parse(first)),
            )
            items = [item async for item in paginator]
        assert items == [1, 2]
        assert transport.wire_urls == [first, second]

    def test_cursor_pagination_splice_preserves_raw_query_sync(self) -> None:
        base = "https://api.example.com/s?q=addClass+user%3Amozilla&flag&x=1&y=2&x=3"
        transport = _RecordingTransport(
            [
                _json_reply({"items": [1], "next_cursor": "c2"}),
                _json_reply({"items": [2], "next_cursor": "c3"}),
                _json_reply({"items": [3], "next_cursor": None}),
            ]
        )
        with Pipeline(transport) as pipeline:
            items = list(
                Paginator[int](
                    pipeline,
                    CursorStrategy(),
                    Request(method=Method.GET, url=Url.parse(base)),
                )
            )
        assert items == [1, 2, 3]
        assert transport.wire_urls == [base, f"{base}&cursor=c2", f"{base}&cursor=c3"]

    async def test_cursor_pagination_splice_preserves_raw_query_async(self) -> None:
        base = "https://api.example.com/s?q=addClass+user%3Amozilla&flag&x=1&y=2&x=3"
        transport = _AsyncRecordingTransport(
            [
                _json_reply({"items": [1], "next_cursor": "c2"}),
                _json_reply({"items": [2], "next_cursor": "c3"}),
                _json_reply({"items": [3], "next_cursor": None}),
            ]
        )
        async with AsyncPipeline(transport) as pipeline:
            paginator = AsyncPaginator[int](
                pipeline,
                CursorStrategy(),
                Request(method=Method.GET, url=Url.parse(base)),
            )
            items = [item async for item in paginator]
        assert items == [1, 2, 3]
        assert transport.wire_urls == [base, f"{base}&cursor=c2", f"{base}&cursor=c3"]

    def test_parsed_query_encodes_spaces_while_keeping_plus_and_escapes(self) -> None:
        raw_url = "https://api.example.com/s?q=hello world&a+b=c+d&enc=x%2By&low=%2f"
        parsed = Url.parse(raw_url)
        expected = "https://api.example.com/s?q=hello%20world&a+b=c+d&enc=x%2By&low=%2f"
        assert str(parsed) == expected
        assert parsed.wire_form() == expected
        assert parsed.query.get("q") == "hello world"
        assert parsed.query.get("a+b") == "c+d"
        assert parsed.query.get("enc") == "x+y"
        assert parsed.query.get("low") == "/"

    def test_parsed_query_encodes_non_ascii_utf8(self) -> None:
        parsed = Url.parse("https://api.example.com/s?q=café&plus=a+b")
        assert str(parsed) == "https://api.example.com/s?q=caf%C3%A9&plus=a+b"
        assert parsed.wire_form() == "https://api.example.com/s?q=caf%C3%A9&plus=a+b"
        assert parsed.query.get("q") == "café"
        assert parsed.query.get("plus") == "a+b"

    def test_parsed_query_encodes_hash_without_truncating_url_fragment(self) -> None:
        query = QueryParams.parse("a=1#frag")
        assert query.encode() == "a=1%23frag"
        assert query.get("a") == "1#frag"
        url = Url(
            scheme="https",
            host="api.example.com",
            path="/s",
            query=query,
            fragment="real",
        )
        assert str(url) == "https://api.example.com/s?a=1%23frag#real"
        assert url.wire_form() == "https://api.example.com/s?a=1%23frag#real"

    def test_parsed_query_encodes_nul_and_crlf_preventing_smuggling(self) -> None:
        nul_query = QueryParams.parse("a=1\x00b&k=v+1")
        assert nul_query.encode() == "a=1%00b&k=v+1"
        assert "\x00" not in nul_query.encode()

        crlf_query = QueryParams.parse("a=1 HTTP/1.1\r\nX-Evil: 1")
        encoded = crlf_query.encode()
        assert encoded == "a=1%20HTTP/1.1%0D%0AX-Evil:%201"
        assert "\r" not in encoded
        assert "\n" not in encoded
        assert " " not in encoded
        url = Url(scheme="https", host="api.example.com", path="/s", query=crlf_query)
        assert str(url) == "https://api.example.com/s?a=1%20HTTP/1.1%0D%0AX-Evil:%201"
        assert url.wire_form() == "https://api.example.com/s?a=1%20HTTP/1.1%0D%0AX-Evil:%201"

    def test_parsed_query_encodes_bare_percent_and_preserves_valid_escapes(self) -> None:
        query = QueryParams.parse("a=100%25&b=100%&c=%2&d=%GG&e=%%20&f=%2B&g=a+b")
        assert query.encode() == "a=100%25&b=100%25&c=%252&d=%25GG&e=%25%20&f=%2B&g=a+b"
        assert query.get("a") == "100%"
        assert query.get("b") == "100%"
        assert query.get("f") == "+"
        assert query.get("g") == "a+b"

    def test_parsed_query_encodes_unsafe_delimiters_and_controls(self) -> None:
        query = QueryParams.parse('a=<>"{\\}|^`\x7f&filter[status]=open&flag&sas=a+b%2Fc%3D')
        assert query.encode() == (
            "a=%3C%3E%22%7B%5C%7D%7C%5E%60%7F&filter[status]=open&flag&sas=a+b%2Fc%3D"
        )
