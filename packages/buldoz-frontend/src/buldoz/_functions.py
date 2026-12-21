"""Provider functions in the program (20, 12 § B7): ``ns.fn.<name>(…)``.

Signatures live in the registry bundles the engine names in
``hello.registries`` — the namespace's own bundle for provider functions
(``fake.fn.concat``, ``aws.fn.arn_parse``), the engine's built-in ``buldoz``
bundle for ``buldoz.fn.*`` — so the callables are built from the bundle's
index exactly as resource classes are, no provider process involved.

A call is **lazy**: it checks the arguments (arity, sensitivity) and returns
an unknown ``Output`` holding the IR call node::

    {"$t": "fn", "fn": "buldoz::cidrsubnet@1", "args": ["10.0.0.0/16", 8, 3],
     "origin": {"file": "main.py", "line": 12}}

which the engine evaluates at plan time (built-ins in-engine, provider
functions through their provider). The ref is pinned here by the type-ref
rule (20 § Reference grammar): a built-in name to its only ``@<v>`` key, or
``manifest.defaults``; a provider function has no version.

**Inspecting** the result (truth value, comparison, ``int``, ``len``,
iteration, indexing) needs the value at synth: every argument must then be
a literal (nested calls are inspected too), else ``fe.unknown_at_synth``;
the value comes from the lock-backed ``lookup`` RPC with kind
``fn:<pinned ref>``, no backend and ``args: {"args": [...]}`` (20 §
Synth-time results), and counts in the IR's ``lock_hash``. ``apply`` over a
result follows 12 § A4: arguments known at plan (literals, values the
engine answers through ``known``) → the same lookup, the function runs for
real; otherwise traced. The Output itself stays the call node in the IR
either way: the engine computes the same value at plan (purity).
"""

from __future__ import annotations

import copy
import json
import keyword
import sys
import types
from typing import Any

from ._program import BuldozError, UnknownAtSynth, program

__all__ = ["call_value", "function_module", "is_call"]


def is_call(value: Any) -> bool:
    return isinstance(value, dict) and value.get("$t") == "fn"


def _is_function_ref(key: str) -> bool:
    """A bundle index key naming a function (``<ns>::<name>``), not a type."""
    return key.partition(":")[2].startswith(":")


def python_name(name: str) -> str:
    """A function's Python binding: its snake_case name, a keyword with a
    trailing ``_`` (as ``buldoz_core.naming`` spells modules and properties)."""
    return name + "_" if keyword.iskeyword(name) else name


def pinned_functions(index: dict[str, str], manifest: dict[str, Any]) -> dict[str, str]:
    """``{name: pinned ref}`` of a bundle's functions (20 § Reference grammar):
    an unversioned key is itself; a name with versioned keys pins to its only
    one, else to ``manifest.defaults``; an ambiguous name is left out (the
    program cannot call it unversioned)."""
    versions: dict[str, list[str]] = {}
    for key in index:
        if _is_function_ref(key):
            name = key.split("::", 1)[1].split("@", 1)[0]
            versions.setdefault(name, []).append(key)
    defaults = manifest.get("defaults") or {}
    out: dict[str, str] = {}
    for name, keys in versions.items():
        ns = keys[0].split("::", 1)[0]
        plain = f"{ns}::{name}"
        if plain in keys:
            out[name] = plain
        elif len(keys) == 1:
            out[name] = keys[0]
        elif defaults.get(plain) in keys:
            out[name] = defaults[plain]
    return out


class Function:
    """One function of a namespace: calling it builds the IR call node."""

    def __init__(self, ref: str, loaded: Any):
        self.ref, self._bundle = ref, loaded
        self.__name__ = python_name(ref.split("::", 1)[1].split("@", 1)[0])

    def entry(self) -> dict[str, Any]:
        return self._bundle.function_entry(self.ref)

    def __repr__(self) -> str:
        return f"<buldoz function {self.ref}>"

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        from .origin import node_origin
        from .output import Output, _any_sensitive, to_ir

        origin = node_origin()
        values = _bind(self.ref, self.entry(), list(args), kwargs, origin)
        params = self.entry().get("params") or []
        for i, value in enumerate(values):
            if _any_sensitive(value):
                name = params[min(i, len(params) - 1)]["name"] if params else str(i)
                raise BuldozError(
                    f"{self.ref}: argument {name!r} is sensitive; a function result would be a plan-visible "
                    "derivative of a secret — use the engine's HMACs, a generator, or cel() at apply "
                    "(20 § Sensitivity)", origin, code="fe.sensitive_function_arg")
        ir_args = [to_ir(value, ("fn", self.ref, i)) for i, value in enumerate(values)]
        program().registries_used.add(self.ref.split("::", 1)[0])
        return Output({"$t": "fn", "fn": self.ref, "args": ir_args, "origin": origin}, known=False)


def _bind(ref: str, entry: dict[str, Any], args: list[Any], kwargs: dict[str, Any],
          origin: dict[str, Any]) -> list[Any]:
    """The call's positional arguments: keyword arguments by parameter name
    (Python only; a variadic parameter takes positional values), arity
    checked against the signature (``fe.invalid_value``)."""
    params = entry.get("params") or []
    variadic = bool(params) and bool(params[-1].get("variadic"))
    fixed = params[:-1] if variadic else params
    signature = f"{ref}({', '.join(p['name'] + ('...' if p.get('variadic') else '') for p in params)})"
    if kwargs:
        names = [p["name"] for p in fixed]
        unknown = sorted(k for k in kwargs if k not in names)
        if unknown:
            raise BuldozError(f"{signature} has no parameter {unknown[0]!r}", origin, code="fe.invalid_value")
        for i, name in enumerate(names):
            if name in kwargs:
                if i < len(args):
                    raise BuldozError(f"{signature}: {name!r} given twice", origin, code="fe.invalid_value")
                if i > len(args):
                    raise BuldozError(f"{signature}: {names[len(args)]!r} is missing", origin, code="fe.invalid_value")
                args.append(kwargs[name])
    if len(args) == len(fixed) or (variadic and len(args) >= len(fixed)):
        return args
    expected = f"at least {len(fixed)}" if variadic else str(len(fixed))
    raise BuldozError(f"{signature} takes {expected} argument{'' if len(fixed) == 1 else 's'}, {len(args)} given",
                      origin, code="fe.invalid_value")


def function_module(ns: str, module_name: str, loaded: Any) -> types.ModuleType:
    """The ``fn`` module of a namespace: one callable per function of the
    bundle (``fake.fn.concat``), built on first access (PEP 562)."""
    module = types.ModuleType(module_name, f"Functions of the {ns} registry ({loaded.root}) (20).")
    pinned = {python_name(name): ref for name, ref in pinned_functions(loaded.index, loaded.manifest).items()}

    def attribute(name: str) -> Function:
        ref = pinned.get(name)
        if ref is None:
            if name.startswith("__"):
                raise AttributeError(name)
            from ._hints import did_you_mean

            raise AttributeError(f"registry {ns} has no function {name!r}" + did_you_mean(name, pinned))
        function = Function(ref, loaded)
        setattr(module, name, function)
        return function

    module.__getattr__ = attribute  # type: ignore[attr-defined]
    module.__dir__ = lambda: sorted({*vars(module), *pinned})  # type: ignore[attr-defined]
    sys.modules[module_name] = module
    return module


# ---------------------------------------------------------------------------- values at synth


def call_value(node: dict[str, Any], what: str, *, ask_engine: bool = False) -> tuple[bool, Any]:
    """``(known, value)`` of a call node at synth: the lock-backed ``fn:``
    lookup over its plain arguments. ``ask_engine`` (``apply``, 12 § A4):
    arguments are resolved like any value known at plan (``known`` RPC);
    otherwise (direct inspection) they must be literals — an unknown one
    raises ``fe.unknown_at_synth`` naming it."""
    from .apply import resolve_known

    ref = node["fn"]
    plain: list[Any] = []
    for i, arg in enumerate(node.get("args") or []):
        if ask_engine:
            known, value = resolve_known(arg)
            if not known:
                return False, None
        else:
            known, value = _literal(arg, what)
            if not known:
                from .output import _describe

                raise UnknownAtSynth(
                    f"{what} of {ref}(…), whose argument {i + 1} is only known at apply ({_describe(arg)}): "
                    "a function result is computed at synth only over literal arguments; use cel() for a lazy "
                    "expression or apply() (12 § B3, 20 § Synth-time results)", node.get("origin"))
        plain.append(value)
    return True, _lookup(ref, plain, node.get("origin"))


def _literal(ir: Any, what: str) -> tuple[bool, Any]:
    """(literal?, plain value) of an argument: no tag but ``lit`` (unwrapped)
    and nested calls (inspected in turn)."""
    if isinstance(ir, dict):
        tag = ir.get("$t")
        if tag == "lit":
            return True, ir["v"]
        if tag == "fn":
            return call_value(ir, what)
        if tag is not None:
            return False, None
        out = {}
        for k, v in ir.items():
            ok, plain = _literal(v, what)
            if not ok:
                return False, None
            out[k] = plain
        return True, out
    if isinstance(ir, list):
        items = []
        for v in ir:
            ok, plain = _literal(v, what)
            if not ok:
                return False, None
            items.append(plain)
        return True, items
    return True, ir


def _lookup(ref: str, args: list[Any], origin: Any) -> Any:
    """The ``fn:`` lookup (06, 20 § Synth-time results), once per distinct call."""
    from .synth import runtime

    state = program()
    key = json.dumps([ref, args], sort_keys=True, ensure_ascii=False)
    cache = state.fn_values
    if key not in cache:
        answer = runtime.call("lookup", {"kind": f"fn:{ref}", "backend": None, "args": {"args": args},
                                         "origin": origin})
        state.consumed[answer["lock_key"]] = answer["value"]
        cache[key] = answer["value"]
    return copy.deepcopy(cache[key])
