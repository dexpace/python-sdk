# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Signature and documentation environment-hygiene guardrails (issue #174).

Binding ``os.environ.get`` as a default argument or dataclass field default
captures the live ``os.environ`` mapping inside the function signature. Because
``repr(os.environ.get)`` embeds ``repr(os.environ)``, any call to
``inspect.signature``, ``help()``, or ``pydoc.render_doc`` dumps every
environment variable in the process — including CI secrets during doc builds.

This module sweeps every public symbol exported across all ``dexpace.sdk.*``
distributions with a canary environment variable set, ensuring neither the
canary key nor its value ever appears in ``inspect.signature``, ``repr``, or
``pydoc.render_doc`` output.
"""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import os
import pydoc
from pathlib import Path
from types import ModuleType

import pytest

from dexpace.sdk.core.config import Configuration
from dexpace.sdk.core.util import ProxyOptions

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DISTRIBUTIONS: tuple[tuple[str, str], ...] = (
    ("dexpace-sdk-core", "dexpace/sdk/core"),
    ("dexpace-sdk-http-stdlib", "dexpace/sdk/http/stdlib"),
    ("dexpace-sdk-http-httpx", "dexpace/sdk/http/httpx"),
    ("dexpace-sdk-http-aiohttp", "dexpace/sdk/http/aiohttp"),
    ("dexpace-sdk-http-requests", "dexpace/sdk/http/requests"),
)
_CANARY_KEY = "CANARY_SECRET_174"
_CANARY_VALUE = "canary-secret-value-174"


def _discover_sdk_modules() -> list[ModuleType]:
    """Import every installed module across all five SDK distributions."""
    modules: list[ModuleType] = []
    for dist, namespace in _DISTRIBUTIONS:
        src_root = _REPO_ROOT / "packages" / dist / "src"
        if not (src_root / namespace).is_dir():
            continue
        for py_file in sorted(src_root.rglob("*.py")):
            rel = py_file.relative_to(src_root)
            parts = rel.parent.parts if rel.name == "__init__.py" else rel.with_suffix("").parts
            module_name = ".".join(parts)
            try:
                modules.append(importlib.import_module(module_name))
            except ModuleNotFoundError:
                if dist == "dexpace-sdk-core":
                    raise
    return modules


def _contains_any(text: str, needles: tuple[str, ...]) -> bool:
    """Return whether ``text`` contains any needle string."""
    return any(needle in text for needle in needles)


def _check_object_hygiene(qualname: str, obj: object, needles: tuple[str, ...]) -> list[str]:
    """Return leak descriptions if ``obj`` exposes any needle in repr/signature/pydoc."""
    leaks: list[str] = []
    if _contains_any(repr(obj), needles):
        leaks.append(f"{qualname}: repr")
    if callable(obj):
        try:
            sig = str(inspect.signature(obj))
        except (TypeError, ValueError):
            sig = ""
        if _contains_any(sig, needles):
            leaks.append(f"{qualname}: inspect.signature")
    try:
        doc = pydoc.plain(pydoc.render_doc(obj))
    except (ImportError, TypeError, ValueError):
        doc = ""
    if _contains_any(doc, needles):
        leaks.append(f"{qualname}: pydoc.render_doc")
    return leaks


def _public_exports(module: ModuleType) -> list[tuple[str, object]]:
    """Return ``(name, value)`` pairs for a module's public exports."""
    declared = getattr(module, "__all__", None)
    names = (
        list(declared)
        if declared is not None
        else [n for n in dir(module) if not n.startswith("_")]
    )
    return [(name, getattr(module, name)) for name in names]


def _sweep_class_members(
    qualname: str,
    cls: type[object],
    needles: tuple[str, ...],
    seen: set[int],
) -> list[str]:
    """Inspect a class's public methods, ``__init__``, and dataclass field defaults."""
    leaks: list[str] = []
    for attr_name in ("__init__", *(n for n in vars(cls) if not n.startswith("_"))):
        attr = getattr(cls, attr_name, None)
        if attr is None or id(attr) in seen:
            continue
        seen.add(id(attr))
        leaks.extend(_check_object_hygiene(f"{qualname}.{attr_name}", attr, needles))
    if dataclasses.is_dataclass(cls):
        for field_info in dataclasses.fields(cls):
            if _contains_any(repr(field_info.default), needles):
                leaks.append(f"{qualname}.{field_info.name}: dataclass default")
            if _contains_any(repr(field_info.default_factory), needles):
                leaks.append(f"{qualname}.{field_info.name}: dataclass default_factory")
    return leaks


def test_proxy_options_from_environment_does_not_leak_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ProxyOptions.from_environment`` never leaks ``os.environ`` into docs/signatures."""
    monkeypatch.setenv(_CANARY_KEY, _CANARY_VALUE)
    needles = (_CANARY_KEY, _CANARY_VALUE)
    assert (
        _check_object_hygiene(
            "ProxyOptions.from_environment", ProxyOptions.from_environment, needles
        )
        == []
    )
    assert _check_object_hygiene("ProxyOptions", ProxyOptions, needles) == []


def test_configuration_does_not_leak_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """``Configuration`` never leaks ``os.environ`` into docs, signatures, or repr."""
    monkeypatch.setenv(_CANARY_KEY, _CANARY_VALUE)
    needles = (_CANARY_KEY, _CANARY_VALUE)
    assert _check_object_hygiene("Configuration", Configuration, needles) == []
    assert _check_object_hygiene("Configuration.__init__", Configuration.__init__, needles) == []
    assert not _contains_any(repr(Configuration()), needles)


def test_no_public_sdk_symbol_leaks_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """No exported class, callable, or module across ``dexpace.sdk.*`` leaks ``os.environ``."""
    monkeypatch.setenv(_CANARY_KEY, _CANARY_VALUE)
    needles = (_CANARY_KEY, _CANARY_VALUE)
    leaks: list[str] = []
    seen: set[int] = set()
    modules = _discover_sdk_modules()
    assert modules, "expected to discover at least one dexpace.sdk module"
    for module in modules:
        mod_doc = pydoc.plain(pydoc.render_doc(module))
        if _contains_any(mod_doc, needles):
            leaks.append(f"{module.__name__}: module pydoc.render_doc")
        for name, obj in _public_exports(module):
            qualname = f"{module.__name__}.{name}"
            if id(obj) not in seen:
                seen.add(id(obj))
                leaks.extend(_check_object_hygiene(qualname, obj, needles))
            if inspect.isclass(obj):
                leaks.extend(_sweep_class_members(qualname, obj, needles, seen))
    assert leaks == [], "Public SDK surfaces leaked os.environ:\n" + "\n".join(leaks)


def test_guard_detects_bound_environ_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Positive control: the hygiene check catches a function binding ``os.environ.get``."""
    monkeypatch.setenv(_CANARY_KEY, _CANARY_VALUE)

    def _leaky_default(env: object = os.environ.get) -> object:
        return env

    leaks = _check_object_hygiene("_leaky_default", _leaky_default, (_CANARY_KEY, _CANARY_VALUE))
    assert "_leaky_default: inspect.signature" in leaks
    assert "_leaky_default: pydoc.render_doc" in leaks
