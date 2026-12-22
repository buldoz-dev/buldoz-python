"""The built-in ``buldoz`` functions (20 § The built-in provider)::

    import buldoz

    cidr = buldoz.fn.cidrsubnet("10.0.0.0/16", 8, 3)       # IR: {"$t": "fn", "fn": "buldoz::cidrsubnet@1", …}
    digest = buldoz.fn.sha256(buldoz.fn.jsonencode(doc))

Pure functions the engine evaluates at plan time (no process): base64,
JSON/YAML codecs (JCS-canonical encoders), hashes, HMAC, CIDR arithmetic,
time offsets and formats. Their signatures come from the engine's built-in
bundle (``hello.registries.buldoz``); a call is lazy, see ``buldoz._functions``.
"""

from __future__ import annotations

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
