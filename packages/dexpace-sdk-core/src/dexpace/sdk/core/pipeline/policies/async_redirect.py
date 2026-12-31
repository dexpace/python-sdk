# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Async twin of ``RedirectPolicy``.

Mirrors `RedirectPolicy` exactly — same status-code matrix, same credential
stripping (``Authorization`` on every reissue; ``Proxy-Authorization``,
``Cookie``, ``X-Api-Key``, ``Api-Key``, and ``X-Auth-Token`` once a hop
crosses the seed origin, latched monotonically across any bounce-back and
enforced again pre-transport against inner custom policies), same HTTPS→HTTP
downgrade denial, same loop guard — but ``send`` is ``async`` and operates on
``AsyncResponse``. The per-hop decision is shared via delegation to a wrapped
sync ``RedirectPolicy`` instance, so the behaviour is identical on both
pillars.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Literal

from ...http.common.url import _origin
from ...http.request.method import Method
from .._pure.credentials import _CROSS_ORIGIN_STRIP_KEY
from ..async_policy import AsyncPolicy
from ..stage import Stage
from .redirect import RedirectPolicy, RedirectPredicate, resolve_http_tracer

if TYPE_CHECKING:
    from ...http.request.request import Request
    from ...http.response.async_response import AsyncResponse
    from ..context import PipelineContext


class AsyncRedirectPolicy(AsyncPolicy):
    """Async redirect policy.

    Reuses `RedirectPolicy` for configuration and per-hop request
    construction (status-code matrix, credential stripping, body replay
    check). Only the dispatch loop is awaited — ``self.next.send`` is the
    async chain head.

    Attributes:
        config: The underlying sync ``RedirectPolicy`` carrying knobs and
            per-hop construction helpers.
    """

    STAGE: ClassVar[Literal[Stage.REDIRECT]] = Stage.REDIRECT

    __slots__ = ("config",)

    config: RedirectPolicy

    def __init__(
        self,
        *,
        max_hops: int = 10,
        follow_303: bool = True,
        allowed_methods: frozenset[Method] = frozenset({Method.GET, Method.HEAD}),
        strip_authorization: bool = True,
        allow_scheme_downgrade: bool = False,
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
        cfg = self.config
        tracer = resolve_http_tracer(ctx)
        tracer.request_url_resolved(str(request.url))
        seed_origin = _origin(request.url)
        visited: dict[str, None] = {str(request.url): None}
        crossed_origin = bool(ctx.data.get(_CROSS_ORIGIN_STRIP_KEY, False))
        hops = 0
        current_request = request
        while True:
            response = await self.next.send(current_request, ctx)
            if hops >= cfg.max_hops:
                return response
            try:
                next_request = cfg._decide_next(
                    current_request,
                    response,
                    seed_origin,
                    hops,
                    tuple(visited),
                    crossed_origin=crossed_origin,
                )
            except RuntimeError:
                # A body-preserving redirect with a non-replayable body cannot
                # be reissued. Close the in-hand 3xx response before the error
                # escapes so the connection is not leaked.
                await response.close()
                raise
            if next_request is None:
                return response
            next_key = str(next_request.url)
            if next_key in visited:
                return response
            visited[next_key] = None
            tracer.request_url_resolved(next_key)
            await response.close()
            if seed_origin != _origin(next_request.url):
                crossed_origin = True
                if cfg.strip_authorization:
                    ctx.data[_CROSS_ORIGIN_STRIP_KEY] = True
            current_request = next_request
            hops += 1


__all__ = ["AsyncRedirectPolicy"]
