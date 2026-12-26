"""Progress of an ``ObserveBatch`` request (05 § observe, silence timeout;
decided, Antoine 12-26).

A provider declaring ``capabilities.observe_progress`` tells the engine it
sends ``Progress`` at least once per page or listing step of a request: the
engine then ends the stream only once its call timeout passes without any
message, not on total time (a Cloud Control listing of a large type is slow
but moving).

The SDK's ``Extension.ObserveBatch`` reports a step after every call of the
cloud operation API (``CloudSession.cloud``). Cloud code that makes several
calls inside one operation (pages of a paginator, a read per listed object)
calls ``step()`` after each of them; outside an ``ObserveBatch`` request it
does nothing. The reporter is a context variable: work handed to other
threads reports only when run in a copy of the caller's context
(``contextvars.copy_context().run``, one copy per task).

    from buldoz_provider import progress

    for page in paginator.paginate(**params):
        progress.step()
        ...
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from contextvars import ContextVar

__all__ = ["Stopped", "reporting", "step"]

_report: ContextVar[Callable[[], None] | None] = ContextVar("buldoz_observe_progress", default=None)


class Stopped(Exception):  # noqa: N818 - not an error: the engine is gone
    """Raised by ``step()`` once the engine has ended the stream (it cancelled
    it, or its silence timeout passed): the request's work is abandoned."""


def step() -> None:
    """One page or listing step of the running ``ObserveBatch`` request was read."""
    report = _report.get()
    if report is not None:
        report()


@contextlib.contextmanager
def reporting(report: Callable[[], None]) -> Iterator[None]:
    """``step()`` calls ``report`` in this context (the SDK's ``ObserveBatch``)."""
    token = _report.set(report)
    try:
        yield
    finally:
        _report.reset(token)
