"""Read registry bundles inside synth (11 § Build output), cheaply.

The engine opens and verifies each bundle (root hash, entry hashes, schema)
and names it in ``hello``::

    "registries": {"<ns>": {"root": "sha256:…", "path": "/abs/bundle/dir"}}

Here entries are only read (plain ``json``, no jsonschema: import cost is
paid on every plan), lazily, once per type.
"""

from __future__ import annotations

import json
import os
from functools import cache
from typing import Any

from ._program import BuldozError

__all__ = ["backend_defaults", "builtin_namespaces", "bundle", "code_dirs", "is_project"]


def is_project(ns: str) -> bool:
    """Is ``ns`` a project provider's namespace? The engine marks its hello
    entry (``"project": true``): the front-end then emits the backend
    ``{"kind": ns, "config": {}}`` when the program declares no provider
    (19 § Types and the registry)."""
    from .synth import runtime

    try:
        spec = (runtime.hello().get("registries") or {}).get(ns) or {}
    except runtime.NotInSynth:  # a Provider built outside synth (unit tests)
        return False
    return bool(spec.get("project"))


def _hello_registries() -> dict[str, Any]:
    from .synth import runtime

    try:
        return runtime.hello().get("registries") or {}
    except runtime.NotInSynth:
        return {}


def builtin_namespaces(name: str) -> list[str]:
    """The namespaces whose provider is the SDK built-in ``buldoz:<name>``:
    the engine marks their hello entry ``"builtin": "<name>"`` (19 §
    bdz.Command, PP4)."""
    return sorted(ns for ns, spec in _hello_registries().items()
                  if isinstance(spec, dict) and spec.get("builtin") == name)


def code_dirs(ns: str) -> list[str] | None:
    """The absolute ``code`` dirs of a project provider's namespace, as the
    engine names them in hello (``"code"``); None when it names none."""
    spec = _hello_registries().get(ns) or {}
    code = spec.get("code") if isinstance(spec, dict) else None
    return [str(c) for c in code] if isinstance(code, list) else None


class Bundle:
    def __init__(self, ns: str, root: str, path: str):
        self.ns, self.root, self.path = ns, root, path
        with open(os.path.join(path, "index.json"), "rb") as f:
            self.index: dict[str, str] = json.load(f)
        self._entries: dict[str, dict[str, Any]] = {}
        self._manifest: dict[str, Any] | None = None

    @property
    def manifest(self) -> dict[str, Any]:
        if self._manifest is None:
            with open(os.path.join(self.path, "manifest.json"), "rb") as f:
                self._manifest = json.load(f)
        return self._manifest

    def types(self) -> list[str]:
        """The type refs (a function ref, ``<ns>::<name>``, is not a type: 20)."""
        return sorted(k for k in self.index if not k.partition(":")[2].startswith(":"))

    def entry(self, type_name: str) -> dict[str, Any]:
        cached = self._entries.get(type_name)
        if cached is None:
            entry_hash = self.index[type_name]
            with open(os.path.join(self.path, "types", entry_hash.split(":", 1)[1] + ".json"), "rb") as f:
                cached = self._entries[type_name] = json.load(f)
        return cached

    def function_entry(self, ref: str) -> dict[str, Any]:
        """A function's entry (``functions/<hex>.json``, 20), read once."""
        cached = self._entries.get(ref)
        if cached is None:
            entry_hash = self.index[ref]
            with open(os.path.join(self.path, "functions", entry_hash.split(":", 1)[1] + ".json"), "rb") as f:
                cached = self._entries[ref] = json.load(f)
        return cached


@cache
def _open(ns: str, root: str, path: str) -> Bundle:
    return Bundle(ns, root, path)


def backend_defaults(ns: str) -> dict[str, Any]:
    """The backend config a provider of ``ns`` gets for the keys the program
    does not set (12 § B6): the bundle manifest's ``backend_defaults`` (11 §
    Build output, buldoz#40). A bundle without them gives none, except
    ``partition: aws`` for ``aws`` (bundles built before the key); never the
    namespace (a ``tfaws`` backend got ``partition: "tfaws"``). A project
    provider's backend config stays ``{}`` (19)."""
    from .synth import runtime

    legacy = {"partition": "aws"} if ns == "aws" else {}
    try:
        spec = (runtime.hello().get("registries") or {}).get(ns) or {}
    except runtime.NotInSynth:  # a Provider built outside synth (unit tests)
        return legacy
    if spec.get("project"):
        return {}
    if not spec.get("path"):
        return legacy
    declared = _open(ns, spec.get("root", ""), spec["path"]).manifest.get("backend_defaults")
    return dict(declared) if isinstance(declared, dict) else legacy


def bundle(ns: str) -> Bundle:
    from .synth import runtime

    registries = runtime.hello().get("registries") or {}
    spec = registries.get(ns)
    if not spec or not spec.get("path"):
        raise BuldozError(
            f"no registry bundle for namespace {ns!r} in this synth (hello.registries); "
            f"is it declared in buldoz.toml [registries]? known: {sorted(registries)}", code="fe.no_registry"
        )
    return _open(ns, spec.get("root", ""), spec["path"])
