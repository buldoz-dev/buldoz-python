"""Compiled JSON Schema validation: ``jsonschema-rs`` decides, ``jsonschema`` words.

Validating a 1,000-resource IR takes ~0.7 s with the pure-Python
``jsonschema`` and ~1 ms with ``jsonschema-rs`` (the Rust crate the Rust
engine will use). A ``Validator`` therefore answers ``is_valid`` with
``jsonschema-rs`` and only builds the ``jsonschema`` validator to word the
errors of an invalid document, so diagnostics keep the messages and paths
they always had (``ValidationError.message``, ``.absolute_path``,
``.context``) and ``jsonschema`` is not even imported while documents are
valid.

Where the two libraries disagree, ``jsonschema-rs`` decides:

* ``pattern`` follows ECMA-262 as the specification says: ``$`` does not
  match before a trailing newline and ``\\d`` is ASCII only (Python's ``re``
  accepts ``"abc\\n"`` for ``^[a-z]+$`` and Arabic-Indic digits for ``\\d``).
  An instance only Python accepts is reported with the ``jsonschema-rs``
  message.
* Values that are not plain JSON are not decided by ``jsonschema-rs``:
  strings with lone surrogates (it cannot read them) fall back to
  ``jsonschema``; tuples are arrays and NaN is not a number for it (callers
  that may hold such values check them first, as ``validate_ir`` does).

Without a ``jsonschema-rs`` wheel for the platform, ``jsonschema`` does
everything (same results as before, at its speed).
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Iterable, Iterator
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

try:
    import jsonschema_rs
except ImportError:  # no wheel for this platform
    jsonschema_rs = None

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator, ValidationError

__all__ = ["FAST", "Validator", "packaged_schema", "validator"]

FAST = jsonschema_rs is not None

# Packaged schemas (copies of docs/specs/m0/*.schema.json) and the ones they $ref by $id.
_PACKAGED = {
    "ir": ("ir.schema.json", ()),
    "registry-entry": ("registry-entry.schema.json", ()),
    "function-entry": ("function-entry.schema.json", ()),
    "plan": ("plan.schema.json", ("ir.schema.json", "registry-entry.schema.json", "permissions.schema.json")),
    "tfmap": ("tfmap.schema.json", ()),
    "tf-address-map": ("tf-address-map.schema.json", ()),
}


@cache
def packaged_schema(file_name: str) -> dict[str, Any]:
    """A schema shipped in ``buldoz_core/schemas`` (parsed once per process)."""
    text = resources.files("buldoz_core").joinpath("schemas", file_name).read_text("utf-8")
    return json.loads(text)


@cache
def validator(name: str) -> Validator:
    """The shared validator of a packaged schema: ``"ir"``, ``"registry-entry"``,
    ``"function-entry"`` (20 § Function entry), ``"plan"`` (its ``$ref``\\ s to the IR, registry-entry and permissions
    schemas are resolved locally), ``"tfmap"`` or ``"tf-address-map"``
    (11 § Terraform map, docs/plan/tf-convert.md)."""
    file_name, refs = _PACKAGED[name]
    return Validator(packaged_schema(file_name), resources=[packaged_schema(r) for r in refs])


class Validator:
    """A Draft 2020-12 validator for ``schema``; ``resources`` are other
    schemas it refers to by their ``$id`` (never fetched over the network)."""

    def __init__(self, schema: dict[str, Any], *, resources: Iterable[dict[str, Any]] = ()):
        self.schema = schema
        self.resources = tuple(resources)
        self._rs = None
        self._py: Draft202012Validator | None = None
        if jsonschema_rs is not None:
            registry = None
            if self.resources:
                registry = jsonschema_rs.Registry([(r["$id"], r) for r in self.resources])
            self._rs = jsonschema_rs.Draft202012Validator(schema, registry=registry, offline=True)

    def is_valid(self, instance: Any) -> bool:
        if self._rs is not None:
            try:
                return self._rs.is_valid(instance)
            except (ValueError, TypeError, OverflowError):
                pass  # not readable by jsonschema-rs (e.g. a lone surrogate): Python decides
        return self._python().is_valid(instance)

    def iter_errors(self, instance: Any) -> Iterator[ValidationError]:
        """Every error of ``instance`` as ``jsonschema`` reports it (none if valid)."""
        if self._rs is None:
            yield from self.python_errors(instance)
            return
        try:
            if self._rs.is_valid(instance):
                return
        except (ValueError, TypeError, OverflowError):
            yield from self.python_errors(instance)
            return
        errors = list(self.python_errors(instance))
        if errors:
            yield from errors
        else:  # only jsonschema accepts it (see the module docstring): word it like jsonschema-rs
            yield from self._rs_errors(instance)

    def python_errors(self, instance: Any) -> Iterator[ValidationError]:
        """``jsonschema``'s verdict and wording alone: for values that may not be
        plain JSON (tuples, NaN), where ``jsonschema-rs`` would decide differently."""
        return self._python().iter_errors(instance)

    # ------------------------------------------------------------------ internals

    def _python(self) -> Draft202012Validator:
        if self._py is None:
            from jsonschema import Draft202012Validator
            from referencing import Registry, Resource

            registry = Registry().with_resources([(r["$id"], Resource.from_contents(r)) for r in self.resources])
            self._py = Draft202012Validator(self.schema, registry=registry)
        return self._py

    def _rs_errors(self, instance: Any) -> Iterator[ValidationError]:
        from jsonschema import ValidationError

        for error in self._rs.iter_errors(instance):
            yield ValidationError(
                error.message,
                path=deque(error.instance_path),
                schema_path=deque(error.schema_path),
                instance=error.instance,
                validator=error.schema_path[-1] if error.schema_path else None,
            )
