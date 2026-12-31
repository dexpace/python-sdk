# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Pure helpers for cross-origin credential header hygiene."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...http.request.request import Request

#: Origin-scoped credential headers stripped when a redirect crosses the
#: initial request's origin (in addition to ``Authorization``, which is
#: stripped on every redirect reissue). Lower-case canonical form.
_CROSS_ORIGIN_CREDENTIAL_HEADERS: tuple[str, ...] = (
    "cookie",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-auth-token",
)

#: Full set of known credential headers stripped right before transport when a
#: redirect with ``strip_authorization=True`` targets a foreign origin.
_ALL_CROSS_ORIGIN_CREDENTIAL_HEADERS: tuple[str, ...] = (
    "authorization",
    *_CROSS_ORIGIN_CREDENTIAL_HEADERS,
)

#: ``ctx.data`` flag latched monotonically to ``True`` by redirect policies
#: once a hop crosses the seed origin with ``strip_authorization=True``,
#: signalling the terminal transport runner to strip all known credential
#: headers added by inner policies for that hop and all subsequent hops.
_CROSS_ORIGIN_STRIP_KEY: str = "_cross_origin_strip_credentials"


def _strip_cross_origin_credentials(request: Request) -> Request:
    """Remove all known credential headers from ``request`` before transport.

    Args:
        request: Outgoing request targeting a foreign origin after a redirect.

    Returns:
        ``request`` with every header in `_ALL_CROSS_ORIGIN_CREDENTIAL_HEADERS`
        removed (or the original instance unchanged if none are present).
    """
    stripped = request
    for name in _ALL_CROSS_ORIGIN_CREDENTIAL_HEADERS:
        if name in stripped.headers:
            stripped = stripped.without_header(name)
    return stripped


__all__ = [
    "_ALL_CROSS_ORIGIN_CREDENTIAL_HEADERS",
    "_CROSS_ORIGIN_CREDENTIAL_HEADERS",
    "_CROSS_ORIGIN_STRIP_KEY",
    "_strip_cross_origin_credentials",
]
