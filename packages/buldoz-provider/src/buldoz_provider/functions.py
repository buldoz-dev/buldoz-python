"""Provider functions (docs/specs/m0/20-provider-functions.md): what a
provider serves of the pure functions it declares, on both services, and
the cty encoding of their values that the plain path (tfplugin
``CallFunction``) shares with the engine and the contract kit.

A provider declares its functions as ``Functions({ref: (entry, implementation)})``:
``entry`` is the compiled function entry (function-entry.schema.json: ref,
positional ``params`` — the last one maybe ``variadic`` — and ``return``),
``implementation`` a callable taking the plain JSON arguments positionally
and returning a plain JSON value, or raising ``FunctionError`` (naming the
argument at fault). Then:

- ``buldoz.v1.Extension`` (``extension.Extension(..., functions=…)``):
  ``Describe.functions`` names each ref with the hash of the entry it
  implements (``describe_functions()``, 20 § Hash check), and
  ``CallFunctions`` answers a batch: one ``Result`` per ``call_id``, a value
  or an ``INVALID`` error. No phase, no credentials: served before and
  without ``UpdateCredentials`` (20 § No credentials, no phase).
- tfplugin6 (``plain.Provider(..., functions=…)``): ``GetFunctions`` (the
  signatures, the inverse of the registry's generated-layer mapping, 11 §
  Generated layer from tfplugin schemas) and ``CallFunction`` (arguments and
  result as msgpack ``DynamicValue``s typed by the signature, a refusal as a
  ``FunctionError`` naming the argument), served before and without
  ``ConfigureProvider``, as Terraform calls them.

Every call is checked first: the arity, and each argument against its
parameter schema — a bad argument is a deterministic refusal naming it, and
the implementation only ever sees arguments of its signature. A result
failing the return schema is the provider's bug: a ``Fatal`` error.

Purity (20 § Purity contract): same arguments → byte-identical result, no
I/O, no clock, no randomness, nothing but the arguments; the contract kit's
function checks (``contract_kit.check_functions``,
``contract_kit.plain_check_functions``) call each function twice, and on a
fresh process, to catch a provider that is not.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from typing import Any

from buldoz_core.hashing import digest
from buldoz_core.schema import Validator

from . import cty

__all__ = ["Function", "FunctionError", "Functions", "Signature", "bare_name", "decode_result", "encode_arguments",
           "entry_hash", "jsonable", "signature", "tf_function", "value_type"]

Implementation = Callable[..., Any]


class FunctionError(Exception):
    """A function's deterministic refusal of its arguments (20 § Errors):
    ``argument`` is the index of the argument at fault, when one is."""

    def __init__(self, message: str, argument: int | None = None):
        super().__init__(message)
        self.message = message
        self.argument = argument


def bare_name(ref: str) -> str:
    """``fake::concat`` → ``concat``: the name tfplugin and ``CallFunctions``
    use (the kind is the process, 20 § Wire protocol)."""
    return ref.split("::", 1)[1] if "::" in ref else ref


def entry_hash(entry: Mapping[str, Any]) -> str:
    """The ``sha256:…`` hash of a function entry, as a bundle's index names
    it (the entry stored as its JCS bytes, 11 § Build output)."""
    return digest(dict(entry))


# --------------------------------------------------------------------------- cty types of a signature


def value_type(schema: Mapping[str, Any]) -> tuple[cty.Type, bool]:
    """(cty type constraint, whether null is allowed) of an entry schema: the
    inverse of the registry's mapping of tfplugin types (``{}`` = dynamic,
    ``uniqueItems`` arrays = sets, objects of ``additionalProperties`` = maps)."""
    kind = schema.get("type")
    # No "type" at all ({} = any value) admits null as JSON Schema does.
    nullable = kind is None or (isinstance(kind, list) and "null" in kind)
    if isinstance(kind, list):
        rest = [k for k in kind if k != "null"]
        kind = rest[0] if len(rest) == 1 else None
    if kind is None:
        return cty.DYNAMIC, nullable
    if kind == "string":
        return cty.STRING, nullable
    if kind in ("number", "integer"):
        return cty.NUMBER, nullable
    if kind == "boolean":
        return cty.BOOL, nullable
    if kind == "array":
        element, _ = value_type(schema.get("items") or {})
        return (cty.SetType(element) if schema.get("uniqueItems") else cty.ListType(element)), nullable
    if kind == "object":
        if "properties" not in schema and isinstance(schema.get("additionalProperties"), dict):
            return cty.MapType(value_type(schema["additionalProperties"])[0]), nullable
        return cty.object_type({k: value_type(v)[0] for k, v in schema.get("properties", {}).items()}), nullable
    raise ValueError(f"no cty type for {schema!r}")


@dataclass(frozen=True)
class Signature:
    """A function's parameters (name, cty type, null allowed), its variadic
    parameter (or None) and its return type."""

    params: tuple[tuple[str, cty.Type, bool], ...]
    variadic: tuple[str, cty.Type, bool] | None
    returns: cty.Type

    def param(self, i: int) -> tuple[str, cty.Type, bool] | None:
        if i < len(self.params):
            return self.params[i]
        return self.variadic


@cache
def _signature(entry_json: str) -> Signature:
    entry = json.loads(entry_json)
    params = entry.get("params") or []
    variadic = params[-1] if params and params[-1].get("variadic") else None
    fixed = tuple((p["name"], *value_type(p["schema"])) for p in params if p is not variadic)
    return Signature(fixed, (variadic["name"], *value_type(variadic["schema"])) if variadic else None,
                     value_type(entry["return"]["schema"])[0])


def signature(entry: Mapping[str, Any]) -> Signature:
    """The cty signature of a function entry (memoized per entry)."""
    return _signature(json.dumps(entry, sort_keys=True))


def tf_function(entry: Mapping[str, Any], pb: Any) -> Any:
    """The tfplugin (``pb``: tfplugin5_pb2 or tfplugin6_pb2) ``Function`` of an
    entry: what ``GetFunctions`` answers for it."""

    def parameter(param: Mapping[str, Any]) -> Any:
        t, nullable = value_type(param["schema"])
        return pb.Function.Parameter(name=param["name"], type=cty.type_json(t), allow_null_value=nullable,
                                     description=param.get("description", ""))

    params = entry["params"]
    variadic = params[-1] if params and params[-1].get("variadic") else None
    fn = pb.Function(parameters=[parameter(p) for p in params if p is not variadic],
                     summary=entry.get("summary", ""), description=entry.get("description", ""),
                     deprecation_message=entry.get("deprecated", ""))
    if variadic is not None:
        fn.variadic_parameter.CopyFrom(parameter(variadic))
    getattr(fn, "return").type = cty.type_json(value_type(entry["return"]["schema"])[0])
    return fn


def jsonable(value: Any) -> Any:
    """A decoded cty value as plain JSON: ``Typed`` unwrapped, a ``Decimal``
    as the int or float it spells (I-JSON numbers)."""
    value = cty.plain(value)
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value


def encode_arguments(entry: Mapping[str, Any], args: Sequence[Any]) -> list[bytes]:
    """The msgpack bytes of each argument, typed by the entry's signature
    (tfplugin ``CallFunction.Request.arguments``). A dynamic parameter carries
    the value's implied type, as Terraform types a literal."""
    sig = signature(entry)
    out = []
    for i, arg in enumerate(args):
        param = sig.param(i)
        if param is None:
            raise FunctionError(f"{entry['function']}: {len(args)} arguments, the signature takes {len(sig.params)}"
                                f"{' or more' if sig.variadic else ''}")
        out.append(cty.encode_msgpack(arg, param[1]))
    return out


def decode_result(entry: Mapping[str, Any], data: bytes) -> Any:
    """The plain JSON value of a ``CallFunction`` result, typed by the entry's return type."""
    return jsonable(cty.decode_msgpack(data, signature(entry).returns)) if data else None


# --------------------------------------------------------------------------- serving


@cache
def _validator(schema_json: str) -> Validator:
    return Validator(json.loads(schema_json))


def _schema_error(schema: Mapping[str, Any], value: Any) -> str | None:
    if not schema:
        return None
    for error in _validator(json.dumps(schema, sort_keys=True)).iter_errors(value):
        where = "".join(f"[{p!r}]" for p in error.absolute_path)
        return f"{where} {error.message}".strip()
    return None


@dataclass(frozen=True)
class Function:
    """One declared function: its compiled entry and its implementation."""

    entry: Mapping[str, Any]
    implementation: Implementation

    @property
    def ref(self) -> str:
        return self.entry["function"]


class Functions:
    """The functions a provider declares, by ref (``<ns>::<name>``).

    ``call(name, args)`` checks the arguments, runs the implementation and
    checks the result; the service methods (``serve_batch``,
    ``serve_call``, ``tf_functions``) are what ``Extension.CallFunctions``
    and ``plain.Provider.GetFunctions`` / ``CallFunction`` answer. A
    provider that needs to wrap every call (the fake's ``impure_function``
    control) passes ``implement(function, args)``."""

    def __init__(self, functions: Mapping[str, tuple[Mapping[str, Any], Implementation] | Function]):
        self._by_ref: dict[str, Function] = {}
        for ref, item in functions.items():
            fn = item if isinstance(item, Function) else Function(dict(item[0]), item[1])
            if fn.ref != ref:
                raise ValueError(f"function {ref!r}: its entry is {fn.ref!r}")
            self._by_ref[ref] = fn
        self._by_name = {bare_name(ref): fn for ref, fn in self._by_ref.items()}

    def __bool__(self) -> bool:
        return bool(self._by_ref)

    def __iter__(self):
        return iter(sorted(self._by_ref))

    def __len__(self) -> int:
        return len(self._by_ref)

    def get(self, name: str) -> Function | None:
        """A function by bare name (what the wire carries) or by ref."""
        return self._by_name.get(name) or self._by_ref.get(name)

    @property
    def entries(self) -> dict[str, Mapping[str, Any]]:
        return {ref: fn.entry for ref, fn in sorted(self._by_ref.items())}

    def hashes(self) -> dict[str, str]:
        """``{ref: entry hash}``: ``Describe.functions`` (20 § Hash check)."""
        return {ref: entry_hash(fn.entry) for ref, fn in sorted(self._by_ref.items())}

    # -- one call -----------------------------------------------------------------

    def check(self, fn: Function, args: Sequence[Any]) -> None:
        """Arity, then each argument against its parameter schema: a
        ``FunctionError`` naming the argument."""
        params = fn.entry.get("params") or []
        variadic = bool(params) and bool(params[-1].get("variadic"))
        fixed = len(params) - 1 if variadic else len(params)
        if len(args) != fixed and not (variadic and len(args) > fixed):
            names = ", ".join(p["name"] + ("..." if p.get("variadic") else "") for p in params)
            raise FunctionError(f"{bare_name(fn.ref)}({names}) takes {'at least ' if variadic else ''}{fixed} "
                                f"argument{'' if fixed == 1 else 's'}, {len(args)} given")
        for i, arg in enumerate(args):
            param = params[min(i, len(params) - 1)]
            problem = _schema_error(param["schema"], arg)
            if problem:
                raise FunctionError(f"{param['name']}: {problem}", i)

    def call(self, name: str, args: Sequence[Any],
             implement: Callable[[Function, list[Any]], Any] | None = None) -> Any:
        """The result of function ``name`` over plain JSON ``args``, or ``FunctionError``."""
        fn = self.get(name)
        if fn is None:
            raise FunctionError(f"no function {name!r} (this provider declares "
                                f"{', '.join(sorted(self._by_name)) or 'none'})")
        args = list(args)
        self.check(fn, args)
        result = implement(fn, args) if implement is not None else fn.implementation(*args)
        problem = _schema_error(fn.entry["return"]["schema"], result)
        if problem:
            raise RuntimeError(f"{fn.ref}: the result fails its return schema: {problem}")
        return result

    # -- buldoz.v1 CallFunctions ------------------------------------------------------

    def serve_batch(self, request: Any, pb: Any, implement: Callable[[Function, list[Any]], Any] | None = None
                    ) -> Any:
        """A ``CallFunctionsResponse`` for a ``CallFunctionsRequest`` (``pb``:
        extension_pb2): every call answered, by its ``call_id``."""
        results = []
        for call in request.calls:
            result = pb.CallFunctionsResponse.Result(call_id=call.call_id)
            try:
                args = [json.loads(a.json) if a.json else None for a in call.args]
                value = self.call(call.function, args, implement)
            except FunctionError as exc:
                result.error.CopyFrom(pb.Error(**{"class": pb.Error.INVALID}, message=exc.message,
                                               raw=pb.Error.Raw(code="InvalidFunctionArgument", message=exc.message)))
            except ValueError as exc:  # an argument that is not JSON
                result.error.CopyFrom(pb.Error(**{"class": pb.Error.INVALID}, message=f"bad argument: {exc}"))
            except Exception as exc:  # noqa: BLE001 - the provider's bug, reported as such
                result.error.CopyFrom(pb.Error(**{"class": pb.Error.FATAL},
                                               message=f"{call.function}: {type(exc).__name__}: {exc}"))
            else:
                result.value.json = json.dumps(value, ensure_ascii=False).encode("utf-8")
            results.append(result)
        return pb.CallFunctionsResponse(results=results)

    # -- tfplugin GetFunctions / CallFunction --------------------------------------------

    def tf_functions(self, pb: Any) -> dict[str, Any]:
        """``GetFunctions.Response.functions``: the signatures by bare name."""
        return {bare_name(ref): tf_function(fn.entry, pb) for ref, fn in sorted(self._by_ref.items())}

    def serve_call(self, request: Any, pb: Any, implement: Callable[[Function, list[Any]], Any] | None = None
                   ) -> Any:
        """A tfplugin ``CallFunction.Response``: the arguments decoded against
        the signature, the result encoded against the return type; a refusal
        is a ``FunctionError`` naming the argument."""
        fn = self.get(request.name)
        if fn is None:
            return pb.CallFunction.Response(error=pb.FunctionError(text=f"no function {request.name!r}"))
        sig = signature(fn.entry)
        args = []
        for i, dv in enumerate(request.arguments):
            param = sig.param(i)
            if param is None:
                break  # the arity check below names it
            try:
                value = cty.decode_msgpack(dv.msgpack, param[1]) if dv.msgpack else (
                    cty.decode_json(dv.json, param[1]) if dv.json else None)
            except (cty.CtyError, ValueError) as exc:
                return pb.CallFunction.Response(error=pb.FunctionError(text=f"{param[0]}: {exc}",
                                                                       function_argument=i))
            if cty.is_unknown(value):
                return pb.CallFunction.Response(error=pb.FunctionError(
                    text=f"{param[0]}: an unknown value (this function does not allow unknown values)",
                    function_argument=i))
            if value is None and not param[2]:
                return pb.CallFunction.Response(error=pb.FunctionError(
                    text=f"{param[0]}: null is not allowed", function_argument=i))
            args.append(jsonable(value))
        if len(request.arguments) > len(args):
            args.extend([None] * (len(request.arguments) - len(args)))  # too many: refused by the arity check
        try:
            value = self.call(fn.ref, args, implement)
        except FunctionError as exc:
            error = pb.FunctionError(text=exc.message)
            if exc.argument is not None:
                error.function_argument = exc.argument
            return pb.CallFunction.Response(error=error)
        except Exception as exc:  # noqa: BLE001 - the provider's bug, reported as such
            return pb.CallFunction.Response(error=pb.FunctionError(text=f"{type(exc).__name__}: {exc}"))
        return pb.CallFunction.Response(result=pb.DynamicValue(msgpack=cty.encode_msgpack(value, sig.returns)))
