"""Small top-level functions of the API (12 § B7, § B8)."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from typing import Any

from ._program import BuldozError, arm, program
from .origin import node_origin
from .output import to_ir

__all__ = ["DATA_SOURCE_MARK", "data_source", "export", "inventory", "lookup", "moved_out"]

_EXPORT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def export(name: str, value: Any) -> None:
    """Declare an export (16): stored as a pointer, never a value."""
    origin = node_origin()
    if not isinstance(name, str) or not _EXPORT_NAME.match(name):
        hint = ""
        if isinstance(name, str):
            from ._hints import camel_to_snake

            snake = camel_to_snake(name).strip("_")
            if _EXPORT_NAME.match(snake):
                hint = f"; did you mean {snake!r}?"
        raise BuldozError(f"export name {name!r} must match [a-z][a-z0-9_]{{0,63}} (01){hint}", origin, code="fe.invalid_export")
    state = program()
    if name in state.exports:
        first = state.export_origins[name]
        raise BuldozError(f"export {name!r} is declared twice (first at {first['file']}:{first['line']})", origin, code="fe.invalid_export")
    marks: list = []
    ir = to_ir(value, ("outputs", name), marks)
    if any(literal for _, literal in marks):
        # 15/16: an export is stored as a definition; a sensitive literal (or a
        # value built from one) would be stored (and shown) in clear.
        raise BuldozError(f"export {name!r} holds a sensitive literal: export a secret_ref(...) or the resource "
                          "attribute instead", origin, code="fe.sensitive_literal")
    state.exports[name] = ir
    state.export_origins[name] = origin
    arm()


def lookup(kind: str, args: Any = None, *, provider: Any = None) -> Any:
    """Low-level lock-backed lookup (06 ``lookup``); provider modules wrap it as
    ``get_*`` functions. The consumed entry counts in the IR's ``lock_hash``."""
    from .resource import _default_provider
    from .synth import runtime

    origin = node_origin()
    ns = kind.split(":", 1)[-1].split(".", 1)[0]
    provider = provider or _default_provider(ns, origin)
    answer = runtime.call("lookup", {"kind": kind, "backend": provider.ir(), "args": args or {}, "origin": origin})
    program().consumed[answer["lock_key"]] = answer["value"]
    return answer["value"]


def inventory(type_name: str, filter: Any = None, *, provider: Any = None) -> list[dict[str, Any]]:
    """Low-level lock-backed inventory read (06 ``inventory``): existing
    resources that no stack manages, served by the provider of ``provider``
    with resolve-phase credentials (10) and pinned in the lock file.
    Returns ``[{pid, properties, tags}]``. ``Resource.get`` will build on it."""
    from .resource import _default_provider
    from .synth import runtime

    origin = node_origin()
    ns = type_name.split(":", 1)[0]
    provider = provider or _default_provider(ns, origin)
    backend = {**provider.ir(), "id": provider.backend_id}
    answer = runtime.call("inventory", {"type": type_name, "backend": backend, "filter": filter or {},
                                        "origin": origin})
    program().consumed[answer["lock_key"]] = answer["value"]
    return list(answer["value"].get("items", []))


DATA_SOURCE_MARK = "__buldoz_data_source__"


def data_source(function: Callable[..., Any]) -> Callable[..., Any]:
    """``@buldoz.data_source`` (06 § User data sources, 12 § B7): the
    decorated function runs in the engine's data-source worker — outside the
    synth sandbox, network allowed, resolve-phase credentials — and its JSON
    result is pinned in ``buldoz.lock`` like a lookup. In the program,
    calling it (keyword arguments only) sends the ``data`` RPC.

    The function must be defined at the top level of a module of the
    project (not the entry module, run as ``__main__``): the engine finds it
    by ``module:function`` under the project root and runs only functions
    carrying this decorator (``DATA_SOURCE_MARK``)."""
    if function.__qualname__ != function.__name__:
        raise BuldozError(f"@data_source {function.__qualname__}: define data sources at a module's top level",
                          node_origin(), code="fe.invalid_data_source")
    name = f"{function.__module__}:{function.__name__}"

    @functools.wraps(function)
    def call(*args: Any, **kwargs: Any) -> Any:
        from .synth import runtime

        origin = node_origin()
        if args:
            raise BuldozError(f"data source {name}: pass arguments by keyword (they are the lock entry's args)",
                              origin, code="fe.invalid_data_source")
        answer = runtime.call("data", {"name": name, "args": kwargs, "origin": origin})
        program().consumed[answer["lock_key"]] = answer["value"]
        return answer["value"]

    setattr(function, DATA_SOURCE_MARK, True)  # what the worker checks, on the function it runs (__wrapped__)
    setattr(call, DATA_SOURCE_MARK, True)
    return call


def _has_tag(value: Any) -> bool:
    """A tagged IR value (``ref``, ``secret``, ``cel``, …) anywhere, ``lit`` aside."""
    if isinstance(value, dict):
        if "$t" in value:
            return value["$t"] != "lit"
        return any(_has_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_tag(v) for v in value)
    return False

def moved_out(address: str, to_stack: str) -> None:
    """The resource at ``address`` (as this stack knows it) is moving to stack
    ``to_stack`` (14 § Source side): until the destination applies, this
    stack's plan waits (``await_move``) and never deletes it."""
    origin = node_origin()
    if not isinstance(address, str) or not address or not isinstance(to_stack, str) or not to_stack:
        raise BuldozError("moved_out(address, to_stack) takes two non-empty strings", origin, code="fe.invalid_move")
    state = program()
    if address in state.resources:
        raise BuldozError(f"moved_out({address!r}): the program still declares {address}; remove it", origin, code="fe.invalid_move")
    if state.moved_out.get(address, to_stack) != to_stack:
        raise BuldozError(f"moved_out({address!r}) names two stacks", origin, code="fe.invalid_move")
    state.moved_out[address] = to_stack
    arm()
