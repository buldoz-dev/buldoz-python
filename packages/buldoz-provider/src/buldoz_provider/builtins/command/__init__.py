"""``bdz.Command``, the first SDK built-in project provider (19 § bdz.Command; PP4).

Declared as ``cmd = { project = "buldoz:command", code = ["ops"] }``; the
program uses ``buldoz.command.Command`` (the front-end wrapper). One type,
``<kind>:Command``, **not observable** (no ``read``: no drift, no refresh, no
rebuild from the cloud, 19 § Not observable resources):

- ``create`` (required), ``update``, ``delete``: an argv list (executed
  directly, no shell), a string (run with ``interpreter``, default
  ``/bin/sh -c``), or ``{"call": "module:function"}`` — a function in a
  module under a ``code`` dir, imported and called in the worker with a
  ``Call`` (``op``, ``environment``, ``dir``, ``prior``, ``log``, ``tmp``,
  ``deadline``); it returns ``None`` or the text taken as its stdout.
- ``update`` runs on an update; without it the front-end makes every input
  replace (``lifecycle.replace_on_paths``), so an update is never planned
  (one that comes anyway records the inputs and runs nothing).
- ``delete`` runs on a delete — taken from ``prior`` (the row's last applied
  inputs), so it runs after the node left the program; absent: delete is
  state-only. It MUST be idempotent (an interrupted delete is run again).
  A ``secret`` ref in ``environment`` reaches it: the engine resolves the
  row's refs again at delete time (19 § Secrets, decided 12-23); a value
  the engine cannot give back (one derived from a secret, a sensitive
  literal the program no longer declares) fails the delete, naming it.
- ``environment``: added to the worker's environment (the engine's
  allowlist plus the entry's ``pass_env``/``env``; the go-plugin and
  ``BULDOZ_*`` variables removed). ``dir``: the working directory, relative
  to the project root (default the root), never outside it.
- Outputs: ``id`` (random, the identifier), ``stdout`` and ``stderr`` as
  ``sha256:<hex>`` digests of the bytes printed — never the text. The text
  goes to the worker's log, line by line (the engine shows it with ``-v``,
  redacted); a stream listed in ``secret_outputs`` (the wrapper sets it from
  ``additional_secret_outputs``) is not shown at all.
- A non-zero exit is ``Fatal`` (never retried), with the exit code and the
  stderr tail; the action's deadline (``lifecycle.timeouts``, default
  ``PT10M`` per op from the entry) kills the process group — ``Fatal`` too:
  the engine must not run a command again on its own. A callable runs in
  the worker's thread: its deadline is not enforced (the engine's RPC
  timeout ends the wait).

The worker holds ``allow.run`` (implied by the built-in); a callable is
under the worker's other allowances (writes outside its temp dir need
``allow.write``, sockets ``allow.net``).
"""

from __future__ import annotations

import atexit
import hashlib
import importlib
import importlib.util
import json
import os
import shlex
import signal
import subprocess
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from buldoz_provider import project

__all__ = ["Call", "Command", "DEFAULT_INTERPRETER", "digest"]

DEFAULT_INTERPRETER = ("/bin/sh", "-c")
# Lines of stderr quoted in the error of a failed command.
_STDERR_TAIL = 20
# Worker variables a command does not inherit: the go-plugin handshake and
# the engine's own (BULDOZ_<KIND>_REGISTRY).
_DROPPED_ENV = ("PLUGIN_", "BULDOZ_")
_STREAMS = ("stdout", "stderr")
_LABEL_MAX = 60

_running: set[subprocess.Popen] = set()
_running_lock = threading.Lock()


def _kill_running() -> None:
    """At the worker's exit, the commands still running go with it."""
    with _running_lock:
        procs = list(_running)
    for proc in procs:
        _kill(proc)


atexit.register(_kill_running)


def digest(data: bytes) -> str:
    """What the row keeps of a stream: ``sha256:<hex>`` of its bytes."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Call:
    """What a callable command receives: the operation (``create``,
    ``update``, ``delete``), the ``environment`` given (values as text), the
    working ``dir``, the ``prior`` inputs (update, delete; ``None`` on
    create), the worker's ``log`` and ``tmp`` dir, the action's ``deadline``."""

    __slots__ = ("deadline", "dir", "environment", "log", "op", "prior", "tmp")

    def __init__(self, *, op: str, environment: dict[str, str], dir: Path, prior: dict[str, Any] | None,  # noqa: A002
                 log: Any, tmp: Any, deadline: datetime | None):
        self.op, self.environment, self.dir, self.prior = op, environment, dir, prior
        self.log, self.tmp, self.deadline = log, tmp, deadline

    def __repr__(self) -> str:
        return f"Call(op={self.op!r}, dir={str(self.dir)!r})"


class Command(project.Resource):
    """Runs a command at create, update and delete; not observable (bdz.Command, 19)."""

    # 19 § bdz.Command: the action's deadline when the node sets none
    timeouts = {"create": "PT10M", "update": "PT10M", "delete": "PT10M"}

    create_command: project.Input[Any] = project.input(
        name="create", doc="argv list (no shell), string (run with interpreter) or {call: 'module:function'}")
    update_command: project.Input[Any] = project.input(
        name="update", required=False, doc="run on an update; absent: any change replaces")
    delete_command: project.Input[Any] = project.input(
        name="delete", required=False, doc="run on delete (from the row: also once the node left the program)")
    environment: project.Input[dict] = project.input(required=False, doc="variables added to the command's")
    dir: project.Input[str] = project.input(required=False, doc="working directory under the project root")
    interpreter: project.Input[list] = project.input(required=False, doc="runs the string form (default sh -c)")
    secret_outputs: project.Input[list] = project.input(
        required=False, doc="streams not shown (set from additional_secret_outputs)")
    id: project.Output[str] = project.output(identifier=True, doc="random identifier of this command")
    stdout: project.Output[str] = project.output(doc="sha256 digest of the bytes printed on stdout")
    stderr: project.Output[str] = project.output(doc="sha256 digest of the bytes printed on stderr")

    # a replace runs the delete command, then the create command (the entry's cbd_default)
    create_before_destroy = False

    def create(self, desired: dict[str, Any], ctx: Any) -> dict[str, Any]:
        out, err = _run("create", desired.get("create"), desired, None, ctx)
        return {"id": uuid.uuid4().hex, **_outputs(out, err, desired)}

    def update(self, identifier: Any, desired: dict[str, Any], prior: dict[str, Any], ctx: Any) -> Any:
        command = desired.get("update")
        if command is None:
            ctx.log.warning("update without an update command: the inputs are recorded, nothing runs "
                            "(buldoz.command.Command plans every change as a replace)")
            return None
        out, err = _run("update", command, desired, prior, ctx)
        return _outputs(out, err, desired)

    def delete(self, identifier: Any, prior: dict[str, Any], ctx: Any) -> None:
        command = prior.get("delete")
        if command is None:
            return  # state-only
        _run("delete", command, prior, prior, ctx)


def _outputs(out: bytes, err: bytes, inputs: dict[str, Any]) -> dict[str, Any]:
    """The digests; a stream listed in ``secret_outputs`` marked sensitive
    (the engine then seals it, 15 § Storage classes: generated)."""
    hidden = set(inputs.get("secret_outputs") or [])
    values = {"stdout": digest(out), "stderr": digest(err)}
    return {k: project.Secret(v) if k in hidden else v for k, v in values.items()}


# --------------------------------------------------------------------------- running


def _label(command: Any) -> str:
    """A short form of the command for log lines and errors."""
    if isinstance(command, dict):
        text = f"call {command.get('call')}"
    elif isinstance(command, list):
        text = shlex.join(str(a) for a in command)
    else:
        text = str(command).strip().splitlines()[0] if str(command).strip() else ""
    return text if len(text) <= _LABEL_MAX else text[:_LABEL_MAX - 1] + "…"


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _environment(op: str, given: Any) -> dict[str, str]:
    """The declared variables as text. A delete's ``prior`` carries the row's
    secret refs resolved again by the engine (19 § Secrets); a sensitive
    value still a marker is one the engine could not give back."""
    if given is None:
        return {}
    if not isinstance(given, dict):
        raise project.Invalid(f"environment must be a map of names to values, not {type(given).__name__}")
    values = {}
    for name, value in sorted(given.items()):
        if isinstance(value, dict) and "$t" in value:
            raise project.Fatal(
                f"{op}: environment {name} is a sensitive value the engine could not give back (only secret "
                "refs are resolved again for a delete: a value derived from a secret, or a sensitive literal "
                "the program no longer declares, is kept in the row only as its HMAC; 19 § Secrets)",
                code="SecretUnavailable")
        values[str(name)] = _text(value)
    return values


def _workdir(given: Any, ctx: Any) -> Path:
    root = Path(ctx.root or os.getcwd()).resolve()
    if given is None:
        return root
    if not isinstance(given, str) or Path(given).is_absolute():
        raise project.Invalid(f"dir {given!r} is a directory relative to the project root")
    where = (root / given).resolve()
    if not where.is_relative_to(root):
        raise project.Invalid(f"dir {given!r} is outside the project root")
    if not where.is_dir():
        raise project.Invalid(f"dir {given!r} is not a directory under the project root")
    return where


def _remaining(deadline: datetime | None) -> float | None:
    if deadline is None:
        return None
    return max((deadline - datetime.now(UTC)).total_seconds(), 0.0)


def _argv(op: str, command: Any, inputs: dict[str, Any]) -> list[str]:
    if isinstance(command, str):
        interpreter = inputs.get("interpreter")
        if interpreter is None:
            interpreter = list(DEFAULT_INTERPRETER)
        if not isinstance(interpreter, list) or not interpreter or not all(isinstance(a, str) for a in interpreter):
            raise project.Invalid("interpreter is a non-empty list of strings (default [\"/bin/sh\", \"-c\"])")
        return [*interpreter, command]
    if isinstance(command, list) and command and all(
            isinstance(a, (str, int, float)) and not isinstance(a, bool) for a in command):
        return [str(a) for a in command]
    raise project.Invalid(f"the {op} command is an argv list of strings, a string (run with the interpreter) "
                          f"or {{\"call\": \"module:function\"}}, not {json.dumps(command)[:80]}")


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # its own session: the shell and what it started
    except (ProcessLookupError, PermissionError):
        pass


def _show(op: str, label: str, streams: dict[str, bytes], hidden: set[str], ctx: Any) -> None:
    """The command's output in the worker's log (the engine's ``-v`` lines)."""
    for name in _STREAMS:
        data = streams.get(name, b"")
        if not data:
            continue
        if name in hidden:
            ctx.log.info("%s `%s` %s: <redacted> (%d bytes, sensitive)", op, label, name, len(data))
            continue
        for line in data.decode("utf-8", "replace").splitlines():
            ctx.log.info("%s `%s` %s: %s", op, label, name, line)


def _run(op: str, command: Any, inputs: dict[str, Any], prior: dict[str, Any] | None, ctx: Any) -> tuple[bytes, bytes]:
    """Run one command; ``(stdout, stderr)`` bytes."""
    if command is None:
        raise project.Invalid(f"no {op} command")
    label = _label(command)
    environment = _environment(op, inputs.get("environment"))
    cwd = _workdir(inputs.get("dir"), ctx)
    hidden = {s for s in inputs.get("secret_outputs") or [] if s in _STREAMS}
    if isinstance(command, dict):
        if set(command) != {"call"} or not isinstance(command["call"], str):
            raise project.Invalid(f"the {op} command {json.dumps(command)[:80]}: a callable is "
                                  "{\"call\": \"module:function\"}")
        out = _call(op, command["call"], environment, cwd, prior, ctx)
        _show(op, label, {"stdout": out}, hidden, ctx)
        return out, b""

    argv = _argv(op, command, inputs)
    env = {k: v for k, v in os.environ.items() if not k.startswith(_DROPPED_ENV)}
    env.update(environment)
    timeout = _remaining(ctx.deadline)
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        raise project.Fatal(f"{op} `{label}` did not start: {exc}", code="CommandNotStarted") from None
    with _running_lock:
        _running.add(proc)
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(proc)
            out, err = proc.communicate()
            _show(op, label, {"stdout": out, "stderr": err}, hidden, ctx)
            raise project.Fatal(f"{op} `{label}` was killed at the action's deadline (lifecycle.timeouts, "
                                f"default PT10M); not run again by the engine", code="DeadlineExceeded") from None
    finally:
        with _running_lock:
            _running.discard(proc)
    _show(op, label, {"stdout": out, "stderr": err}, hidden, ctx)
    if proc.returncode != 0:
        if "stderr" in hidden:
            tail = "<redacted>"
        else:
            lines = err.decode("utf-8", "replace").rstrip().splitlines()[-_STDERR_TAIL:]
            tail = "\n".join(lines) if lines else "(empty)"
        status = (f"was killed by signal {-proc.returncode}" if proc.returncode < 0
                  else f"exited with {proc.returncode}")
        raise project.Fatal(f"{op} `{label}` {status}; stderr (last lines):\n{tail}", code="CommandFailed")
    return out, err


def _under(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


def _call(op: str, ref: str, environment: dict[str, str], cwd: Path, prior: dict[str, Any] | None,
          ctx: Any) -> bytes:
    """Import ``module:function`` — a module under a ``code`` dir (19 §
    Import boundary: fingerprinted, the boundary checked) — and call it."""
    module_name, sep, qualname = ref.partition(":")
    if not sep or not module_name or not qualname:
        raise project.Invalid(f"callable {ref!r}: write it as \"module:function\"")
    code = [os.path.realpath(c) for c in ctx.code]
    try:
        spec = importlib.util.find_spec(module_name)
    except ImportError as exc:  # ProviderImportOutsideBoundary among them: a project file outside the code dirs
        raise project.Fatal(f"callable {ref}: {exc}", code="CallableRefused") from None
    origin = os.path.realpath(spec.origin) if spec is not None and spec.origin else None
    if origin is None or not any(_under(origin, c) for c in code):
        where = origin or "not found"
        raise project.Fatal(f"callable {ref}: its module ({where}) is not under a `code` dir of this provider "
                            "(a callable's code is fingerprinted with them: list its directory in "
                            "code = [...], 19 § bdz.Command)", code="CallableOutsideCode")
    module = importlib.import_module(module_name)
    target: Any = module
    for part in qualname.split("."):
        target = getattr(target, part, None)
        if target is None:
            raise project.Fatal(f"callable {ref}: {module_name} has no {qualname}", code="CallableNotFound")
    if not callable(target):
        raise project.Fatal(f"callable {ref} is not callable", code="CallableNotFound")
    result = target(Call(op=op, environment=dict(environment), dir=cwd, prior=prior, log=ctx.log, tmp=ctx.tmp,
                         deadline=ctx.deadline))
    if result is None:
        return b""
    if isinstance(result, bytes):
        return result
    if isinstance(result, str):
        return result.encode("utf-8")
    raise project.Fatal(f"callable {ref} returned {type(result).__name__}: return None or the text of its "
                        "output", code="CallableResult")
