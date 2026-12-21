"""SDK built-in project providers (19 § Declaration, § bdz.Command; PP4).

A ``[providers]`` entry may name one instead of a directory::

    [providers]
    cmd = { project = "buldoz:command", code = ["ops"] }

A built-in is an ordinary project provider whose code ships with the SDK: its
boundary is its own package directory (fingerprinted with the ``code`` dirs,
19 § Fingerprint and lock), the worker host imports it by name, and the
allowances it implies are added to the declared ones (``bdz.Command``
spawns processes: ``run = true``).
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any

__all__ = ["PREFIX", "Builtin", "BuiltinError", "builtin", "names"]

PREFIX = "buldoz:"


class BuiltinError(ValueError):
    """``project = "buldoz:<name>"`` names no SDK built-in."""


@dataclass(frozen=True)
class Builtin:
    """One SDK built-in: its ``name`` (``project = "buldoz:<name>"``), the
    package serving its types and the allowances it implies."""

    name: str
    module: str
    allow: Mapping[str, Any] = field(default_factory=dict)

    @property
    def project(self) -> str:
        return PREFIX + self.name

    @property
    def directory(self) -> Path:
        """The package directory: the built-in's boundary, what its fingerprint covers."""
        spec = importlib.util.find_spec(self.module)
        if spec is None or not spec.submodule_search_locations:
            raise BuiltinError(f"{self.project}: package {self.module} is not installed")
        return Path(next(iter(spec.submodule_search_locations))).resolve()

    def load(self) -> ModuleType:
        return importlib.import_module(self.module)


_BUILTINS: Mapping[str, Builtin] = MappingProxyType({
    # 19 § bdz.Command: it runs commands, so `run = true` is implied (§ Decisions 2)
    "command": Builtin("command", "buldoz_provider.builtins.command", MappingProxyType({"run": True})),
})


def names() -> list[str]:
    """Every built-in's ``project`` value (``buldoz:command``…)."""
    return sorted(b.project for b in _BUILTINS.values())


def builtin(project: str) -> Builtin | None:
    """The built-in ``project`` names; None for a directory; ``BuiltinError``
    for an unknown ``buldoz:<name>``."""
    if not project.startswith(PREFIX):
        return None
    found = _BUILTINS.get(project[len(PREFIX):])
    if found is None:
        raise BuiltinError(f"project = {project!r} names no SDK built-in (known: {', '.join(names())})")
    return found
