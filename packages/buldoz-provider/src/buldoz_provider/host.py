"""The project-provider worker host (19 § The worker; PP1 surface, PP2
operations).

Launched by the engine as ``python -P -m buldoz_provider.host
<declaration.json>``: it loads the declared boundary package, compiles its
``project.Resource`` subclasses into registry entries and serves them over
the ordinary wire protocol (go-plugin handshake, tfplugin6 **plus**
``buldoz.v1``, AutoMTLS) through ``goplugin.serve``.

The declaration file is written by the engine::

    {"kind": "hooks", "project": "/abs/providers/hooks", "code": ["/abs/ops"],
     "root": "/abs/project", "allow": {...}}

``project`` may instead name an SDK built-in, ``"buldoz:command"``
(``buldoz_provider.builtins``, 19 § bdz.Command, PP4): the host imports the
built-in's package (its boundary is the package's directory; the ``code``
dirs are the project's part) and adds the allowances the built-in implies
(``run = true`` for ``bdz.Command``).

``buldoz.v1`` is the registry-driven ``extension.Extension`` over a cloud
operation API whose calls are the project's classes (``ProjectCloud``):
``ObserveBatch`` (``by_ids`` through ``read``; ``by_owner`` through
``list`` for ``tags``-ownership types), ``Identify`` (provider-assigned
identity: ``unknown_until_create`` at plan; recover by ``pid_expected``,
identifier hint and markers), ``Import`` (``read``), and ``Apply`` with the
project semantics (19 § Authoring):

- create → ``create(desired, ctx)``; the markers (``tags`` ownership) are
  merged into the tag map it is given;
- update → ``update(identifier, desired, prior, ctx)``; a type without
  ``update`` answers ``Invalid`` (the engine plans its changes as replaces);
- delete → ``delete(identifier, prior, ctx)``, ``prior`` carrying the row's
  last applied inputs (what to tear down, even once the node left the
  program); no ``delete``: state-only, done at once.

A type without ``read`` is **not observable**: reads answer ``Invalid``
(``NotObservable``); the engine never sends them (19 § Not observable
resources). ``pid`` = ``<kind>/<type>/<JCS of the identifier>`` (05 §
Operation mapping, no account/region parts). ``Describe`` carries the
compiled entries (``TypeInfo.entry``); ``WhoAmI`` is static (principal
``project:<kind>``, empty identity: the worker holds no cloud identity) and
``UpdateCredentials`` is not served (never sent, 19 § The worker).

tfplugin6 serves ``UpgradeResourceState`` (19 § State): the engine sends a
row's recorded ``schema_version`` and its state (applied inputs over the
last observed values, JSON); the host calls the class's
``upgrade(state, from_version)`` once and answers the upgraded state; a
state newer than the code is refused. The other tfplugin6 RPCs are not
served (the engine never drives a project provider through the plain
layer).

Errors raised as ``project.Error`` subclasses keep their taxonomy class;
anything else is ``Fatal`` with the exception and the last frames of its
traceback, the request's sensitive input values redacted.

Enforcement (PP3, ``guard``): before the boundary package is imported the
host installs the import boundary (a project file outside the boundary and
the ``code`` dirs is refused, ``ProviderImportOutsideBoundary``) and the
allowance audit hook (no process, no socket, no write outside the worker's
temp dir unless ``allow`` declares it), so both cover the provider's
import-time code too. The worker's temp dir is its own (``TMPDIR`` and
``tempfile`` point at it, removed at exit). Its stdout/stderr are redacted:
every sensitive value an operation received (a sensitive input) or returned
(a sensitive output) is replaced by ``<redacted>`` in what the provider
prints or logs (19 § Secrets); the engine captures that output as log lines
(15 § Redaction applies there too).

Action tags (19 § The worker, decided 12-23): with ``"action_tags": true`` in
its declaration, every line the worker writes while it serves an ``Apply``
— from the thread serving it: ``ctx.log``, ``print``, ``bdz.Command``'s
output — starts with ``[bdz:<tag>] `` (``<tag>``: the first 16 characters of
the request's ``client_token``), and the end of the ``Apply`` is the bare
line ``[bdz:<tag>]``, written before the answer. The engine folds each
action's lines under it in its apply output, with no protocol change.
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import traceback
from collections.abc import Iterable, Mapping
from datetime import UTC as _UTC
from pathlib import Path
from typing import Any

import grpc

from .extension import Extension

__all__ = ["ProjectCloud", "ProjectExtension", "ProjectHost", "ProjectUpgrades", "RedactingStream", "SecretValues",
           "action_tag", "collect_types", "load_boundary", "main", "pid_of", "worker_tmp"]

# Ownership codec of a project provider (03 § Ownership codec): the generic
# "buldoz:" keys, values of any printable character (the tag map is the
# provider's own store).
_PROFILE = "azure"
_REDACTED = "<redacted>"
_TRACEBACK_FRAMES = 5


def load_declaration(path: str) -> dict[str, Any]:
    try:
        declaration = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"buldoz_provider.host: cannot read declaration {path}: {exc}") from None
    for key in ("kind", "project"):
        if not isinstance(declaration.get(key), str) or not declaration[key]:
            raise SystemExit(f"buldoz_provider.host: declaration {path} lacks {key!r}")
    return declaration


def load_boundary(kind: str, boundary: Path) -> Any:
    """Import the boundary directory as the package ``buldoz_project_<kind>``.

    The package is loaded by file location (never through ``sys.path``), with
    submodule search inside the boundary so relative imports work."""
    init = boundary / "__init__.py"
    if not init.is_file():
        raise SystemExit(f"buldoz_provider.host: {boundary} is not a Python package (no __init__.py)")
    name = f"buldoz_project_{kind}"
    spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[str(boundary)])
    if spec is None or spec.loader is None:
        raise SystemExit(f"buldoz_provider.host: cannot load {init}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def collect_types(module: Any) -> list[type]:
    """Every ``project.Resource`` subclass the boundary package defined."""
    from .project import Resource

    prefix = module.__name__
    found: list[type] = []

    def walk(cls: type) -> None:
        for sub in cls.__subclasses__():
            if sub.__module__ == prefix or sub.__module__.startswith(prefix + "."):
                found.append(sub)
            walk(sub)

    walk(Resource)
    return found


def pid_of(kind: str, type_name: str, identifier: Mapping[str, Any]) -> str:
    """05 § Operation mapping's engine-built format, without account/region
    parts (19 § Plan and apply semantics): ``<kind>/<type>/<JCS>``."""
    from buldoz_core.jcs import canonical_str

    return f"{kind}/{type_name}/{canonical_str(dict(identifier))}"


class _Entries:
    """The ``Registry`` surface ``extension.Extension`` uses, over the
    compiled entries (no bundle on disk: the engine generates that one)."""

    def __init__(self, entries: Mapping[str, Mapping[str, Any]]):
        from .registry import TypeSpec

        self.types = {name: TypeSpec(name, dict(entry)) for name, entry in entries.items()}

    def get(self, type_name: str) -> Any:
        return self.types[type_name]


def _cloud_error(error_class: str, code: str, message: str, retry_after: float | None = None) -> Exception:
    from .errors import CloudError

    return CloudError({"class": error_class, "code": code, "message": message, "retry_after": retry_after})


def _redact(text: str, secrets: Iterable[str]) -> str:
    for value in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(value, _REDACTED)
    return text


def _sensitive_values(value: Any) -> list[str]:
    """Every string (and number) inside a sensitive value, for redaction."""
    if isinstance(value, Mapping):
        return [s for v in value.values() for s in _sensitive_values(v)]
    if isinstance(value, list):
        return [s for v in value for s in _sensitive_values(v)]
    if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value):
        return [str(value)]
    return []


# Values shorter than this are not redacted from the output stream: "1" or
# "true" would garble every line (errors still redact them, they are local).
_MIN_REDACTED = 4


class SecretValues:
    """The sensitive values this worker has seen (inputs received, outputs
    returned): what its output stream redacts, for the worker's life (they
    are in its memory anyway)."""

    def __init__(self) -> None:
        self._values: set[str] = set()
        self._ordered: tuple[str, ...] = ()
        self._lock = threading.Lock()

    def add(self, values: Iterable[str]) -> None:
        fresh = {v for v in values if len(v) >= _MIN_REDACTED} - self._values
        if fresh:
            with self._lock:
                self._values |= fresh
                self._ordered = tuple(sorted(self._values, key=len, reverse=True))

    def redact(self, text: str) -> str:
        for value in self._ordered:
            if value in text:
                text = text.replace(value, _REDACTED)
        return text


# The action the current thread serves (module docstring, action tags):
# ``tag`` and whether its next write starts a line.
_action = threading.local()
_TAG_CHARS = frozenset("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_")
_TAG_LEN = 16


def action_tag(client_token: str) -> str | None:
    """The tag of an ``Apply`` (its client token's first characters), or None."""
    tag = (client_token or "")[:_TAG_LEN]
    return tag if tag and set(tag) <= _TAG_CHARS else None


class RedactingStream:
    """A text stream writing through ``SecretValues.redact`` (the worker's
    stdout/stderr, 19 § Secrets), each line prefixed with the action tag of
    the thread writing it, if any."""

    def __init__(self, stream: Any, secrets: SecretValues):
        self._stream = stream
        self._secrets = secrets

    def write(self, text: str) -> int:
        out = self._secrets.redact(text)
        tag = getattr(_action, "tag", None)
        if tag and out:
            pieces = []
            for piece in out.splitlines(keepends=True):
                if getattr(_action, "at_start", True):
                    pieces.append(f"[bdz:{tag}] ")
                pieces.append(piece)
                _action.at_start = piece.endswith("\n")
            out = "".join(pieces)
        self._stream.write(out)
        return len(text)

    def begin(self, tag: str) -> None:
        """The current thread serves the ``Apply`` tagged ``tag``."""
        _action.tag, _action.at_start = tag, True

    def end(self, tag: str) -> None:
        """The ``Apply`` is done: its end line, before the answer."""
        pending = not getattr(_action, "at_start", True)
        _action.tag, _action.at_start = None, True
        self._stream.write(("\n" if pending else "") + f"[bdz:{tag}]\n")
        try:
            self._stream.flush()
        except (OSError, ValueError):
            pass

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class ProjectCloud:
    """The cloud operation API (``extension`` module docstring) over the
    project's classes: ``config``, ``whoami``, ``read`` and ``list``
    (mutations are ``ProjectExtension._apply``'s, with the project
    semantics). Views are ``{pid, type, identifier, properties}``."""

    def __init__(self, kind: str, classes: Mapping[str, type], registry: _Entries, tmp: Path,
                 secrets: SecretValues | None = None, root: Path | None = None, code: Iterable[Path] = ()):
        self.kind = kind
        self.classes = dict(classes)
        self.registry = registry
        self.tmp = tmp
        self.root = root
        self.code = tuple(code)
        self.secrets = secrets if secrets is not None else SecretValues()
        self.log = logging.getLogger(f"buldoz.project.{kind}")

    # -- helpers used by the extension too --------------------------------------

    def context(self, type_name: str, phase: str, config: Mapping[str, Any] | None = None,
                deadline: Any = None) -> Any:
        from .project import Context

        return Context(kind=self.kind, type=type_name, phase=phase, config=dict(config or {}), log=self.log,
                       tmp=self.tmp, root=self.root, code=self.code, deadline=deadline)

    def view(self, type_name: str, values: Mapping[str, Any], *, sensitive_inputs: bool = False) -> dict[str, Any]:
        """A view from the values an operation returned: the identifier from
        the primary outputs, the declared properties only (a sensitive input
        is left out unless ``sensitive_inputs``: the engine keeps its HMAC, O
        never stands in for it, 03 § Three-way diff)."""
        spec = self.registry.get(type_name)
        declared = set(spec.properties)
        unknown = sorted(k for k in values if k not in declared)
        if unknown:
            raise _cloud_error("Fatal", "UndeclaredField",
                               f"{type_name}: the provider returned undeclared fields {', '.join(unknown)}")
        missing = [k for k in spec.primary if values.get(k) in (None, "")]
        if missing:
            raise _cloud_error("Fatal", "NoIdentifier",
                               f"{type_name}: the provider returned no value for its identifier {', '.join(missing)}")
        props = {k: v for k, v in values.items()
                 if v is not None and (sensitive_inputs or k in spec.read_only or not spec.meta(k).get("sensitive"))}
        identifier = {k: values[k] for k in spec.primary}
        return {"pid": pid_of(self.kind, type_name, identifier), "type": type_name, "identifier": identifier,
                "properties": props}

    def call(self, type_name: str, op: str, *args: Any, secrets: Iterable[str] = ()) -> Any:
        """``op`` of ``type_name``'s class on a fresh instance; failures as
        ``CloudError`` (05 taxonomy; anything else ``Fatal`` with the
        redacted traceback)."""
        from .errors import CloudError
        from .project import Error

        cls = self.classes.get(type_name)
        if cls is None:
            raise _cloud_error("Invalid", "UnknownType", f"unknown type {type_name!r}")
        method = getattr(cls(), op, None)
        if not callable(method):
            raise _cloud_error("Invalid", "NotImplemented", f"{type_name} does not implement {op}")
        try:
            return method(*args)
        except Error as exc:
            raise _cloud_error(exc.error_class, exc.code, _redact(exc.message or str(exc), secrets),
                               exc.retry_after) from None
        except CloudError:
            raise
        except Exception as exc:  # noqa: BLE001 - 19 § Authoring: anything else is Fatal
            frames = traceback.format_exception(exc)
            tail = "".join(frames[-_TRACEBACK_FRAMES:]).rstrip()
            message = _redact(f"{type_name}.{op} raised {type(exc).__name__}: {exc}\n{tail}", secrets)
            raise _cloud_error("Fatal", "ProviderException", message) from None

    # -- the operation API ---------------------------------------------------------

    def cloud(self, op: str, /, **params: Any) -> Any:
        phase = (params.get("auth") or {}).get("phase") or "observe"
        if op == "config":
            return {"extension": True, "profile": _PROFILE, "owned_types": False}
        if op == "whoami":  # 19 § The worker: no cloud identity
            return {"principal": f"project:{self.kind}", "identity": {}}
        if op == "read":
            return self.read(params["type"], params.get("identifier") or {}, phase, params.get("instance"))
        if op == "list":
            return self.list(params["type"], params.get("selector") or {}, phase, params.get("instance"))
        raise _cloud_error("Invalid", "NotServed", f"a project provider does not serve {op}")

    def read(self, type_name: str, identifier: Any, phase: str = "observe",
             config: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = self.registry.get(type_name)
        if not spec.selectors:
            raise _cloud_error("Invalid", "NotObservable",
                               f"{type_name} has no read: not observable (19 § Not observable resources)")
        values = self.call(type_name, "read", identifier, self.context(type_name, phase, config))
        if values is None:
            raise _cloud_error("NotFound", "NotFound", f"{type_name} {json.dumps(identifier)} is absent")
        if not isinstance(values, Mapping):
            raise _cloud_error("Fatal", "BadRead", f"{type_name}.read returned {type(values).__name__}, not a dict")
        return self.view(type_name, {**dict(identifier or {}), **values})

    def list(self, type_name: str, selector: Mapping[str, Any], phase: str = "observe",
             config: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = self.registry.get(type_name)
        if "by_ids" in selector:  # bulk types: one read per identifier
            items, absent = [], []
            for identifier in selector["by_ids"]:
                from .errors import CloudError

                try:
                    items.append(self.read(type_name, identifier, phase, config))
                except CloudError as exc:
                    if exc.error_class != "NotFound":
                        raise
                    absent.append(identifier)
            return {"items": items, "absent": absent}
        if "by_owner" in selector and spec.tag_property and "by_owner" in spec.selectors:
            wanted = dict((selector["by_owner"] or {}).get("tags") or {})
            found = self.call(type_name, "list", self.context(type_name, phase, config)) or []
            items = []
            for values in found:
                if not isinstance(values, Mapping):
                    raise _cloud_error("Fatal", "BadList", f"{type_name}.list yielded {type(values).__name__}")
                tags = values.get(spec.tag_property) or {}
                if all(tags.get(k) == v for k, v in wanted.items()):  # tag_filter: client
                    items.append(self.view(type_name, values))
            return {"items": items}
        raise _cloud_error("Invalid", "NotSupported", f"{type_name} cannot be listed by {sorted(selector)}")


class ProjectExtension(Extension):
    """``buldoz.v1.Extension`` of a project provider (module docstring)."""

    def __init__(self, kind: str, entries: Mapping[str, Mapping[str, Any]], cloud: ProjectCloud,
                 tags: RedactingStream | None = None):
        from buldoz_core.hashing import digest

        super().__init__(cloud.registry, {name: digest(entry) for name, entry in entries.items()})  # type: ignore[arg-type]
        self.kind = kind
        self.entries = dict(entries)
        self.project = cloud
        self.tags = tags  # the stream tagging an Apply's lines (action tags), when the engine asks

    def Apply(self, request, context):  # noqa: N802
        tag = action_tag(request.client_token) if self.tags is not None else None
        if tag is None:
            return super().Apply(request, context)
        self.tags.begin(tag)
        try:
            return super().Apply(request, context)
        finally:
            self.tags.end(tag)

    # -- hooks of extension.Extension ----------------------------------------------

    def _client(self) -> ProjectCloud:
        return self.project

    def _instance(self, backend: Any) -> dict[str, Any]:
        """The backend config as the operations' ``ctx.config``."""
        from .extension import from_jv

        return dict(from_jv(backend.config) or {}) if backend is not None and backend.config.json else {}

    def pid_for(self, spec: Any, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
        return pid_of(self.kind, spec.name, identifier)

    def identifier_from_pid(self, spec: Any, pid: str) -> dict[str, Any]:
        parts = pid.split("/", 2)
        if len(parts) != 3 or parts[0] != self.kind or parts[1] != spec.name:
            raise _cloud_error("Invalid", "BadPid", f"{pid!r} is not a pid of {spec.name}")
        return json.loads(parts[2])

    # -- describe / identity ---------------------------------------------------------

    def Describe(self, request, context):  # noqa: N802
        from .extension import jv
        from .gen.buldoz.v1 import extension_pb2 as pb

        return pb.DescribeResponse(
            kind=self.kind,
            contract=1,
            config_schema=jv({"type": "object"}),  # provider config fields: a later step
            identity_config=[],  # no account/region parts in pids (19 § Plan and apply semantics)
            types={name: pb.TypeInfo(registry_entry_hash=self._index[name], entry=jv(entry))
                   for name, entry in sorted(self.entries.items())},
            # 05 § observe, silence timeout (Antoine 12-26): the SDK's ObserveBatch sends a
            # Progress after every call of the project's code (and its progress.step())
            capabilities=pb.Capabilities(observe_progress=True),
            ownership_codec=self._codec(None),
            pid_format=f"{self.kind}/<type>/<JCS of the identifier>",
            concurrency=pb.Concurrency(max_inflight=8),  # 19 § The worker (default)
        )

    def UpdateCredentials(self, request, context):  # noqa: N802
        context.abort(grpc.StatusCode.UNIMPLEMENTED, "a project provider holds no cloud identity: "
                                                     "UpdateCredentials is never sent (19 § The worker)")

    # -- apply -------------------------------------------------------------------------

    def _apply(self, spec: Any, instance: dict[str, Any], request: Any, cloud: Any) -> Any:
        from .extension import from_jv
        from .gen.buldoz.v1 import extension_pb2 as pb
        from .tags import put_tags, tag_map

        project = self.project
        desired = {k: v for k, v in (from_jv(request.desired) or {}).items() if v is not None}
        identifier = from_jv(request.identifier)
        applied = from_jv(request.prior.applied) or {}
        observed = from_jv(request.prior.observed) or {}
        prior = {**observed, **applied}  # inputs as last applied over the last observed values
        # the action's deadline (05 § apply: from lifecycle.timeouts, else the entry's timeouts)
        deadline = request.deadline.ToDatetime(tzinfo=_UTC) if request.HasField("deadline") else None
        ctx = project.context(spec.name, "apply", instance, deadline)
        secrets = [s for name, value in desired.items() if spec.meta(name).get("sensitive")
                   for s in _sensitive_values(value)]
        project.secrets.add(secrets)  # redacted from the worker's output from now on (19 § Secrets)
        tag_prop = spec.tag_property
        ownership = dict(request.ownership_tags) if tag_prop else {}

        if request.op == pb.ApplyRequest.CREATE:
            props = self._writable(spec, desired)
            if tag_prop:
                props[tag_prop] = {**tag_map(desired.get(tag_prop)), **ownership}
            outputs = project.call(spec.name, "create", props, ctx, secrets=secrets)
            if not isinstance(outputs, Mapping):
                raise _cloud_error("Fatal", "BadCreate",
                                   f"{spec.name}.create returned {type(outputs).__name__}, not a dict of outputs")
            outputs, marked = _unwrap(outputs)
            self._seen_outputs(spec, outputs, marked)
            return self._done(spec, {**project.view(spec.name, {**props, **outputs}), "sensitive": marked})

        if request.op == pb.ApplyRequest.DELETE:
            pid = pid_of(self.kind, spec.name, identifier) if isinstance(identifier, Mapping) else ""
            if callable(getattr(project.classes.get(spec.name), "delete", None)):
                project.call(spec.name, "delete", identifier, prior, ctx)
            return pb.OperationResult(done=pb.OperationResult.Done(pid=pid))

        if request.op != pb.ApplyRequest.UPDATE:
            raise _cloud_error("Invalid", "BadOp", f"op {request.op}")
        if not callable(getattr(project.classes.get(spec.name), "update", None)):
            raise _cloud_error("Invalid", "NoUpdate", f"{spec.name} has no update: every input is create_only "
                                                      "(its changes are replaces)")
        props = self._writable(spec, desired)
        if tag_prop:
            wanted = {**tag_map(desired.get(tag_prop)), **ownership}
            props[tag_prop] = put_tags(tag_map(observed.get(tag_prop)), self._owned(spec, request.prior), wanted)
        outputs = project.call(spec.name, "update", identifier, props, prior, ctx, secrets=secrets)
        if outputs is not None and not isinstance(outputs, Mapping):
            raise _cloud_error("Fatal", "BadUpdate",
                               f"{spec.name}.update returned {type(outputs).__name__}, not a dict of outputs")
        outputs, marked = _unwrap(outputs or {})
        self._seen_outputs(spec, outputs, marked)
        # an output kept from before stays sensitive when it was (a sealed value comes back as its marker)
        before = {k: v for k, v in observed.items() if k in spec.read_only and k not in outputs}
        marked += sorted(k for k, v in before.items() if isinstance(v, Mapping) and "$t" in v)
        return self._done(spec, {**project.view(spec.name, {**before, **dict(identifier or {}), **props,
                                                            **outputs}), "sensitive": marked})

    def _done(self, spec: Any, view: dict[str, Any], generated: dict[str, Any] | None = None) -> Any:
        """``Done`` with the outputs the operation marked (``project.Secret``)
        among its sensitive paths, besides the declared ones."""
        from .extension import path_of

        result = super()._done(spec, view, generated)
        props = view.get("properties") or {}
        extra = [n for n in view.get("sensitive") or () if n in props and not spec.meta(n).get("sensitive")]
        result.done.properties.sensitive_paths.extend(path_of(n) for n in sorted(set(extra)))
        return result

    def _seen_outputs(self, spec: Any, outputs: Mapping[str, Any], marked: Iterable[str] = ()) -> None:
        """A sensitive output (a generated secret, or one the operation
        marked) is redacted from the worker's output from now on."""
        marked = set(marked)
        self.project.secrets.add([s for name, value in outputs.items()
                                  if name in marked or spec.meta(name).get("sensitive")
                                  for s in _sensitive_values(value)])


def _unwrap(outputs: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The outputs with ``project.Secret`` values unwrapped, and their names."""
    from .project import Secret

    plain, marked = {}, []
    for name, value in outputs.items():
        if isinstance(value, Secret):
            marked.append(name)
            value = value.value
        plain[name] = value
    return plain, sorted(marked)


class ProjectUpgrades:
    """tfplugin6 for a project provider: ``UpgradeResourceState`` only
    (module docstring; 19 § State)."""

    def __init__(self, cloud: ProjectCloud):
        from .gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

        host = self

        class _Servicer(tf_grpc.ProviderServicer):
            def UpgradeResourceState(self, request, context):  # noqa: N802
                return host.upgrade(request)

        self.cloud = cloud
        self.servicer = _Servicer()

    def upgrade(self, request: Any) -> Any:
        from .errors import CloudError
        from .gen.tfplugin6 import tfplugin6_pb2 as tf

        def refused(summary: str, detail: str) -> Any:
            return tf.UpgradeResourceState.Response(diagnostics=[tf.Diagnostic(
                severity=tf.Diagnostic.ERROR, summary=summary, detail=detail)])

        name = request.type_name
        cls = self.cloud.classes.get(name)
        if cls is None:
            return refused("Invalid: UnknownResourceType", name)
        try:
            state = json.loads(request.raw_state.json) if request.raw_state.json else {}
        except ValueError as exc:
            return refused("Invalid: StoredState", str(exc))
        version, current = int(request.version), int(cls.schema_version)
        if version > current:
            return refused("Invalid: StateNewerThanCode",
                           f"{name}: the state was written with schema_version {version}, the provider code "
                           f"declares {current}: provider code older than its state (19 § State)")
        if version < current:
            if not callable(getattr(cls, "upgrade", None)):
                return refused("Invalid: NoUpgrade", f"{name}: schema_version {current} but no upgrade(state, "
                                                     f"from_version) for a state of version {version}")
            try:
                state = self.cloud.call(name, "upgrade", dict(state), version)
            except CloudError as exc:
                return refused(f"{exc.error_class}: {exc.code}", exc.message or "")
            if not isinstance(state, Mapping):
                return refused("Fatal: BadUpgrade", f"{name}.upgrade returned {type(state).__name__}, not a dict")
        return tf.UpgradeResourceState.Response(
            upgraded_state=tf.DynamicValue(json=json.dumps(dict(state), ensure_ascii=False).encode("utf-8")))


class ProjectHost:
    """The services of one project provider: ``buldoz.v1`` and tfplugin6."""

    def __init__(self, kind: str, entries: dict[str, dict[str, Any]], classes: Mapping[str, type] | None = None,
                 tmp: Path | None = None, secrets: SecretValues | None = None, root: Path | None = None,
                 code: Iterable[Path] = (), tags: RedactingStream | None = None):
        self.kind = kind
        self.entries = entries
        if tmp is None:
            tmp = Path(tempfile.mkdtemp(prefix=f"bdz-{kind}-"))
            atexit.register(shutil.rmtree, tmp, True)
        self.cloud = ProjectCloud(kind, classes or {}, _Entries(entries), tmp, secrets, root=root, code=code)
        self.servicer = ProjectExtension(kind, entries, self.cloud, tags)
        self.upgrades = ProjectUpgrades(self.cloud)

    def describe(self) -> Any:
        return self.servicer.Describe(None, None)

    def whoami(self) -> Any:
        """Static (19 § The worker): the worker holds no cloud identity."""
        from .gen.buldoz.v1 import extension_pb2 as pb

        return pb.WhoAmIResponse(principal=f"project:{self.kind}", identity={})

    def register(self, server: Any) -> None:
        from .gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
        from .gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

        pb_grpc.add_ExtensionServicer_to_server(self.servicer, server)
        tf_grpc.add_ProviderServicer_to_server(self.upgrades.servicer, server)


def worker_tmp(kind: str) -> Path:
    """The worker's own temp dir (19 § The worker: a per-run temp dir), the
    only place it writes by default: ``TMPDIR`` and ``tempfile`` point at it,
    removed at exit."""
    tmp = Path(tempfile.mkdtemp(prefix=f"bdz-{kind}-")).resolve()
    atexit.register(shutil.rmtree, tmp, True)
    os.environ["TMPDIR"] = str(tmp)
    tempfile.tempdir = str(tmp)
    return tmp


def _absolute_allow(allow: Mapping[str, Any], root: Path) -> dict[str, Any]:
    out = dict(allow or {})
    for key in ("read", "write"):
        if key in out:
            out[key] = [str((root / str(p)).resolve()) for p in out[key] or []]
    return out


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -P -m buldoz_provider.host <declaration.json>", file=sys.stderr)
        return 2
    declaration = load_declaration(argv[0])
    kind = declaration["kind"]
    from .builtins import BuiltinError, builtin

    try:
        found = builtin(declaration["project"])  # "buldoz:<name>": an SDK built-in (PP4)
    except BuiltinError as exc:
        print(f"buldoz_provider.host: {exc}", file=sys.stderr)
        return 2
    boundary = found.directory if found is not None else Path(declaration["project"])
    if found is None:
        root = Path(declaration.get("root") or boundary.parent)
    else:
        root = Path(declaration.get("root") or os.getcwd())
    allow = dict(declaration.get("allow") or {})
    if found is not None:
        allow.update(found.allow)  # what the built-in implies (bdz.Command: run = true)
    code = [Path(c) for c in declaration.get("code") or []]
    from .guard import ProviderImportOutsideBoundary, install_allowances, install_boundary

    # 19 § The worker / § Secrets: its own temp dir, its output redacted
    tmp = worker_tmp(kind)
    secrets = SecretValues()
    sys.stderr = RedactingStream(sys.stderr, secrets)
    # stdout carries the go-plugin handshake line: what the provider prints
    # while it loads goes to stderr (``serve`` points stdout there after it)
    handshake, sys.stdout = sys.stdout, sys.stderr
    socket_dir = os.environ.get("PLUGIN_UNIX_SOCKET_DIR") or str(tmp)
    # 19 § Import boundary and § Allowances, before any provider code runs
    install_boundary(kind, root=root, boundary=boundary, code=[str(c) for c in code],
                     label=declaration["project"] if found is not None else None)
    install_allowances(kind, _absolute_allow(allow, root), root=root, writable=[tmp, socket_dir])
    try:
        module = load_boundary(kind, boundary) if found is None else found.load()
    except ProviderImportOutsideBoundary as exc:
        print(f"buldoz_provider.host: {exc}", file=sys.stderr)
        return 2
    except PermissionError as exc:  # an allowance refused at import time
        print(f"buldoz_provider.host: importing {boundary}: {exc}", file=sys.stderr)
        return 2
    from .project import ProjectError, compile_entries

    types = collect_types(module)
    try:
        entries = compile_entries(types, kind)
    except ProjectError as exc:
        print(f"buldoz_provider.host: {exc}", file=sys.stderr)
        return 2
    if not entries:
        print(f"buldoz_provider.host: {declaration['project']} declares no project.Resource subclass",
              file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    tags = sys.stderr if declaration.get("action_tags") is True else None  # the engine folds the lines (19)
    host = ProjectHost(kind, entries, {f"{kind}:{cls.__name__}": cls for cls in types}, tmp=tmp, secrets=secrets,
                       root=root, code=code, tags=tags)
    from .goplugin import serve

    sys.stdout = handshake
    return serve(host.register, versions=(6,))


if __name__ == "__main__":
    sys.exit(main())
