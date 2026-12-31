# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Cancellation-shielded cleanup shared by the async request/response bodies.

Both the request and response sides release transport resources from a
``finally`` block that may run while an ``asyncio.CancelledError`` is already
propagating. ``_shielded_cleanup`` is the single convention they share to run
that release to completion before letting the cancellation continue. It lives
here — under ``http`` rather than ``http.response`` — so the request-side body
can import it without reaching into the response package and recreating the
import cycle between the two body modules.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Awaitable


async def _shielded_cleanup(cleanup: Awaitable[object]) -> None:
    """Run a cleanup coroutine without letting cancellation interrupt it.

    This is the single cancellation convention used by the async request and
    response bodies: a ``finally`` block that releases transport resources may
    run while an ``asyncio.CancelledError`` is already propagating through the
    enclosing task. Awaiting the cleanup directly would let that cancellation
    interrupt it mid-way, leaking the underlying connection.

    The cleanup is wrapped in ``asyncio.shield`` so it always runs to
    completion. If the surrounding scope is cancelled, the ``CancelledError``
    raised by ``shield`` is caught and the wait retried until the shielded
    cleanup finishes; the cancellation is then re-raised so it continues to
    propagate. Cleanup never swallows cancellation — it merely defers it
    until the resource is released. A ``CancelledError`` raised because the
    cleanup *itself* was cancelled is propagated immediately.

    A pending outer cancellation always wins: if the cleanup runs to
    completion but raises an ordinary exception while a cancellation is
    waiting, the cancellation is re-raised (the cleanup error does not mask
    it). When no cancellation is pending, a cleanup failure surfaces to the
    caller unchanged.

    Args:
        cleanup: The resource-release coroutine to run to completion.

    Raises:
        asyncio.CancelledError: Re-raised after the cleanup completes when
            the enclosing scope was cancelled while the cleanup ran.
        Exception: Whatever the cleanup coroutine raised, when no outer
            cancellation is pending.
    """
    inner = asyncio.ensure_future(cleanup)
    try:
        await asyncio.shield(inner)
    except asyncio.CancelledError as cancelled:
        if inner.cancelled():
            # The cleanup itself was cancelled, not just our wait on it.
            raise
        # An outer cancellation hit our wait, not the shielded cleanup. Finish
        # the wait, then re-raise the same object: anyio only absorbs the
        # cancellation it recognises as its own.
        await _wait_out(inner)
        raise cancelled
    inner.result()


async def _wait_out(inner: asyncio.Future[object]) -> None:
    """Wait for ``inner`` to finish, deferring any further cancellation.

    asyncio delivers a cancellation once, but an anyio cancel scope delivers it
    again on every pass of the event loop, which would make the retry loop spin.
    anyio stops doing so inside a shielded scope, so use one when anyio is
    already loaded (it is not a dependency).
    """
    anyio = sys.modules.get("anyio")
    with anyio.CancelScope(shield=True) if anyio else contextlib.nullcontext():
        while not inner.done():
            # ``wait`` neither cancels ``inner`` nor raises its exception.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([inner])
    if not inner.cancelled():
        inner.exception()  # Mark as retrieved: the cancellation takes precedence.


__all__ = ["_shielded_cleanup"]
