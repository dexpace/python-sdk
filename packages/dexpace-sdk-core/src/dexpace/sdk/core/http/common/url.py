# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Immutable URL value objects backed by `furl` for parse/serialise."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Final, Self
from urllib.parse import urlsplit

from furl import furl as _furl

from ._query_codec import parse_query, render_query

type _QueryValue = str | Iterable[str]
type _QueryEntries = Mapping[str, _QueryValue] | Iterable[tuple[str, _QueryValue]]

# Wire-safe ASCII query characters: RFC 3986 §3.4 ``query``
# (``pchar / "/" / "?"``) plus ``[`` and ``]``. Any bare ``%`` not followed by
# two ASCII hex digits and any character outside this set (spaces, ``#``,
# C0/DEL controls including NUL and CRLF, unsafe ASCII delimiters, and
# non-ASCII text) is UTF-8 percent-encoded when storing a parsed query's raw
# wire text.
_RAW_QUERY_UNSAFE_RE: Final[re.Pattern[str]] = re.compile(
    r"%(?![0-9A-Fa-f]{2})|[^A-Za-z0-9\-._~!$&'()*+,;=:@/?\[\]%]+",
    re.ASCII,
)


def _percent_encode_match(match: re.Match[str]) -> str:
    """Percent-encode a matched wire-unsafe run as upper-case UTF-8 ``%XX``."""
    return "".join(f"%{byte:02X}" for byte in match.group(0).encode("utf-8"))


def _normalize_raw_query(raw: str) -> str:
    """Normalise a parsed raw query string so it is wire-safe.

    Existing valid ``%XX`` percent-escapes and wire-safe ASCII query characters
    (RFC 3986 §3.4 ``pchar / "/" / "?"`` plus ``[`` and ``]``) are preserved
    verbatim — keeping ``+``, bare flags, escape casing, and parameter order
    intact. Spaces, ``#``, C0/DEL controls (including NUL and CRLF), bare ``%``
    not followed by two hex digits, unsafe ASCII delimiters, and non-ASCII
    characters are UTF-8 percent-encoded with upper-case hex.

    Args:
        raw: The raw query string with any leading ``?`` already stripped.

    Returns:
        The wire-safe query string.
    """
    if not raw:
        return ""
    return _RAW_QUERY_UNSAFE_RE.sub(_percent_encode_match, raw)


class QueryParams:
    """Immutable, multi-valued query parameters.

    Mirrors ``Headers`` in shape: each name maps to an ordered tuple of
    string values, and ``with_*`` / ``without`` return new instances rather
    than mutating. Insertion order of distinct names is preserved.

    Unlike ``Headers``, names are case-sensitive — RFC 3986 §3.4 makes
    case-sensitivity URL-scheme-defined and the HTTP/HTTPS schemes do not
    canonicalise. Compare names exactly as written.

    Instances built via ``QueryParams.parse`` preserve the wire-normalised raw
    query string until edited; equality, hashing, and lookups always operate on
    the decoded parameter pairs.
    """

    __slots__ = ("_data", "_hash", "_raw")

    _data: tuple[tuple[str, tuple[str, ...]], ...]
    _hash: int | None
    _raw: str | None

    def __init__(self, entries: _QueryEntries | None = None) -> None:
        data: dict[str, tuple[str, ...]] = {}
        if entries is not None:
            items: Iterable[tuple[str, _QueryValue]] = (
                entries.items() if isinstance(entries, Mapping) else entries
            )
            for name, value in items:
                existing = data.get(name, ())
                if isinstance(value, str):
                    data[name] = (*existing, value)
                else:
                    data[name] = (*existing, *value)
        object.__setattr__(self, "_data", tuple(data.items()))
        object.__setattr__(self, "_hash", None)
        object.__setattr__(self, "_raw", None)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def get(self, name: str, default: str | None = None) -> str | None:
        """First value for ``name`` or ``default`` if absent."""
        for key, values in self._data:
            if key == name:
                return values[0] if values else default
        return default

    def values(self, name: str) -> tuple[str, ...]:
        """Every value for ``name`` (empty tuple if absent)."""
        for key, values in self._data:
            if key == name:
                return values
        return ()

    def __getitem__(self, name: str) -> str:
        value = self.get(name)
        if value is None:
            raise KeyError(name)
        return value

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        return any(key == name for key, _ in self._data)

    def __iter__(self) -> Iterator[str]:
        for key, _ in self._data:
            yield key

    def __len__(self) -> int:
        return len(self._data)

    def items(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """The underlying ``(name, values)`` tuples in insertion order."""
        return self._data

    def flatten(self) -> tuple[tuple[str, str], ...]:
        """Flat ``[(name, value), …]`` tuple — one entry per value, in order."""
        return tuple((key, value) for key, values in self._data for value in values)

    def with_added(self, name: str, value: str) -> Self:
        entries: list[tuple[str, tuple[str, ...]]] = []
        appended = False
        for key, values in self._data:
            if key == name:
                entries.append((key, (*values, value)))
                appended = True
            else:
                entries.append((key, values))
        if not appended:
            entries.append((name, (value,)))
        return _construct_query(type(self), tuple(entries))

    def with_set(self, name: str, *values: str) -> Self:
        """Return a new ``QueryParams`` with ``name`` set to exactly ``values``.

        If no values are provided, the parameter is removed (mirroring
        ``Headers.with_set``) rather than left behind as an empty entry.
        """
        if not values:
            return self.without(name)
        entries: list[tuple[str, tuple[str, ...]]] = []
        replaced = False
        for key, existing in self._data:
            if key == name:
                if not replaced:
                    entries.append((key, tuple(values)))
                    replaced = True
            else:
                entries.append((key, existing))
        if not replaced:
            entries.append((name, tuple(values)))
        return _construct_query(type(self), tuple(entries))

    def without(self, name: str) -> Self:
        entries = tuple((key, values) for key, values in self._data if key != name)
        if len(entries) == len(self._data):
            return self
        return _construct_query(type(self), entries)

    def encode(self) -> str:
        """Render to a wire query string (no leading ``?``).

        An instance created via ``QueryParams.parse`` returns its
        wire-normalised raw query string until edited with ``with_added``,
        ``with_set``, or ``without``. Programmatically constructed or edited
        instances render via the pure, furl-free RFC 3986 query codec: a space
        renders as ``%20`` (never ``+``) and a ``+`` as ``%2B``, so the output
        is a true query component rather than an
        ``application/x-www-form-urlencoded`` payload, with insertion order
        preserved verbatim.
        """
        if self._raw is not None:
            return self._raw
        return render_query(self.flatten())

    def __str__(self) -> str:
        return self.encode()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, QueryParams):
            return NotImplemented
        return self._data == other._data

    def __hash__(self) -> int:
        cached = self._hash
        if cached is None:
            cached = hash(self._data)
            object.__setattr__(self, "_hash", cached)
        return cached

    def __repr__(self) -> str:
        parts = ", ".join(f"{key!r}: {list(values)!r}" for key, values in self._data)
        return f"QueryParams({{{parts}}})"

    @classmethod
    def parse(cls, raw: str) -> Self:
        """Parse a ``foo=1&bar=2`` query string (leading ``?`` is tolerated).

        Delegates to the pure, furl-free query codec: percent escapes are
        UTF-8 decoded, a wire ``+`` stays a literal ``+`` (it is NOT
        form-decoded to a space, unlike ``parse_qsl``), and a bare flag with no
        ``=`` becomes a present empty-string value distinct from an absent name.

        Wire-safe query characters and valid ``%XX`` percent-escapes (stripped
        of any leading ``?``) are preserved verbatim so ``encode()``
        round-trips untouched parsed queries without re-encoding ``+`` to
        ``%2B``, appending ``=`` to bare flags, or regrouping repeated names;
        wire-unsafe characters (spaces, ``#``, control bytes, bare ``%``,
        non-ASCII) are percent-encoded. Editing the result clears the raw text
        and re-renders through the strict RFC 3986 codec.
        """
        if raw.startswith("?"):
            raw = raw[1:]
        instance = cls(parse_query(raw))
        object.__setattr__(instance, "_raw", _normalize_raw_query(raw))
        return instance

    @classmethod
    def empty(cls) -> QueryParams:
        return _EMPTY_QUERY


def _construct_query[Q: QueryParams](
    cls: type[Q],
    data: tuple[tuple[str, tuple[str, ...]], ...],
) -> Q:
    instance = cls.__new__(cls)
    object.__setattr__(instance, "_data", data)
    object.__setattr__(instance, "_hash", None)
    object.__setattr__(instance, "_raw", None)
    return instance


_EMPTY_QUERY = QueryParams()


@dataclass(frozen=True, slots=True)
class Url:
    """Immutable parsed URL.

    Construct via ``Url.parse`` for a wire-form string; use
    ``dataclasses.replace`` or the ``with_*`` helpers for derivative
    instances. ``__str__`` serialises back to wire form via
    ``urllib.parse.urlunsplit``.

    The ``query`` component is a ``QueryParams`` so caller code can read and
    mutate query parameters without reparsing.

    Attributes:
        scheme: URL scheme (e.g. ``https``).
        host: Hostname without port or userinfo.
        path: Path component (may be empty).
        port: Optional explicit port.
        query: Query parameters as a ``QueryParams``.
        fragment: Fragment after ``#``.
        userinfo: Optional ``user[:password]`` segment.
    """

    scheme: str
    host: str
    path: str = ""
    port: int | None = None
    query: QueryParams = field(default_factory=QueryParams)
    fragment: str = ""
    userinfo: str | None = None

    def authority(self, *, with_userinfo: bool) -> str:
        """``[userinfo@]host[:port]`` — the netloc component.

        Args:
            with_userinfo: When True, includes ``user[:password]@`` in the
                result. Default callers (``__str__``) pass False to avoid
                leaking credentials into logs.
        """
        parts: list[str] = []
        if with_userinfo and self.userinfo is not None:
            parts.append(self.userinfo + "@")
        parts.append(self.host)
        if self.port is not None:
            parts.append(f":{self.port}")
        return "".join(parts)

    def _to_furl(self, *, with_userinfo: bool) -> _furl:
        """Build a furl carrying every component EXCEPT the query.

        furl handles only the scheme / authority / path / fragment
        parse-and-serialise plumbing. The query is rendered by the pure,
        furl-free codec and spliced in by ``_serialise`` instead, so furl's own
        normalisations never touch the wire-exact query bytes (furl re-encodes
        ``%20`` back to ``+`` when it serialises a query it was handed).

        Args:
            with_userinfo: When True, includes ``user[:password]`` credentials.

        Returns:
            A furl for every component except the query.
        """
        f = _furl()
        f.scheme = self.scheme
        f.host = self.host
        if self.port is not None:
            f.port = self.port
        if self.path:
            f.path = self.path
        if self.fragment:
            f.fragment = self.fragment
        if with_userinfo and self.userinfo is not None:
            user, sep, pwd = self.userinfo.partition(":")
            f.username = user
            if sep:
                f.password = pwd
        return f

    def _serialise(self, *, with_userinfo: bool) -> str:
        """Serialise to wire form, splicing the pure-codec query before any fragment.

        Args:
            with_userinfo: When True, includes ``user[:password]@`` credentials.

        Returns:
            The wire-form URL string.
        """
        rendered = str(self._to_furl(with_userinfo=with_userinfo))
        if not len(self.query):
            return rendered
        query = self.query.encode()
        hash_index = rendered.find("#")
        if hash_index == -1:
            return f"{rendered}?{query}"
        return f"{rendered[:hash_index]}?{query}{rendered[hash_index:]}"

    def __str__(self) -> str:
        return self._serialise(with_userinfo=False)

    def wire_form(self) -> str:
        """Serialise to wire form including ``userinfo`` if present.

        Use this when building a literal request line that must carry
        credentials; default ``str(url)`` redacts userinfo to avoid
        accidental leakage through logging.
        """
        return self._serialise(with_userinfo=True)

    def __repr__(self) -> str:
        userinfo = "[REDACTED]" if self.userinfo else None
        return (
            f"Url(scheme={self.scheme!r}, host={self.host!r}, "
            f"path={self.path!r}, port={self.port!r}, "
            f"query={self.query!r}, fragment={self.fragment!r}, "
            f"userinfo={userinfo!r})"
        )

    def with_path(self, path: str) -> Self:
        return replace(self, path=path)

    def with_query(self, query: QueryParams) -> Self:
        return replace(self, query=query)

    def with_fragment(self, fragment: str) -> Self:
        return replace(self, fragment=fragment)

    @classmethod
    def parse(cls, raw: str) -> Self:
        """Parse a wire-form URL string.

        Args:
            raw: Full URL including scheme and host.

        Returns:
            The parsed URL.

        Raises:
            ValueError: If ``raw`` is empty or lacks a scheme or host.
        """
        if not raw:
            raise ValueError("URL must not be empty")
        f = _furl(raw)
        if not f.scheme:
            raise ValueError(f"URL missing scheme: {raw!r}")
        if not f.host:
            raise ValueError(f"URL missing host: {raw!r}")
        userinfo: str | None = None
        if f.username is not None:
            userinfo = f.username
            if f.password is not None:
                userinfo = f"{f.username}:{f.password}"
        # Extract the query from the raw string via ``urlsplit`` (which
        # preserves the bytes verbatim) rather than ``f.query`` — furl
        # re-encodes ``%20`` to ``+`` when it re-serialises a parsed query,
        # which would corrupt the wire-exact round-trip.
        split = urlsplit(raw)
        return cls(
            scheme=f.scheme,
            host=f.host,
            port=split.port,
            path=str(f.path),
            query=QueryParams.parse(split.query),
            fragment=str(f.fragment),
            userinfo=userinfo,
        )


_DEFAULT_PORTS: dict[str, int] = {"https": 443, "http": 80}


def _origin(url: Url) -> tuple[str, str, int | None]:
    """Return the ``(scheme, host, effective_port)`` origin tuple for ``url``.

    The scheme and host are lower-cased and the port is resolved to its scheme
    default (443 for https, 80 for http) when not explicit, so two URLs that
    differ only in an implied/explicit default port compare equal. Shared by
    the redirect and auth policies for their cross-origin checks so the origin
    definition stays in one place.

    Args:
        url: The URL to derive an origin from.

    Returns:
        A ``(scheme, host, effective_port)`` tuple suitable for equality
        comparison.
    """
    scheme = url.scheme.lower()
    port = url.port if url.port is not None else _DEFAULT_PORTS.get(scheme)
    return scheme, url.host.lower(), port


__all__ = ["QueryParams", "Url"]
