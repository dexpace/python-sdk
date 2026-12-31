# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Registers the real-``aiohttp`` harness into the shared conformance registry.

The shared transport-adapter conformance battery (the installed
``dexpace.sdk.tck`` package) reads ``ASYNC_HARNESS_FACTORIES`` at collection
time to parametrize its ``async_harness`` fixture. Appending this package's
harness factory here is the entire integration: no test body in that battery
changes.

The harness ABCs resolve from the installed ``dexpace.sdk.tck`` distribution as
an ordinary import; this package's own ``conformance_harness`` module is a bare
module in this test directory, so the ``sys.path`` insertion below makes it
importable regardless of pytest's import mode (``consider_namespace_packages``
stops pytest from adding a plain test directory to ``sys.path`` on its own).
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from conformance_harness import AiohttpAsyncHarness  # noqa: E402
from dexpace.sdk.tck.harness import ASYNC_HARNESS_FACTORIES  # noqa: E402


def _register(registry: list[tuple[str, type]], label: str, factory: type) -> None:
    """Append ``(label, factory)`` to ``registry`` unless the label is present."""
    if not any(existing == label for existing, _ in registry):
        registry.append((label, factory))


_register(ASYNC_HARNESS_FACTORIES, "aiohttp", AiohttpAsyncHarness)
