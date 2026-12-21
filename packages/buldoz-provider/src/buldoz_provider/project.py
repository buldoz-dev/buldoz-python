"""Project providers: the authoring surface (19 § Authoring, PP1).

A project provider declares resource types next to the program::

    from buldoz_provider import project

    class Webhook(project.Resource):
        schema_version = 1
        url: project.Input[str]
        token: project.Input[str] = project.input(sensitive=True, required=False)
        hook_id: project.Output[str] = project.output(identifier=True)

        def create(self, desired, ctx): ...
        def read(self, identifier, ctx): ...     # omit it -> the type is not observable
        def update(self, identifier, desired, prior, ctx): ...
        def delete(self, identifier, prior, ctx): ...

``compile_entry`` turns such a class into an ordinary registry entry
(19 § Types and the registry): no JSON Schema is written by hand. The worker
host (``buldoz_provider.host``) serves the compiled entries over the wire
protocol; the operations themselves are planned and applied by the engine
from PP2 on.

What the compilation encodes:

- inputs/outputs -> ``schema`` (a JSON Schema subset), ``read_only`` (the
  outputs), ``names`` (field names are already snake_case);
- ``output(identifier=True)`` fields -> ``identity.primary`` (declaration
  order), ``assigned: provider``, location ``global`` (no account/region
  parts, 19 § Plan and apply semantics);
- ownership is ``state_only`` (19: the state row is the proof);
- no ``read`` -> ``observe.selectors: []`` — the **not observable** flag
  (19 § Not observable resources); with ``read`` -> ``by_ids``;
- no ``update`` -> every input is ``create_only`` (changes replace);
- ``sensitive=True`` / ``default=`` -> the entry's per-property metadata;
- ``schema_version`` -> the entry's ``schema_version`` (19 § State: a row
  recorded with an older version is upgraded through ``upgrade``);
- ``ownership = "tags"`` with one ``project.input(tags=True)`` map field and
  a ``list(ctx)`` method -> ``tags`` ownership (the engine's markers are
  written in that field, ``by_owner`` observe and rebuild work); default
  ``state_only``.

The operations (PP2) run in the worker host (``buldoz_provider.host``):
``create`` returns the output values (the identifier outputs included);
``read`` the object's values (inputs and outputs) or ``None`` when absent;
``update`` the outputs that changed (``None``: unchanged); ``delete``
returns nothing and MUST be idempotent. ``prior`` is the row's last state:
the inputs as last applied (sensitive ones as HMAC markers, never
plaintext) over the last observed values. Failures are raised as the error
classes below (the 05 taxonomy); anything else is ``Fatal`` with the
redacted traceback.
"""

from __future__ import annotations

import re
import sys
import typing
from typing import Any

__all__ = ["AlreadyExists", "Context", "DependencyViolation", "Error", "Fatal", "Forbidden", "Input", "Invalid",
           "NotFound", "OperationInProgress", "Output", "PreconditionFailed", "ProjectError", "QuotaExceeded",
           "Resource", "Throttled", "Transient", "compile_entries", "compile_entry", "input", "output"]

_MISSING = object()

# Python annotation type -> registry entry property type (a deliberate subset).
_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", dict: "object", list: "array"}

# The operations of 19 § Authoring; create is required, the rest optional
# (``list``: the search a ``tags``-ownership type serves ``by_owner`` with).
OPERATIONS = ("create", "read", "update", "delete", "check", "upgrade", "list")

# Ownership strategies a project type may declare (19 § Authoring, entry facts).
_OWNERSHIP = ("state_only", "tags")

# 11 § names: the snake_case binding the front-end exposes.
_FIELD_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


class ProjectError(ValueError):
    """A project provider's declaration is invalid (named class and field)."""


# --------------------------------------------------------------------------- errors (05 taxonomy)


class Error(Exception):
    """An operation failed with a class of the 05 error taxonomy. Raise one of
    the subclasses (``project.NotFound("no such hook")``); ``code`` is the
    provider's own error code (default: the class name), ``retry_after``
    seconds when the remote said when to retry."""

    error_class = "Fatal"

    def __init__(self, message: str = "", *, code: str = "", retry_after: float | None = None):
        super().__init__(message)
        self.message = message
        self.code = code or type(self).__name__
        self.retry_after = retry_after


class Transient(Error):
    error_class = "Transient"


class Throttled(Error):
    error_class = "Throttled"


class AlreadyExists(Error):
    error_class = "AlreadyExists"


class PreconditionFailed(Error):
    error_class = "PreconditionFailed"


class DependencyViolation(Error):
    error_class = "DependencyViolation"


class OperationInProgress(Error):
    error_class = "OperationInProgress"


class NotFound(Error):
    error_class = "NotFound"


class Invalid(Error):
    error_class = "Invalid"


class Forbidden(Error):
    error_class = "Forbidden"


class QuotaExceeded(Error):
    error_class = "QuotaExceeded"


class Fatal(Error):
    error_class = "Fatal"


class Context:
    """What an operation is given besides its values (19 § Authoring): the
    backend ``config``, the ``phase`` (``observe`` for reads, ``apply`` for
    mutations), a ``log`` (the worker's stderr, captured and redacted by the
    engine), a ``tmp`` directory of the worker's own, the ``kind`` and the
    ``type`` — never engine internals."""

    __slots__ = ("config", "kind", "log", "phase", "tmp", "type")

    def __init__(self, *, kind: str, type: str, phase: str, config: dict[str, Any], log: Any, tmp: Any):  # noqa: A002
        self.kind, self.type, self.phase, self.config, self.log, self.tmp = kind, type, phase, config, log, tmp

    def __repr__(self) -> str:
        return f"Context(kind={self.kind!r}, type={self.type!r}, phase={self.phase!r})"


class _Annotation:
    """What ``project.Input[str]`` / ``project.Output[str]`` evaluate to."""

    __slots__ = ("kind", "py_type")

    def __init__(self, kind: str, py_type: Any):
        self.kind, self.py_type = kind, py_type

    def __repr__(self) -> str:
        return f"project.{self.kind.capitalize()}[{getattr(self.py_type, '__name__', self.py_type)!r}]"


class Input:
    """Annotation marker for a declared input: ``url: project.Input[str]``."""

    def __class_getitem__(cls, py_type: Any) -> _Annotation:
        return _Annotation("input", py_type)


class Output:
    """Annotation marker for a declared output: ``id: project.Output[str]``."""

    def __class_getitem__(cls, py_type: Any) -> _Annotation:
        return _Annotation("output", py_type)


class _Field:
    """Options attached to a declared field (``project.input`` / ``project.output``)."""

    __slots__ = ("kind", "sensitive", "required", "default", "identifier", "create_only", "doc", "py_type", "tags")

    def __init__(self, kind: str, *, sensitive: bool = False, required: bool = True, default: Any = _MISSING,
                 identifier: bool = False, create_only: bool = False, doc: str | None = None, tags: bool = False):
        self.kind = kind
        self.py_type: Any = None
        self.sensitive = bool(sensitive)
        self.required = bool(required)
        self.default = default
        self.identifier = bool(identifier)
        self.create_only = bool(create_only)
        self.doc = doc
        self.tags = bool(tags)


def input(*, sensitive: bool = False, required: bool = True, default: Any = _MISSING,  # noqa: A001
          create_only: bool = False, doc: str | None = None, tags: bool = False) -> Any:
    """Options for an input field (19 § Authoring). ``default`` goes into the
    entry's per-property metadata (absent ≡ default in comparisons, 11).
    ``tags=True`` (a ``dict`` field, with ``ownership = "tags"``): the
    resource's tag map, where the engine writes its ownership markers."""
    return _Field("input", sensitive=sensitive, required=required, default=default,
                  create_only=create_only, doc=doc, tags=tags)


def output(*, identifier: bool = False, sensitive: bool = False, doc: str | None = None) -> Any:
    """Options for an output field. ``identifier=True`` on the output(s)
    forming the primary identifier (at least one per type)."""
    return _Field("output", identifier=identifier, sensitive=sensitive, doc=doc)


class Resource:
    """Base class of a project provider's resource types (19 § Authoring).

    Subclasses declare fields with ``Input``/``Output`` annotations and
    implement ``create`` (required) and, optionally, ``read``, ``update``,
    ``delete``, ``check`` and ``upgrade`` — each mapping one to one onto the
    backend semantics of 05 (19 § Authoring's table). ``delete`` MUST be
    idempotent (absent object -> done)."""

    #: Bumped on a breaking change to the type's state shape, with ``upgrade``
    #: implemented (19 § State): the compiled entry's ``schema_version``; a
    #: row recorded with an older one is upgraded (tfplugin6
    #: ``UpgradeResourceState`` → ``upgrade(state, from_version)``) before
    #: the engine diffs it.
    schema_version = 1

    #: ``"state_only"`` (default: the state row is the proof) or ``"tags"``
    #: (the resource carries the engine's markers in its ``tags=True`` field
    #: and ``list(ctx)`` returns every object: ``by_owner`` observe, recover by
    #: markers and rebuild work; 19 § Plan and apply semantics).
    ownership = "state_only"


# --------------------------------------------------------------------------- compilation


def _annotations_of(cls: type) -> dict[str, Any]:
    """The declared fields of ``cls``, base classes first (a subclass wins)."""
    out: dict[str, Any] = {}
    for klass in reversed(cls.__mro__):
        if klass in (object, Resource):
            continue
        out.update(vars(klass).get("__annotations__") or {})
    return out


def _resolve(annotation: Any, cls: type, name: str) -> Any:
    """A ``from __future__ import annotations`` module leaves strings."""
    if not isinstance(annotation, str):
        return annotation
    module = sys.modules.get(cls.__module__)
    try:
        return eval(annotation, getattr(module, "__dict__", {}))  # noqa: S307 - the author's own module
    except Exception:
        raise ProjectError(f"{cls.__name__}.{name}: cannot evaluate annotation {annotation!r}") from None


def _json_type(py_type: Any, where: str) -> str:
    origin = typing.get_origin(py_type) or py_type
    json_type = _TYPES.get(origin)
    if json_type is None:
        raise ProjectError(f"{where}: unsupported type {py_type!r} (use str, int, float, bool, dict or list)")
    return json_type


def _fields_of(cls: type) -> dict[str, _Field]:
    """Resolve annotations + assigned options into one ``_Field`` per field."""
    fields: dict[str, _Field] = {}
    for name, raw in _annotations_of(cls).items():
        if name.startswith("_") or name in ("schema_version", "ownership"):
            continue
        annotation = _resolve(raw, cls, name)
        where = f"{cls.__name__}.{name}"
        if not isinstance(annotation, _Annotation):
            raise ProjectError(f"{where}: annotate declared fields with project.Input[...] or project.Output[...]")
        value = _MISSING
        for klass in cls.__mro__:  # the assigned options may come from a base class
            if name in vars(klass):
                value = vars(klass)[name]
                break
        if value is _MISSING:
            field = _Field(annotation.kind)
        elif isinstance(value, _Field):
            field = value
            if field.kind != annotation.kind:
                raise ProjectError(f"{where}: project.{annotation.kind.capitalize()}[...] annotation with "
                                   f"project.{field.kind}(...) options")
        else:
            raise ProjectError(f"{where}: assign project.input(...)/project.output(...) options "
                               f"(a plain default goes in project.input(default=...))")
        if name in OPERATIONS or name == "ownership":
            raise ProjectError(f"{where}: {name!r} is an operation name, not a field")
        if not _FIELD_NAME.match(name):
            raise ProjectError(f"{where}: a field name is snake_case ([a-z][a-z0-9_]*, 11 § names)")
        if field.kind == "output" and field.create_only:
            raise ProjectError(f"{where}: create_only is for inputs")
        if field.kind == "input" and field.identifier:
            raise ProjectError(f"{where}: identifier=True is for outputs")
        if field.tags and (field.kind != "input" or _json_type(annotation.py_type, where) != "object"):
            raise ProjectError(f"{where}: tags=True is for a dict input (the tag map)")
        field.py_type = annotation.py_type  # type: ignore[attr-defined]
        fields[name] = field
    return fields


def operations_of(cls: type[Resource]) -> dict[str, bool]:
    """Which of the 19 § Authoring operations ``cls`` implements."""
    return {op: callable(getattr(cls, op, None)) for op in OPERATIONS}


def compile_entry(cls: type[Resource], ns: str) -> dict[str, Any]:
    """Compile one declared type into a registry entry for namespace ``ns``."""
    name = cls.__name__
    fields = _fields_of(cls)
    ops = operations_of(cls)
    if not ops["create"]:
        raise ProjectError(f"{name}: a project resource implements create(self, desired, ctx) (19 § Authoring)")
    if not isinstance(getattr(cls, "schema_version", None), int) or cls.schema_version < 1:
        raise ProjectError(f"{name}: schema_version is a positive integer")

    inputs = {n: f for n, f in fields.items() if f.kind == "input"}
    outputs = {n: f for n, f in fields.items() if f.kind == "output"}
    identifiers = [n for n, f in outputs.items() if f.identifier]
    if not identifiers:
        raise ProjectError(f"{name}: declare the primary identifier with project.output(identifier=True)")

    properties: dict[str, Any] = {}
    meta: dict[str, Any] = {}
    for field_name, field in fields.items():
        prop: dict[str, Any] = {"type": _json_type(field.py_type, f"{name}.{field_name}")}
        if field.doc:
            prop["description"] = field.doc
        properties[field_name] = prop
        extra: dict[str, Any] = {}
        if field.sensitive:
            extra["sensitive"] = True
        if field.default is not _MISSING:
            extra["default"] = field.default
        if extra:
            meta[f"/{field_name}"] = extra

    strategy = getattr(cls, "ownership", "state_only")
    if strategy not in _OWNERSHIP:
        raise ProjectError(f"{name}: ownership is {' or '.join(map(repr, _OWNERSHIP))}, not {strategy!r}")
    tag_fields = [n for n, f in inputs.items() if f.tags]
    if strategy == "tags":
        if len(tag_fields) != 1:
            raise ProjectError(f"{name}: ownership = \"tags\" needs exactly one project.input(tags=True) dict "
                               "field (the tag map the engine writes its markers in)")
        if not ops["read"] or not ops["list"]:
            raise ProjectError(f"{name}: ownership = \"tags\" needs read() and list() (the engine finds its "
                               "objects by their markers)")
    elif tag_fields:
        raise ProjectError(f"{name}.{tag_fields[0]}: tags=True needs ownership = \"tags\"")

    create_only = sorted(inputs) if not ops["update"] else sorted(n for n, f in inputs.items() if f.create_only)
    if strategy == "tags":
        # The markers travel in the tag map, written with the create (19).
        ownership: dict[str, Any] = {"strategy": "tags", "tag_property": [tag_fields[0]], "tag_format": "map",
                                     "tag_on_create": True, "tag_api": "inline", "idempotency": "none"}
        observe: dict[str, Any] = {"bulk": True, "selectors": ["by_ids", "by_owner"], "tag_filter": "client",
                                   "list_complete": True}
    else:
        # 19 § Plan and apply semantics: the state row is the proof; a lost
        # create answer is resolved by the recover rules, never re-sent.
        ownership = {"strategy": "state_only", "idempotency": "none"}
        # No read -> not observable (19 § Not observable resources).
        observe = {"bulk": False, "selectors": ["by_ids"] if ops["read"] else []}
    entry: dict[str, Any] = {
        "entry_version": "0.1",
        "type": f"{ns}:{name}",
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": sorted(n for n, f in inputs.items() if f.required and f.default is _MISSING),
        },
        "identity": {"primary": [[n] for n in identifiers], "location": "global", "assigned": "provider"},
        "ownership": ownership,
        "observe": observe,
        "names": {f"/{n}": n for n in fields},
        "read_only": [[n] for n in sorted(outputs)],
        "schema_version": cls.schema_version,
    }
    if create_only:
        entry["create_only"] = [[n] for n in create_only]
    if meta:
        entry["properties"] = meta
    doc = (cls.__doc__ or "").strip().splitlines()
    if doc and doc[0]:
        entry["description"] = doc[0].strip()
    return entry


def compile_entries(classes: typing.Iterable[type[Resource]], ns: str) -> dict[str, dict[str, Any]]:
    """``{type ref: entry}`` for the declared classes; refuses duplicate names."""
    out: dict[str, dict[str, Any]] = {}
    seen: dict[str, type[Resource]] = {}
    for cls in sorted(set(classes), key=lambda c: (c.__name__, c.__module__)):
        previous = seen.get(cls.__name__)
        if previous is not None:
            raise ProjectError(f"two resource types named {cls.__name__!r} "
                               f"({previous.__module__} and {cls.__module__}): one type per name")
        seen[cls.__name__] = cls
        entry = compile_entry(cls, ns)
        out[entry["type"]] = entry
    return out
