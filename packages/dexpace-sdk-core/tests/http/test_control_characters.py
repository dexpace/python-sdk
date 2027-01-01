# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for control-character rejection in URLs and header names."""

from __future__ import annotations

import pytest

from dexpace.sdk.core.http.common import Headers, Url


class TestUrlControlCharacters:
    def test_constructor_rejects_control_characters(self) -> None:
        with pytest.raises(ValueError, match="control characters"):
            Url(scheme="http", host="127.0.0.1", path="/p HTTP/1.1\r\nEvil: 1\r\nX: ")
        with pytest.raises(ValueError, match="control characters"):
            Url(scheme="http", host="example.com\r\nEvil: 1")
        with pytest.raises(ValueError, match="control characters"):
            Url(scheme="http", host="example.com", fragment="a\x00b")
        with pytest.raises(ValueError, match="control characters"):
            Url(scheme="http", host="example.com", userinfo="u\nv")

    def test_with_path_rejects_control_characters(self) -> None:
        u = Url.parse("https://example.com/old")
        with pytest.raises(ValueError, match="control characters"):
            u.with_path("/new\r\nX-Injected: 1")

    def test_clean_url_with_escapes_is_accepted(self) -> None:
        u = Url.parse("https://example.com/a%0Ab?x=1")
        assert u.path == "/a%0Ab"
        assert u.query.get("x") == "1"


class TestHeaderNameControlCharacters:
    @pytest.mark.parametrize("name", ["X-Test\n", "X-Test\r\n", "X-Test\r"])
    def test_name_with_trailing_newline_rejected(self, name: str) -> None:
        with pytest.raises(ValueError, match="invalid header name"):
            Headers([(name, "value")])
