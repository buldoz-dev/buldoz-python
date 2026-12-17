"""Synth sandbox: a PEP 578 audit hook (docs/specs/m0/06-synth-rpc.md § Sandbox).

**This is a determinism guard, not a security boundary.** It turns the usual
accidental side effects of a program (network calls, subprocesses, writes to
the project tree) into an immediate ``PermissionError`` that names the
Buldoz way of doing it. Audit hooks cannot stop a determined program:
native extensions bypass them, and so does anything that reaches the C API
without going through an audited call. Running untrusted programs needs OS
isolation (Landlock + seccomp, or a microVM), a later milestone.

What it blocks once ``install()`` has run:

- network: ``socket.*`` (creation, connect, bind, name resolution, sendto,
  sendmsg), ``urllib.Request``, ``http.client.connect``, ``ftplib``, ``smtplib``
- processes: ``subprocess.Popen``, ``os.system``, ``os.exec*``, ``os.spawn*``,
  ``os.posix_spawn*``, ``os.fork``, ``os.forkpty``, ``os.kill``, ``pty.spawn``
- filesystem writes outside ``BULDOZ_SYNTH_TMP``: ``open`` with a writing
  mode or flags, ``os.remove``/``unlink``/``rename``/``replace``/``mkdir``/
  ``rmdir``/``truncate``/``chmod``/``chown``/``link``/``symlink``/``utime``,
  ``shutil`` copy/move/rmtree/archive operations
- native code: importing ``ctypes``/``_ctypes`` (CPython 3.13 raises no
  audit event for foreign calls such as ``ctypes.memmove``, so the module
  itself is refused); if it was imported before ``install()``,
  ``ctypes.dlopen``, ``ctypes.dlsym``, ``ctypes.call_function``,
  ``ctypes.addressof``, ``ctypes.string_at``/``wstring_at``, ``ctypes.cdata``
- tracing: ``sys.settrace``, ``sys.setprofile``
- ``webbrowser.open``
- ``sqlite3.connect`` to anything but an in-memory database or a file in
  ``BULDOZ_SYNTH_TMP`` (connecting creates the file)
- ``_posixsubprocess.fork_exec`` (what ``subprocess`` calls below its
  audited ``Popen``): replaced by a refusal in the loaded module and in
  ``subprocess``, and a fresh copy of the module cannot be created
- turning the sandbox off from Python: the hook keeps its tables and the
  functions it calls in its own default arguments (frozen copies), and
  refuses to let anyone read or replace those (``__defaults__``,
  ``__code__``…) or walk the garbage collector to reach them
  (``gc.get_referents``/``get_referrers``/``get_objects``).
  ``_BLOCKED_ALWAYS.clear()`` or changing ``_state`` after ``install()``
  changes nothing.

Reads stay allowed (programs read templates and files next to them), and so
does importing any module but ``ctypes``: only audited *actions* are refused.

The synth RPC channel uses ``os.read``/``os.write`` on an already-open file
descriptor, which raise no audit event, so it keeps working.
"""

from __future__ import annotations

import os
import sys
from typing import Any

__all__ = ["SANDBOX_MESSAGE_PREFIX", "install", "installed"]

SANDBOX_MESSAGE_PREFIX = "buldoz synth sandbox"

_NETWORK_HINT = (
    "network access is not allowed during synth. Use a lookup (lock-file backed) or a "
    "@data_source function, which the engine runs outside synth, so the result is pinned "
    "in buldoz.lock (06 § Sandbox)"
)
_PROCESS_HINT = (
    "starting processes is not allowed during synth. Compute in Python, or use a "
    "@data_source function, which the engine runs outside synth (06 § Sandbox)"
)
_WRITE_HINT = (
    "writing files outside the synth temp dir (BULDOZ_SYNTH_TMP) is not allowed during synth: "
    "a program must not change the project or the machine it runs on (06 § Sandbox)"
)
_NATIVE_HINT = "calling native code through ctypes is not allowed during synth (06 § Sandbox)"
_TRACE_HINT = "installing trace or profile functions is not allowed during synth (06 § Sandbox)"

_BLOCKED_ALWAYS: dict[str, str] = {
    "socket.__new__": _NETWORK_HINT,
    "socket.connect": _NETWORK_HINT,
    "socket.bind": _NETWORK_HINT,
    "socket.getaddrinfo": _NETWORK_HINT,
    "socket.gethostbyname": _NETWORK_HINT,
    "socket.gethostbyaddr": _NETWORK_HINT,
    "socket.getnameinfo": _NETWORK_HINT,
    "socket.sendto": _NETWORK_HINT,
    "socket.sendmsg": _NETWORK_HINT,
    "socket.sethostname": _NETWORK_HINT,
    "urllib.Request": _NETWORK_HINT,
    "http.client.connect": _NETWORK_HINT,
    "ftplib.connect": _NETWORK_HINT,
    "smtplib.connect": _NETWORK_HINT,
    "subprocess.Popen": _PROCESS_HINT,
    "os.system": _PROCESS_HINT,
    "os.exec": _PROCESS_HINT,
    "os.spawn": _PROCESS_HINT,
    "os.posix_spawn": _PROCESS_HINT,
    "os.fork": _PROCESS_HINT,
    "os.forkpty": _PROCESS_HINT,
    "os.kill": _PROCESS_HINT,
    "os.killpg": _PROCESS_HINT,
    "pty.spawn": _PROCESS_HINT,
    "webbrowser.open": _PROCESS_HINT,
    "ctypes.dlsym": _NATIVE_HINT,
    "ctypes.dlsym/handle": _NATIVE_HINT,
    "ctypes.call_function": _NATIVE_HINT,
    "ctypes.addressof": _NATIVE_HINT,
    "ctypes.string_at": _NATIVE_HINT,
    "ctypes.wstring_at": _NATIVE_HINT,
    "ctypes.cdata": _NATIVE_HINT,
    "ctypes.cdata/buffer": _NATIVE_HINT,
    "sys.settrace": _TRACE_HINT,
    "sys.setprofile": _TRACE_HINT,
}

# Events whose listed arguments are paths being written (index into args).
_WRITE_PATH_ARGS: dict[str, tuple[int, ...]] = {
    "os.remove": (0,),
    "os.rename": (0, 1),  # also os.replace
    "os.mkdir": (0,),
    "os.rmdir": (0,),
    "os.truncate": (0,),
    "os.chmod": (0,),
    "os.chown": (0,),
    "os.chflags": (0,),
    "os.lchflags": (0,),
    "os.link": (0, 1),
    "os.symlink": (1,),
    "os.utime": (0,),
    "os.setxattr": (0,),
    "os.removexattr": (0,),
    "shutil.copyfile": (1,),
    "shutil.copymode": (1,),
    "shutil.copystat": (1,),
    "shutil.copytree": (1,),
    "shutil.move": (0, 1),
    "shutil.rmtree": (0,),
    "shutil.chown": (0,),
    "shutil.make_archive": (0,),
    "shutil.unpack_archive": (1,),
}

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

_SQLITE_HINT = (
    "opening an SQLite database file is not allowed during synth (connecting creates it): use "
    "\":memory:\" or a file in BULDOZ_SYNTH_TMP (06 § Sandbox)"
)
_TAMPER_HINT = "the synth sandbox cannot be inspected or turned off (06 § Sandbox)"
# Reaching the hook's frozen tables through the garbage collector.
_GC_EVENTS = frozenset({"gc.get_referents", "gc.get_referrers", "gc.get_objects"})
# Modules whose fresh instances would give back what install() took away.
_NO_FRESH_MODULES = frozenset({"_posixsubprocess"})

_state: dict[str, Any] = {"installed": False, "tmp": None}


def installed() -> bool:
    return bool(_state["installed"])


def _make_hook(tmp: str | None, protected: list[Any]) -> Any:
    """The audit hook. Everything it reads is bound now, in its default
    arguments: immutable copies of the tables and the functions it calls, so
    nothing a program changes later (module globals, ``_BLOCKED_ALWAYS``,
    ``os.path.realpath``…) changes what it refuses. ``protected`` (filled by
    ``install``) lists the functions whose ``__defaults__``/``__code__`` may
    not be read or replaced."""
    import types

    def hook(event: str, args: tuple, *,
             _blocked: Any = types.MappingProxyType(dict(_BLOCKED_ALWAYS)),
             _write_args: Any = types.MappingProxyType(dict(_WRITE_PATH_ARGS)),
             _tmp: str | None = tmp, _protected: list[Any] = protected,
             _realpath: Any = os.path.realpath, _fsdecode: Any = os.fsdecode, _sep: str = os.sep,
             _write_flags: int = _WRITE_FLAGS, _modules: Any = sys.modules,
             _gc: frozenset[str] = _GC_EVENTS, _prefix: str = SANDBOX_MESSAGE_PREFIX,
             _hints: tuple[str, ...] = (_WRITE_HINT, _NATIVE_HINT, _SQLITE_HINT, _TAMPER_HINT),
             _PermissionError: type = PermissionError, _isinstance: Any = isinstance, _int: type = int,
             _str: type = str, _tuple: type = tuple, _any: Any = any, _len: Any = len,
             _getattr: Any = getattr) -> None:
        write_hint, native_hint, sqlite_hint, tamper_hint = _hints

        def deny(what: str, hint: str) -> BaseException:
            return _PermissionError(f"{_prefix}: {what} refused: {hint}")

        def inside_tmp(path: Any) -> bool:
            if _tmp is None:
                return False
            if _isinstance(path, _int):
                # An already-open descriptor (stdout, stderr, the RPC channel):
                # the write was decided when it was opened.
                return True
            try:
                real = _realpath(_fsdecode(path))
            except (TypeError, ValueError):
                return False
            return real == _tmp or real.startswith(_tmp + _sep)

        hint = _blocked.get(event)
        if hint is not None:
            raise deny(event, hint)
        if event == "open":
            path, mode, flags = (_tuple(args) + (None, None, None))[:3]
            if _isinstance(mode, _str):
                writing = _any(c in mode for c in "wax+")
            else:
                writing = _isinstance(flags, _int) and (flags & _write_flags) != 0
            if writing and not inside_tmp(path):
                raise deny(f"open({path!r}, {mode or flags!r})", write_hint)
            return
        indices = _write_args.get(event)
        if indices is not None:
            for i in indices:
                if i < _len(args) and not inside_tmp(args[i]):
                    raise deny(f"{event}({args[i]!r})", write_hint)
            return
        if event == "object.__getattr__" or event == "object.__setattr__":
            if args and _any(args[0] is f for f in _protected):
                raise deny(f"{event}({args[1]!r})", tamper_hint)
            return
        if event in _gc:
            raise deny(event, tamper_hint)
        if event == "import":
            name = args[0] if args else ""
            if name in ("ctypes", "_ctypes") or (_isinstance(name, _str) and name.startswith("ctypes.")):
                raise deny(f"import {name}", native_hint)
            return
        if event == "sqlite3.connect":
            database = args[0] if args else None
            if _isinstance(database, _str) and database in (":memory:", "") or inside_tmp(database):
                return
            raise deny(f"sqlite3.connect({database!r})", sqlite_hint)
        if event == "ctypes.dlopen":
            # `import ctypes` itself opens the running process (name None) to
            # build ctypes.pythonapi; the spec allows importing escape modules,
            # so that one call is let through. Anything later is refused.
            ctypes_module = _modules.get("ctypes")
            importing_ctypes = ctypes_module is not None and _getattr(ctypes_module, "pythonapi", None) is None
            if not (args and args[0] is None and importing_ctypes):
                raise deny(event, native_hint)

    return hook


def _refuse_fork_exec(protected: list[Any]) -> None:
    """``_posixsubprocess.fork_exec`` raises no audit event: ``subprocess``
    audits ``Popen`` above it. Replace it (in the module and in
    ``subprocess``, which keeps its own reference) by a refusal, and refuse
    creating a fresh instance of the module through the builtin loader."""
    import _imp
    import _posixsubprocess  # noqa: F401 - loaded now, so the neutered copy is the one imports find

    def fork_exec(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError(f"{SANDBOX_MESSAGE_PREFIX}: _posixsubprocess.fork_exec refused: {_PROCESS_HINT}")

    sys.modules["_posixsubprocess"].fork_exec = fork_exec
    subprocess_module = sys.modules.get("subprocess")
    if subprocess_module is not None and hasattr(subprocess_module, "_fork_exec"):
        subprocess_module._fork_exec = fork_exec

    # The module is builtin in some CPython builds (Debian) and an extension
    # module (lib-dynload .so) in others (python-build-standalone, used by uv
    # and CI): refuse both creation paths. The init symbol is named after the
    # last component of the spec name, so compare that (a spec renamed
    # "pkg._posixsubprocess" over a copied .so still yields the real module).
    message = f"{SANDBOX_MESSAGE_PREFIX}: a fresh _posixsubprocess refused: {_PROCESS_HINT}"

    def create_builtin(spec: Any, *, _create: Any = _imp.create_builtin, _no_fresh: frozenset[str] = _NO_FRESH_MODULES,
                       _getattr: Any = getattr, _str: type = str, _PermissionError: type = PermissionError,
                       _message: str = message) -> Any:
        if _str(_getattr(spec, "name", "")).rpartition(".")[2] in _no_fresh:
            raise _PermissionError(_message)
        return _create(spec)

    def create_dynamic(spec: Any, *args: Any, _create: Any = _imp.create_dynamic,
                       _no_fresh: frozenset[str] = _NO_FRESH_MODULES, _getattr: Any = getattr, _str: type = str,
                       _PermissionError: type = PermissionError, _message: str = message) -> Any:
        if _str(_getattr(spec, "name", "")).rpartition(".")[2] in _no_fresh:
            raise _PermissionError(_message)
        return _create(spec, *args)

    _imp.create_builtin = create_builtin
    _imp.create_dynamic = create_dynamic
    protected.extend((create_builtin, create_dynamic))


def install(tmp_dir: str | None = None) -> None:
    """Install the audit hook (irreversible for the life of the process).

    ``tmp_dir`` (default: ``BULDOZ_SYNTH_TMP``) is the only place where
    writes are allowed. Bytecode caching is turned off so importing the
    user's modules writes nothing into the project tree.
    """
    if _state["installed"]:
        return
    tmp = tmp_dir if tmp_dir is not None else os.environ.get("BULDOZ_SYNTH_TMP")
    _state["tmp"] = os.path.realpath(tmp) if tmp else None
    sys.dont_write_bytecode = True
    # the hook, and the Python functions it calls (their code must not be swapped)
    protected: list[Any] = [os.path.realpath, os.fsdecode]
    hook = _make_hook(_state["tmp"], protected)
    protected.append(hook)
    _refuse_fork_exec(protected)
    sys.addaudithook(hook)
    _state["installed"] = True
