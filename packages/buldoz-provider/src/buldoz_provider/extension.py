"""A registry-driven ``buldoz.v1.Extension`` service (05) over a cloud
operation API: everything the extension does is decided by the registry
entries (identity, tags, composites, LRO, observe selectors); the provider
supplies only the operations, the ``Describe`` answer and its pid format.

A provider subclasses ``Extension`` and implements:

- ``_client()``: an object with ``cloud(op, /, **params)``, the cloud
  operation API below, raising ``CloudError`` (``buldoz_provider.errors``);
- ``Describe`` (kind, config schema, capabilities, concurrency…);
- ``pid_for`` / ``identifier_from_pid``: its pid format.

The operation API is the fake cloud's (the engine's fake provider,
``buldoz_fake/PROTOCOL.md`` in buldoz-dev/buldoz, has the full table):
``config`` (``{extension, profile, owned_types}``: plain mode, ownership
codec profile, tag index), ``whoami``, ``create``, ``read``, ``update``,
``delete``, ``tag``, ``untag``, ``list`` (selectors ``by_ids``,
``by_natural_key``, ``by_owner``, ``children_of``, ``unowned_since``,
``inventory``; a listing selector may answer in pages: ``next_token``, sent
back as ``next_token`` for the next page, ``list_pages``), ``poll``, ``find_by_token``, ``owned_types``, ``events``,
``put_secret``, ``get_secret``, ``secret_meta``, ``kms_wrap``,
``kms_unwrap``; each call may carry ``auth`` (``{phase, credentials}``, the
caller: ``CloudSession``). A cloud whose ``config`` says ``update_applied``
also gets ``applied`` on ``update``: the request's ``prior.applied`` when the
engine knows it (HMACs for sensitive values), so a cloud that keeps the nested
members of an object it is not sent tells one the program removed (in
``applied``) from one it never named (05 § apply, Nested members); a cloud
without the key never gets it. Reads and mutations answer *views*
``{pid, type, identifier, properties, etag, created_at, status}``;
mutations ``{"done": view}`` or ``{"pending": {token, identifier}}``.
Values cross the wire as JSON (``JsonValue``).

``ObserveBatch`` sends ``Progress`` after every call of the operation API
made for a request (and every ``progress.step()`` the cloud code reports): a
provider may declare ``capabilities.observe_progress`` (05 § observe,
silence timeout).

When ``config`` says ``extension: false``, every RPC answers gRPC
``UNIMPLEMENTED``: the provider then looks like a plain Terraform provider
(07 § Plain-provider mode), served by ``buldoz_provider.plain``.

Functions (20): a provider declaring functions hands them to ``Extension``
(``functions=``, a ``functions.Functions``), lists them in its ``Describe``
(``describe_functions()``); ``CallFunctions`` serves them, phase-less and
credential-less.

Permissions (18, proposal; M7.2): a provider serving the capability
returns it from ``permissions_capability()`` (and puts it in its
``Describe``), maps each call of the operation API to its native
permissions in ``call_requirements()`` (the SDK knows which calls each
engine operation makes: ``permissions.calls_for``), and implements
``render_permission_documents()`` / ``check_permissions()`` for the formats
and the check it advertises. ``Permissions`` and
``RenderPermissionDocuments`` are pure: no cloud call.
"""

from __future__ import annotations

import base64
import contextvars
import json
import queue
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, Protocol

import grpc
from google.protobuf import duration_pb2, timestamp_pb2

from . import progress
from .errors import CloudError
from .functions import Function, Functions  # noqa: F401 - Functions: the constructor's type
from .gen.buldoz.v1 import extension_pb2 as pb
from .gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from .permissions import (
    Call,
    Query,
    calls_for,
    labels_for,
    query_from_pb,
    requirement_from_pb,
    requirement_pb,
)
from .registry import Registry, TypeSpec, strip_paths
from .tags import dropped_tags, put_tags, tag_map, tags_in_format, tags_list

__all__ = ["CODECS", "PHASE_NAMES", "CloudClient", "CloudError", "CloudSession", "Extension", "error_pb",
           "from_jv", "instance_of", "jv", "list_pages", "path_of", "tags_dict", "tags_value", "ts"]

# 05 error taxonomy (class names of CloudError) → proto enum.
ERROR_CLASSES = {
    "Transient": pb.Error.TRANSIENT,
    "Throttled": pb.Error.THROTTLED,
    "AlreadyExists": pb.Error.ALREADY_EXISTS,
    "PreconditionFailed": pb.Error.PRECONDITION_FAILED,
    "DependencyViolation": pb.Error.DEPENDENCY_VIOLATION,
    "OperationInProgress": pb.Error.OPERATION_IN_PROGRESS,
    "NotFound": pb.Error.NOT_FOUND,
    "Invalid": pb.Error.INVALID,
    "Forbidden": pb.Error.FORBIDDEN,
    "QuotaExceeded": pb.Error.QUOTA_EXCEEDED,
    "Fatal": pb.Error.FATAL,
}

# Ownership codecs per tag profile (``config``'s ``profile``; 03 § Ownership codec per backend).
CODECS = {
    "aws": ("buldoz:", r"[\p{L}\p{Z}\p{N}_.:/=+\-@]", 256, True),
    "azure": ("buldoz:", r"[\s\S]", 256, True),  # values: any character (names exclude <>%&\?/)
    "gcp": ("buldoz-", r"[a-z0-9_-]", 63, False),
}


# --------------------------------------------------------------------------- helpers


def jv(value: Any) -> pb.JsonValue:
    return pb.JsonValue(json=json.dumps(value, ensure_ascii=False).encode("utf-8"))


def from_jv(value: pb.JsonValue) -> Any:
    return json.loads(value.json) if value.json else None


def path_of(*names: str) -> pb.AttributePath:
    return pb.AttributePath(steps=[pb.AttributePath.Step(attribute_name=n) for n in names])


def ts(seconds: float) -> timestamp_pb2.Timestamp:
    out = timestamp_pb2.Timestamp()
    out.FromNanoseconds(int(seconds * 1e9))
    return out


def error_pb(exc: CloudError) -> pb.Error:
    err = pb.Error(
        **{"class": ERROR_CLASSES.get(exc.error_class or "", pb.Error.FATAL)},
        message=exc.message or "",
        raw=pb.Error.Raw(code=exc.code or "", message=exc.message or ""),
    )
    if exc.retry_after:
        err.retry_after.CopyFrom(duration_pb2.Duration(nanos=int((exc.retry_after % 1) * 1e9),
                                                       seconds=int(exc.retry_after)))
    # Expired credentials: the engine refreshes the phase's credentials and
    # retries once (10 § Expiry, 05 § Error taxonomy).
    if (exc.code or "") in EXPIRED_CREDENTIAL_CODES:
        err.refresh_credentials = True
    return err


EXPIRED_CREDENTIAL_CODES = frozenset({"ExpiredToken", "ExpiredTokenException", "RequestExpired"})


def instance_of(backend: pb.BackendConfig) -> dict[str, Any]:
    config = from_jv(backend.config) or {}
    return {k: config[k] for k in ("partition", "account", "region") if k in config}


def tags_dict(view: dict[str, Any], spec: TypeSpec) -> dict[str, str]:
    if not spec.tag_property:
        return {}
    return tag_map(view.get("properties", {}).get(spec.tag_property))


def tags_value(tags: dict[str, str], spec: TypeSpec) -> Any:
    """``tags`` as the value of ``spec``'s tag property, in its ``tag_format``."""
    return tags_in_format(tags, spec.ownership.get("tag_format"))


PHASE_NAMES = {pb.PHASE_RESOLVE: "resolve", pb.PHASE_OBSERVE: "observe", pb.PHASE_SECRETS: "secrets",
               pb.PHASE_APPLY: "apply"}


_TOKEN_PREFIX = "bdzlro1:"


def _wrap_token(token: str, then: dict[str, Any]) -> str:
    """A cloud LRO token with the work left for its end (``then``)."""
    data = json.dumps({"token": token, "then": then}, sort_keys=True, separators=(",", ":")).encode()
    return _TOKEN_PREFIX + base64.urlsafe_b64encode(data).decode("ascii")


def _unwrap_token(token: str) -> tuple[str, dict[str, Any] | None]:
    if not token.startswith(_TOKEN_PREFIX):
        return token, None
    try:
        data = json.loads(base64.urlsafe_b64decode(token[len(_TOKEN_PREFIX):]))
        return data["token"], data["then"]
    except (ValueError, KeyError, TypeError):
        raise CloudError({"class": "Invalid", "code": "BadLroToken", "message": "malformed LRO token"}) from None


class CloudClient(Protocol):
    """The cloud operation API a provider implements (module docstring)."""

    def cloud(self, op: str, /, **params: Any) -> Any: ...


class CloudSession:
    """The cloud operation API as one caller uses it: drops ``None``
    parameters (optional on the wire) and forwards who is calling (``auth``:
    the phase and the credentials the engine handed for it, 10)."""

    def __init__(self, client: CloudClient, auth: dict[str, Any] | None = None):
        self._client = client
        self._auth = auth

    def cloud(self, op: str, /, **params: Any) -> Any:
        out = {k: v for k, v in params.items() if v is not None}
        if self._auth is not None:
            out["auth"] = self._auth
        result = self._client.cloud(op, **out)
        progress.step()  # 05 § observe: one step of the running ObserveBatch request
        return result


class _Failed:
    """An exception of ``ObserveBatch``'s helper thread, raised again on the answering one."""

    def __init__(self, exc: BaseException):
        self.exc = exc


def list_pages(cloud: CloudSession, /, **params: Any) -> Iterator[dict[str, Any]]:
    """The pages of one ``list`` call: a listing selector may answer
    ``next_token``, sent back for the next page until a page has none."""
    token = None
    while True:
        page = cloud.cloud("list", **params, next_token=token)
        yield page
        token = page.get("next_token")
        if not token:
            return


# --------------------------------------------------------------------------- extension


class Extension(pb_grpc.ExtensionServicer):
    """``index``: the bundle's ``{type: entry hash}`` (``Describe``'s types)."""

    # partition of the ambient identity when the backend config names none (WhoAmI)
    default_partition: str | None = None

    def __init__(self, registry: Registry, index: dict[str, str], functions: Functions | None = None):
        self._registry = registry
        self._index = index
        # 20: the functions the provider declares (``Describe.functions``,
        # ``CallFunctions``); None or empty: none, CallFunctions UNIMPLEMENTED
        self.functions = functions
        self._credentials: dict[tuple[str, int], Any] = {}
        self._lock = threading.Lock()

    # -- plumbing ----------------------------------------------------------------

    def _instance(self, backend: pb.BackendConfig) -> dict[str, Any]:
        """The backend instance handed to the cloud operations (hook: a
        provider adds the config keys its operations need, e.g. the AWS
        provider's per-type API choice)."""
        return instance_of(backend)

    def _client(self) -> CloudClient:
        """The cloud operation API (hook: every provider implements it; called
        on every operation, from the gRPC server's threads)."""
        raise NotImplementedError

    def pid_for(self, spec: TypeSpec, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
        """The pid of an object (hook: the provider's pid format, as its views carry)."""
        raise NotImplementedError

    def identifier_from_pid(self, spec: TypeSpec, pid: str) -> dict[str, Any]:
        """Parse a pid of this provider's format (hook)."""
        raise NotImplementedError

    def _cloud(self, request: Any = None) -> CloudSession:
        """The operation API, acting with the credentials of ``request``'s
        (backend, phase) when given (10: one identity per phase)."""
        client = self._client()
        if request is None:
            return CloudSession(client)
        with self._lock:
            credentials = self._credentials.get((request.backend.backend_id, request.phase))
        return CloudSession(client, {"phase": PHASE_NAMES.get(request.phase), "credentials": credentials})

    def _gate(self, context: grpc.ServicerContext, backend: pb.BackendConfig | None = None) -> None:
        """Plain-provider mode: every Extension RPC is UNIMPLEMENTED."""
        instance = self._instance(backend) if backend is not None and backend.config.json else None
        config = self._cloud().cloud("config", **({"instance": instance} if instance else {}))
        if not config["extension"]:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, "buldoz.v1.Extension is switched off (plain mode)")

    def _spec(self, type_name: str, context: grpc.ServicerContext) -> TypeSpec:
        try:
            return self._registry.get(type_name)
        except KeyError:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"unknown type {type_name!r}")
            raise  # unreachable

    def _sensitive(self, spec: TypeSpec, properties: dict[str, Any]) -> list[pb.AttributePath]:
        return [path_of(p) for p in sorted(properties) if spec.meta(p).get("sensitive")]

    def _observation(self, spec: TypeSpec, view: dict[str, Any], via: int) -> pb.Observation:
        props = view.get("properties", {})
        obs = pb.Observation(
            pid=view["pid"],
            identifier=jv(view["identifier"]),
            type=spec.name,
            properties=pb.MarkedValue(value=jv(props), sensitive_paths=self._sensitive(spec, props)),
            tags=tags_dict(view, spec),
            etag=view.get("etag", ""),
            via=via,
        )
        obs.observed_at.CopyFrom(ts(time.time()))
        if view.get("created_at"):
            obs.created_at.CopyFrom(ts(view["created_at"]))
        return obs

    def _done(self, spec: TypeSpec, view: dict[str, Any], generated: dict[str, Any] | None = None):
        props = dict(view.get("properties", {}))
        props.update(generated or {})
        return pb.OperationResult(done=pb.OperationResult.Done(
            pid=view["pid"],
            identifier=jv(view["identifier"]),
            properties=pb.MarkedValue(value=jv(props), sensitive_paths=self._sensitive(spec, props)),
            etag=view.get("etag", ""),
        ))

    def _result(self, spec: TypeSpec, result: dict[str, Any], then: dict[str, Any] | None = None
                ) -> pb.OperationResult:
        """``then``: what is left to do once a pending operation finishes,
        carried in its token (opaque to the engine, and it MUST survive
        restarts, 05: so the token holds it, not this process)."""
        if "pending" in result:
            pending = result["pending"]
            token = _wrap_token(pending["token"], then) if then else pending["token"]
            return pb.OperationResult(pending=pb.OperationResult.Pending(
                lro_token=token, identifier=jv(pending.get("identifier")),
                retry_after=duration_pb2.Duration(nanos=100_000_000),
            ))
        done = result["done"]
        if "properties" not in done:  # delete: {pid, deleted}
            return pb.OperationResult(done=pb.OperationResult.Done(pid=done.get("pid", "")))
        return self._done(spec, done, done.get("generated"))

    # -- describe / identity ---------------------------------------------------------

    def UpdateCredentials(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        with self._lock:
            self._credentials[(request.backend.backend_id, request.phase)] = from_jv(request.credentials)
        return pb.UpdateCredentialsResponse()

    def WhoAmI(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        with self._lock:
            credentials = self._credentials.get((request.backend.backend_id, request.phase))
        if credentials is None:  # ambient: the identity the backend config names
            instance = self._instance(request.backend)
            credentials = {"account": instance.get("account"),
                           "partition": instance.get("partition", self.default_partition)}
        try:
            who = self._cloud(request).cloud("whoami", credentials=credentials)
        except CloudError as exc:
            return pb.WhoAmIResponse(error=error_pb(exc))
        return pb.WhoAmIResponse(principal=who["principal"], identity=who["identity"],
                                 ownership_codec=self._codec(self._instance(request.backend)))

    def _codec(self, instance: dict[str, Any] | None) -> pb.OwnershipCodec:
        """Codec of the tag profile of this backend instance (default profile without one)."""
        config = self._cloud().cloud("config", **({"instance": instance} if instance else {}))
        prefix, charset, value_max, case_sensitive = CODECS[config["profile"]]
        return pb.OwnershipCodec(
            keys=pb.OwnershipCodec.Keys(managed_by=prefix + "managed-by", stack=prefix + "stack",
                                        address=prefix + "address"),
            value_charset=charset, value_max=value_max, case_sensitive=case_sensitive,
        )

    # -- observe ---------------------------------------------------------------------

    def ObserveBatch(self, request, context) -> Iterator[pb.ObserveBatchResponse]:  # noqa: N802
        """05 § observe. The requests are read on a helper thread while this one
        answers: besides the results, a ``Progress`` per step of a request (each
        operation API call, each ``progress.step()``), so the engine's silence
        timeout only ends a stream that stopped moving."""
        self._gate(context, request.backend)
        instance = self._instance(request.backend)
        specs = [self._spec(req.type, context) for req in request.requests]
        cloud = self._cloud(request)
        out: queue.SimpleQueue = queue.SimpleQueue()
        stopped = threading.Event()
        end = object()

        def reporter(rid: int) -> Callable[[], None]:
            steps = 0
            lock = threading.Lock()  # cloud code may report from its own threads (copied contexts)

            def report() -> None:
                nonlocal steps
                if stopped.is_set():
                    raise progress.Stopped
                with lock:  # numbered and queued in one go: the steps rise in the stream
                    steps += 1
                    out.put(pb.ObserveBatchResponse(request_id=rid, progress=pb.ObserveBatchResponse.Progress(
                        steps=steps)))

            return report

        def read_all() -> None:
            try:
                for spec, req in zip(specs, request.requests, strict=True):
                    rid = req.request_id
                    with progress.reporting(reporter(rid)):
                        try:
                            for resp in self._observe_one(rid, spec, instance, req, cloud):
                                out.put(resp)
                        except CloudError as exc:
                            out.put(pb.ObserveBatchResponse(request_id=rid, partial=pb.ObserveBatchResponse.Partial(
                                error=error_pb(exc))))
                    if stopped.is_set():
                        return
                    out.put(pb.ObserveBatchResponse(request_id=rid, done=pb.ObserveBatchResponse.Done()))
            except progress.Stopped:
                pass
            except BaseException as exc:  # noqa: BLE001 - raised again on the answering thread
                out.put(_Failed(exc))
            finally:
                out.put(end)

        # the context (contextvars) of this call goes with the work: cloud code may keep its own there
        worker = threading.Thread(target=contextvars.copy_context().run, args=(read_all,), daemon=True,
                                  name="observe-batch")
        worker.start()
        try:
            while (item := out.get()) is not end:
                if isinstance(item, _Failed):
                    raise item.exc
                yield item
        finally:
            stopped.set()  # the engine went away (or we failed): the helper stops at its next step

    def _observe_one(self, rid: int, spec: TypeSpec, instance: dict[str, Any], req, cloud: CloudSession) -> Iterator:
        which = req.WhichOneof("selector")
        via = pb.Observation.BULK

        def emit(views: list[dict[str, Any]]) -> Iterator:
            for view in views:
                yield pb.ObserveBatchResponse(request_id=rid, observation=self._observation(spec, view, via))

        if which in ("by_ids", "by_natural_key"):
            values = [from_jv(v) for v in (req.by_ids.identifiers if which == "by_ids" else req.by_natural_key.keys)]
            if spec.bulk and which in spec.selectors:
                found = cloud.cloud("list", instance=instance, type=spec.name, selector={which: values})
                yield from emit(found["items"])
                for missing in found.get("absent", []):
                    yield pb.ObserveBatchResponse(request_id=rid, absent=pb.ObserveBatchResponse.Absent(
                        identifier=jv(missing)))
                return
            # No list API (or natural key == primary identifier): one read per value.
            via = pb.Observation.READ
            if which == "by_natural_key" and not all(isinstance(v, dict) and set(spec.primary) <= set(v)
                                                     for v in values):
                # Without a list API a natural key is read by identifier: only when it holds one.
                raise CloudError({"class": "Invalid", "code": "NaturalKeyNotIdentifier",
                                  "message": f"{spec.name}: no list API, and its natural key is not its identifier"})
            for value in values:
                identifier = value if which == "by_ids" else {k: value[k] for k in spec.primary}
                try:
                    yield from emit([cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier)])
                except CloudError as exc:
                    if exc.error_class != "NotFound":
                        raise
                    yield pb.ObserveBatchResponse(request_id=rid, absent=pb.ObserveBatchResponse.Absent(
                        identifier=jv(identifier)))
            return
        if which == "by_owner":
            prefix = CODECS[cloud.cloud("config", instance=instance)["profile"]][0]
            selector = {"by_owner": {"tags": {prefix + "managed-by": req.by_owner.encoded_store_id,
                                              prefix + "stack": req.by_owner.encoded_stack}}}
        elif which == "children_of":
            parent_type = req.children_of.parent_pid.split("/")[4]
            parent_spec = self._registry.get(parent_type)
            parent_id = self.identifier_from_pid(parent_spec, req.children_of.parent_pid)
            selector = {"children_of": {"parent_id": next(iter(parent_id.values())), "parent_type": parent_type}}
        elif which == "unowned_since":
            selector = {"unowned_since": {"since": req.unowned_since.since.ToNanoseconds() / 1e9,
                                          "marker_prefixes": ["buldoz:", "buldoz-"]}}
        else:  # inventory (06): unowned objects matching the filter
            selector = {"inventory": from_jv(req.inventory.filter) or {}}
        for page in list_pages(cloud, instance=instance, type=spec.name, selector=selector):
            yield from emit(page["items"])

    def OwnedTypes(self, request, context):  # noqa: N802
        """05 § owned_types (proposal): the cloud's tag index, one call for every type."""
        self._gate(context, request.backend)
        instance = self._instance(request.backend)
        cloud = self._cloud(request)
        try:
            prefix = CODECS[cloud.cloud("config", instance=instance)["profile"]][0]
            out = cloud.cloud("owned_types", instance=instance,
                              tags={prefix + "managed-by": request.encoded_store_id,
                                    prefix + "stack": request.encoded_stack})
        except CloudError as exc:
            return pb.OwnedTypesResponse(error=error_pb(exc))
        return pb.OwnedTypesResponse(types=out["types"], complete_for=out["complete_for"])

    # -- identify / import -------------------------------------------------------------

    def Identify(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        instance = self._instance(request.backend)
        desired = from_jv(request.desired) or {}
        if request.mode == pb.IdentifyRequest.PLAN:
            if spec.assigned != "derived" or not all(k in desired for k in spec.primary):
                return pb.IdentifyResponse(unknown_until_create=pb.IdentifyResponse.UnknownUntilCreate())
            identifier = {k: desired[k] for k in spec.primary}
            return pb.IdentifyResponse(found=pb.IdentifyResponse.Found(
                pid=self.pid_for(spec, instance, identifier), identifier=jv(identifier)))
        try:
            candidates = self._recover_candidates(spec, instance, request, desired, self._cloud(request))
        except CloudError as exc:
            return pb.IdentifyResponse(error=error_pb(exc))
        excluded = set(request.exclude_pids)
        found = [pb.IdentifyResponse.Found(pid=v["pid"], identifier=jv(v["identifier"]))
                 for pid, v in sorted(candidates.items()) if pid not in excluded]
        if not found:
            return pb.IdentifyResponse(not_found=pb.IdentifyResponse.NotFound())
        if len(found) > 1:
            return pb.IdentifyResponse(ambiguous=pb.IdentifyResponse.Ambiguous(candidates=found))
        return pb.IdentifyResponse(found=found[0])

    def _recover_candidates(self, spec, instance, request, desired, cloud: CloudSession) -> dict[str, dict[str, Any]]:
        """Recover mode (05 § identify): try every clue the intent journaled; the
        union of what they find is the candidate set."""
        out: dict[str, dict[str, Any]] = {}

        def read(identifier: dict[str, Any]) -> None:
            try:
                view = cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier)
                out[view["pid"]] = view
            except CloudError as exc:
                if exc.error_class != "NotFound":
                    raise

        if request.pid_expected:
            read(self.identifier_from_pid(spec, request.pid_expected))
        hint = from_jv(request.identifier_hint)
        if hint:
            read(hint)
        if request.ownership_tags and spec.tag_property and "by_owner" in spec.selectors and spec.bulk:
            for page in list_pages(cloud, instance=instance, type=spec.name,
                                   selector={"by_owner": {"tags": dict(request.ownership_tags)}}):
                out.update({v["pid"]: v for v in page["items"]})
        if spec.natural_key and all(k in desired for k in spec.natural_key):
            key = {k: desired[k] for k in spec.natural_key}
            if spec.bulk and "by_natural_key" in spec.selectors:
                found = cloud.cloud("list", instance=instance, type=spec.name, selector={"by_natural_key": [key]})
                out.update({v["pid"]: v for v in found["items"]})
            elif set(spec.natural_key) == set(spec.primary):
                read(key)
        # client_token: like EC2's `client-token` filter, objects created with an
        # idempotency token can be found by it (client-token types only).
        if request.client_token and spec.idempotency == "client_token":
            found = cloud.cloud("find_by_token", instance=instance, type=spec.name, client_token=request.client_token)
            out.update({v["pid"]: v for v in found["items"]})
        return out

    def Import(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        try:
            view = self._cloud(request).cloud("read", instance=self._instance(request.backend), type=spec.name,
                                              identifier=from_jv(request.identifier))
        except CloudError as exc:
            return pb.ImportResponse(error=error_pb(exc))
        return pb.ImportResponse(observation=self._observation(spec, view, pb.Observation.READ))

    # -- apply / poll ----------------------------------------------------------------------

    def Apply(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        try:
            return self._apply(spec, self._instance(request.backend), request, self._cloud(request))
        except CloudError as exc:
            return pb.OperationResult(error=error_pb(exc))

    def _writable(self, spec: TypeSpec, desired: dict[str, Any]) -> dict[str, Any]:
        """What the cloud takes: no read-only property, no provider-assigned part of one."""
        props = {k: v for k, v in desired.items() if k not in spec.read_only and k != spec.tag_property}
        return strip_paths(props, spec.nested_read_only)

    def _owned(self, spec: TypeSpec, prior: pb.Prior) -> list[str]:
        """The tag keys the engine wrote before (03 § owned_tags): ``prior.owned_tags``,
        else (an engine that does not send them) the keys of ``prior.applied``'s tags."""
        if prior.owned_tags:
            return sorted(prior.owned_tags)
        return sorted(tag_map((from_jv(prior.applied) or {}).get(spec.tag_property or "")))

    def _apply(self, spec: TypeSpec, instance: dict[str, Any], request, cloud: CloudSession) -> pb.OperationResult:
        desired = from_jv(request.desired) or {}
        identifier = from_jv(request.identifier)
        ownership = dict(request.ownership_tags) if spec.tag_property else {}
        wanted_tags = {**tag_map(desired.get(spec.tag_property or "")), **ownership}
        step = request.step or None

        if request.op == pb.ApplyRequest.CREATE:
            props = self._writable(spec, desired)
            if spec.steps:  # composite: the create step only takes what it covers
                covers = {str(p[0]) for s in spec.steps if s["name"] == "create" for p in s.get("covers", [])}
                props = {k: v for k, v in props.items() if k in covers}
            if spec.tag_property and spec.tag_on_create:
                props[spec.tag_property] = tags_value(wanted_tags, spec)
            result = cloud.cloud("create", instance=instance, type=spec.name, properties=props,
                                 client_token=request.client_token or None)
            if not spec.tag_property or spec.tag_on_create or not wanted_tags:
                return self._result(spec, result)
            # No tag on create (05 § apply): create, then tag — in this Apply, or in
            # the Poll that sees a pending create finish (the token carries the tags).
            if "pending" in result:
                return self._result(spec, result, then={"tag_created": wanted_tags})
            return self._tag_created(cloud, spec, instance, result["done"], wanted_tags)

        if request.op == pb.ApplyRequest.DELETE:
            return self._result(spec, cloud.cloud("delete", instance=instance, type=spec.name,
                                                  identifier=identifier, step=step if step == "empty" else None))

        if request.op != pb.ApplyRequest.UPDATE:
            raise CloudError({"class": "Invalid", "code": "BadOp", "message": f"op {request.op}"})
        etag = request.prior.etag or None
        applied = from_jv(request.prior.applied) or {}
        owned = self._owned(spec, request.prior)
        handed = self._handed_applied(cloud, instance, applied)
        if spec.steps:  # composite: exactly one step per call
            covers = {str(p[0]) for s in spec.steps if s["name"] == step for p in s.get("covers", [])}
            props = {k: desired.get(k) for k in covers if k in desired or k in applied}
            tags_step = bool(spec.tag_property) and spec.tag_property in covers
            if tags_step:
                # 05 § apply, Tags (simulation finding F8): the step writes the
                # whole tag set (put-style, S3 PutBucketTagging); what it sends
                # is the object's tags now, without the owned keys the program
                # dropped, plus the wanted ones: another tool's tags survive.
                current = tags_dict(cloud.cloud("read", instance=instance, type=spec.name,
                                                identifier=identifier), spec)
                props[spec.tag_property] = tags_value(put_tags(current, owned, wanted_tags), spec)
            result = cloud.cloud("update", instance=instance, type=spec.name, identifier=identifier,
                                 properties=props, step=step, etag=etag, applied=handed)
            # A cloud whose tag write merges instead (it keeps the keys it is
            # not sent) keeps the dropped ones too: they are removed after it.
            dropped = dropped_tags(owned, wanted_tags) if tags_step else []
            if not dropped:
                return self._result(spec, result)
            if "pending" in result:  # the Poll that sees the step finish removes them
                return self._result(spec, result, then={"untag": {"identifier": identifier, "keys": dropped}})
            return self._result(spec, self._untag_dropped(cloud, spec, instance, identifier, result, dropped))
        props = self._writable(spec, desired)
        for key in self._writable(spec, applied):
            props.setdefault(key, None)  # removed from config → back to default (03 § three-way diff)
        if spec.tag_api == "inline" and spec.tag_property:
            props[spec.tag_property] = tags_value(self._merged_tags(cloud, spec, instance, identifier, owned,
                                                                    wanted_tags), spec)
        result = cloud.cloud("update", instance=instance, type=spec.name, identifier=identifier,
                             properties=props, etag=etag, applied=handed) if props else {"done": cloud.cloud(
                                 "read", instance=instance, type=spec.name, identifier=identifier)}
        if spec.tag_property and spec.tag_api == "separate":
            if "pending" in result:  # the Poll that sees the update finish syncs the tags
                return self._result(spec, result, then={"sync_tags": {
                    "identifier": identifier, "owned": owned, "wanted": wanted_tags}})
            result = self._sync_tags(cloud, spec, instance, identifier, owned, wanted_tags) or result
        return self._result(spec, result)

    @staticmethod
    def _handed_applied(cloud: CloudSession, instance: dict[str, Any],
                        applied: dict[str, Any]) -> dict[str, Any] | None:
        """What an update hands the cloud as ``applied`` (05 § apply, Nested
        members): the engine's last applied inputs, for a cloud that keeps the
        nested members it is not sent — present there and gone from the update
        = removed by the program, never there = another's. None (not sent) when
        unknown (after a rebuild or an import the engine sends it empty) or when
        the cloud's ``config`` does not say ``update_applied`` (its ``update``
        takes no such parameter)."""
        if not applied or not cloud.cloud("config", instance=instance).get("update_applied"):
            return None
        return applied

    def _tag_created(self, cloud: CloudSession, spec: TypeSpec, instance: dict[str, Any], done: dict[str, Any],
                     wanted: dict[str, str]) -> pb.OperationResult:
        """Tag the object a create just made. A tag call that fails leaves the
        object made and untagged: the error names it (``Error.identifier``,
        05 § apply, simulation finding F5), so the engine keeps it and tags it
        again rather than creating a second one — for a type without client
        token, natural key or derived identity, nothing else could find it."""
        generated = done.get("generated")
        ident = done["identifier"]
        try:
            if spec.steps:
                tagged = cloud.cloud("update", instance=instance, type=spec.name, identifier=ident,
                                     properties={spec.tag_property: tags_value(wanted, spec)}, step="tags")
            else:
                tagged = cloud.cloud("tag", instance=instance, type=spec.name, identifier=ident,
                                     tags=tags_list(wanted))
        except CloudError as exc:
            err = error_pb(exc)
            err.identifier.CopyFrom(jv(ident))
            return pb.OperationResult(error=err)
        return self._done(spec, tagged["done"], generated)

    def _merged_tags(self, cloud: CloudSession, spec, instance, identifier, owned, wanted) -> dict[str, str]:
        """Foreign tags survive: only keys we wrote before and no longer want go away (03)."""
        current = tags_dict(cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier), spec)
        dropped = set(dropped_tags(owned, wanted))
        return {**{k: v for k, v in current.items() if k not in dropped}, **wanted}

    def _untag_dropped(self, cloud: CloudSession, spec, instance, identifier, result: dict[str, Any],
                       dropped: list[str]) -> dict[str, Any]:
        """After a composite ``tags`` step: remove the ``dropped`` keys the
        object still carries (all of them when the step's answer shows no
        tags), and answer the object as it is then."""
        tags = (result.get("done") or {}).get("properties", {}).get(spec.tag_property)
        keys = dropped if tags is None else [k for k in dropped if k in tag_map(tags)]
        if not keys:
            return result
        return cloud.cloud("untag", instance=instance, type=spec.name, identifier=identifier, keys=keys)

    def _sync_tags(self, cloud: CloudSession, spec, instance, identifier, owned, wanted) -> dict[str, Any] | None:
        current = tags_dict(cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier), spec)
        dropped = sorted(set(dropped_tags(owned, wanted)) & set(current))
        changed = {k: v for k, v in wanted.items() if current.get(k) != v}
        result = None
        if dropped:
            result = cloud.cloud("untag", instance=instance, type=spec.name, identifier=identifier, keys=dropped)
        if changed:
            result = cloud.cloud("tag", instance=instance, type=spec.name, identifier=identifier,
                                 tags=tags_list(changed))
        return result

    def Poll(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        try:
            token, then = _unwrap_token(request.lro_token)
            cloud = self._cloud(request)
            result = cloud.cloud("poll", token=token)
            if "pending" in result or not then:
                return self._result(spec, result, then=then)
            # The operation finished: what the Apply left for then (05 § apply: tags).
            instance = self._instance(request.backend)
            if "tag_created" in then:
                return self._tag_created(cloud, spec, instance, result["done"], then["tag_created"])
            if "untag" in then:  # a composite tags step (_apply)
                untag = then["untag"]
                return self._result(spec, self._untag_dropped(cloud, spec, instance, untag["identifier"], result,
                                                              untag["keys"]))
            sync = then["sync_tags"]
            owned = sync["owned"] if "owned" in sync else list(sync.get("applied") or {})  # a token of an older SDK
            result = self._sync_tags(cloud, spec, instance, sync["identifier"], owned, sync["wanted"]) or result
            return self._result(spec, result)
        except CloudError as exc:
            return pb.OperationResult(error=error_pb(exc))

    # -- events / secrets ----------------------------------------------------------------

    def Events(self, request, context):  # noqa: N802
        """05 § events: the cloud's out-of-band change feed, cursor-based."""
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("events", instance=self._instance(request.backend), cursor=request.cursor,
                                             types=list(request.types))
        except CloudError as exc:
            return pb.EventsResponse(error=error_pb(exc))
        kinds = {"changed": pb.Event.CHANGED, "deleted": pb.Event.DELETED}
        events, cursor = out["events"], out["cursor"]
        if request.max_events and len(events) > request.max_events:
            # cursors are change sequence numbers: resume after the last event returned
            events = events[: request.max_events]
            cursor = str(events[-1]["seq"])
        return pb.EventsResponse(cursor=cursor, cursor_expired=out["cursor_expired"],
                                 events=[pb.Event(pid=e["pid"], kind=kinds[e["kind"]], at=ts(e["at"])) for e in events])

    def PutSecret(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        tags = {**dict(request.ownership_tags), "buldoz:pid": request.pid,
                "buldoz:generation": str(request.generation)}
        try:
            out = self._cloud(request).cloud("put_secret", uri=request.uri, value=request.value.decode("utf-8"),
                                             tags=tags)
        except CloudError as exc:
            return pb.PutSecretResponse(error=error_pb(exc))
        return pb.PutSecretResponse(version=str(out["version"]))

    def SecretMeta(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("secret_meta", uri=request.uri)
        except CloudError as exc:
            return pb.SecretMetaResponse(error=error_pb(exc))
        if not out.get("exists"):
            return pb.SecretMetaResponse(exists=False)
        tags = out.get("tags") or {}
        return pb.SecretMetaResponse(exists=True, pid=tags.get("buldoz:pid", ""),
                                     generation=int(tags.get("buldoz:generation") or 0),
                                     version=str(out.get("version", "")))


    def GetSecret(self, request, context):  # noqa: N802
        """10 § Phases (`secrets`), step 12: the value of a secret ref this provider serves."""
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("get_secret", uri=request.uri)
        except CloudError as exc:
            return pb.GetSecretResponse(error=error_pb(exc))
        return pb.GetSecretResponse(value=str(out["value"]).encode("utf-8"), version=str(out.get("version", "")))

    def WrapKey(self, request, context):  # noqa: N802
        """15 § Keys: the cloud's KMS encrypt, bound to the encryption context."""
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("kms_wrap", key_uri=request.key_uri,
                                             plaintext=base64.b64encode(request.plaintext).decode(),
                                             context=dict(request.context))
        except CloudError as exc:
            return pb.WrapKeyResponse(error=error_pb(exc))
        return pb.WrapKeyResponse(wrapped=base64.b64decode(out["wrapped"]))

    def UnwrapKey(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("kms_unwrap", key_uri=request.key_uri,
                                             wrapped=base64.b64encode(request.wrapped).decode(),
                                             context=dict(request.context))
        except CloudError as exc:
            return pb.UnwrapKeyResponse(error=error_pb(exc))
        return pb.UnwrapKeyResponse(plaintext=base64.b64decode(out["plaintext"]))

    # -- functions (20) -------------------------------------------------------------------

    def describe_functions(self) -> dict[str, pb.FunctionInfo]:
        """``DescribeResponse.functions``: every declared function with the
        hash of the entry it implements (20 § Hash check). A provider puts it
        in its ``Describe``."""
        hashes = self.functions.hashes() if self.functions else {}
        return {ref: pb.FunctionInfo(registry_entry_hash=h) for ref, h in hashes.items()}

    def call_function(self, function: Function, args: list[Any]) -> Any:
        """Run one checked call (hook: a provider wrapping every call, as the
        fake's ``impure_function`` control does). Pure: the arguments only."""
        return function.implementation(*args)

    def CallFunctions(self, request, context):  # noqa: N802
        """20 § Wire protocol: a batch of pure calls, no phase, no
        credentials — served before and without ``UpdateCredentials``."""
        self._gate(context)
        if not self.functions:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, "this provider declares no functions")
        return self.functions.serve_batch(request, pb, self.call_function)

    # -- permissions (18, proposal: M7.2) ------------------------------------------------

    def permissions_capability(self, instance: dict[str, Any] | None = None) -> pb.PermissionsCapability | None:
        """What this provider serves of 18's capability (hook; also its
        ``Describe``'s ``Capabilities.permissions``). None: nothing, every
        permissions RPC answers UNIMPLEMENTED."""
        return None

    def call_requirements(self, spec: TypeSpec | None, call: Call, query: Query,
                          instance: dict[str, Any]) -> list[dict[str, Any]] | None:
        """The native requirements of one call of the operation API (hook):
        neutral requirements (``action``, ``resource``, ``conditions``…;
        ``phase``, ``labels``, ``certainty``, ``note`` default from the query
        and the call). None: no data (the answer is ``unsupported``). Pure:
        never a cloud call."""
        return None

    def permission_requirements(self, spec: TypeSpec | None, query: Query,
                                instance: dict[str, Any]) -> list[dict[str, Any]] | None:
        """One query's answer: the calls ``calls_for`` says the SDK makes,
        each mapped by ``call_requirements``; None (``unsupported``) when
        either has nothing to say. A provider overrides it for operations
        the SDK does not make (``lookup:<fn>``)."""
        calls = calls_for(spec, query)
        if calls is None:
            return None
        out: list[dict[str, Any]] = []
        for call in calls:
            reqs = self.call_requirements(spec, call, query, instance)
            if reqs is None:
                return None
            for req in reqs:
                out.append({"phase": query.phase, "conditions": [], "contingent": False,
                            "certainty": "conditional" if call.when else "always", "labels": labels_for(call),
                            "note": call.note + (f" ({call.when})" if call.when else ""), **req})
        return out

    def render_permission_documents(self, requirements: list[dict[str, Any]],
                                    request: pb.RenderPermissionDocumentsRequest
                                    ) -> pb.RenderPermissionDocumentsResponse:
        """Native documents for ``requirements`` in ``request.format`` (hook,
        pure): every requirement covered by a document's
        ``requirement_indexes`` or listed in ``not_rendered``."""
        raise NotImplementedError

    def check_permissions(self, principal: str, requirements: list[dict[str, Any]], cloud: CloudSession,
                          request: pb.CheckPermissionsRequest) -> pb.CheckPermissionsResponse:
        """One decision per requirement for ``principal`` (hook), asked of the
        cloud's checking API through ``cloud`` (the request phase's
        credentials). ``unknown`` is never ``allowed``."""
        raise NotImplementedError

    def _capability(self, context: grpc.ServicerContext, backend: pb.BackendConfig, what: str
                    ) -> pb.PermissionsCapability:
        self._gate(context, backend)
        cap = self.permissions_capability(self._instance(backend) if backend.config.json else None)
        served = cap is not None and {"requirements": cap.requirements, "check": cap.check,
                                      "render": bool(cap.render_formats)}[what]
        if not served:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, f"permissions: {what} not served by this provider")
        return cap

    def Permissions(self, request, context):  # noqa: N802
        """18 § permissions: pure, one answer per query, in order."""
        self._capability(context, request.backend, "requirements")
        instance = self._instance(request.backend)
        answers = []
        for msg in request.queries:
            query = query_from_pb(msg)
            answer = pb.PermissionsResponse.Answer(query_id=msg.query_id)
            spec = None
            if query.type:
                try:
                    spec = self._registry.get(query.type)
                except KeyError:
                    answer.error.CopyFrom(error_pb(CloudError({"class": "Invalid", "code": "UnknownType",
                                                               "message": f"unknown type {query.type!r}"})))
                    answers.append(answer)
                    continue
            try:
                reqs = self.permission_requirements(spec, query, instance)
            except CloudError as exc:
                answer.error.CopyFrom(error_pb(exc))
            else:
                if reqs is None:
                    answer.unsupported = True
                else:
                    answer.requirements.extend(requirement_pb(r) for r in reqs)
            answers.append(answer)
        return pb.PermissionsResponse(answers=answers)

    def RenderPermissionDocuments(self, request, context):  # noqa: N802
        """18 § render: pure."""
        cap = self._capability(context, request.backend, "render")
        if request.format not in cap.render_formats:
            return pb.RenderPermissionDocumentsResponse(error=error_pb(CloudError({
                "class": "Invalid", "code": "UnknownFormat",
                "message": f"format {request.format!r} not served (one of {', '.join(cap.render_formats)})"})))
        try:
            return self.render_permission_documents([requirement_from_pb(r) for r in request.requirements], request)
        except (CloudError, ValueError) as exc:
            err = exc if isinstance(exc, CloudError) else CloudError({"class": "Invalid", "code": "BadRequirement",
                                                                     "message": str(exc)})
            return pb.RenderPermissionDocumentsResponse(error=error_pb(err))

    def CheckPermissions(self, request, context):  # noqa: N802
        """18 § check: the cloud's checking API, under the request phase's credentials."""
        self._capability(context, request.backend, "check")
        try:
            return self.check_permissions(request.principal, [requirement_from_pb(r) for r in request.requirements],
                                          self._cloud(request), request)
        except CloudError as exc:
            return pb.CheckPermissionsResponse(error=error_pb(exc))
