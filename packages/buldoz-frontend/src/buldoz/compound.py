"""Compound properties (12 § A9, § B11): the generated ``set_<prop>`` and
``add_<item>`` methods of resource classes, and the handle they return.

The registry entry's ``methods`` (JSON Pointer → stem) says which methods a
type has; ``resource_class`` adds them to the class once, when the class is
built, so a resource that calls none pays nothing. Each call converts and
checks its value like the same constructor argument, then writes it into
the resource's one IR node: the IR is emitted when the program ends.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ._program import BuldozError, program
from .origin import node_origin
from .output import Marks, Output, to_ir

if TYPE_CHECKING:
    from .resource import Resource, _TypeInfo

__all__ = ["PropertyHandle", "add_methods", "check_deferred_required", "refuse_handle"]


class PropertyHandle(Output):
    """What ``set_<prop>``/``add_<item>`` return: the parent's property at
    ``path`` (``b.versioning``, ``b.lifecycle_configuration.rules[2]``). Not a
    resource (no address, no IR node); its values are refs into the parent's
    property path, like any resource attribute."""

    __slots__ = ("_resource", "_path")

    def __init__(self, resource: Resource, path: tuple[Any, ...]):
        super().__init__(resource._ref(list(path)), known=False)
        self._resource = resource
        self._path = path

    def __getattr__(self, name: str) -> Output:
        if name.startswith("_"):
            raise AttributeError(name)
        info = self._resource._info
        path = list(self._path)
        child = info.child_name(path, name)
        if child is None and name in info.schema_at(path).get("properties", {}):
            child = name
        if child is None:
            origin = node_origin()
            if name in ("address", "id", "urn"):
                raise BuldozError(
                    f"{describe(self)} is a property handle, not a resource: it has no {name}; use the resource "
                    f"({self._resource.address}) itself (12 § A9)", origin, code="fe.not_a_resource")
            from ._hints import did_you_mean

            prefix = info.pointer(path) + "/"
            candidates = [n for p, n in info.names.items() if p.startswith(prefix) and "/" not in p[len(prefix):]]
            raise BuldozError(f"{info.type_name}: {describe(self)} has no {name!r}{did_you_mean(name, candidates)}",
                              origin, code="fe.unknown_property")
        return Output(self._resource._ref([*path, child]), known=False)


def describe(handle: PropertyHandle) -> str:
    """``b.versioning``: the parent's address and the program's path."""
    return f"{handle._resource.address}.{handle._resource._info.display(list(handle._path))}"


def refuse_handle(value: Any, what: str, origin: Any) -> None:
    """``fe.not_a_resource`` for a handle given where a resource is expected."""
    if isinstance(value, PropertyHandle):
        raise BuldozError(
            f"{what}: {describe(value)} is a property handle, not a resource (it has no address); "
            f"use {value._resource.address} itself (12 § A9)", origin, code="fe.not_a_resource")


# ---------------------------------------------------------------------------- methods


def add_methods(namespace: dict[str, Any], info: _TypeInfo) -> None:
    """Put the type's ``set_``/``add_`` methods in the class namespace."""
    for name, (kind, path) in info.methods.items():
        namespace[name] = _setter(name, path) if kind == "set" else _adder(name, path)


def _setter(method: str, path: tuple[str, ...]) -> Any:
    def setter(self: Resource, args: Any = None, /, **fields: Any) -> PropertyHandle:
        return _set(self, method, path, args, fields)

    setter.__name__ = setter.__qualname__ = method
    setter.__doc__ = f"Set {path[0]} once (12 § A9); returns a handle on it."
    return setter


def _adder(method: str, path: tuple[str, ...]) -> Any:
    def adder(self: Resource, item: Any = None, /, **fields: Any) -> PropertyHandle:
        return _add(self, method, path, item, fields)

    adder.__name__ = adder.__qualname__ = method
    adder.__doc__ = f"Append an item to {'.'.join(path)} (12 § A9); returns a handle on it."
    return adder


def _object_value(info: _TypeInfo, method: str, value: Any, fields: Mapping[str, Any], origin: Any) -> dict[str, Any]:
    """A mapping (positional) and keyword fields as one object; ``None`` left out."""
    if value is None:
        value = {}
    elif not isinstance(value, Mapping):
        value = vars(value) if hasattr(value, "__dataclass_fields__") else value
        if not isinstance(value, Mapping):
            raise BuldozError(f"{info.type_name}.{method}() takes a mapping or keyword fields, got "
                              f"{type(value).__name__}", origin, code="fe.invalid_value")
    merged = {**value, **fields}
    return {k: v for k, v in merged.items() if v is not None}


def _set(resource: Resource, method: str, path: tuple[str, ...], args: Any, fields: Mapping[str, Any]) -> PropertyHandle:
    from .resource import _convert

    origin = node_origin()
    info = resource._info
    name = path[0]
    properties = resource._node["properties"]
    if name in properties:
        by = (resource._filled or {}).get(name, "the constructor")
        raise BuldozError(
            f"{resource.address}.{method}(): {info.display([name])} is already set (by {by}); a compound property "
            "is set once: pass every field in one call (12 § A9)", origin, code="fe.already_set")
    value = _object_value(info, method, args, fields, origin)
    _check_not_read(resource, (name,), method, origin)
    marks: Marks = []
    properties[name] = _convert(info, to_ir(value, (name,), marks), [name], origin)
    _filled(resource)[name] = f"{method}() at {origin.get('file')}:{origin.get('line')}"
    _commit(resource, marks)
    return PropertyHandle(resource, (name,))


def _add(resource: Resource, method: str, path: tuple[str, ...], item: Any, fields: Mapping[str, Any]) -> PropertyHandle:
    from .resource import _convert

    origin = node_origin()
    info = resource._info
    items_schema = info.resolve(info.schema_at([*path, 0]))
    if items_schema.get("type") == "object" or "properties" in items_schema:
        value: Any = _object_value(info, method, item, fields, origin)
    else:
        if fields or item is None:
            raise BuldozError(f"{info.type_name}.{method}() takes the item itself (a list of "
                              f"{items_schema.get('type', 'values')})", origin, code="fe.invalid_value")
        value = item
    properties = resource._node["properties"]
    container: dict[str, Any] = properties
    if len(path) == 2:
        parent = properties.get(path[0])
        if parent is None:
            _check_creatable(resource, method, path, origin)
            _check_not_read(resource, (path[0],), method, origin)
            parent = properties[path[0]] = {}
            _filled(resource)[path[0]] = f"{method}() at {origin.get('file')}:{origin.get('line')}"
        elif not isinstance(parent, dict) or "$t" in parent:
            raise _given_whole(resource, method, path[:1], origin)
        container = parent
    items = container.get(path[-1])
    if items is None:
        items = container[path[-1]] = []
    elif not isinstance(items, list):
        raise _given_whole(resource, method, path, origin)
    index = len(items)
    _check_not_read(resource, (*path, index), method, origin)
    marks: Marks = []
    items.append(_convert(info, to_ir(value, (*path, index), marks), [*path, index], origin))
    _filled(resource).setdefault(path[0], f"{method}() at {origin.get('file')}:{origin.get('line')}")
    _commit(resource, marks)
    return PropertyHandle(resource, (*path, index))


def _given_whole(resource: Resource, method: str, path: tuple[Any, ...], origin: Any) -> BuldozError:
    return BuldozError(
        f"{resource.address}.{method}(): {resource._info.display(list(path))} was given whole as a value known only "
        "at apply; items cannot be added to it (12 § A9)", origin, code="fe.already_set")


def _check_creatable(resource: Resource, method: str, path: tuple[str, ...], origin: Any) -> None:
    """``add_`` creating the object that holds the list: its other required keys are missing."""
    info = resource._info
    missing = [r for r in info.resolve(info.schema_at([path[0]])).get("required", [])
               if r != path[1] and info.pointer([path[0], r]) not in info.add_pointers]
    if missing:
        setter = next((n for n, (k, p) in info.methods.items() if k == "set" and p == (path[0],)), None)
        how = f"call {setter}(…) first" if setter else f"give {info.display([path[0]])} to the constructor"
        raise BuldozError(
            f"{resource.address}.{method}(): {info.display([path[0]])} needs "
            f"{', '.join(repr(info.display([path[0], r]).rsplit('.', 1)[-1]) for r in missing)}: {how} (12 § A9)",
            origin, code="fe.missing_required")


def _filled(resource: Resource) -> dict[str, str]:
    if resource._filled is None:
        resource._filled = {}
    return resource._filled


def _commit(resource: Resource, marks: Marks) -> None:
    from .resource import _minimal_paths

    node = resource._node
    node["properties"] = dict(sorted(node["properties"].items()))
    if marks:
        paths = [*node.get("sensitive_paths", []), *(resource._info.mark_path(p) for p, _ in marks)]
        node["sensitive_paths"] = _minimal_paths(paths)


# ---------------------------------------------------------------------------- reads (fe.changed_after_read)


def _check_not_read(resource: Resource, changed: tuple[Any, ...], method: str, origin: Any) -> None:
    reads = program().reads.get(resource.address)
    if not reads:
        return
    for read in reads:
        n = min(len(read), len(changed))
        if tuple(read[:n]) == tuple(changed[:n]):
            raise BuldozError(
                f"{resource.address}.{method}(): {resource._info.display(list(read))} was already read by an apply() "
                "(or asked of the engine); changing it now would leave that function's result stale. Configure "
                "the resource before reading it (12 § A9)", origin, code="fe.changed_after_read")


# ---------------------------------------------------------------------------- end of synth


def check_deferred_required(resource: Resource) -> None:
    """A required list that has an ``add_`` method may be filled after its
    object was given; it is checked when synth ends (12 § A9)."""
    info = resource._info
    for parent, name in info.deferred_required:
        value: Any = resource._node["properties"]
        if parent:
            value = value.get(parent[0])
            if not isinstance(value, dict) or "$t" in value:
                continue
        if name not in value:
            where = f" in {info.display(list(parent))}" if parent else ""
            adder = next((n for n, (k, p) in info.methods.items() if k == "add" and p == (*parent, name)), None)
            raise BuldozError(
                f"{info.type_name} {resource.address}: missing required {info.display([*parent, name]).rsplit('.', 1)[-1]!r}"
                f"{where}" + (f": add at least one item with {adder}(…)" if adder else ""),
                resource._origin, code="fe.missing_required")
