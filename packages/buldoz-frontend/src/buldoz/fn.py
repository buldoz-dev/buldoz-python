"""The built-in ``buldoz`` functions (20 § The built-in provider)::

    import buldoz

    cidr = buldoz.fn.cidrsubnet("10.0.0.0/16", 8, 3)       # IR: {"$t": "fn", "fn": "buldoz::cidrsubnet@1", …}
    digest = buldoz.fn.sha256(buldoz.fn.jsonencode(doc))

Pure functions the engine evaluates at plan time (no process): base64,
JSON/YAML codecs (JCS-canonical encoders), hashes, HMAC, CIDR arithmetic,
time offsets and formats, Terraform templates. Their signatures come from
the engine's built-in bundle (``hello.registries.buldoz``); a call is lazy,
see ``buldoz._functions``.

``templatefile(path, **vars)`` is the one binding that is not its entry's
signature (20 § templatefile@1): it reads the file at synth and emits the
``buldoz::templatefile@1`` call over its **text**, so no path reaches the
IR, the plan or state::

    user_data = buldoz.fn.templatefile("templates/web.tftpl", port=8080, bucket=bucket.name)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _module() -> Any:
    from ._bundle import bundle
    from ._functions import function_module

    loaded = bundle("buldoz")
    module = _modules.get(id(loaded))
    if module is None:
        module = _modules[id(loaded)] = function_module("buldoz", "buldoz._fn_builtin", loaded)
    return module


_modules: dict[int, Any] = {}


def __getattr__(name: str) -> Any:
    if name.startswith("__"):
        raise AttributeError(name)
    return getattr(_module(), name)


def __dir__() -> list[str]:
    try:
        return dir(_module())
    except Exception:  # noqa: BLE001 - outside synth: no bundle to list
        return []


def templatefile(path: str | os.PathLike[str], vars: Mapping[str, Any] | None = None, /,  # noqa: A002
                 **kwargs: Any) -> Any:
    """Render the Terraform template file at ``path`` (relative to the
    program root) over the variables — a mapping, keyword arguments, or
    both (a name in neither is an error at plan, as in Terraform). The file
    is read now, as UTF-8 bytes (line ends kept); the result is a lazy
    ``Output[str]`` the engine renders at plan: a value known only at apply
    interpolated whole (``${bucket}``) stays a named part of the text, one
    used by a directive or an expression makes the whole result late-bound
    (20 § templatefile@1)."""
    from ._program import BuldozError, program_root
    from .origin import node_origin

    variables: dict[str, Any] = {}
    if vars is not None:
        if not isinstance(vars, Mapping):
            raise BuldozError(f"templatefile: vars must be a mapping of names to values, not {type(vars).__name__}",
                              node_origin(), code="fe.invalid_value")
        variables.update(vars)
    for name, value in kwargs.items():
        if name in variables:
            raise BuldozError(f"templatefile: variable {name!r} given twice", node_origin(), code="fe.invalid_value")
        variables[name] = value
    for name in variables:
        if not isinstance(name, str):
            raise BuldozError(f"templatefile: variable names are strings, not {name!r}", node_origin(),
                              code="fe.invalid_value")
    try:
        file = Path(os.fspath(path))
    except TypeError:
        raise BuldozError(f"templatefile: the path must be a string or a path known at synth, not "
                          f"{type(path).__name__}", node_origin(), code="fe.invalid_value") from None
    if not file.is_absolute():
        file = Path(program_root()) / file
    try:
        text = file.read_bytes().decode("utf-8")
    except OSError as exc:
        raise BuldozError(f"templatefile: cannot read {os.fspath(path)!r}: {exc.strerror or exc}", node_origin(),
                          code="fe.invalid_value") from None
    except UnicodeDecodeError as exc:
        raise BuldozError(f"templatefile: {os.fspath(path)!r} is not UTF-8 (byte {exc.start})", node_origin(),
                          code="fe.invalid_value") from None
    return _module().templatefile(text, variables)  # the bundle's buldoz::templatefile@1
