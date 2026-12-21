"""``bdz.Command`` in Python (19 § bdz.Command, PP4): the typed wrapper of the
SDK built-in project provider ``buldoz:command``.

::

    # buldoz.toml
    [providers]
    cmd = { project = "buldoz:command", code = ["ops"] }   # allow.run is implied

    # main.py
    from buldoz.command import Command
    from ops.seed import seed

    Command("seed-db",
            create=["./ops/seed.sh", db.endpoint],           # argv: no shell
            delete="./ops/unseed.sh || true",                # string: /bin/sh -c (interpreter=…)
            environment={"PGPASSWORD": buldoz.secret_ref("ssm:/db/password")},
            triggers=[schema_hash])
    Command("warm", create=seed)                              # a function in a `code` dir

It emits a ``<kind>:Command`` node, ``<kind>`` being the ``[providers]``
entry with ``project = "buldoz:command"`` (the only one, or the namespace of
``opts=ResourceOptions(provider=…)``); ``buldoz.providers.<kind>.Command`` is
the same class. What it adds to the generic resource:

- a function given as a command is recorded as ``{"call": "module:function"}``
  — a module-level function of a module under a ``code`` dir (the worker
  imports it there; its code is fingerprinted with the dir);
- without ``update=``, every input is in ``lifecycle.replace_on_paths``: any
  change replaces (the delete command, then the create command);
- ``triggers=[…]`` → ``lifecycle.replace_on`` (one entry per trigger): a
  change plans a replace, the trigger as its reason;
- ``stdout`` / ``stderr`` are recorded (their digests), **not referencable**:
  reading them is ``fe.not_referencable``, with the way out;
- ``additional_secret_outputs=["stdout"]`` also hides the stream from the
  worker's log (the ``secret_outputs`` input, outside the diff).
"""

from __future__ import annotations

import inspect
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import cache
from typing import Any

from ._program import BuldozError
from .options import ResourceOptions
from .origin import node_origin
from .output import Marks, Output, to_ir
from .resource import Provider, Resource

__all__ = ["Command", "command_class"]

_BUILTIN = "command"
_STREAMS = ("stdout", "stderr")
_INPUTS = ("create", "update", "delete", "environment", "dir", "interpreter")
_DECLARE = 'declare it in buldoz.toml: [providers] cmd = { project = "buldoz:command" } (19 § bdz.Command)'
_NOT_REFERENCABLE = (
    "{type}.{name} is recorded, not referencable: the row keeps its digest, never the text (19 § bdz.Command). "
    "A result the program needs is a data source (buldoz.data_source, 06 § User data sources); a script that "
    "manages something with state deserves its own project provider with a real read (19) — then drift, "
    "import and rebuild exist"
)


def _namespace(opts: Any, origin: dict[str, Any]) -> str:
    """The ``buldoz:command`` namespace this node goes to."""
    from ._bundle import builtin_namespaces

    found = builtin_namespaces(_BUILTIN)
    provider = getattr(opts, "provider", None) if isinstance(opts, ResourceOptions) else None
    if isinstance(provider, Provider):
        if provider.ns not in found:
            raise BuldozError(f"Command: provider {provider.backend_id} is not a buldoz:command provider "
                              f"({', '.join(found) or 'none declared'}); {_DECLARE}", origin, code="fe.wrong_provider")
        return provider.ns
    if len(found) == 1:
        return found[0]
    if not found:
        raise BuldozError(f"Command: no buldoz:command provider in this project; {_DECLARE}", origin,
                          code="fe.no_provider")
    raise BuldozError(f"Command: several buldoz:command providers ({', '.join(found)}): pass "
                      "opts=ResourceOptions(provider=<ns>.Provider(...))", origin, code="fe.ambiguous_provider")


def _callable(fn: Callable[..., Any], what: str, ns: str, origin: dict[str, Any]) -> dict[str, str]:
    """A function given as a command → ``{"call": "module:function"}``."""
    from ._bundle import code_dirs

    module_name = getattr(fn, "__module__", None)
    qualname = getattr(fn, "__qualname__", "")
    how = ("define it at the top level of a module under a `code` dir (code = [\"ops\"] → ops/seed.py) and "
           "pass it imported (from ops.seed import seed)")
    if not inspect.isfunction(fn) or not module_name or "<" in qualname or "." in qualname:
        raise BuldozError(f"Command {what}={fn!r}: a callable command is a module-level function; {how}",
                          origin, code="fe.invalid_value")
    module = sys.modules.get(module_name)
    path = getattr(module, "__file__", None)
    if module_name == "__main__" or path is None:
        raise BuldozError(f"Command {what}={qualname}: defined in the program itself; {how} (the worker "
                          "imports it there, never the program)", origin, code="fe.invalid_value")
    dirs = code_dirs(ns)
    if dirs is not None:
        real = os.path.realpath(path)
        if not any(real.startswith(os.path.realpath(d).rstrip(os.sep) + os.sep) for d in dirs):
            raise BuldozError(f"Command {what}={module_name}.{qualname}: {os.path.relpath(real)} is not under a "
                              f"`code` dir of [providers] {ns} ({', '.join(os.path.relpath(d) for d in dirs) or 'none'})"
                              f"; list its directory in code = [...] (its code is fingerprinted with them)",
                              origin, code="fe.invalid_value")
    return {"call": f"{module_name}:{qualname}"}


def _command(value: Any, what: str, ns: str, origin: dict[str, Any]) -> Any:
    """One command input as the node records it: an argv list, a string, or
    ``{"call": "module:function"}``."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        if set(value) == {"call"} and isinstance(value["call"], str) and ":" in value["call"]:
            return {"call": value["call"]}
        raise BuldozError(f"Command {what}: a mapping is {{'call': 'module:function'}}", origin,
                          code="fe.invalid_value")
    if isinstance(value, (str, Output)):
        return value
    if isinstance(value, (list, tuple)):
        if not value:
            raise BuldozError(f"Command {what}: an empty argv", origin, code="fe.invalid_value")
        for item in value:
            if not isinstance(item, (str, Output, int, float)) or isinstance(item, bool):
                raise BuldozError(f"Command {what}: argv items are strings (or values), not {type(item).__name__}",
                                  origin, code="fe.invalid_value")
        return list(value)
    if callable(value):
        return _callable(value, what, ns, origin)
    raise BuldozError(f"Command {what}: give an argv list, a string (run with the interpreter) or a function, "
                      f"not {type(value).__name__}", origin, code="fe.invalid_value")


class Command(Resource):
    """``bdz.Command`` (module docstring): ``Command(name, create=…, update=…,
    delete=…, environment=…, dir=…, interpreter=…, triggers=…, opts=…)``."""

    def __new__(cls, resource_name: str = "", *args: Any, **kwargs: Any) -> Command:
        if getattr(cls, "_info", None) is None:  # buldoz.command.Command: find the namespace
            cls = command_class(_namespace(kwargs.get("opts"), node_origin()))
        return object.__new__(cls)

    def __init__(
        self,
        resource_name: str,
        *,
        create: Any,
        update: Any = None,
        delete: Any = None,
        environment: Mapping[str, Any] | None = None,
        dir: str | None = None,  # noqa: A002 - the input's name (Pulumi's command.local.Command: dir)
        interpreter: Sequence[str] | None = None,
        triggers: Sequence[Any] | None = None,
        opts: ResourceOptions | None = None,
        key: str | None = None,
    ):
        origin = node_origin()
        ns = self._info.ns
        if create is None:
            raise BuldozError("Command: create= is required", origin, code="fe.missing_required")
        props: dict[str, Any] = {
            "create": _command(create, "create", ns, origin),
            "update": _command(update, "update", ns, origin),
            "delete": _command(delete, "delete", ns, origin),
            "environment": dict(environment) if environment is not None else None,
            "dir": dir,
            "interpreter": list(interpreter) if interpreter is not None else None,
        }
        if opts is not None and not isinstance(opts, ResourceOptions):
            raise BuldozError("opts must be a ResourceOptions", origin, code="fe.invalid_option")
        hidden = sorted({s for s in (opts.additional_secret_outputs if opts else []) if s in _STREAMS})
        if hidden:
            props["secret_outputs"] = hidden
        super().__init__(resource_name, opts=opts, key=key, **props)

        lifecycle = self._node.setdefault("lifecycle", {})
        if triggers is not None:
            if isinstance(triggers, (str, bytes, Mapping)) or not isinstance(triggers, Sequence):
                raise BuldozError("Command triggers= is a list of values", origin, code="fe.invalid_value")
            marks: Marks = []
            entries = [to_ir(t, ("lifecycle", "replace_on"), marks) for t in triggers]
            if any(literal for _, literal in marks):
                raise BuldozError("Command triggers hold a sensitive value: use a secret_ref(...), a resource "
                                  "attribute, or nonsensitive(...) of a digest of it", origin,
                                  code="fe.sensitive_literal")
            if entries:
                lifecycle["replace_on"] = [*lifecycle.get("replace_on", []), *entries]
        if update is None:
            # 19 § bdz.Command: no update command → any change of an input replaces
            paths = {tuple(p) for p in lifecycle.get("replace_on_paths", [])} | {(name,) for name in _INPUTS}
            lifecycle["replace_on_paths"] = [list(p) for p in sorted(paths)]
        if hidden:
            # a display setting, never a change to run a command for
            ignored = {tuple(p) for p in lifecycle.get("ignore_changes", [])} | {("secret_outputs",)}
            lifecycle["ignore_changes"] = [list(p) for p in sorted(ignored)]
        if not lifecycle:
            del self._node["lifecycle"]

    def __getattr__(self, snake: str) -> Output:
        if snake in _STREAMS:
            raise BuldozError(_NOT_REFERENCABLE.format(type=self._info.type_name, name=snake), node_origin(),
                              code="fe.not_referencable")
        return super().__getattr__(snake)


def command_class(ns: str) -> type[Command]:
    """``Command`` bound to the namespace of a ``buldoz:command`` provider."""
    from ._bundle import bundle

    loaded = bundle(ns)
    return _command_class(ns, loaded.root, loaded.path)


@cache
def _command_class(ns: str, root: str, path: str) -> type[Command]:
    from ._bundle import bundle
    from .resource import _TypeInfo

    type_name = f"{ns}:Command"
    loaded = bundle(ns)
    if type_name not in loaded.index:
        raise BuldozError(f"[providers] {ns}: its bundle has no {type_name} (is it project = \"buldoz:command\"?)",
                          code="fe.no_registry")
    info = _TypeInfo(type_name, loaded.entry(type_name))
    return type("Command", (Command,), {"_info": info, "__doc__": Command.__doc__,
                                        "__module__": f"buldoz.providers.{ns}"})
