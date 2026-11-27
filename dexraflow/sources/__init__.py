"""Lead sources. Each file in this folder that defines a `LeadSource` subclass is a source,
found by its `name` and switched on in rules.yaml under `sources`."""
from __future__ import annotations

import importlib
import pkgutil

from .base import LeadSource, SourceError

__all__ = ["LeadSource", "SourceError", "available", "get_sources"]


def available() -> dict[str, type[LeadSource]]:
    for m in pkgutil.iter_modules(__path__):
        if m.name != "base":
            importlib.import_module(f"{__name__}.{m.name}")
    return {cls.name: cls for cls in LeadSource.__subclasses__()}


def get_sources(names: list[str]) -> list[LeadSource]:
    found = available()
    unknown = [n for n in names if n not in found]
    if unknown:
        raise ValueError(f"unknown lead source(s): {', '.join(unknown)}. Available: {', '.join(sorted(found))}")
    return [found[n]() for n in names]
