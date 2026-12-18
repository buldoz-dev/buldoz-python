"""``buldoz.log``, as Pulumi's ``pulumi.log``: lines for the engine (06 ``log``)
with the caller's file and line. ``resource=`` is accepted and ignored."""

from __future__ import annotations

from typing import Any

__all__ = ["debug", "error", "info", "warn"]


def _log(level: str, message: str) -> None:
    from .origin import capture
    from .synth import runtime

    runtime.log(level, str(message), capture()[0])


def debug(msg: str, resource: Any = None, stream_id: Any = None, ephemeral: Any = None) -> None:
    _log("debug", msg)


def info(msg: str, resource: Any = None, stream_id: Any = None, ephemeral: Any = None) -> None:
    _log("info", msg)


def warn(msg: str, resource: Any = None, stream_id: Any = None, ephemeral: Any = None) -> None:
    _log("warning", msg)


def error(msg: str, resource: Any = None, stream_id: Any = None, ephemeral: Any = None) -> None:
    _log("error", msg)
