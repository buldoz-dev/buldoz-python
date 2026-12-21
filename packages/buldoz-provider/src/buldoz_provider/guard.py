"""The project-provider worker's guards (19 § Allowances, § Import boundary;
PP3): an audit hook refusing what the provider's ``allow`` table does not
declare, and an import hook refusing project files outside the declared
boundary.

**Accident-proofing, not a security boundary** — as the synth sandbox
(``buldoz.synth.sandbox``, 06 § Sandbox): native extensions and anything
reaching the C API without an audited call bypass audit hooks. The Deno
worker (PP5) gets real enforcement from its permission flags.

Allowances (``install_allowances``), deny-all by default (19 § Decisions 2):

- ``run = true`` — starting processes (``subprocess``, ``os.system``,
  ``os.exec*``/``spawn*``/``posix_spawn*``, ``os.fork``, ``pty.spawn``…);
- ``net = [hosts]`` or ``true`` — sockets and name resolution; the hosts are
  **not** enforced in Python (the audit events see addresses late and in
  any form; Deno does enforce them): any declared ``net`` allows sockets;
- ``write = [paths]`` — writing under those paths besides the worker's temp
  dir (``open`` for writing, ``os.remove``/``rename``/``mkdir``…,
  ``shutil`` copies/moves/rmtree, ``sqlite3.connect`` to a file);
- ``read = [paths]`` and ``env = [names]`` — accepted, nothing to enforce in
  Python: reads stay allowed (the interpreter reads its standard library and
  site-packages; the import boundary is what pins the provider's code), and
  the environment is already the engine's allowlist plus ``pass_env``/``env``.

Each refusal is a ``PermissionError`` naming the provider, the action and the
``allow`` key that would permit it; raised inside an operation it reaches
the engine as that operation's ``Fatal`` error.

Import boundary (``install_boundary``): a ``sys.meta_path`` finder placed
first resolves each import through the other finders and refuses
(``ProviderImportOutsideBoundary``, an ``ImportError``) a module whose file
lies under the project root but outside the boundary and the ``code`` dirs —
before the module runs. The standard library, installed packages (anything
under ``sys.prefix``/``sys.base_prefix`` or a site directory, so a ``.venv``
inside the project passes) and the SDK pass. The project root is appended to
``sys.path`` so a ``code`` dir's modules import by their path under the root,
as in the program (``code = ["ops"]`` → ``import ops.seed``).
"""

from __future__ import annotations

import os
import site
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

__all__ = ["ProviderImportOutsideBoundary", "install_allowances", "install_boundary", "refusal"]

_SPEC = "19 § Allowances"

_NETWORK_EVENTS = frozenset({
    "socket.__new__", "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyaddr", "socket.getnameinfo", "socket.sendto", "socket.sendmsg", "urllib.Request",
    "http.client.connect", "ftplib.connect", "smtplib.connect",
})
_PROCESS_EVENTS = frozenset({
    "subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "os.forkpty",
    "pty.spawn", "webbrowser.open",
})
# Events whose listed arguments are paths being written (index into args), as
# the synth sandbox's table.
_WRITE_PATH_ARGS: dict[str, tuple[int, ...]] = {
    "os.remove": (0,), "os.rename": (0, 1), "os.mkdir": (0,), "os.rmdir": (0,), "os.truncate": (0,),
    "os.chmod": (0,), "os.chown": (0,), "os.chflags": (0,), "os.lchflags": (0,), "os.link": (0, 1),
    "os.symlink": (1,), "os.utime": (0,), "os.setxattr": (0,), "os.removexattr": (0,),
    "shutil.copyfile": (1,), "shutil.copymode": (1,), "shutil.copystat": (1,), "shutil.copytree": (1,),
    "shutil.move": (0, 1), "shutil.rmtree": (0,), "shutil.chown": (0,), "shutil.make_archive": (0,),
    "shutil.unpack_archive": (1,),
}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def refusal(kind: str, what: str, key: str) -> PermissionError:
    """The refusal of ``what`` for the provider ``kind``, naming the ``allow``
    key that permits it."""
    how = {
        "run": "starting processes needs `allow = { run = true }`",
        "net": "network access needs `allow.net` (`allow = { net = [\"host\", …] }` or `net = true`)",
        "write": "writing outside the worker's temp dir needs `allow.write` listing the path "
                 "(`allow = { write = [\"path\", …] }`)",
    }[key]
    return PermissionError(f"buldoz project provider {kind}: {what} refused: {how} on [providers] {kind} "
                           f"in buldoz.toml ({_SPEC})")


def _absolute(paths: Iterable[str], root: Path) -> tuple[str, ...]:
    return tuple(os.path.realpath(root / p) for p in paths)


def install_allowances(kind: str, allow: Mapping[str, Any], *, root: str | os.PathLike[str],
                       writable: Sequence[str | os.PathLike[str]]) -> None:
    """Install the allowance audit hook (irreversible for the process).

    ``allow`` is the declaration's table (paths relative to ``root`` or
    absolute); ``writable`` the directories the host itself writes to (the
    worker's temp dir, the plugin socket dir). Bytecode caching is turned off
    so imports write nothing into the project tree."""
    base = Path(root)
    allow_run = bool(allow.get("run"))
    allow_net = bool(allow.get("net"))
    # /dev/null too: subprocess opens it read-write for a DEVNULL stream (bdz.Command, PP4)
    places = (*_absolute((str(w) for w in writable), base), *_absolute(allow.get("write") or [], base),
              os.path.realpath(os.devnull))
    sys.dont_write_bytecode = True

    def writable(path: Any, *, _places: tuple[str, ...] = places, _realpath: Any = os.path.realpath,
                 _fsdecode: Any = os.fsdecode, _sep: str = os.sep) -> bool:
        if isinstance(path, int):
            return True  # an already-open descriptor: decided when it was opened
        try:
            real = _realpath(_fsdecode(path))
        except (TypeError, ValueError):
            return False
        return any(real == p or real.startswith(p + _sep) for p in _places)

    def hook(event: str, args: tuple, *, _kind: str = kind, _run: bool = allow_run, _net: bool = allow_net,
             _process: frozenset[str] = _PROCESS_EVENTS, _network: frozenset[str] = _NETWORK_EVENTS,
             _write_args: Mapping[str, tuple[int, ...]] = dict(_WRITE_PATH_ARGS), _write_flags: int = _WRITE_FLAGS,
             _refusal: Any = refusal, writable_path: Any = writable) -> None:
        if event in _process:
            if not _run:
                raise _refusal(_kind, event, "run")
            return
        if event in _network:
            if not _net:
                raise _refusal(_kind, event, "net")
            return
        if event == "open":
            path, mode, flags = (tuple(args) + (None, None, None))[:3]
            if isinstance(mode, str):
                writing = any(c in mode for c in "wax+")
            else:
                writing = isinstance(flags, int) and (flags & _write_flags) != 0
            if writing and path is not None and not writable_path(path):
                raise _refusal(_kind, f"open({path!r}, {mode or flags!r})", "write")
            return
        indices = _write_args.get(event)
        if indices is not None:
            for i in indices:
                if i < len(args) and not writable_path(args[i]):
                    raise _refusal(_kind, f"{event}({args[i]!r})", "write")
            return
        if event == "sqlite3.connect":
            database = args[0] if args else None
            if isinstance(database, str) and database in (":memory:", "") or writable_path(database):
                return
            raise _refusal(_kind, f"sqlite3.connect({database!r})", "write")

    sys.addaudithook(hook)


# --------------------------------------------------------------------------- import boundary


class ProviderImportOutsideBoundary(ImportError):
    """19 § Import boundary: a provider module imported a project file outside
    the declared boundary (and its ``code`` dirs)."""


def _under(path: str, bases: Iterable[str]) -> bool:
    return any(path == b or path.startswith(b.rstrip(os.sep) + os.sep) for b in bases)


class _BoundaryFinder:
    """The ``sys.meta_path`` finder of ``install_boundary``."""

    def __init__(self, kind: str, root: Path, allowed: Sequence[Path], declared: Mapping[str, str],
                 label: str | None = None):
        self.kind = kind
        self.label = label  # an SDK built-in ("buldoz:command"): its code is not the project's to move
        self.root = os.path.realpath(root)
        self.allowed = tuple(os.path.realpath(p) for p in allowed)
        self.declared = dict(declared)  # absolute dir -> as declared (for the message)
        installed = {sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix}
        try:
            installed.update(site.getsitepackages())
        except AttributeError:  # pragma: no cover - some virtualenv builds
            pass
        installed.add(site.getusersitepackages())
        self.installed = tuple(os.path.realpath(p) for p in installed if p)

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> Any:
        spec = None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None:
                break
        if spec is None or not spec.has_location or not spec.origin:
            return spec
        origin = os.path.realpath(spec.origin)
        if (_under(origin, (self.root,)) and not _under(origin, self.allowed)
                and not _under(origin, self.installed)):
            raise ProviderImportOutsideBoundary(self._message(name, origin), name=name, path=origin)
        return spec

    def _message(self, name: str, origin: str) -> str:
        importer = _importer()
        rel = os.path.relpath(origin, self.root)
        where = os.path.relpath(importer, self.root) if importer and _under(importer, (self.root,)) else importer
        directory = os.path.relpath(os.path.dirname(origin), self.root)
        if self.label is not None:
            return (f"project provider {self.kind} ({self.label}): {where or 'the provider'} imports {name} "
                    f"({rel}), a project file outside its `code` dirs: ProviderImportOutsideBoundary — the "
                    f"fingerprint covers those only. List its directory in `code` (code = [\"{directory}\"]) "
                    f"on [providers] {self.kind} (19 § Import boundary)")
        boundary = self.declared.get(self.allowed[0], self.allowed[0]) if self.allowed else "?"
        return (f"project provider {self.kind}: {where or 'the provider'} imports {name} ({rel}), a project file "
                f"outside its boundary ({boundary}): ProviderImportOutsideBoundary — the fingerprint covers the "
                f"boundary only. Move it into {boundary}, or list its directory in `code` "
                f"(code = [\"{directory}\"]) on [providers] {self.kind} (19 § Import boundary)")


def _importer() -> str | None:
    """The file of the innermost frame that is not the import machinery nor
    this module: the module doing the import."""
    frame = sys._getframe(2)
    here = os.path.realpath(__file__)
    while frame is not None:
        filename = frame.f_code.co_filename
        if not (filename.startswith("<frozen importlib") or os.path.realpath(filename) == here
                or filename.endswith(os.path.join("importlib", "__init__.py"))):
            return os.path.realpath(filename)
        frame = frame.f_back
    return None


def install_boundary(kind: str, *, root: str | os.PathLike[str], boundary: str | os.PathLike[str],
                     code: Sequence[str | os.PathLike[str]] = (), label: str | None = None) -> None:
    """Refuse imports of project files outside ``boundary`` and the ``code``
    dirs (module docstring); append the project root to ``sys.path`` so the
    ``code`` dirs' modules import by their path under the root. ``label``
    names an SDK built-in (``buldoz:command``), whose boundary is its own
    package: a refusal then points at ``code`` only."""
    base = Path(root)
    allowed = [Path(boundary), *(Path(c) for c in code)]
    declared = {os.path.realpath(p): os.path.relpath(os.path.realpath(p), os.path.realpath(base))
                for p in allowed}
    sys.meta_path.insert(0, _BoundaryFinder(kind, base, allowed, declared, label))
    if str(base) not in sys.path:
        sys.path.append(str(base))
