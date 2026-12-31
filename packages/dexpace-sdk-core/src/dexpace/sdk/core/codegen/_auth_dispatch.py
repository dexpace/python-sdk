# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Private ``Stage.AUTH`` dispatch policies applying per-call resolved auth."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, ClassVar, Literal

from ..pipeline.async_policy import AsyncPolicy
from ..pipeline.policy import Policy
from ..pipeline.stage import Stage
from ._pure.options import AUTH_OPTION_KEY

if TYPE_CHECKING:
    from ..http.request.request import Request
    from ..http.response.async_response import AsyncResponse
    from ..http.response.response import Response
    from ..pipeline.context import PipelineContext


class _AuthDispatchPolicy(Policy):
    """Apply the sync auth `Policy` parked in ``ctx.options["auth"]``.

    Falls back to an optional static ``default`` policy when the call resolved
    no per-call/operation policy. Shallow-copies the active policy per call so
    its `.next` pointer can be bound to this node's `.next` without mutating
    the policy stored in `AuthRegistry` or on this dispatcher (keeping
    concurrent calls isolated and token caches shared).
    """

    STAGE: ClassVar[Literal[Stage.AUTH]] = Stage.AUTH
    __slots__ = ("_default",)

    def __init__(self, default: Policy | None = None) -> None:
        self._default = default

    def send(self, request: Request, ctx: PipelineContext) -> Response:
        policy = ctx.options.get(AUTH_OPTION_KEY)
        if policy is None:
            policy = self._default
        if policy is None:
            return self.next.send(request, ctx)
        if not isinstance(policy, Policy):
            raise TypeError(
                f"ctx.options[{AUTH_OPTION_KEY!r}] must be a Policy, got {type(policy).__name__}"
            )
        clone = copy.copy(policy)
        clone.next = self.next
        return clone.send(request, ctx)


class _AsyncAuthDispatchPolicy(AsyncPolicy):
    """Async twin of `_AuthDispatchPolicy`."""

    STAGE: ClassVar[Literal[Stage.AUTH]] = Stage.AUTH
    __slots__ = ("_default",)

    def __init__(self, default: AsyncPolicy | None = None) -> None:
        self._default = default

    async def send(self, request: Request, ctx: PipelineContext) -> AsyncResponse:
        policy = ctx.options.get(AUTH_OPTION_KEY)
        if policy is None:
            policy = self._default
        if policy is None:
            return await self.next.send(request, ctx)
        if not isinstance(policy, AsyncPolicy):
            raise TypeError(
                f"ctx.options[{AUTH_OPTION_KEY!r}] must be an AsyncPolicy, "
                f"got {type(policy).__name__}"
            )
        clone = copy.copy(policy)
        clone.next = self.next
        return await clone.send(request, ctx)


__all__ = ["_AsyncAuthDispatchPolicy", "_AuthDispatchPolicy"]
