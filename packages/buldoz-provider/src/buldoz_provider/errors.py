"""The error a cloud operation fails with (``extension`` § cloud operation API)."""

from __future__ import annotations

from typing import Any

__all__ = ["CloudError"]


class CloudError(Exception):
    """A failed cloud operation: a 05 taxonomy ``error_class`` (``Transient``,
    ``Throttled``, ``NotFound``…), the cloud's own ``code`` and ``message``,
    and ``retry_after`` (seconds) when the cloud said when to retry. ``error``
    is the wire form ``{class, code, message, retry_after}``."""

    def __init__(self, error: dict[str, Any]):
        super().__init__(f"{error.get('class')}/{error.get('code')}: {error.get('message')}")
        self.error_class = error.get("class")
        self.code = error.get("code")
        self.message = error.get("message")
        self.retry_after = error.get("retry_after")
        self.raw = error
