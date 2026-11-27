"""CRM connectors. Each file in this folder that defines a `CRM` subclass is a connector,
found by its `name`. Adding a CRM is adding one file here."""
from __future__ import annotations

import importlib
import pkgutil

from ..capabilities import NotSupported
from .base import CRM, CRMError, MissingScope, WriteRefused

__all__ = ["CRM", "CRMError", "MissingScope", "NotSupported", "WriteRefused", "connectors", "get_crm"]


def connectors() -> dict[str, type[CRM]]:
    for m in pkgutil.iter_modules(__path__):
        if m.name != "base":
            importlib.import_module(f"{__name__}.{m.name}")
    found: dict[str, type[CRM]] = {}
    stack = list(CRM.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        found[cls.name] = cls
    return found


def get_crm(name: str) -> CRM:
    found = connectors()
    if name not in found:
        raise CRMError(f"unknown CRM '{name}'. Available: {', '.join(sorted(found))}")
    return found[name].from_env()
