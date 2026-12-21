"""A provider's registry bundle (layout of 11 § Build output), read as the
facts a registry-driven provider acts on, per type.

The provider surfaces of this package (``extension``, ``plain``) are
*driven by* these entries: identity, natural keys, create-only / read-only /
write-only / generated attributes, tag handling, idempotency, collections,
composite steps, LRO operations and observe capabilities all come from here,
never from per-type code.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from buldoz_core.registry import Bundle, is_function_ref

if TYPE_CHECKING:  # pragma: no cover
    from jsonschema import Draft202012Validator


def _top(paths: list[list[Any]] | None) -> set[str]:
    """The top-level properties a list of paths names *whole* (length-1 paths).
    A longer path names a part of its property, never all of it (RDS
    ``["MasterUserSecret", "SecretArn"]`` is read-only; ``MasterUserSecret``
    is settable)."""
    return {str(p[0]) for p in (paths or []) if len(p) == 1}


def _nested(paths: list[list[Any]] | None) -> list[tuple[Any, ...]]:
    """The paths below a top-level property (length > 1), ``"*"`` for every list element."""
    return [tuple(p) for p in (paths or []) if len(p) > 1]


def values_at(value: Any, path: tuple[Any, ...] | list[Any]) -> list[Any]:
    """The values at ``path`` in ``value`` (``"*"`` expands every list element;
    missing parts give nothing)."""
    if not path:
        return [value]
    head, rest = path[0], path[1:]
    if head == "*":
        return [v for item in value for v in values_at(item, rest)] if isinstance(value, list) else []
    if isinstance(value, dict) and head in value:
        return values_at(value[head], rest)
    if isinstance(value, list) and isinstance(head, int) and 0 <= head < len(value):
        return values_at(value[head], rest)
    return []


def strip_paths(values: dict[str, Any], paths: list[tuple[Any, ...]]) -> dict[str, Any]:
    """A copy of ``values`` without the members at ``paths`` (nested paths; the
    top-level properties stay)."""
    if not paths or not isinstance(values, dict):
        return values

    def strip(value: Any, path: tuple[Any, ...]) -> Any:
        head, rest = path[0], path[1:]
        if head == "*":
            return [strip(item, rest) for item in value] if isinstance(value, list) and rest else value
        if isinstance(value, dict) and head in value:
            if not rest:
                return {k: v for k, v in value.items() if k != head}
            return {**value, head: strip(value[head], rest)}
        return value

    out = dict(values)
    for path in paths:
        if path[0] in out:
            out[path[0]] = strip(out[path[0]], path[1:])
    return out


@dataclass
class TypeSpec:
    name: str
    entry: dict[str, Any]
    _validator: Draft202012Validator | None = field(default=None, repr=False, compare=False)

    @property
    def validator(self) -> Draft202012Validator:
        """The entry's JSON Schema validator, built on first use: ``jsonschema``
        is not even imported by a provider that never validates (its process
        starts ≈ 60 ms sooner, once per (backend, phase) of a plain provider)."""
        if self._validator is None:
            from jsonschema import Draft202012Validator

            self._validator = Draft202012Validator(self.entry.get("schema", {}))
        return self._validator

    # -- identity ------------------------------------------------------------
    @property
    def short(self) -> str:
        return self.name.split(":", 1)[1].lower()

    @property
    def primary(self) -> list[str]:
        return [str(p[0]) for p in self.entry["identity"]["primary"]]

    @property
    def assigned(self) -> str:
        return self.entry["identity"]["assigned"]

    @property
    def global_location(self) -> bool:
        return self.entry["identity"].get("location") == "global"

    @property
    def natural_key(self) -> list[str]:
        return [str(p[0]) for p in self.entry["identity"].get("natural_key", [])]

    # -- property classes ----------------------------------------------------
    @property
    def properties(self) -> set[str]:
        return set(self.entry.get("schema", {}).get("properties", {}))

    @property
    def create_only(self) -> set[str]:
        """Top-level properties whose change forces replace (whole)."""
        return _top(self.entry.get("create_only"))

    @property
    def nested_create_only(self) -> list[tuple[Any, ...]]:
        return _nested(self.entry.get("create_only"))

    @property
    def read_only(self) -> set[str]:
        """Top-level properties the provider assigns (whole): never sent."""
        return _top(self.entry.get("read_only"))

    @property
    def nested_read_only(self) -> list[tuple[Any, ...]]:
        """Provider-assigned parts of settable properties: stripped from what is sent."""
        return _nested(self.entry.get("read_only"))

    @property
    def write_only(self) -> set[str]:
        """Top-level properties never returned by reads (whole)."""
        return _top(self.entry.get("write_only"))

    @property
    def nested_write_only(self) -> list[tuple[Any, ...]]:
        return _nested(self.entry.get("write_only"))

    def meta(self, prop: str) -> dict[str, Any]:
        return self.entry.get("properties", {}).get("/" + prop, {})

    @property
    def generated_secrets(self) -> set[str]:
        """Read-only *and* sensitive: generated by the provider, returned only
        by create (an AccessKey's secret)."""
        return {p for p in self.read_only if self.meta(p).get("sensitive")}

    @property
    def provider_computed(self) -> set[str]:
        return {p for p in self.properties if self.meta(p).get("provider_computed")}

    @property
    def defaults(self) -> dict[str, Any]:
        out = {}
        for prop in self.properties:
            meta = self.meta(prop)
            if "default" in meta:
                out[prop] = meta["default"]
        return out

    @property
    def derive(self) -> dict[str, str]:
        return {k: v["cel"] for k, v in self.entry.get("derive", {}).items()}

    # -- tags / ownership ------------------------------------------------------
    @property
    def ownership(self) -> dict[str, Any]:
        return self.entry.get("ownership", {})

    @property
    def tag_property(self) -> str | None:
        prop = self.ownership.get("tag_property")
        return str(prop[0]) if prop else None

    @property
    def tag_on_create(self) -> bool:
        return bool(self.ownership.get("tag_on_create"))

    @property
    def tag_api(self) -> str | None:
        return self.ownership.get("tag_api")

    @property
    def idempotency(self) -> str:
        return self.ownership.get("idempotency", "none")

    @property
    def parent(self) -> tuple[str, str] | None:
        """(parent type, property holding the parent's id) for children."""
        parent = self.ownership.get("parent")
        return (parent["type"], str(parent["ref_property"][0])) if parent else None

    # -- composites, LRO, observe ----------------------------------------------
    @property
    def steps(self) -> list[dict[str, Any]]:
        return self.entry.get("composite", {}).get("steps", [])

    @property
    def delete_steps(self) -> list[dict[str, Any]]:
        return self.entry.get("composite", {}).get("delete_steps", [])

    @property
    def lro(self) -> set[str]:
        return set(self.entry.get("lro", []))

    @property
    def observe(self) -> dict[str, Any]:
        return self.entry.get("observe", {})

    @property
    def bulk(self) -> bool:
        return bool(self.observe.get("bulk"))

    @property
    def selectors(self) -> set[str]:
        return set(self.observe.get("selectors", []))


class _Types(Mapping[str, TypeSpec]):
    """``{type name: TypeSpec}`` over a bundle, loading each entry on first
    access (11 § Build output: a provider of thousands of types starts in the
    time it takes to read its index)."""

    def __init__(self, bundle: Bundle):
        self._bundle = bundle
        self._specs: dict[str, TypeSpec] = {}
        self._lock = threading.Lock()

    def __getitem__(self, name: str) -> TypeSpec:
        spec = self._specs.get(name)
        if spec is not None:
            return spec
        if name not in self._bundle:
            raise KeyError(name)
        with self._lock:
            spec = self._specs.get(name)
            if spec is None:
                entry = self._bundle.entry(name)
                spec = self._specs[name] = TypeSpec(name, entry)
        return spec

    def __iter__(self) -> Iterator[str]:
        return iter(self._bundle.types())

    def __len__(self) -> int:
        return len(self._bundle.types())

    def __contains__(self, name: object) -> bool:
        return name in self._bundle.index and not is_function_ref(str(name))


__all__ = ["Registry", "TypeSpec", "strip_paths", "values_at"]


class Registry:
    """The types of one registry bundle, loaded lazily (``types``)."""

    def __init__(self, bundle_dir: str | Path):
        # buldoz-core's loader: root hash, entry hashes and entry schema are
        # verified (each entry on first use), so a provider never runs on a tampered bundle.
        self.bundle = Bundle.open(Path(bundle_dir))
        self.types: Mapping[str, TypeSpec] = _Types(self.bundle)
        self._collections: dict[str, list[tuple[str, str, str]]] | None = None

    @property
    def collections(self) -> dict[str, list[tuple[str, str, str]]]:
        """Collections declared on parents, indexed by child type: child ->
        [(parent, parent_property, mode)]. Reads every entry (first use only)."""
        if self._collections is None:
            collections: dict[str, list[tuple[str, str, str]]] = {}
            for spec in self.types.values():
                for collection in spec.entry.get("collections", {}).values():
                    collections.setdefault(collection["child"], []).append(
                        (spec.name, str(collection["parent_property"][0]), collection["mode"])
                    )
            self._collections = collections
        return self._collections

    def get(self, type_name: str) -> TypeSpec:
        return self.types[type_name]

    def children_of(self, parent_type: str) -> list[tuple[str, str]]:
        """(child type, property holding the parent id) for every collection of a parent."""
        return [
            (child, prop)
            for child, parents in self.collections.items()
            for parent, prop, _ in parents
            if parent == parent_type
        ]
