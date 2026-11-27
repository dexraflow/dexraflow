"""The checks. Every file in this folder that defines a `Check` subclass is picked up
automatically, in `order`. Adding a check is adding one file here."""
from __future__ import annotations

import importlib
import pkgutil

from .base import Check, NotUndoable

__all__ = ["Check", "NotUndoable", "all_checks", "by_name"]
_extra: list[Check] = []


def register(check: Check) -> Check:
    """Add a check defined outside this folder (a plugin, or a test)."""
    _extra.append(check)
    return check


def all_checks() -> list[Check]:
    for m in pkgutil.iter_modules(__path__):
        if m.name != "base":
            importlib.import_module(f"{__name__}.{m.name}")
    found: dict[str, Check] = {}
    stack = list(Check.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        if cls.name and cls.__module__.startswith(__name__ + "."):
            found[cls.name] = cls()
    for c in _extra:
        found[c.name] = c
    return sorted(found.values(), key=lambda c: (c.order, c.name))


def by_name(name: str) -> Check | None:
    return next((c for c in all_checks() if c.name == name), None)
