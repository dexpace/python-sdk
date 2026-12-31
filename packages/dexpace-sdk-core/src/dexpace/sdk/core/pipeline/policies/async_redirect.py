# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Async twin of `RedirectPolicy`.

Mirrors `RedirectPolicy` exactly — same status-code matrix, same credential
stripping (`Authorization` on every reissue, `Cookie` / `Proxy-Authorization`
on a cross-origin hop judged against the seed origin), same HTTPS→HTTP
downgrade denial, same loop guard — because both pillars drive the single
sans-I/O hop generator on `RedirectPolicy` (`_hops`), differing only in the
sync (`_drive`) vs async (`_adrive`) I/O runner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Literal

from .._flow import _adrive
from ..async_policy import AsyncPolicy
from ..stage import Stage
from .redirect import (
    _DEFAULT_ALLOW_SCHEME_DOWNGRADE,
    _DEFAULT_ALLOWED_METHODS,
    _DEFAULT_FOLLOW_303,
    _DEFAULT_MAX_HOPS,
    _DEFAULT_STRIP_AUTHORIZATION,
    RedirectPolicy,
)

if TYPE_CHECKING:
    from ...http.request.method import Method
    from ...http.request.request import Request
    from ...http.response.async_response import AsyncResponse
    from ..context import PipelineContext
    from .redirect import RedirectPredicate


class AsyncRedirectPolicy(AsyncPolicy):
    """Async redirect policy.

    Drives `self.config._hops` via `_adrive` against `self.next.send`, sharing
    configuration, hop loop, credential stripping, and body replay checks with
    `RedirectPolicy`.

    Attributes:
        config: The underlying sync `RedirectPolicy` carrying knobs and the
            shared sans-I/O redirect flow.
    """

    STAGE: ClassVar[Literal[Stage.REDIRECT]] = Stage.REDIRECT

    __slots__ = ("config",)

    config: RedirectPolicy

    def __init__(
        self,
        *,
        max_hops: int = _DEFAULT_MAX_HOPS,
        follow_303: bool = _DEFAULT_FOLLOW_303,
        allowed_methods: frozenset[Method] = _DEFAULT_ALLOWED_METHODS,
        strip_authorization: bool = _DEFAULT_STRIP_AUTHORIZATION,
        allow_scheme_downgrade: bool = _DEFAULT_ALLOW_SCHEME_DOWNGRADE,
        should_redirect: RedirectPredicate | None = None,
    ) -> None:
        self.config = RedirectPolicy(
            max_hops=max_hops,
            follow_303=follow_303,
            allowed_methods=allowed_methods,
            strip_authorization=strip_authorization,
            allow_scheme_downgrade=allow_scheme_downgrade,
            should_redirect=should_redirect,
        )

    async def send(self, request: Request, ctx: PipelineContext) -> AsyncResponse:
        return await _adrive(self.config._hops(request, ctx), lambda req: self.next.send(req, ctx))


__all__ = ["AsyncRedirectPolicy"]
