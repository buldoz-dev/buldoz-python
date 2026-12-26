"""Contract kit: what every provider serving ``buldoz.v1.Extension`` must
satisfy (CF-02, docs/specs/m0/07-conformance.md § G; operations in 05).

The kit talks to the provider only over gRPC. Everything provider-specific
(backend config, sample resources, how to inject a failure) comes from a
``Driver``: the fake provider's driver injects faults through the fake
cloud daemon; an AWS driver (M2) will use real API conditions instead.

Usage: ``for check in CHECKS: check(Kit(channel, driver))``; each check
raises ``ContractViolation`` with a precise message on failure.

Eventual consistency: a provider whose lists lag a write (AWS: SQS
``ListQueues`` right after ``CreateQueue``, M4 night of 12-16) declares how
long in its driver's ``lag_s``; the checks that search for an object just
created (by owner tags, ``ListResource``) then ask again for that long before
concluding. Reads by identifier are never waited for.

Throttling: the kit calls the provider as the engine does, so a throttled
answer (extension: an ``Error`` of class ``THROTTLED``, a ``Partial`` observe
page; plain: an error diagnostic the engine classifies as throttling) is asked
again after its ``retry_after`` (else a growing pause) for up to
``THROTTLE_BUDGET_S`` (05 § Error taxonomy; real AWS throttled the kit's SQS
calls, M4 night of 12-17), except a plain ``ApplyResourceChange`` (no client
token: asked again, a create may happen twice). The checks of injected error
classes see every answer as it comes (``as_is()``).

Transient: a ``Transient`` answer (extension: an ``Error`` or ``Partial``
page of class ``TRANSIENT``; plain: an error diagnostic whose summary is
``"Transient: <code>"``, as the SDK writes it) is sent again too, as the
engine's executor does (05 § Error taxonomy: 5xx, timeouts, connection reset;
real AWS: an IAM ``ConnectTimeout``, night of 12-18), at most
``TRANSIENT_RETRIES`` times, with the same pauses and within the same budget,
the request unchanged (same client token). Only where a resend cannot make a
second object (05 § Executor details):

- every read (describe, whoami, observe, identify, import, poll; plain:
  schemas, validate, plan, read, list, data sources) and an extension
  ``UPDATE`` / ``DELETE`` (put-style; a delete sent again after its first
  answer was lost may answer ``NOT_FOUND``, returned as it is);
- an extension ``CREATE`` only when the driver's optional
  ``registry_entry(type_name)`` says how its objects are found again: a
  ``client_token`` type (the provider dedupes the token) is sent again; a
  type the cloud refuses twice (natural key, derived identity) or whose
  objects carry the markers from their create (``tag_on_create``) is sent
  again after a lookup (``Identify`` recover by markers, client token and
  desired, the driver's ``lag_s`` waited for) found nothing. An object the
  lookup finds, or the error names (``identifier``), is not created again: the
  answer is returned and the object deleted by ``cleanup()``. Other types
  (create-then-tag with no client token, natural key or derived identity:
  simulation finding F5) and drivers without the hook: returned as it is;
- never a plain ``ApplyResourceChange`` (no client token, and a plain
  Terraform tool does not either: plain providers retry inside — the SDK's
  plain surface does, ``buldoz_provider.plain`` § Retries inside — and
  ``plain_check_fault_diagnostics`` expects a create throttled once to succeed).

Cleanup: every check deletes what it created, pass or fail (``finally``):
each kit records the objects its creates made (``apply``) and forgets those
its deletes removed; ``cleanup()`` deletes the rest, newest first. A delete
that fails there is a ``KitCleanupWarning``, not a failed check: the objects
carry the driver's ownership markers, so a sweep finds them (buldoz-aws
nightly). Each check's stacks are its own (``_stack``: a fixed stack such as
``kit-import``, reused night after night on a real account, made conflicts no
rebuild resolves).

Plain mode (05 § Operation mapping, fallback column): ``PLAIN_CHECKS`` with
``PlainKit`` exercise the tfplugin6 surface every Terraform provider serves,
as a plain Terraform tool would use it. The driver then also implements
``PlainDriver``. ``PlainKit(..., encoding="msgpack")`` sends cty msgpack
values like Terraform does (real cty unknowns in plans); the default
``"json"`` uses plain JSON values (unknowns listed in ``planned_private``).
``PlainKit(..., protocol=5)`` drives a tfplugin5 provider through
``tfplugin5.V5Channel`` (most Terraform providers serve protocol 5 only).

Functions (20 § Purity contract and kit checks): ``check_functions`` and
``plain_check_functions`` run against a provider declaring functions, from
the driver's ``function_entries()`` / ``function_vectors()`` /
``function_refusals()`` and, for the cross-process and before-configure
parts, its ``fresh_channel()``: the declarations agree with the bundle's
entries (hashes; plain: signatures), every result is the same on a second
call and on a fresh process, and refusals are deterministic ``Invalid``
errors (plain: ``FunctionError``s).

What the plain checks assume holds for any Terraform provider, not only for
a buldoz.v1 provider's tfplugin6 surface (found driving hashicorp/aws,
buldoz-aws tf-aws step 6): identity schemas are optional (tfplugin 5.10), so
``plain_check_schema`` requires one for the driver's sample types, and for
every type unless the driver sets ``identity_schemas = "samples"``; a
provider whose configuration attributes are all optional accepts any
configuration, so the refusal step of ``plain_check_configure`` sends the
driver's ``invalid_provider_config()`` and is skipped without the hook; an
identity's attributes need not be resource attributes (``account_id``), so
``plain_check_lifecycle`` takes it from the create's ``new_identity``; an
importer may answer the identity alone (SDKv2 passthrough), so the import is
compared after the ``ReadResource`` Terraform sends next; a list schema need
not have ``tags``, so the list step uses the driver's ``list_config(type_name,
tags)`` (the object looked for among what it lists) and is skipped when the
list schema has no ``tags`` and the driver no hook.
"""

from __future__ import annotations

import contextlib
import functools
import json
import re
import time
import uuid
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import cty
from .gen.buldoz.v1 import extension_pb2 as pb
from .gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from .gen.tfplugin6 import tfplugin6_pb2 as tf
from .gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

__all__ = ["CHECKS", "PLAIN_CHECKS", "CheckSkipped", "ContractViolation", "Driver", "Kit", "KitCleanupWarning", "PlainDriver",
           "PlainKit", "Sample", "check_functions", "plain_check_functions"]

HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
TAXONOMY = {
    "Transient": "TRANSIENT", "Throttled": "THROTTLED", "AlreadyExists": "ALREADY_EXISTS",
    "PreconditionFailed": "PRECONDITION_FAILED", "DependencyViolation": "DEPENDENCY_VIOLATION",
    "OperationInProgress": "OPERATION_IN_PROGRESS", "NotFound": "NOT_FOUND", "Invalid": "INVALID",
    "Forbidden": "FORBIDDEN", "QuotaExceeded": "QUOTA_EXCEEDED", "Fatal": "FATAL",
}


THROTTLE_BUDGET_S = 60.0  # how long one call is asked again while the provider throttles (or fails Transient)
TRANSIENT_RETRIES = 3  # how many times one call answered Transient is sent again (4 sends in all)
# throttling diagnostics, as the engine's default plain-provider table classifies them (05 § Errors in fallback)
_THROTTLED_DIAGNOSTIC = re.compile(r"(?i)throttl|rate exceeded|too many requests|RequestLimitExceeded|SlowDown")
# transient diagnostics: the SDK's "<class>: <code>" summary (plain.py), as provider overlays classify it
_TRANSIENT_DIAGNOSTIC = re.compile(r"^Transient:")


class ContractViolation(AssertionError):
    pass


class CheckSkipped(Exception):
    """The check needs a sample role the driver declares it cannot serve
    (``Driver.roles``): a project provider has no late tag, derived identity
    or long-running operation (19 § Conformance). Never raised for a driver
    without ``roles``: every role is then required."""


class KitCleanupWarning(UserWarning):
    """A check could not delete an object it created (its markers stay: a sweep finds it)."""


def _stack(name: str) -> str:
    """A stack of this check alone: ``name`` + a random suffix."""
    return f"{name}-{uuid.uuid4().hex[:6]}"


def _cleaning(check: Callable[[Any], None]) -> Callable[[Any], None]:
    """``check``, then ``kit.cleanup()`` whatever happened."""
    @functools.wraps(check)
    def run(kit: Any) -> None:
        try:
            check(kit)
        finally:
            kit.cleanup()

    return run


def require(condition: Any, message: str) -> None:
    if not condition:
        raise ContractViolation(message)


def _error_of(message: Any) -> Any:
    """Extension answer: its ``Error`` (an observe page's ``Partial`` one too), else None."""
    if "result" in message.DESCRIPTOR.oneofs_by_name:
        kind = message.WhichOneof("result")
        if kind == "error":
            return message.error
        if kind == "partial":  # an observe page that failed
            return message.partial.error
    elif "error" in message.DESCRIPTOR.fields_by_name and message.HasField("error"):
        return message.error
    return None


def _retryable_error(message: Any) -> tuple[str, float] | None:
    """Extension answer: ``("Throttled" | "Transient", retry_after)`` (0.0 when
    the error gives none) for an error of those classes, else None."""
    error = _error_of(message)
    cls = {pb.Error.THROTTLED: "Throttled", pb.Error.TRANSIENT: "Transient"}.get(
        getattr(error, "class") if error is not None else None)
    if cls is None:
        return None
    return cls, error.retry_after.ToTimedelta().total_seconds() if error.HasField("retry_after") else 0.0


def _retryable_diagnostic(message: Any) -> tuple[str, float] | None:
    """Plain answer: ``("Throttled" | "Transient", 0.0)`` when an error diagnostic
    is a throttling or a transient one (tfplugin6 carries no retry_after), else None."""
    for name in ("diagnostics", "diagnostic"):
        if name in message.DESCRIPTOR.fields_by_name:
            for d in getattr(message, name):
                if d.severity != tf.Diagnostic.ERROR:
                    continue
                if _THROTTLED_DIAGNOSTIC.search(f"{d.summary} {d.detail}"):
                    return "Throttled", 0.0
                if _TRANSIENT_DIAGNOSTIC.match(d.summary):
                    return "Transient", 0.0
    return None


class _Retrying:
    """A stub whose calls are made again while the answer is throttled or
    transient, as the engine's executor does: after the answer's
    ``retry_after``, else a pause doubling from 0.25 s to 4 s, for up to
    ``THROTTLE_BUDGET_S``, a transient answer at most ``TRANSIENT_RETRIES``
    times and only when ``resend(method, request, answer)`` allows it (a create
    may not be sent again); then the last answer is returned (the check fails on
    it). A streamed answer comes back as a list. While ``owner.retrying`` is
    False, and for the ``once`` methods, every answer as it comes."""

    def __init__(self, stub: Any, owner: Any, retryable: Callable[[Any], tuple[str, float] | None],
                 once: frozenset[str] = frozenset(),
                 resend: Callable[[str, Any, Any], bool] = lambda method, request, answer: True):
        self._stub = stub
        self._owner = owner
        self._retryable = retryable
        self._once = once
        self._resend = resend

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._stub, name)
        if name in self._once:
            return method

        def call(request: Any, *args: Any, **kwargs: Any) -> Any:
            deadline = time.monotonic() + THROTTLE_BUDGET_S
            pause = 0.25
            transient_sent = 0
            while True:
                answer = method(request, *args, **kwargs)
                if not hasattr(answer, "DESCRIPTOR"):  # a stream
                    answer = list(answer)
                if not self._owner.retrying:
                    return answer
                messages = answer if isinstance(answer, list) else [answer]
                found = [r for r in map(self._retryable, messages) if r is not None]
                now = time.monotonic()
                if not found or now >= deadline:
                    return answer
                if any(cls == "Transient" for cls, _ in found):
                    if transient_sent >= TRANSIENT_RETRIES or not self._resend(name, request, answer):
                        return answer
                    transient_sent += 1
                    now = time.monotonic()  # the create's lookup (resend) may have taken a while
                time.sleep(max(0.0, min(max(w for _, w in found) or pause, deadline - now)))
                pause = min(pause * 2, 4.0)

        return call


class _Throttling:
    """``retrying`` and ``as_is()`` of both kits."""

    retrying = True

    @contextlib.contextmanager
    def as_is(self) -> Iterator[None]:
        """Within: throttled and transient answers are not asked again (checks of injected error classes)."""
        self.retrying = False
        try:
            yield
        finally:
            self.retrying = True


@dataclass
class Sample:
    """A resource the driver knows how to create on its provider."""

    type: str
    desired: Callable[[str], dict[str, Any]]  # unique suffix → desired properties
    update: dict[str, Any] = field(default_factory=dict)  # properties an UPDATE changes
    generated: str | None = None  # attribute the provider generates (sensitive), if any
    replace: dict[str, Any] = field(default_factory=dict)  # a create-only change (plain: requires_replace)
    write_only: str | None = None  # a write-only attribute set by ``desired``, if any


class Driver(Protocol):
    backend_id: str
    config: dict[str, Any]
    store_id: str  # encoded value of the managed-by marker
    # optional ``lag_s: float``: how long the provider's lists may miss an object
    # just created or retagged (default 0: lists are current)
    # optional ``missing_identifier(type_name, identifier) -> dict``: an identifier of
    # the same shape naming no object (default: each value becomes ``kit-missing-<hex>``).
    # For providers whose API refuses malformed ids (an ARN) or whose test credentials
    # may only read some names, so the by_ids check gets NotFound, not a failed batch.
    # optional ``equivalent(type_name, name, a, b) -> bool``: the two values of
    # attribute ``name`` mean the same (a policy document with its principals in
    # another order). An import has no earlier value to keep, so it may spell a
    # value the cloud's way, and so may an update's Done (the read-back the engine
    # compares through the registry's normalizers) (default: exact equality).
    # optional ``registry_entry(type_name) -> Mapping | None``: the type's registry
    # entry (its ``ownership`` and ``identity``), for the kit to tell whether a
    # create answered Transient may be sent again (module docstring § Transient).
    # Default: never sent again. ``check_permissions`` also reads the operations
    # to ask about from it (default: a generic set).
    # optional ``call_count() -> int``: how many cloud calls the provider has made
    # so far, for ``check_permissions`` to tell that the pure permissions RPCs
    # make none (default: not checked).
    # optional ``roles: set[str]``: the sample roles the provider can serve at
    # all; a check needing another one raises ``CheckSkipped`` (default: every
    # role is required, a missing sample is a violation).
    # optional ``global_pids: bool``: the provider's pids carry no backend
    # config part, so ``Describe.identity_config`` may be empty (a project
    # provider, 19 § Plan and apply semantics; default False).
    # optional ``function_entries() -> Mapping[str, Mapping]``: the compiled
    # function entries of the provider's bundle, by ref (20 § Function entry);
    # ``function_vectors() -> Mapping[str, list[list]]``: argument lists each
    # function is called with (at least one per function); optional
    # ``function_refusals() -> Mapping[str, list[list]]``: out-of-range
    # argument lists each must refuse; optional ``fresh_channel()``: a context
    # manager yielding the channel of a new provider process, nothing asked or
    # configured yet (the cross-process and before-configure checks). Default:
    # no functions — a provider declaring some then fails ``check_functions``.

    def samples(self) -> dict[str, Sample]:
        """Roles: ``tagged`` (provider-assigned id, tag on create), ``late_tag``
        (no tag on create), ``derived`` (identity derived from desired),
        ``lro`` (long-running create/delete), ``secret`` (generated attribute)."""
        ...

    def expected_identity(self) -> dict[str, str]: ...
    def injectable_classes(self) -> list[str]: ...
    def inject(self, op: str, type_name: str, error_class: str) -> str | None:
        """Make the next ``op`` on ``type_name`` fail with ``error_class``;
        returns the provider error code to expect, when the driver knows it."""
        ...


class PlainDriver(Driver, Protocol):
    """What the plain-mode kit additionally needs from a driver."""

    def provider_config(self) -> dict[str, Any]: ...
    def tf_type(self, type_name: str) -> str:
        """Registry type → Terraform resource type name."""
        ...

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict[str, Any]:
        """Configuration fragment setting these tags on that type."""
        ...

    def identity_data_source(self) -> str:
        """The curated identity data source (05 § Operation mapping: whoami fallback)."""
        ...

    # optional ``identity_schemas: str``: ``"all"`` (default) — every resource type
    # has an identity schema (a buldoz.v1 provider's tfplugin6 surface promises it);
    # ``"samples"`` — only the driver's sample types are required to (identity
    # schemas are optional in tfplugin 5.10: hashicorp/aws has 594 of 1,775).
    # optional ``invalid_provider_config() -> dict``: a provider configuration the
    # provider must refuse (``plain_check_configure``); without the hook the
    # refusal is not checked (a provider whose attributes are all optional, the
    # rest from the environment, accepts every configuration).
    # optional ``list_config(type_name, tags) -> dict``: the ``ListResource``
    # configuration listing objects that carry ``tags`` — or more: the kit looks
    # for its object among them (hashicorp/aws lists take ``region``, no tag
    # filter). Default: ``{"tags": tags}`` when the list schema has ``tags``,
    # else no list step.


class Kit(_Throttling):
    def __init__(self, channel: Any, driver: Driver):
        self.stub = _Retrying(pb_grpc.ExtensionStub(channel), self, _retryable_error, resend=self._resend)
        self.driver = driver
        self.backend = pb.BackendConfig(backend_id=driver.backend_id, config=_jv(driver.config))
        self._codec: pb.OwnershipCodec | None = None
        self._made: dict[bytes, tuple[str, Any]] = {}  # identifier JSON -> (type, identifier): to delete

    # -- transient answers ---------------------------------------------------------

    def _resend(self, method: str, request: Any, answer: Any) -> bool:
        """May a call answered ``Transient`` be sent again? Any but a create (module
        docstring § Transient)."""
        if method != "Apply" or request.op != pb.ApplyRequest.CREATE:
            return True
        return self._resend_create(request, answer.error)

    def _resend_create(self, request: pb.ApplyRequest, error: pb.Error) -> bool:
        """05 § Executor details, as the engine decides it: a create whose answer
        was lost is sent again (same client token) only when that cannot make a
        second object."""
        if error.identifier.json:  # made, then its tag call failed: never created again
            self._remember(request.type, error.identifier)
            return False
        entry = getattr(self.driver, "registry_entry", lambda _type: None)(request.type)
        if not entry:
            return False  # nothing tells how its objects are found again
        ownership, identity = entry.get("ownership") or {}, entry.get("identity") or {}
        idempotency = ownership.get("idempotency") or "none"
        if idempotency == "client_token" and request.client_token:
            return True  # the provider answers the first attempt's object for the same token
        refused_twice = idempotency == "natural_key" or bool(identity.get("natural_key")) \
            or identity.get("assigned") == "derived"
        marked = bool(ownership.get("tag_property") and ownership.get("tag_on_create") and request.ownership_tags)
        if not (refused_twice or marked):
            return False  # simulation finding F5: an object nothing could find, a second one
        # the lost attempt's object, if it made one (the lists may lag: lag_s)
        found = eventually(
            lambda: self.stub.Identify(pb.IdentifyRequest(
                phase=pb.PHASE_APPLY, backend=self.backend, type=request.type, mode=pb.IdentifyRequest.RECOVER,
                desired=request.desired, client_token=request.client_token,
                ownership_tags=request.ownership_tags)),
            lambda r: r.WhichOneof("result") != "not_found", _lag(self.driver))
        kind = found.WhichOneof("result")
        if kind == "found" and request.ownership_tags:  # found by this kit's markers: ours, deleted at cleanup
            self._remember(request.type, found.found.identifier)
        return kind == "not_found"

    def _remember(self, type_name: str, identifier: pb.JsonValue) -> None:
        self._made[identifier.json] = (type_name, pb.JsonValue(json=identifier.json))

    # -- helpers -----------------------------------------------------------------

    @property
    def codec(self) -> pb.OwnershipCodec:
        if self._codec is None:
            self._codec = self.stub.Describe(pb.DescribeRequest()).ownership_codec
        return self._codec

    def markers(self, stack: str, address: str) -> dict[str, str]:
        keys = self.codec.keys
        return {keys.managed_by: self.driver.store_id, keys.stack: stack, keys.address: address}

    def sample(self, role: str) -> Sample:
        roles = getattr(self.driver, "roles", None)
        if roles is not None and role not in roles:
            raise CheckSkipped(f"the provider serves no {role!r} sample (driver roles: {sorted(roles)})")
        sample = self.driver.samples().get(role)
        require(sample is not None, f"driver provides no {role!r} sample")
        return sample

    def create(self, role: str, stack: str, address: str, token: str | None = None) -> tuple[Sample, Any]:
        sample = self.sample(role)
        self.last_desired = sample.desired(uuid.uuid4().hex[:8])
        result = self.apply(pb.ApplyRequest.CREATE, sample.type, desired=self.last_desired,
                            tags=self.markers(stack, address), token=token or uuid.uuid4().hex)
        return sample, self.settle(sample.type, result)

    def apply(self, op: int, type_name: str, *, desired: dict | None = None, identifier: Any = None,
              tags: dict | None = None, token: str = "", step: str = "", prior: pb.Prior | None = None):
        request = pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=self.backend, op=op, type=type_name,
                                  desired=_jv(desired or {}), ownership_tags=tags or {}, client_token=token,
                                  step=step)
        if identifier is not None:
            request.identifier.CopyFrom(identifier)
        if prior is not None:
            request.prior.CopyFrom(prior)
        result = self.stub.Apply(request)
        self._track(op, type_name, request, result)
        return result

    def _track(self, op: int, type_name: str, request: Any, result: Any) -> None:
        """Record what a create made (its identifier as soon as known), forget
        what a delete removed."""
        kind = result.WhichOneof("result")
        if op == pb.ApplyRequest.CREATE and kind in ("done", "pending"):
            identifier = getattr(result, kind).identifier
            if identifier.json:
                self._remember(type_name, identifier)
        elif op == pb.ApplyRequest.DELETE and kind == "done":
            self._made.pop(request.identifier.json, None)

    def cleanup(self) -> None:
        """Delete what this kit's creates made and its deletes did not remove,
        newest first; a failure is a ``KitCleanupWarning`` (06: the delete of
        an object already gone is done, or NOT_FOUND)."""
        made, self._made = list(self._made.values()), {}
        for type_name, identifier in reversed(made):
            try:
                result = self.apply(pb.ApplyRequest.DELETE, type_name, identifier=identifier)
                if result.WhichOneof("result") == "error":
                    if getattr(result.error, "class") != pb.Error.NOT_FOUND:
                        raise ContractViolation(f"delete: {result.error}")
                    continue
                self.settle(type_name, result)
            except Exception as exc:  # noqa: BLE001 - reported: the object keeps its markers
                warnings.warn(f"contract kit: {type_name} {identifier.json.decode()} left behind: {exc}",
                              KitCleanupWarning, stacklevel=2)

    def settle(self, type_name: str, result: pb.OperationResult, max_polls: int = 50) -> pb.OperationResult.Done:
        """Follow Pending results with Poll until Done (05 § poll), waiting
        between polls (doubling from 50 ms, at most 10 s: ~6 min in all) so
        a real cloud's long-running operation has time to finish."""
        delay = 0.05
        for _ in range(max_polls):
            kind = result.WhichOneof("result")
            if kind == "done":
                return result.done
            require(kind == "pending", f"unexpected result {kind}: {result}")
            require(result.pending.lro_token, "Pending without lro_token")
            time.sleep(delay)
            delay = min(delay * 2, 10.0)
            result = self.stub.Poll(pb.PollRequest(phase=pb.PHASE_APPLY, backend=self.backend, type=type_name,
                                                   lro_token=result.pending.lro_token))
        raise ContractViolation(f"operation on {type_name} still pending after {max_polls} polls")

    def observe(self, *requests: pb.ObserveRequest) -> dict[int, list[pb.ObserveBatchResponse]]:
        """The results of each request, its ``Progress`` messages left out once
        checked (05 § observe, silence timeout: before its Done, steps rising)."""
        out: dict[int, list[pb.ObserveBatchResponse]] = {r.request_id: [] for r in requests}
        steps: dict[int, int] = {}
        for response in self.stub.ObserveBatch(pb.ObserveBatchRequest(
                phase=pb.PHASE_OBSERVE, backend=self.backend, requests=list(requests))):
            require(response.request_id in out, f"response for unknown request {response.request_id}")
            require(not out[response.request_id] or out[response.request_id][-1].WhichOneof("result") != "done",
                    f"request {response.request_id}: results after Done")
            if response.WhichOneof("result") == "progress":
                require(response.progress.steps > steps.get(response.request_id, 0),
                        f"request {response.request_id}: Progress steps must rise, got {response.progress.steps}")
                steps[response.request_id] = response.progress.steps
                continue
            out[response.request_id].append(response)
        for rid, responses in out.items():
            kinds = [r.WhichOneof("result") for r in responses]
            require(kinds and kinds[-1] == "done" and kinds.count("done") == 1,
                    f"request {rid} must end with exactly one Done, got {kinds}")
        return out

    def identify(self, type_name: str, mode: int, **fields: Any) -> pb.IdentifyResponse:
        return self.stub.Identify(pb.IdentifyRequest(phase=pb.PHASE_OBSERVE, backend=self.backend, type=type_name,
                                                     mode=mode, **fields))


def _lag(driver: Any) -> float:
    return float(getattr(driver, "lag_s", 0.0) or 0.0)


def eventually(ask: Callable[[], Any], good: Callable[[Any], bool], lag_s: float) -> Any:
    """``ask()`` until ``good(answer)`` or ``lag_s`` seconds have passed; the last
    answer (the check then requires on it). ``lag_s`` 0: asked once."""
    deadline = time.monotonic() + lag_s
    pause = 0.25
    while True:
        answer = ask()
        if good(answer) or time.monotonic() >= deadline:
            return answer
        time.sleep(min(pause, max(0.0, deadline - time.monotonic())))
        pause = min(pause * 2, 4.0)


def _jv(value: Any) -> pb.JsonValue:
    return pb.JsonValue(json=json.dumps(value).encode("utf-8"))


def _from_jv(value: pb.JsonValue) -> Any:
    return json.loads(value.json) if value.json else None


def _kinds(responses: list[pb.ObserveBatchResponse], kind: str) -> list[Any]:
    return [getattr(r, kind) for r in responses if r.WhichOneof("result") == kind]


# --------------------------------------------------------------------------- checks


@_cleaning
def check_describe(kit: Kit) -> None:
    d = kit.stub.Describe(pb.DescribeRequest())
    require(d.kind, "describe: empty kind")
    require(d.contract >= 1, "describe: contract major must be >= 1")
    require(d.identity_config or getattr(kit.driver, "global_pids", False), "describe: identity_config is empty")
    require(d.types, "describe: no types")
    for name, info in d.types.items():
        require(":" in name, f"describe: type {name!r} is not namespaced")
        require(HASH.match(info.registry_entry_hash), f"describe: {name} registry hash {info.registry_entry_hash!r}")
    keys = d.ownership_codec.keys
    require(keys.managed_by and keys.stack and keys.address, "describe: ownership codec keys missing")
    require(len({keys.managed_by, keys.stack, keys.address}) == 3, "describe: codec keys must differ")
    require(d.ownership_codec.value_max > 0, "describe: codec value_max must be > 0")
    require(isinstance(_from_jv(d.config_schema), dict), "describe: config_schema is not a JSON object")
    require(d.concurrency.max_inflight > 0, "describe: concurrency.max_inflight must be > 0")
    for name in d.concurrency.op_family:
        require(name in d.types, f"describe: op_family names unknown type {name}")


@_cleaning
def check_whoami(kit: Kit) -> None:
    who = kit.stub.WhoAmI(pb.WhoAmIRequest(phase=pb.PHASE_OBSERVE, backend=kit.backend))
    require(not who.HasField("error"), f"whoami: {who.error}")
    require(who.principal, "whoami: empty principal")
    for key, value in kit.driver.expected_identity().items():
        require(who.identity.get(key) == value, f"whoami: identity[{key}] = {who.identity.get(key)!r}, want {value!r}")


@_cleaning
def check_create_and_observe(kit: Kit) -> None:
    stack = "kit-" + uuid.uuid4().hex[:6]
    sample, done = kit.create("tagged", stack, "net-a")
    require(done.pid and done.identifier.json, "create: Done needs pid and identifier")
    identifier = _from_jv(done.identifier)
    shape = getattr(kit.driver, "missing_identifier", None)
    missing = _jv(shape(sample.type, identifier) if shape else
                  {k: "kit-missing-" + uuid.uuid4().hex[:6] for k in identifier})
    results = kit.observe(
        pb.ObserveRequest(request_id=1, type=sample.type, by_ids=pb.ByIds(identifiers=[done.identifier, missing])))
    by_ids = _kinds(results[1], "observation")
    require([o.pid for o in by_ids] == [done.pid], f"by_ids: observations {[o.pid for o in by_ids]}")
    require(len(_kinds(results[1], "absent")) == 1, "by_ids: the missing identifier must come back as Absent")
    owner = pb.ObserveRequest(request_id=2, type=sample.type,
                              by_owner=pb.ByOwner(encoded_store_id=kit.driver.store_id, encoded_stack=stack))
    owned = eventually(lambda: _kinds(kit.observe(owner)[2], "observation"),
                       lambda found: [o.pid for o in found] == [done.pid], _lag(kit.driver))
    require([o.pid for o in owned] == [done.pid], f"by_owner: {[o.pid for o in owned]}, want only {done.pid}")
    markers = kit.markers(stack, "net-a")
    require(all(owned[0].tags.get(k) == v for k, v in markers.items()),
            f"by_owner: ownership markers missing from tags {dict(owned[0].tags)}")


@_cleaning
def check_tag_after_create(kit: Kit) -> None:
    """Types without tag on create get their markers within the same Apply (05 § apply)."""
    stack = "kit-" + uuid.uuid4().hex[:6]
    sample, done = kit.create("late_tag", stack, "late-a")
    [obs] = _kinds(kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                                 by_ids=pb.ByIds(identifiers=[done.identifier])))[1], "observation")
    markers = kit.markers(stack, "late-a")
    require(all(obs.tags.get(k) == v for k, v in markers.items()), f"late tag: markers missing {dict(obs.tags)}")


@_cleaning
def check_identify_plan(kit: Kit) -> None:
    tagged = kit.sample("tagged")
    r = kit.identify(tagged.type, pb.IdentifyRequest.PLAN, desired=_jv(tagged.desired("x")))
    require(r.WhichOneof("result") == "unknown_until_create",
            f"identify plan: provider-assigned identity must be unknown_until_create, got {r.WhichOneof('result')}")
    if "derived" not in getattr(kit.driver, "roles", {"derived"}):
        return  # no derived identity (a project provider): the provider-assigned half is the check
    derived = kit.sample("derived")
    desired = derived.desired(uuid.uuid4().hex[:8])
    r = kit.identify(derived.type, pb.IdentifyRequest.PLAN, desired=_jv(desired))
    require(r.WhichOneof("result") == "found", f"identify plan: derived identity must be found, got {r}")
    done = kit.settle(derived.type, kit.apply(pb.ApplyRequest.CREATE, derived.type, desired=desired,
                                              tags=kit.markers(_stack("kit-plan"), "derived"), token=uuid.uuid4().hex))
    require(done.pid == r.found.pid, f"identify plan: predicted pid {r.found.pid} != created {done.pid}")


@_cleaning
def check_identify_recover(kit: Kit) -> None:
    stack = "kit-" + uuid.uuid4().hex[:6]
    sample, first = kit.create("tagged", stack, "rec-a")
    tags = kit.markers(stack, "rec-a")
    recover = pb.IdentifyRequest.RECOVER
    r = eventually(lambda: kit.identify(sample.type, recover, ownership_tags=tags),
                   lambda r: r.WhichOneof("result") != "not_found", _lag(kit.driver))
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by tags: {r}")
    r = kit.identify(sample.type, recover, ownership_tags=tags, exclude_pids=[first.pid])
    require(r.WhichOneof("result") == "not_found", f"recover must honour exclude_pids: {r}")
    r = kit.identify(sample.type, recover, pid_expected=first.pid)
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by pid_expected: {r}")
    r = kit.identify(sample.type, recover, identifier_hint=first.identifier)
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by identifier hint: {r}")
    second = kit.settle(sample.type, kit.apply(pb.ApplyRequest.CREATE, sample.type, desired=sample.desired("b"),
                                               tags=tags, token=uuid.uuid4().hex))
    r = eventually(lambda: kit.identify(sample.type, recover, ownership_tags=tags),
                   lambda r: r.WhichOneof("result") == "ambiguous", _lag(kit.driver))
    require(r.WhichOneof("result") == "ambiguous", f"two objects with one address must be Ambiguous: {r}")
    require({c.pid for c in r.ambiguous.candidates} == {first.pid, second.pid}, f"ambiguous candidates: {r}")


@_cleaning
def check_lro(kit: Kit) -> None:
    sample = kit.sample("lro")
    result = kit.apply(pb.ApplyRequest.CREATE, sample.type, desired=sample.desired(uuid.uuid4().hex[:8]),
                       tags=kit.markers(_stack("kit-lro"), "slow"), token=uuid.uuid4().hex)
    require(result.WhichOneof("result") == "pending", f"lro create must be Pending, got {result.WhichOneof('result')}")
    require(result.pending.identifier.json, "Pending must carry the identifier as soon as known (03 § write protocol)")
    done = kit.settle(sample.type, result)
    gone = kit.settle(sample.type, kit.apply(pb.ApplyRequest.DELETE, sample.type, identifier=done.identifier))
    require(gone.pid == done.pid, f"lro delete Done pid {gone.pid} != {done.pid}")
    results = kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                            by_ids=pb.ByIds(identifiers=[done.identifier])))
    require(len(_kinds(results[1], "absent")) == 1, "deleted object must be Absent")


@_cleaning
def check_import(kit: Kit) -> None:
    sample, done = kit.create("tagged", _stack("kit-import"), "imp")
    r = kit.stub.Import(pb.ImportRequest(phase=pb.PHASE_APPLY, backend=kit.backend, type=sample.type,
                                         identifier=done.identifier))
    require(not r.HasField("error"), f"import: {r.error}")
    require(r.observation.pid == done.pid, f"import: pid {r.observation.pid} != {done.pid}")
    require(r.observation.via == pb.Observation.READ, "import: observation via must be READ")


@_cleaning
def check_sensitive_marks(kit: Kit) -> None:
    sample, done = kit.create("secret", _stack("kit-secret"), "sec")
    require(sample.generated, "secret sample must name its generated attribute")
    props = _from_jv(done.properties.value) or {}
    require(sample.generated in props, f"create Done must return the generated {sample.generated}")
    marked = {tuple(s.attribute_name for s in p.steps) for p in done.properties.sensitive_paths}
    require((sample.generated,) in marked, f"generated {sample.generated} must be marked sensitive, marks {marked}")
    [obs] = _kinds(kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                                 by_ids=pb.ByIds(identifiers=[done.identifier])))[1], "observation")
    require(sample.generated not in (_from_jv(obs.properties.value) or {}),
            "a generated secret must not be readable after create")


@_cleaning
def check_update_and_delete(kit: Kit) -> None:
    stack = _stack("kit-upd")
    sample, done = kit.create("tagged", stack, "upd")
    require(sample.update, "tagged sample must define an update")
    sent = kit.last_desired
    desired = {**sent, **sample.update}  # same identity, only the update changes
    prior = pb.Prior(applied=_jv(sent), observed=done.properties.value, etag=done.etag)  # applied: as sent
    updated = kit.settle(sample.type, kit.apply(pb.ApplyRequest.UPDATE, sample.type, desired=desired,
                                                identifier=done.identifier, tags=kit.markers(stack, "upd"),
                                                prior=prior))
    props = _from_jv(updated.properties.value) or {}
    # the Done answers the cloud's read-back, which may spell a value its own way (AWS
    # collapses a policy's one-element Action list to a string): the engine's diff
    # compares through the registry's normalizers, the kit through the driver's hook
    for key, value in sample.update.items():
        require(_same_value(kit.driver, sample.type, key, props.get(key), value),
                f"update: {key} = {props.get(key)!r}, want {value!r}")
    kit.settle(sample.type, kit.apply(pb.ApplyRequest.DELETE, sample.type, identifier=done.identifier))
    results = kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                            by_ids=pb.ByIds(identifiers=[done.identifier])))
    require(len(_kinds(results[1], "absent")) == 1, "deleted object must be Absent")


@_cleaning
def check_error_classes(kit: Kit) -> None:
    """Each failure the driver can inject comes back with its taxonomy class (05 § error taxonomy)."""
    sample = kit.sample("tagged")
    for name in kit.driver.injectable_classes():
        kit.driver.inject("create", sample.type, name)
        with kit.as_is():  # an injected Throttled must come back, not be retried away
            result = kit.apply(pb.ApplyRequest.CREATE, sample.type, desired=sample.desired("err"),
                               tags=kit.markers(_stack("kit-err"), "err"), token=uuid.uuid4().hex)
        require(result.WhichOneof("result") == "error", f"{name}: injected failure not reported ({result})")
        got = pb.Error.Class.Name(getattr(result.error, "class"))
        require(got == TAXONOMY[name], f"{name}: provider reported {got}, want {TAXONOMY[name]}")
        require(result.error.raw.code, f"{name}: raw provider code missing")


def _permission_operations(entry: dict[str, Any] | None) -> list[str]:
    """The engine operations ``check_permissions`` asks about for a type (18 §
    Operations and phases), from its registry entry when the driver gives it."""
    if not entry:
        return ["create", "read", "delete", "observe:by_ids", "observe:by_owner", "identify:recover", "tag", "untag"]
    ops = ["create", "read", "delete", "identify:recover", "import"]
    ops += [f"observe:{s}" for s in (entry.get("observe") or {}).get("selectors") or []]
    composite = entry.get("composite") or {}
    ops += [f"update:{s['name']}" for s in composite.get("steps") or [] if s.get("op") != "create"]
    ops += [f"delete:{s['name']}" for s in composite.get("delete_steps") or [] if s.get("name") != "delete"]
    ops += sorted(k for k in entry.get("api_calls") or {} if k.startswith("update:") and not composite)
    if (entry.get("ownership") or {}).get("tag_property") and not composite:
        ops += ["tag", "untag"]
    return list(dict.fromkeys(ops))


_LABELS = {"list", "read", "write", "tagging", "permission_management"}
_WRITE_LABELS = {"write", "tagging", "permission_management"}


@_cleaning
def check_permissions(kit: Kit) -> None:
    """18 § Backend contract extension (proposal, M7.2), for a provider
    advertising ``Capabilities.permissions``: one answer per query; every
    requirement well formed and of the query's phase; no write, tagging or
    permission-management action for a read-only phase (``resolve``,
    ``observe``); ``Permissions`` and ``RenderPermissionDocuments`` make no
    cloud call (when the driver counts them); a render covers every
    requirement (a document or ``not_rendered``); a check answers each
    requirement once. A provider without the capability passes."""
    described = kit.stub.Describe(pb.DescribeRequest())
    if not described.capabilities.HasField("permissions"):
        return
    cap = described.capabilities.permissions
    keys = described.ownership_codec.keys
    stack = _stack("kit-perm")
    counted = getattr(kit.driver, "call_count", None)
    before = counted() if counted else None
    collected: list[pb.PermissionRequirement] = []
    seen: set[str] = set()
    if cap.requirements:
        entry_of = getattr(kit.driver, "registry_entry", lambda _type: None)
        queries: list[pb.PermissionQuery] = []
        for sample in kit.driver.samples().values():
            if sample.type in seen:
                continue
            seen.add(sample.type)
            for op in _permission_operations(entry_of(sample.type)):
                read_only = op.startswith("observe:") or op == "identify:recover"
                queries.append(pb.PermissionQuery(
                    query_id=len(queries) + 1, phase=pb.PHASE_OBSERVE if read_only else pb.PHASE_APPLY,
                    type=sample.type, operation=op, desired=_jv(sample.desired("perm")),
                    ownership_tags={keys.managed_by: kit.driver.store_id, keys.stack: stack}))
        answer = kit.stub.Permissions(pb.PermissionsRequest(backend=kit.backend, queries=queries))
        by_id = {q.query_id: q for q in queries}
        ids = [a.query_id for a in answer.answers]
        require(sorted(ids) == sorted(by_id), f"permissions: answers for queries {sorted(ids)}, want {sorted(by_id)}")
        for a in answer.answers:
            q = by_id[a.query_id]
            what = f"permissions {q.type} {q.operation}"
            require(not a.HasField("error"), f"{what}: {a.error}")
            if a.unsupported:
                require(not a.requirements, f"{what}: unsupported with requirements")
                continue
            if q.operation == "create":
                require(a.requirements, f"{what}: a create needs at least one permission")
            for r in a.requirements:
                require(r.action, f"{what}: empty action")
                require(r.resource.WhichOneof("selector"), f"{what}: {r.action} has no resource selector")
                require(r.certainty != pb.PermissionRequirement.CERTAINTY_UNSPECIFIED,
                        f"{what}: {r.action} certainty unspecified")
                require(set(r.labels) <= _LABELS, f"{what}: {r.action} labels {list(r.labels)}")
                require(r.phase == q.phase, f"{what}: {r.action} of phase {pb.Phase.Name(r.phase)}, "
                                            f"asked {pb.Phase.Name(q.phase)}")
                bad = set(r.labels) & _WRITE_LABELS
                require(not (q.phase in (pb.PHASE_OBSERVE, pb.PHASE_RESOLVE) and bad),
                        f"{what}: {r.action} labelled {sorted(bad)} for a read-only phase (18 § Operations and phases)")
                for c in r.conditions:
                    require(c.kind != pb.CONDITION_KIND_UNSPECIFIED, f"{what}: {r.action} condition kind unspecified")
                    require(c.kind in cap.condition_kinds,
                            f"{what}: {r.action} condition {pb.ConditionKind.Name(c.kind)} not advertised")
                collected.append(r)
    for fmt in cap.render_formats:
        rendered = kit.stub.RenderPermissionDocuments(pb.RenderPermissionDocumentsRequest(
            backend=kit.backend, requirements=collected, format=fmt, name_prefix="kit", scope_tags=True))
        require(not rendered.HasField("error"), f"render {fmt}: {rendered.error}")
        covered = {i for d in rendered.documents for i in d.requirement_indexes}
        covered |= {n.requirement_index for n in rendered.not_rendered}
        require(covered == set(range(len(collected))),
                f"render {fmt}: requirements {sorted(set(range(len(collected))) - covered)} neither rendered nor "
                "listed not_rendered")
        require(all(d.content and d.name for d in rendered.documents), f"render {fmt}: a document without content")
        require(len({d.name for d in rendered.documents}) == len(rendered.documents),
                f"render {fmt}: document names repeat")
    if counted:
        require(counted() == before, f"permissions/render made {counted() - before} cloud call(s): they are pure")
    if cap.check and collected:
        who = kit.stub.WhoAmI(pb.WhoAmIRequest(phase=pb.PHASE_APPLY, backend=kit.backend))
        checked = kit.stub.CheckPermissions(pb.CheckPermissionsRequest(
            phase=pb.PHASE_OBSERVE, backend=kit.backend, principal=who.principal, requirements=collected))
        if not checked.HasField("error"):
            indexes = sorted(r.requirement_index for r in checked.results)
            require(indexes == list(range(len(collected))), f"check: results for {indexes}")
            require(all(r.decision != pb.CheckPermissionsResponse.Result.DECISION_UNSPECIFIED
                        for r in checked.results), "check: a decision unspecified")


# --------------------------------------------------------------------------- functions (20)


def _function_hooks(driver: Any) -> tuple[dict[str, Any], dict[str, list[list[Any]]], dict[str, list[list[Any]]]]:
    """The driver's ``function_entries()``, ``function_vectors()`` and
    ``function_refusals()`` (each optional: none)."""
    def hook(name: str) -> dict[str, Any]:
        fn = getattr(driver, name, None)
        return dict(fn() or {}) if fn is not None else {}
    return hook("function_entries"), hook("function_vectors"), hook("function_refusals")


def _function_calls(entries: dict[str, Any], vectors: dict[str, list[list[Any]]]) -> list[tuple[str, list[Any]]]:
    calls = []
    for ref in sorted(entries):
        cases = vectors.get(ref) or []
        require(cases, f"function {ref}: the driver gives no argument vector for it (function_vectors)")
        calls += [(ref, list(args)) for args in cases]
    return calls


def _batch(stub: Any, calls: list[tuple[str, list[Any]]]) -> list[tuple[str, Any]]:
    """One ``CallFunctions`` of ``calls``: per call, ``("value", JCS bytes)``
    or ``("error", (class name, message))``, in the calls' order."""
    from buldoz_core import canonicalize

    from .functions import bare_name

    request = pb.CallFunctionsRequest(calls=[
        pb.CallFunctionsRequest.Call(call_id=i + 1, function=bare_name(ref), args=[_jv(a) for a in args])
        for i, (ref, args) in enumerate(calls)])
    response = stub.CallFunctions(request)
    by_id: dict[int, Any] = {}
    for result in response.results:
        require(1 <= result.call_id <= len(calls), f"CallFunctions: unknown call_id {result.call_id}")
        require(result.call_id not in by_id, f"CallFunctions: call_id {result.call_id} answered twice")
        by_id[result.call_id] = result
    out = []
    for i, (ref, args) in enumerate(calls):
        result = by_id.get(i + 1)
        require(result is not None, f"function {ref}{tuple(args)}: no result (call_id {i + 1} not answered)")
        if result.WhichOneof("result") == "error":
            out.append(("error", (pb.Error.Class.Name(getattr(result.error, "class")), result.error.message)))
        else:
            require(result.WhichOneof("result") == "value", f"function {ref}{tuple(args)}: neither value nor error")
            out.append(("value", canonicalize(_from_jv(result.value))))
    return out


def _schema_problem(schema: Any, value: Any) -> str | None:
    from buldoz_core.schema import Validator

    for error in Validator(dict(schema)).iter_errors(value) if schema else ():
        return error.message
    return None


@_cleaning
def check_functions(kit: Kit) -> None:
    """20 § Purity contract and kit checks, extension: ``Describe.functions``
    names exactly the driver's ``function_entries()`` with their entry
    hashes; each function called with the driver's ``function_vectors()``
    answers values of its return schema, byte-identical (JCS) when called
    again — and, with the driver's ``fresh_channel()``, on a new process
    asked nothing before (no credentials: served before any
    ``UpdateCredentials``); each of ``function_refusals()`` is a
    deterministic ``INVALID`` error, the same when repeated; a wrong arity is
    ``INVALID``. A result carries no sensitivity mark by construction (a
    plain ``JsonValue``). A provider declaring no function, with a driver
    naming none, passes."""
    import json as _json

    from .functions import entry_hash

    entries, vectors, refusals = _function_hooks(kit.driver)
    calls = _function_calls(entries, vectors) if entries else []
    first = None
    fresh = getattr(kit.driver, "fresh_channel", None)
    if fresh is not None and calls:
        with fresh() as channel:  # nothing asked before: no Describe, no credentials
            first = _batch(pb_grpc.ExtensionStub(channel), calls)
    described = kit.stub.Describe(pb.DescribeRequest()).functions
    require(set(described) == set(entries),
            f"describe: functions {sorted(described)}, the bundle's entries {sorted(entries)} (function_entries)")
    for ref, info in sorted(described.items()):
        want = entry_hash(entries[ref])
        require(info.registry_entry_hash == want, f"function {ref}: Describe serves registry_entry_hash "
                f"{info.registry_entry_hash!r}, the bundle's entry is {want}")
    if not calls:
        return
    once, again = _batch(kit.stub, calls), _batch(kit.stub, calls)
    for (ref, args), a, b in zip(calls, once, again, strict=True):
        require(a[0] == "value", f"function {ref}{tuple(args)}: refused a valid call: {a[1]}")
        require(a == b, f"function {ref}{tuple(args)}: not pure: {a[1]!r} then {b[1]!r}")
        problem = _schema_problem(entries[ref]["return"]["schema"], _json.loads(a[1]))
        require(problem is None, f"function {ref}{tuple(args)}: the result fails the return schema: {problem}")
    if first is not None:
        for (ref, args), a, b in zip(calls, first, once, strict=True):
            require(a == b, f"function {ref}{tuple(args)}: not pure across processes: {a[1]!r} on a fresh "
                    f"process, {b[1]!r} here" if a[0] == "value" else
                    f"function {ref}{tuple(args)}: refused on a fresh process, before any credentials: {a[1]}")
    arity = []  # one argument too many (fixed arity), one too few (variadic): refused
    for ref in sorted(entries):
        params = entries[ref].get("params") or []
        variadic = bool(params) and bool(params[-1].get("variadic"))
        if not variadic:
            arity.append((ref, [None] * (len(params) + 1)))
        elif len(params) > 1:
            arity.append((ref, [None] * (len(params) - 2)))
    bad = [(ref, list(args)) for ref in sorted(refusals) for args in refusals[ref]]
    for case, batch in ((bad, "refusal"), (arity, "arity")):
        if not case:
            continue
        once, again = _batch(kit.stub, case), _batch(kit.stub, case)
        for (ref, args), a, b in zip(case, once, again, strict=True):
            require(a[0] == "error" and a[1][0] == "INVALID",
                    f"function {ref}{tuple(args)}: {'out-of-range arguments' if batch == 'refusal' else 'a wrong arity'}"
                    f" must be an INVALID error, got {a[0]} {a[1]!r}")
            require(a == b, f"function {ref}{tuple(args)}: refusal not deterministic: {a[1]!r} then {b[1]!r}")


CHECKS: list[Callable[[Kit], None]] = [
    check_describe,
    check_whoami,
    check_create_and_observe,
    check_tag_after_create,
    check_identify_plan,
    check_identify_recover,
    check_lro,
    check_import,
    check_sensitive_marks,
    check_update_and_delete,
    check_error_classes,
    check_permissions,
    check_functions,
]


# =========================================================================== plain mode


def _set(value: tf.DynamicValue) -> bool:
    return bool(value.json or value.msgpack)


def _errors(diagnostics: Any) -> list[Any]:
    return [d for d in diagnostics if d.severity == tf.Diagnostic.ERROR]


def _no_errors(diagnostics: Any, what: str) -> None:
    errors = _errors(diagnostics)
    require(not errors, f"{what}: " + "; ".join(f"{d.summary} ({d.detail})" for d in errors))


class PlainKit(_Throttling):
    """Drives the tfplugin6 surface like a plain Terraform tool, in JSON or
    msgpack ``DynamicValue``s (throttled and transient answers asked again, as the engine does)."""

    def __init__(self, channel: Any, driver: PlainDriver, encoding: str = "json", protocol: int = 6):
        if encoding not in ("json", "msgpack"):
            raise ValueError(f"encoding must be json or msgpack, not {encoding!r}")
        if protocol not in (5, 6):
            raise ValueError(f"protocol must be 5 or 6, not {protocol!r}")
        if protocol == 5:  # the provider speaks tfplugin5: messages converted by field name
            from .tfplugin5 import V5Channel

            channel = V5Channel(channel)
        # ApplyResourceChange is not asked again: tfplugin6 has no client token, and a
        # create throttled (or transient) after it succeeded (its read-back) would
        # create a second object
        self.stub = _Retrying(tf_grpc.ProviderStub(channel), self, _retryable_diagnostic,
                              once=frozenset({"ApplyResourceChange"}))
        self.driver = driver
        self.encoding = encoding
        self.protocol = protocol
        self._schema: Any = None
        self._identity_schemas: Any = None
        self._made: list[tuple[str, dict[str, Any]]] = []  # (tf type, state) of what is to delete
        self.last_identity: Any = None  # the identity the last create answered (``new_identity``), if any

    # -- values ------------------------------------------------------------------

    def type_of(self, kind: str, name: str = "") -> cty.Type:
        """Wire type of a schema: provider, resource, identity, list or data."""
        schema = self.schema
        if kind == "provider":
            return cty.block_type(schema.provider.block)
        if kind == "resource":
            return cty.block_type(schema.resource_schemas[name].block)
        if kind == "list":
            return cty.block_type(schema.list_resource_schemas[name].block)
        if kind == "data":
            return cty.block_type(schema.data_source_schemas[name].block)
        if kind == "identity":
            if self._identity_schemas is None:
                self._identity_schemas = self.stub.GetResourceIdentitySchemas(
                    tf.GetResourceIdentitySchemas.Request()).identity_schemas
            return cty.object_type({a.name: cty.parse_type(a.type)
                                    for a in self._identity_schemas[name].identity_attributes})
        raise ValueError(f"unknown schema kind {kind!r}")

    def dv(self, value: Any, kind: str, name: str = "") -> tf.DynamicValue:
        if self.encoding == "msgpack":
            return tf.DynamicValue(msgpack=cty.encode_msgpack(value, self.type_of(kind, name)))
        return tf.DynamicValue(json=json.dumps(value).encode("utf-8"))

    def value(self, dynamic_value: tf.DynamicValue, kind: str, name: str = "") -> Any:
        if dynamic_value.msgpack:
            return cty.decode_msgpack(dynamic_value.msgpack, self.type_of(kind, name))
        return json.loads(dynamic_value.json) if dynamic_value.json else None

    def unknown_names(self, plan: Any, tf_type: str) -> set[str]:
        """Attributes a plan left unknown: cty unknowns, or JSON's planned_private list."""
        if plan.planned_state.msgpack:
            planned = self.value(plan.planned_state, "resource", tf_type) or {}
            return {n for n, v in planned.items() if cty.is_unknown(v)}
        paths = json.loads(plan.planned_private or b"{}").get("unknown_paths", [])
        return {p[0] for p in paths if len(p) == 1}

    @property
    def schema(self) -> Any:
        if self._schema is None:
            self._schema = self.stub.GetProviderSchema(tf.GetProviderSchema.Request())
        return self._schema

    def attributes(self, tf_type: str) -> dict[str, Any]:
        require(tf_type in self.schema.resource_schemas, f"no schema for {tf_type}")
        return {a.name: a for a in self.schema.resource_schemas[tf_type].block.attributes}

    def sample(self, role: str) -> Sample:
        sample = self.driver.samples().get(role)
        require(sample is not None, f"driver provides no {role!r} sample")
        return sample

    def configure(self) -> None:
        _no_errors(self.stub.ConfigureProvider(tf.ConfigureProvider.Request(
            terraform_version="buldoz-kit", config=self.dv(self.driver.provider_config(), "provider"))).diagnostics,
            "configure")

    def config(self, tf_type: str, values: dict[str, Any]) -> dict[str, Any]:
        """A full configuration object: Terraform sends every attribute, null when unset."""
        return {name: values.get(name) for name in self.attributes(tf_type)}

    def proposed(self, tf_type: str, prior: dict[str, Any] | None, config: dict[str, Any]) -> dict[str, Any]:
        """Terraform core's proposed new state: config values, prior values for
        computed attributes the config leaves null."""
        out = {}
        for name, attr in self.attributes(tf_type).items():
            value = config.get(name)
            if value is None and attr.computed and prior:
                value = prior.get(name)
            out[name] = value
        return out

    def plan(self, tf_type: str, prior: dict | None, config: dict | None) -> Any:
        proposed = None if config is None else self.proposed(tf_type, prior, config)
        dv = self.dv
        response = self.stub.PlanResourceChange(tf.PlanResourceChange.Request(
            type_name=tf_type, prior_state=dv(prior, "resource", tf_type),
            proposed_new_state=dv(proposed, "resource", tf_type), config=dv(config, "resource", tf_type)))
        _no_errors(response.diagnostics, f"plan {tf_type}")
        return response

    def apply(self, tf_type: str, prior: dict | None, plan: Any, config: dict | None) -> Any:
        applied = self.stub.ApplyResourceChange(tf.ApplyResourceChange.Request(
            type_name=tf_type, prior_state=self.dv(prior, "resource", tf_type), planned_state=plan.planned_state,
            config=self.dv(config, "resource", tf_type), planned_private=plan.planned_private))
        self._track(tf_type, prior, applied)
        return applied

    def _track(self, tf_type: str, prior: dict | None, applied: Any) -> None:
        """What exists after this apply: its new state replaces its prior one
        (none for a create), a null new state removes it (a delete)."""
        new = self.value(applied.new_state, "resource", tf_type) if _set(applied.new_state) else None
        if prior is not None:
            self._made = [(t, st) for t, st in self._made if not (t == tf_type and st == prior)]
        if isinstance(new, dict):
            self._made.append((tf_type, new))

    def cleanup(self) -> None:
        """Delete what this kit's applies left, newest first; a failure is a
        ``KitCleanupWarning``."""
        made, self._made = self._made, []
        for tf_type, state in reversed(made):
            try:
                self.delete(tf_type, state)
            except Exception as exc:  # noqa: BLE001 - reported: the object keeps its markers
                warnings.warn(f"contract kit (plain): {tf_type} left behind: {exc}", KitCleanupWarning,
                              stacklevel=2)

    def create(self, role: str, stack: str, address: str) -> tuple[Sample, str, dict, dict]:
        """Plan + apply a create; returns (sample, tf_type, config, new_state)."""
        sample = self.sample(role)
        tf_type = self.driver.tf_type(sample.type)
        markers = {"buldoz:managed-by": self.driver.store_id, "buldoz:stack": stack, "buldoz:address": address}
        config = self.config(tf_type, {**sample.desired(uuid.uuid4().hex[:8]),
                                       **self.driver.tags_config(sample.type, markers)})
        _no_errors(self.stub.ValidateResourceConfig(tf.ValidateResourceConfig.Request(
            type_name=tf_type, config=self.dv(config, "resource", tf_type))).diagnostics, f"validate {tf_type}")
        plan = self.plan(tf_type, None, config)
        applied = self.apply(tf_type, None, plan, config)
        _no_errors(applied.diagnostics, f"apply create {tf_type}")
        state = self.value(applied.new_state, "resource", tf_type)
        require(isinstance(state, dict), f"apply create {tf_type}: no new state")
        self.last_identity = _identity_of(self, applied.new_identity, tf_type) \
            if applied.HasField("new_identity") else None
        return sample, tf_type, config, state

    def read(self, tf_type: str, state: dict, private: bytes = b"", identity: Any = None) -> Any:
        """``ReadResource`` of ``state`` (with its ``private`` and identity, as
        Terraform sends them after an import)."""
        request = tf.ReadResource.Request(type_name=tf_type, current_state=self.dv(state, "resource", tf_type),
                                          private=private)
        if identity is not None:
            request.current_identity.CopyFrom(identity)
        response = self.stub.ReadResource(request)
        _no_errors(response.diagnostics, f"read {tf_type}")
        return self.value(response.new_state, "resource", tf_type)

    def delete(self, tf_type: str, state: dict) -> None:
        plan = self.plan(tf_type, state, None)
        require(self.value(plan.planned_state, "resource", tf_type) is None,
                f"plan destroy {tf_type}: planned state must be null")
        applied = self.apply(tf_type, state, plan, None)
        _no_errors(applied.diagnostics, f"apply delete {tf_type}")
        require(self.value(applied.new_state, "resource", tf_type) is None,
                f"apply delete {tf_type}: new state must be null")


def _identity_of(kit: PlainKit, response_identity: Any, tf_type: str) -> Any:
    data = response_identity.identity_data
    return kit.value(data, "identity", tf_type) if _set(data) else None


@_cleaning
def plain_check_schema(kit: PlainKit) -> None:
    metadata = kit.stub.GetMetadata(tf.GetMetadata.Request())
    _no_errors(metadata.diagnostics, "metadata")
    schema = kit.schema
    resources = [r.type_name for r in metadata.resources]
    require(resources, "metadata: no resources")
    for name in resources:
        require(name in schema.resource_schemas, f"metadata lists {name} without a schema")
    identities = kit.stub.GetResourceIdentitySchemas(tf.GetResourceIdentitySchemas.Request()).identity_schemas
    scope = getattr(kit.driver, "identity_schemas", "all")
    require(scope in ("all", "samples"), f"driver identity_schemas = {scope!r}: all or samples")
    samples = {kit.driver.tf_type(sample.type) for sample in kit.driver.samples().values()}
    for name in resources if scope == "all" else sorted(samples):
        require(name in identities and identities[name].identity_attributes, f"{name}: no identity schema")
    for listed in metadata.list_resources:
        require(listed.type_name in schema.list_resource_schemas, f"list resource {listed.type_name} has no schema")
    data_sources = [d.type_name for d in metadata.data_sources]
    require(kit.driver.identity_data_source() in data_sources, "the curated identity data source is not served")


@_cleaning
def plain_check_configure(kit: PlainKit) -> None:
    good = kit.driver.provider_config()
    _no_errors(kit.stub.ValidateProviderConfig(tf.ValidateProviderConfig.Request(
        config=kit.dv(good, "provider"))).diagnostics, "validate provider config")
    invalid = getattr(kit.driver, "invalid_provider_config", None)
    if invalid is not None:  # without the hook: nothing a provider must refuse is known (module docstring)
        bad_config = invalid()
        bad = kit.stub.ValidateProviderConfig(tf.ValidateProviderConfig.Request(config=kit.dv(bad_config,
                                                                                             "provider")))
        require(_errors(bad.diagnostics), f"an invalid provider config must be refused: {bad_config!r}")
    kit.configure()


def _same_value(driver: Any, type_name: str, name: str, got: Any, want: Any) -> bool:
    """Equal, or equivalent by the driver's optional ``equivalent`` hook."""
    if got == want:
        return True
    same = getattr(driver, "equivalent", None)
    return bool(same is not None and same(type_name, name, got, want))


def _differences(planned: Any, prior: dict[str, Any], unknown: set[str], config: dict[str, Any]) -> str:
    """What a plan changes from ``prior``, per attribute (unknown: planned
    unknown, the provider recomputing it), with the configuration's value: the
    message names the attribute a real cloud answered unlike the plan expects
    (a value the configuration leaves null, an equivalent spelling)."""
    if not isinstance(planned, dict):
        return f"planned {planned!r}"
    parts = []
    for name in sorted(set(planned) | set(prior)):
        if name in unknown:
            parts.append(f"{name}: unknown (prior {prior.get(name)!r})")
        elif planned.get(name) != prior.get(name):
            parts.append(f"{name}: planned {planned.get(name)!r}, prior {prior.get(name)!r}, "
                         f"config {config.get(name)!r}")
    return "; ".join(parts)


def _list_config(kit: PlainKit, type_name: str, tf_type: str, tags: dict[str, str]) -> dict[str, Any] | None:
    """The list step's configuration: the driver's ``list_config``, else a
    ``tags`` filter when the list schema has one; None: no list step."""
    if tf_type not in kit.schema.list_resource_schemas:
        return None
    hook = getattr(kit.driver, "list_config", None)
    if hook is not None:
        return hook(type_name, dict(tags))
    if "tags" not in cty.block_type(kit.schema.list_resource_schemas[tf_type].block).attrs:
        return None
    return {"tags": dict(tags)}


@_cleaning
def plain_check_lifecycle(kit: PlainKit) -> None:
    """create → read → no-op plan → update → replace plan → import → list → delete."""
    kit.configure()
    stack = "plain-" + uuid.uuid4().hex[:6]
    sample, tf_type, config, state = kit.create("tagged", stack, "life")
    attributes = kit.attributes(tf_type)
    identity_keys = [a.name for a in kit.stub.GetResourceIdentitySchemas(
        tf.GetResourceIdentitySchemas.Request()).identity_schemas[tf_type].identity_attributes]
    # the identity the create answered (its attributes need not be resource
    # attributes: account_id, region), else the identity attributes of the state
    identity = kit.last_identity if isinstance(kit.last_identity, dict) else \
        {k: state.get(k) for k in identity_keys}
    require(all(identity.get(k) is not None for k in identity_keys),
            f"create: identity {identity_keys} not answered: {identity}")
    read = kit.read(tf_type, state)
    require(read == state, f"read after create differs: {read} != {state}")

    noop = kit.plan(tf_type, state, config)
    noop_planned = kit.value(noop.planned_state, "resource", tf_type)
    require(noop_planned == state, "no-op plan must equal the prior state: "
            + _differences(noop_planned, state, kit.unknown_names(noop, tf_type), config))
    require(not noop.requires_replace, "no-op plan must not require replace")

    require(sample.update, "tagged sample must define an update")
    updated_config = kit.config(tf_type, {**config, **sample.update})
    plan = kit.plan(tf_type, state, updated_config)
    require(not plan.requires_replace, f"update plan must not replace: {plan.requires_replace}")
    applied = kit.apply(tf_type, state, plan, updated_config)
    _no_errors(applied.diagnostics, "apply update")
    state = kit.value(applied.new_state, "resource", tf_type)
    for key, value in sample.update.items():
        require(state.get(key) == value, f"update: {key} = {state.get(key)!r}, want {value!r}")
    planned = kit.value(plan.planned_state, "resource", tf_type)
    unknown = kit.unknown_names(plan, tf_type)
    for name, value in planned.items():  # apply honours the plan except where it planned unknowns
        if name not in unknown and name in attributes and not attributes[name].write_only:
            require(state.get(name) == value, f"apply changed {name}: planned {value!r}, got {state.get(name)!r}")

    if sample.replace:
        replace_plan = kit.plan(tf_type, state, kit.config(tf_type, {**updated_config, **sample.replace}))
        paths = {p.steps[0].attribute_name for p in replace_plan.requires_replace}
        require(set(sample.replace) <= paths, f"create-only change must require replace: {paths}")

    imported = kit.stub.ImportResourceState(tf.ImportResourceState.Request(
        type_name=tf_type, identity=tf.ResourceIdentityData(identity_data=kit.dv(identity, "identity", tf_type))))
    _no_errors(imported.diagnostics, "import")
    require(len(imported.imported_resources) == 1, "import must return one resource")
    resource = imported.imported_resources[0]
    imported_state = kit.value(resource.state, "resource", tf_type)
    require(isinstance(imported_state, dict), "import: no state")
    # Terraform (and the engine's import) reads what was imported before using
    # it: an importer may answer the identity alone (SDKv2 passthrough)
    imported_state = kit.read(tf_type, imported_state, resource.private,
                              resource.identity if resource.HasField("identity") else None)
    require(isinstance(imported_state, dict), "read after import: no state")
    for name, value in state.items():
        # nested blocks are not among the plain attributes, and a block itself
        # is never sensitive (only attributes inside it can be)
        attribute = attributes.get(name)
        if attribute is None or not attribute.sensitive:
            got = imported_state.get(name)
            require(_same_value(kit.driver, sample.type, name, got, value), f"import: {name} = {got!r}, want {value!r}")

    list_config = _list_config(kit, sample.type, tf_type, {"buldoz:stack": stack})
    if list_config is not None:
        hooked = getattr(kit.driver, "list_config", None) is not None

        def listed() -> list[Any]:
            events = list(kit.stub.ListResource(tf.ListResource.Request(
                type_name=tf_type, config=kit.dv(list_config, "list", tf_type), include_resource_object=True)))
            for event in events:
                _no_errors(event.diagnostic, "list")
            return [_identity_of(kit, e.identity, tf_type) for e in events]

        # the kit's own tag filter lists exactly its object; a driver's list
        # configuration may list more (no tag filter): the object is among them
        def good(found: list[Any]) -> bool:
            return identity in found if hooked else found == [identity]

        found = eventually(listed, good, _lag(kit.driver))
        require(good(found), f"list by owner tag: {found}, want {'among them ' if hooked else ''}[{identity}]")

    kit.delete(tf_type, state)
    require(kit.read(tf_type, state) is None, "read after delete must return a null state")


@_cleaning
def plain_check_unknowns(kit: PlainKit) -> None:
    """A create plan leaves computed-only attributes unknown: real cty unknowns in
    msgpack; in JSON (no unknown) null in planned_state and listed in planned_private."""
    kit.configure()
    sample = kit.sample("tagged")
    tf_type = kit.driver.tf_type(sample.type)
    config = kit.config(tf_type, sample.desired("unk"))
    plan = kit.plan(tf_type, None, config)
    unknown = kit.unknown_names(plan, tf_type)
    planned = kit.value(plan.planned_state, "resource", tf_type)
    computed_only = [n for n, a in kit.attributes(tf_type).items() if a.computed and not a.optional]
    for name in computed_only:
        shown = cty.is_unknown(planned.get(name)) if kit.encoding == "msgpack" else planned.get(name) is None
        require(name in unknown and shown, f"create plan: {name} must be unknown")


@_cleaning
def plain_check_tag_after_create(kit: PlainKit) -> None:
    kit.configure()
    _, tf_type, _, state = kit.create("late_tag", _stack("plain-late"), "late")
    require(kit.read(tf_type, state) == state, "late-tag type: read differs from the applied state")
    tags_attr = next(iter(kit.driver.tags_config(kit.sample("late_tag").type, {"k": "v"})))
    require(state.get(tags_attr), "tags must be set by the same ApplyResourceChange")
    kit.delete(tf_type, state)


@_cleaning
def plain_check_composite(kit: PlainKit) -> None:
    """Every step of a composite runs within one ApplyResourceChange."""
    if "composite" not in kit.driver.samples():
        return
    kit.configure()
    sample, tf_type, config, state = kit.create("composite", _stack("plain-comp"), "comp")
    for name, value in config.items():
        if value is not None and not kit.attributes(tf_type)[name].write_only:
            require(state.get(name) == value, f"composite create: {name} = {state.get(name)!r}, want {value!r}")
    kit.delete(tf_type, state)


@_cleaning
def plain_check_lro(kit: PlainKit) -> None:
    """Long-running operations complete within one blocking ApplyResourceChange."""
    kit.configure()
    _, tf_type, _, state = kit.create("lro", _stack("plain-lro"), "slow")
    require(kit.read(tf_type, state) is not None, "LRO create must have completed when apply returns")
    kit.delete(tf_type, state)
    require(kit.read(tf_type, state) is None, "LRO delete must have completed when apply returns")


@_cleaning
def plain_check_secrets(kit: PlainKit) -> None:
    kit.configure()
    sample, tf_type, _, state = kit.create("secret", _stack("plain-sec"), "sec")
    attributes = kit.attributes(tf_type)
    if sample.generated:
        require(attributes[sample.generated].sensitive, f"{sample.generated} must be sensitive in the schema")
        require(state.get(sample.generated), "the generated secret must be in the state returned by create")
        require(kit.read(tf_type, state).get(sample.generated) == state[sample.generated],
                "read must keep the generated secret it cannot fetch again")
    if sample.write_only:
        require(attributes[sample.write_only].write_only, f"{sample.write_only} must be write_only")
        require(state.get(sample.write_only) is None, "write-only values are never in state")
    kit.delete(tf_type, state)


@_cleaning
def plain_check_fault_diagnostics(kit: PlainKit) -> None:
    """Failures are error diagnostics whose summary carries the provider code
    (05 § Errors in fallback) — but one ``Throttled`` answer: a plain provider
    sends a throttled call again inside (nobody resends an ApplyResourceChange),
    so the create succeeds."""
    kit.configure()
    sample = kit.sample("tagged")
    tf_type = kit.driver.tf_type(sample.type)
    for name in kit.driver.injectable_classes():
        code = kit.driver.inject("create", sample.type, name)
        config = kit.config(tf_type, sample.desired("fault"))
        plan = kit.plan(tf_type, None, config)
        with kit.as_is():  # the kit asks nothing again: what comes back is the provider's answer
            applied = kit.apply(tf_type, None, plan, config)
        if name == "Throttled":
            _no_errors(applied.diagnostics, "create throttled once (a plain provider retries inside)")
            require(kit.value(applied.new_state, "resource", tf_type) is not None,
                    "create throttled once: no state (a plain provider retries inside)")
            kit.cleanup()  # the next class creates the same desired object
            continue
        errors = _errors(applied.diagnostics)
        require(errors, f"{name}: injected failure not reported as an error diagnostic")
        require(errors[0].summary, f"{name}: empty diagnostic summary")
        if code:
            require(code in errors[0].summary, f"{name}: code {code!r} not in summary {errors[0].summary!r}")
        require(kit.value(applied.new_state, "resource", tf_type) is None,
                f"{name}: a failed create must leave no state")


@_cleaning
def plain_check_identity_data_source(kit: PlainKit) -> None:
    kit.configure()
    source = kit.driver.identity_data_source()
    config = kit.dv(dict.fromkeys(kit.type_of("data", source).attrs), "data", source)
    response = kit.stub.ReadDataSource(tf.ReadDataSource.Request(type_name=source, config=config))
    _no_errors(response.diagnostics, "identity data source")
    state = kit.value(response.state, "data", source) or {}
    for key, value in kit.driver.expected_identity().items():
        require(state.get(key) == value, f"identity data source: {key} = {state.get(key)!r}, want {value!r}")


def _tf_types(fn: Any) -> tuple[list[cty.Type], cty.Type | None, cty.Type]:
    """(parameter types, variadic type or None, return type) of a tfplugin ``Function``."""
    variadic = cty.parse_type(fn.variadic_parameter.type) if fn.HasField("variadic_parameter") else None
    return [cty.parse_type(p.type) for p in fn.parameters], variadic, cty.parse_type(getattr(fn, "return").type)


def _plain_calls(stub: Any, declared: Any, calls: list[tuple[str, list[Any]]]) -> list[tuple[str, Any]]:
    """``CallFunction`` per call, arguments in msgpack typed by the provider's
    own signature (as Terraform sends them): ``("value", JCS bytes)`` or
    ``("error", text)``."""
    from buldoz_core import canonicalize

    from .functions import bare_name, jsonable

    out = []
    for ref, args in calls:
        name = bare_name(ref)
        require(name in declared, f"function {ref}: not in GetFunctions")
        params, variadic, returns = _tf_types(declared[name])
        types = [params[i] if i < len(params) else (variadic or cty.DYNAMIC) for i in range(len(args))]
        response = stub.CallFunction(tf.CallFunction.Request(name=name, arguments=[
            tf.DynamicValue(msgpack=cty.encode_msgpack(a, t)) for a, t in zip(args, types, strict=True)]))
        if response.HasField("error") and response.error.text:
            out.append(("error", response.error.text))
        else:
            value = cty.decode_msgpack(response.result.msgpack, returns) if response.result.msgpack else None
            out.append(("value", canonicalize(jsonable(value))))
    return out


def _declared_functions(stub: Any) -> Any:
    """``GetFunctions`` after ``GetProviderSchema``, the order Terraform core
    (and the engine) asks in: hashicorp/aws 6.75's plugin mux answers every
    later ``CallFunction`` "Duplicate function" when ``GetFunctions`` is a
    process's first call."""
    stub.GetProviderSchema(tf.GetProviderSchema.Request())
    return stub.GetFunctions(tf.GetFunctions.Request()).functions


@_cleaning
def plain_check_functions(kit: PlainKit) -> None:
    """20 § Purity contract and kit checks, plain: ``GetFunctions`` names
    exactly the driver's ``function_entries()`` (bare names) with their
    signatures (parameter names, types, nullability, variadic parameter,
    return type); ``CallFunction`` over each of ``function_vectors()`` (msgpack
    typed by the provider's signature, as Terraform sends them) answers
    values of the return schema, byte-identical (JCS) when called again —
    and, with the driver's ``fresh_channel()``, on a new process never
    configured (served before ``ConfigureProvider``); each of
    ``function_refusals()`` is a ``FunctionError``, the same text when
    repeated. A provider declaring no function, with a driver naming none,
    passes."""
    import json as _json

    from .functions import bare_name, tf_function

    entries, vectors, refusals = _function_hooks(kit.driver)
    calls = _function_calls(entries, vectors) if entries else []
    first = None
    fresh = getattr(kit.driver, "fresh_channel", None)
    if fresh is not None and calls:
        with fresh() as channel:  # never configured: the schema, GetFunctions, then the calls
            other = PlainKit(channel, kit.driver, protocol=kit.protocol)
            first = _plain_calls(other.stub, _declared_functions(other.stub), calls)
    declared = _declared_functions(kit.stub)
    want = {bare_name(ref): ref for ref in entries}
    require(set(declared) == set(want),
            f"GetFunctions: {sorted(declared)}, the bundle's entries {sorted(want)} (function_entries)")
    for name, ref in sorted(want.items()):
        got, expected = declared[name], tf_function(entries[ref], tf)
        require([(p.name, cty.parse_type(p.type), p.allow_null_value) for p in got.parameters] ==
                [(p.name, cty.parse_type(p.type), p.allow_null_value) for p in expected.parameters],
                f"function {ref}: GetFunctions parameters differ from the bundle's entry")
        require(got.HasField("variadic_parameter") == expected.HasField("variadic_parameter") and (
            not got.HasField("variadic_parameter") or
            (got.variadic_parameter.name, cty.parse_type(got.variadic_parameter.type)) ==
            (expected.variadic_parameter.name, cty.parse_type(expected.variadic_parameter.type))),
            f"function {ref}: GetFunctions variadic parameter differs from the bundle's entry")
        require(cty.parse_type(getattr(got, "return").type) == cty.parse_type(getattr(expected, "return").type),
                f"function {ref}: GetFunctions return type differs from the bundle's entry")
    if not calls:
        return
    once, again = _plain_calls(kit.stub, declared, calls), _plain_calls(kit.stub, declared, calls)
    for (ref, args), a, b in zip(calls, once, again, strict=True):
        require(a[0] == "value", f"function {ref}{tuple(args)}: refused a valid call: {a[1]}")
        require(a == b, f"function {ref}{tuple(args)}: not pure: {a[1]!r} then {b[1]!r}")
        problem = _schema_problem(entries[ref]["return"]["schema"], _json.loads(a[1]))
        require(problem is None, f"function {ref}{tuple(args)}: the result fails the return schema: {problem}")
    if first is not None:
        for (ref, args), a, b in zip(calls, first, once, strict=True):
            require(a == b, f"function {ref}{tuple(args)}: not pure across processes: {a[1]!r} on a fresh "
                    f"process, {b[1]!r} here" if a[0] == "value" else
                    f"function {ref}{tuple(args)}: refused before ConfigureProvider: {a[1]}")
    bad = [(ref, list(args)) for ref in sorted(refusals) for args in refusals[ref]]
    if bad:
        once, again = _plain_calls(kit.stub, declared, bad), _plain_calls(kit.stub, declared, bad)
        for (ref, args), a, b in zip(bad, once, again, strict=True):
            require(a[0] == "error", f"function {ref}{tuple(args)}: out-of-range arguments must be a FunctionError, "
                    f"got {a[1]!r}")
            require(a == b, f"function {ref}{tuple(args)}: refusal not deterministic: {a[1]!r} then {b[1]!r}")


PLAIN_CHECKS: list[Callable[[PlainKit], None]] = [
    plain_check_schema,
    plain_check_configure,
    plain_check_lifecycle,
    plain_check_unknowns,
    plain_check_tag_after_create,
    plain_check_composite,
    plain_check_lro,
    plain_check_secrets,
    plain_check_fault_diagnostics,
    plain_check_identity_data_source,
    plain_check_functions,
]
