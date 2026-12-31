# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for the built-in pagination strategies."""

from __future__ import annotations

import pytest

from dexpace.sdk.core.http.common import Headers, Protocol, Url
from dexpace.sdk.core.http.request import Method, Request
from dexpace.sdk.core.http.response import Response, Status
from dexpace.sdk.core.pagination import (
    CursorStrategy,
    LinkHeaderStrategy,
    PageNumberStrategy,
)


def _request(url: str = "https://api.example.com/items") -> Request:
    return Request(method=Method.GET, url=Url.parse(url))


def _response(req: Request, *, headers: Headers | None = None) -> Response:
    return Response(
        request=req,
        protocol=Protocol.HTTP_1_1,
        status=Status.OK,
        headers=headers or Headers(),
    )


class TestCursorStrategy:
    @pytest.mark.req("PAGE-16")
    def test_extracts_items_and_builds_next_with_cursor_param(self) -> None:
        strategy: CursorStrategy[int] = CursorStrategy(
            items_field="data",
            cursor_response_field="next_cursor",
            cursor_param="cursor",
        )
        req = _request()
        payload = {"data": [1, 2, 3], "next_cursor": "abc123"}
        page = strategy.parse(_response(req), payload, req)
        assert page.items == [1, 2, 3]
        assert page.next_request is not None
        assert page.next_request.url.query.get("cursor") == "abc123"

    def test_token_convention_uses_configured_field_names(self) -> None:
        strategy: CursorStrategy[int] = CursorStrategy(
            items_field="results",
            cursor_response_field="next_page_token",
            cursor_param="page_token",
        )
        req = _request()
        payload = {"results": [9], "next_page_token": "tok"}
        page = strategy.parse(_response(req), payload, req)
        assert page.next_request is not None
        assert page.next_request.url.query.get("page_token") == "tok"

    @pytest.mark.req("PAGE-4")
    def test_absent_cursor_ends_sequence(self) -> None:
        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_response(req), {"data": [1]}, req)
        assert page.next_request is None
        assert not page.has_next

    @pytest.mark.req("PAGE-16")
    def test_empty_cursor_string_ends_sequence(self) -> None:
        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_response(req), {"data": [], "next_cursor": ""}, req)
        assert page.next_request is None

    def test_nested_dotted_item_path(self) -> None:
        strategy: CursorStrategy[int] = CursorStrategy(items_field="result.items")
        req = _request()
        payload = {"result": {"items": [1, 2]}, "next_cursor": "c"}
        page = strategy.parse(_response(req), payload, req)
        assert page.items == [1, 2]

    def test_integer_cursor_is_coerced_and_drives_next_request(self) -> None:
        # Real APIs return numeric cursors (`"next_cursor": 17283`); a numeric
        # cursor must still build the next request rather than silently ending
        # the sequence after page 1.
        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_response(req), {"data": [1], "next_cursor": 17283}, req)
        assert page.next_request is not None
        assert page.next_request.url.query.get("cursor") == "17283"

    def test_zero_integer_cursor_is_coerced(self) -> None:
        # A falsy-but-valid scalar cursor (``0``) is a legitimate page key and
        # must not be mistaken for exhaustion.
        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_response(req), {"data": [1], "next_cursor": 0}, req)
        assert page.next_request is not None
        assert page.next_request.url.query.get("cursor") == "0"

    @pytest.mark.req("PAGE-16", "PAGE-4")
    def test_null_cursor_ends_sequence(self) -> None:
        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_response(req), {"data": [1], "next_cursor": None}, req)
        assert page.next_request is None

    def test_boolean_cursor_ends_sequence(self) -> None:
        # ``bool`` is an ``int`` subclass but is never a real cursor value; it
        # must terminate rather than send ``cursor=True``.
        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_response(req), {"data": [1], "next_cursor": True}, req)
        assert page.next_request is None

    @pytest.mark.req("PAGE-5")
    def test_end_decision_reads_only_the_decoded_payload(self) -> None:
        # The null-vs-empty-cursor termination is decided from the single
        # pre-decoded payload the paginator already read; the strategy never
        # reaches back into the response body for a second read.
        class _BodyExplodes:
            @property
            def headers(self) -> Headers:
                return Headers()

            @property
            def body(self) -> object:  # pragma: no cover - must never be hit
                raise AssertionError("strategy must not read the response body")

        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_BodyExplodes(), {"data": [1], "next_cursor": None}, req)
        assert page.next_request is None

    @pytest.mark.req("PAGE-24")
    def test_next_request_preserves_untouched_encoded_param(self) -> None:
        # An unrelated, pre-encoded query parameter on the template request
        # survives verbatim into the next request when the cursor is spliced.
        strategy: CursorStrategy[int] = CursorStrategy(items_field="data")
        req = _request("https://api.example.com/items?q=a%20b")
        page = strategy.parse(_response(req), {"data": [1], "next_cursor": "c2"}, req)
        assert page.next_request is not None
        assert str(page.next_request.url) == "https://api.example.com/items?q=a%20b&cursor=c2"


class TestPageNumberStrategy:
    @pytest.mark.req("PAGE-17")
    def test_increments_page_param_when_full_page(self) -> None:
        strategy: PageNumberStrategy[int] = PageNumberStrategy(
            items_field="data",
            page_size=2,
        )
        req = _request("https://api.example.com/items?page=1")
        page = strategy.parse(_response(req), {"data": [1, 2]}, req)
        assert page.next_request is not None
        assert page.next_request.url.query.get("page") == "2"

    def test_short_page_ends_sequence(self) -> None:
        strategy: PageNumberStrategy[int] = PageNumberStrategy(
            items_field="data",
            page_size=2,
        )
        req = _request("https://api.example.com/items?page=1")
        page = strategy.parse(_response(req), {"data": [1]}, req)
        assert page.next_request is None

    @pytest.mark.req("PAGE-17", "PAGE-4")
    def test_empty_page_ends_sequence(self) -> None:
        strategy: PageNumberStrategy[int] = PageNumberStrategy(items_field="data")
        req = _request("https://api.example.com/items?page=4")
        page = strategy.parse(_response(req), {"data": []}, req)
        assert page.next_request is None

    def test_total_pages_field_bounds_iteration(self) -> None:
        strategy: PageNumberStrategy[int] = PageNumberStrategy(
            items_field="data",
            total_pages_field="total_pages",
        )
        req = _request("https://api.example.com/items?page=3")
        last = strategy.parse(_response(req), {"data": [1], "total_pages": 3}, req)
        assert last.next_request is None
        req2 = _request("https://api.example.com/items?page=2")
        more = strategy.parse(_response(req2), {"data": [1], "total_pages": 3}, req2)
        assert more.next_request is not None
        assert more.next_request.url.query.get("page") == "3"

    @pytest.mark.req("PAGE-17")
    def test_defaults_to_start_page_when_param_absent(self) -> None:
        strategy: PageNumberStrategy[int] = PageNumberStrategy(
            items_field="data",
            start_page=1,
            page_size=2,
        )
        req = _request()
        page = strategy.parse(_response(req), {"data": [1, 2]}, req)
        assert page.next_request is not None
        assert page.next_request.url.query.get("page") == "2"

    @pytest.mark.req("PAGE-17")
    def test_garbage_page_value_falls_back_to_start_page(self) -> None:
        # An unparseable ``page`` value must not raise; it falls back to the
        # documented start page so the next index is derived deterministically.
        strategy: PageNumberStrategy[int] = PageNumberStrategy(
            items_field="data",
            start_page=1,
            page_size=2,
        )
        req = _request("https://api.example.com/items?page=notanumber")
        page = strategy.parse(_response(req), {"data": [1, 2]}, req)
        assert page.next_request is not None
        assert page.next_request.url.query.get("page") == "2"


class TestLinkHeaderStrategy:
    @pytest.mark.req("PAGE-18")
    def test_follows_rel_next_target(self) -> None:
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers(
            [("Link", '<https://api.example.com/items?page=2>; rel="next"')],
        )
        req = _request()
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is not None
        assert str(page.next_request.url) == "https://api.example.com/items?page=2"

    def test_exposes_prev_request_when_present(self) -> None:
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers(
            [
                (
                    "Link",
                    '<https://api.example.com/items?page=3>; rel="next", '
                    '<https://api.example.com/items?page=1>; rel="prev"',
                ),
            ],
        )
        req = _request()
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.prev_request is not None
        assert str(page.prev_request.url) == "https://api.example.com/items?page=1"

    @pytest.mark.req("PAGE-20")
    def test_no_link_header_ends_sequence(self) -> None:
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        req = _request()
        page = strategy.parse(_response(req), {"data": [1]}, req)
        assert page.next_request is None
        assert page.prev_request is None

    @pytest.mark.req("PAGE-36")
    def test_next_request_preserves_method_and_headers(self) -> None:
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers([("Link", '<https://api.example.com/p2>; rel="next"')])
        req = Request(
            method=Method.GET,
            url=Url.parse("https://api.example.com/items"),
            headers=Headers([("Authorization", "Bearer t")]),
        )
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is not None
        assert page.next_request.method is Method.GET
        assert page.next_request.headers.get("authorization") == "Bearer t"

    @pytest.mark.req("PAGE-19")
    def test_relative_target_is_resolved_against_request_url(self) -> None:
        # RFC 5988 permits a relative target; it must be resolved against the
        # request URL rather than raising on a missing scheme.
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers([("Link", '</items?page=2>; rel="next"')])
        req = _request("https://api.example.com/items?page=1")
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is not None
        assert str(page.next_request.url) == "https://api.example.com/items?page=2"

    @pytest.mark.req("PAGE-20")
    def test_next_across_multiple_link_header_lines(self) -> None:
        # RFC 9110 permits the Link header to be split across separate header
        # lines; reading only the first line drops the rel="next" on the
        # second and stops pagination after page 1 (silent data loss).
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers(
            [
                ("Link", '<https://api.example.com/items?page=1>; rel="prev"'),
                ("Link", '<https://api.example.com/items?page=3>; rel="next"'),
            ],
        )
        req = _request("https://api.example.com/items?page=2")
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is not None
        assert str(page.next_request.url) == "https://api.example.com/items?page=3"
        assert page.prev_request is not None
        assert str(page.prev_request.url) == "https://api.example.com/items?page=1"

    def test_next_target_with_comma_in_query_is_followed(self) -> None:
        # A comma is a legal unencoded URI sub-delim (e.g. ?fields=a,b); the
        # tokenizer must not split inside <...> or the whole next link evaporates.
        # The re-serialised URL may percent-encode the comma; what matters is
        # that the link is followed and the decoded query is preserved.
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers(
            [("Link", '<https://api.example.com/items?fields=a,b&page=2>; rel="next"')],
        )
        req = _request("https://api.example.com/items?fields=a,b&page=1")
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is not None
        query = page.next_request.url.query
        assert query.get("fields") == "a,b"
        assert query.get("page") == "2"

    @pytest.mark.req("PAGE-19")
    def test_query_only_target_resolves_against_base_path(self) -> None:
        # A query-only reference (RFC 3986 §5.4) replaces only the query; the
        # base request's path is preserved rather than dropped.
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers([("Link", '<?page=2>; rel="next"')])
        req = _request("https://api.example.com/v2/items?page=1")
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is not None
        assert str(page.next_request.url) == "https://api.example.com/v2/items?page=2"

    def test_multi_token_rel_value_resolves_next_and_prev(self) -> None:
        # RFC 5988 §5.3 lets one link-value carry a space-separated rel set; a
        # single ``rel="next prev"`` value must satisfy both relations.
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers(
            [("Link", '<https://api.example.com/items?page=2>; rel="next prev"')],
        )
        req = _request()
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is not None
        assert page.prev_request is not None
        assert str(page.next_request.url) == "https://api.example.com/items?page=2"
        assert str(page.prev_request.url) == "https://api.example.com/items?page=2"

    @pytest.mark.req("PAGE-19")
    def test_unparseable_target_ends_sequence_without_error(self) -> None:
        # A malformed ``rel="next"`` target (here one that resolves to a
        # scheme-only, host-less URI) must terminate pagination — never raise
        # and abort a walk that had already yielded good pages.
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers([("Link", '<http://>; rel="next"')])
        req = _request()
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is None
        assert not page.has_next

    @pytest.mark.req("PAGE-19")
    def test_target_urljoin_raises_ends_sequence_without_error(self) -> None:
        # ``urljoin`` itself raises ``ValueError`` on some malformed targets
        # (an invalid IPv6 literal here). That failure must end the walk like
        # any other unparseable target — the page's items are still delivered.
        strategy: LinkHeaderStrategy[int] = LinkHeaderStrategy(items_field="data")
        headers = Headers([("Link", '<https://[bad/x>; rel="next"')])
        req = _request()
        page = strategy.parse(_response(req, headers=headers), {"data": [1]}, req)
        assert page.next_request is None
        assert page.items == [1]
