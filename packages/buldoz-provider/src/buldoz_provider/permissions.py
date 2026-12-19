"""Permission requirements, provider side (docs/specs/m0/18-permissions.md,
proposal; M7.2): the ``Permissions`` / ``RenderPermissionDocuments`` /
``CheckPermissions`` capability of a registry-driven provider.

The neutral model is the engine's (``permissions.schema.json`` in
buldoz-dev/buldoz): a requirement is ``{phase, action, resource, conditions,
certainty, contingent, labels, note}`` with ``resource`` one of
``{"exact": s}`` / ``{"pattern": s}`` / ``{"any": True}`` (``*`` = any run of
characters, nothing else special) and conditions of four kinds
(``request_tag``, ``resource_tag``, ``request_tag_keys``, ``native``).
Actions, resources and condition keys are the provider's own strings.

What this module knows is the SDK's half of the answer: **which calls of the
cloud operation API** (``extension`` module docstring) the registry-driven
``Extension`` makes for one engine operation (``calls_for``) — a create that
tags afterwards makes two, an update of a type with a separate tag API reads
the tags back, a move rewrites the markers of an object still carrying the
source stack's, an observe lists or reads every object of the type. A
provider maps each ``Call`` to its native permissions
(``Extension.call_requirements``); ``marker_conditions`` gives the ownership
conditions a call can carry, for a provider whose cloud evaluates them.

``allows`` evaluates a neutral document (requirements used as statements)
for one call: what an emulator enforcing documents needs (the engine's fake
cloud) and a reference for ``check``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from .gen.buldoz.v1 import extension_pb2 as pb
from .registry import TypeSpec

__all__ = [
    "CONDITION_KINDS_PB", "Call", "Query", "READ_ONLY_PHASES", "WRITE_LABELS", "allows", "calls_for", "condition_holds", "known",
    "labels_for", "marker_conditions", "phase_violations", "query_from_pb", "requirement_from_pb", "requirement_pb",
    "selector_covers",
]

PHASES = {pb.PHASE_RESOLVE: "resolve", pb.PHASE_OBSERVE: "observe", pb.PHASE_SECRETS: "secrets",
          pb.PHASE_APPLY: "apply"}
PHASE_ENUMS = {name: value for value, name in PHASES.items()}
READ_ONLY_PHASES = frozenset({"resolve", "observe"})
WRITE_LABELS = frozenset({"write", "tagging", "permission_management"})
LABELS = ("list", "read", "write", "tagging", "permission_management")
_CERTAINTY = {"always": pb.PermissionRequirement.ALWAYS, "conditional": pb.PermissionRequirement.CONDITIONAL,
              "possible": pb.PermissionRequirement.POSSIBLE}
_CERTAINTY_NAMES = {v: k for k, v in _CERTAINTY.items()}
_KINDS = {"request_tag": pb.REQUEST_TAG, "resource_tag": pb.RESOURCE_TAG, "request_tag_keys": pb.REQUEST_TAG_KEYS,
          "native": pb.NATIVE}
_KIND_NAMES = {v: k for k, v in _KINDS.items()}
CONDITION_KINDS_PB = dict(_KINDS)  # neutral condition kind -> ConditionKind


# --------------------------------------------------------------------------- wire forms


def _selector_pb(sel: Mapping[str, Any]) -> pb.ResourceSelector:
    if sel.get("any"):
        return pb.ResourceSelector(any=True)
    if "pattern" in sel:
        return pb.ResourceSelector(pattern=str(sel["pattern"]))
    return pb.ResourceSelector(exact=str(sel["exact"]))


def _selector(msg: pb.ResourceSelector) -> dict[str, Any]:
    which = msg.WhichOneof("selector")
    if which == "exact":
        return {"exact": msg.exact}
    if which == "pattern":
        return {"pattern": msg.pattern}
    return {"any": True}


def condition_pb(cond: Mapping[str, Any]) -> pb.PermissionCondition:
    kind = str(cond["kind"])
    if kind == "request_tag_keys":
        return pb.PermissionCondition(kind=pb.REQUEST_TAG_KEYS, values=list(cond.get("keys") or []),
                                      operator=str(cond.get("op", "subset")))
    operator = str(cond.get("op", "equals")) if kind == "resource_tag" else str(cond.get("operator", ""))
    return pb.PermissionCondition(kind=_KINDS[kind], key=str(cond.get("key", "")),
                                  values=list(cond.get("values") or []), operator=operator)


def condition_from_pb(msg: pb.PermissionCondition) -> dict[str, Any]:
    kind = _KIND_NAMES.get(msg.kind)
    if kind is None:
        raise ValueError(f"condition kind {msg.kind} unknown")
    if kind == "request_tag":
        return {"kind": kind, "key": msg.key, "values": list(msg.values)}
    if kind == "resource_tag":
        return {"kind": kind, "key": msg.key, "values": list(msg.values), "op": msg.operator or "equals"}
    if kind == "request_tag_keys":
        return {"kind": kind, "keys": list(msg.values), "op": msg.operator or "subset"}
    return {"kind": kind, "key": msg.key, "operator": msg.operator, "values": list(msg.values)}


def requirement_pb(req: Mapping[str, Any]) -> pb.PermissionRequirement:
    """A neutral requirement (without ``why``) on the wire."""
    return pb.PermissionRequirement(
        phase=PHASE_ENUMS.get(str(req.get("phase")), pb.PHASE_UNSPECIFIED), action=str(req["action"]),
        resource=_selector_pb(req.get("resource") or {"any": True}),
        conditions=[condition_pb(c) for c in req.get("conditions") or []],
        certainty=_CERTAINTY.get(str(req.get("certainty", "always")), pb.PermissionRequirement.ALWAYS),
        contingent=bool(req.get("contingent")), labels=list(req.get("labels") or []), note=str(req.get("note", "")),
    )


def requirement_from_pb(msg: pb.PermissionRequirement) -> dict[str, Any]:
    out: dict[str, Any] = {
        "phase": PHASES.get(msg.phase, ""), "action": msg.action, "resource": _selector(msg.resource),
        "conditions": [condition_from_pb(c) for c in msg.conditions],
        "certainty": _CERTAINTY_NAMES.get(msg.certainty, "possible"), "contingent": msg.contingent,
        "labels": list(msg.labels),
    }
    if msg.note:
        out["note"] = msg.note
    return out


def _json(value: pb.JsonValue) -> Any:
    return json.loads(value.json) if value.json else None


@dataclass
class Query:
    """One ``PermissionQuery``, decoded (18 § permissions)."""

    query_id: int
    phase: str
    type: str
    operation: str
    action_kind: str = ""
    desired: dict[str, Any] | None = None
    identifier: dict[str, Any] | None = None
    ownership_tags: dict[str, str] = field(default_factory=dict)
    source_ownership_tags: dict[str, str] = field(default_factory=dict)
    uri: str = ""
    context: dict[str, str] = field(default_factory=dict)
    lookup: str = ""


def query_from_pb(msg: pb.PermissionQuery) -> Query:
    desired = _json(msg.desired)
    identifier = _json(msg.identifier)
    return Query(query_id=msg.query_id, phase=PHASES.get(msg.phase, ""), type=msg.type, operation=msg.operation,
                 action_kind=msg.action_kind, desired=desired if isinstance(desired, dict) else None,
                 identifier=identifier if isinstance(identifier, dict) else None,
                 ownership_tags=dict(msg.ownership_tags), source_ownership_tags=dict(msg.source_ownership_tags),
                 uri=msg.uri, context=dict(msg.context), lookup=msg.lookup)


def known(value: Any) -> tuple[bool, Any]:
    """``(True, value)`` for a value the query knows (a ``lit`` unwrapped),
    ``(False, None)`` for a marker (``{"$t": "unknown" | "ref" | "secret" |
    "autoname" | "hmac" | …}``: plan and IR values carry them as they are)."""
    if isinstance(value, dict) and "$t" in value:
        if value.get("$t") == "lit":
            return True, value.get("v")
        return False, None
    return True, value


# --------------------------------------------------------------------------- the SDK's calls


@dataclass(frozen=True)
class Call:
    """One call of the cloud operation API the registry-driven ``Extension``
    makes for an engine operation.

    ``target``: ``object`` (an existing object), ``new`` (the object a create
    makes), ``type`` (no one object: a list, or reads of any object of the
    type), ``uri`` (a secret or key). ``marked``: the markers the object
    carries when called — ``own`` (the stack's), ``source`` (a move: the
    source stack's), ``unmarked`` (an adopted object: no managed-by marker
    yet), ``none`` (nothing to say: a new object, a type-wide call).
    ``request_markers``: what the request carries of the markers — ``all``
    (the stack's), ``changed`` (a move: those differing from the source's),
    ``remove`` (a release: it removes the marker keys), ``""`` none.
    ``when``: the call depends on a value (``certainty: conditional``), named."""

    op: str
    step: str | None = None
    selector: str | None = None
    target: str = "object"
    marked: str = "own"
    request_markers: str = ""
    note: str = ""
    when: str = ""


def _writable(spec: TypeSpec, desired: Mapping[str, Any] | None) -> bool | None:
    """Does an update send properties (``Extension._writable``)? None: unknown."""
    if desired is None:
        return None
    return any(k not in spec.read_only and k != spec.tag_property for k in desired)


def _update_or_read(spec: TypeSpec, query: Query, marked: str) -> Call:
    """``Extension._apply``'s update of a non-composite: the cloud's ``update``
    when it sends properties, else a read (nothing to send)."""
    sends = _writable(spec, query.desired)
    if sends is False:
        return Call("read", marked=marked, note="update with nothing to send: read")
    return Call("update", marked=marked, note="update")


def _tag_calls(spec: TypeSpec, query: Query, op: str) -> list[Call] | None:
    """``tag`` / ``untag`` of an engine action (a tag diff, adopt, move,
    release): the update that carries them (05 § apply, Tags)."""
    if not spec.tag_property:
        return None
    kind = query.action_kind
    marked = {"move": "source", "adopt": "unmarked"}.get(kind, "own")
    if spec.steps:  # composites: the put-style tags step
        return _tags_step(spec, query)
    if spec.tag_api == "inline":  # tags ride on the update, every tag in the request
        return [Call("read", marked=marked, note="current tags, merged"),
                Call("update", marked=marked, request_markers="changed" if kind == "move" else "all",
                     note="update with the tags")]
    calls = [_update_or_read(spec, query, marked), Call("read", marked=marked, note="current tags")]
    if op == "tag":
        request = {"move": "changed", "adopt": "all"}.get(kind, "")
        calls.append(Call("tag", marked=marked, request_markers=request,
                          note={"move": "markers rewritten", "adopt": "markers written"}.get(kind, "tags added")))
    else:
        calls.append(Call("untag", marked=marked, request_markers="remove" if kind == "release" else "",
                          note="markers removed" if kind == "release" else "tags removed"))
    return calls


def _tags_step(spec: TypeSpec, query: Query) -> list[Call]:
    kind = query.action_kind
    marked = {"move": "source", "adopt": "unmarked"}.get(kind, "own")
    request = {"move": "changed", "adopt": "all"}.get(kind, "")
    return [Call("read", marked=marked, note="current tags (put-style tags step)"),
            Call("update", step="tags", marked=marked, request_markers=request, note="tags step")]


def _step(spec: TypeSpec, name: str) -> dict[str, Any] | None:
    return next((s for s in spec.steps if s.get("name") == name), None)


def calls_for(spec: TypeSpec | None, query: Query) -> list[Call] | None:
    """The cloud operations ``Extension`` makes for ``query.operation`` (18 §
    Operations and phases keys), in order; None when it makes none this SDK
    knows (a ``lookup:<fn>``, a step the type lacks): the provider then
    answers ``unsupported`` unless it knows better."""
    op = query.operation
    if spec is None:
        # check_permissions (18 § Checking, M7.3): the engine's pre-apply
        # check itself, the CheckPermissions call under `check_with`
        untyped = {"get_secret": "get_secret", "put_secret": "put_secret", "secret_meta": "secret_meta",
                   "wrap_key": "kms_wrap", "unwrap_key": "kms_unwrap", "owned_types": "owned_types",
                   "events": "events", "check_permissions": "check_permissions"}
        if op not in untyped:
            return None
        target = "type" if op in ("owned_types", "events", "check_permissions") else "uri"
        return [Call(untyped[op], target=target, marked="none")]
    tagged = bool(spec.tag_property)
    if op == "create":
        calls = [Call("create", target="new", marked="none",
                      request_markers="all" if tagged and spec.tag_on_create else "",
                      note="create with the markers" if tagged and spec.tag_on_create else "create")]
        if "create" in spec.lro:
            calls.append(Call("poll", target="new", marked="own" if tagged and spec.tag_on_create else "none",
                              note="create in progress"))
        if tagged and not spec.tag_on_create:  # 05 § apply: tagged in the same Apply
            if spec.steps:
                calls.append(Call("update", step="tags", target="new", marked="none", request_markers="all",
                                  note="markers written after create (tags step)"))
            else:
                calls.append(Call("tag", target="new", marked="none", request_markers="all",
                                  note="markers written after create"))
        return calls
    if op == "read":
        return [Call("read")]
    if op == "import":  # the object is not ours yet
        return [Call("read", marked="unmarked" if tagged else "none", note="import")]
    if op == "poll":
        return [Call("poll")]
    if op == "delete":
        return [Call("delete")]
    if op.startswith("delete:"):
        name = op.split(":", 1)[1]
        if not any(s.get("name") == name for s in spec.delete_steps):
            return None
        return [Call("delete", step=name, note=f"delete step {name}")]
    if op.startswith("update:"):
        name = op.split(":", 1)[1]
        if spec.steps:
            step = _step(spec, name)
            if step is None or step.get("op") == "create":
                return None
            if tagged and spec.tag_property in {str(p[0]) for p in step.get("covers") or []}:
                return _tags_step(spec, query)
            return [Call("update", step=name, note=f"step {name}")]
        if name == "tags":  # a non-composite's tags: the engine asks tag / untag
            return _tag_calls(spec, query, "tag")
        calls = []
        if tagged and spec.tag_api == "inline":
            calls += [Call("read", note="current tags, merged"),
                      Call("update", request_markers="all", note="update with the tags")]
        else:
            calls.append(_update_or_read(spec, query, "own"))
            if tagged and spec.tag_api == "separate":
                calls.append(Call("read", note="current tags"))
        return calls
    if op in ("tag", "untag"):
        return _tag_calls(spec, query, op)
    if op.startswith("observe:") or op == "lookup:inventory":
        selector = "inventory" if op == "lookup:inventory" else op.split(":", 1)[1]
        if selector in ("by_ids", "by_natural_key") and not (spec.bulk and selector in spec.selectors):
            return [Call("read", target="type", marked="none", note=f"{selector}: one read per object")]
        if not spec.bulk or (selector != "inventory" and selector not in spec.selectors):
            return None
        return [Call("list", selector=selector, target="type", marked="none", note=f"list {selector}")]
    if op == "identify:recover":  # Extension._recover_candidates: every clue
        calls = [Call("read", target="type", marked="none", note="recover: read by expected pid or hint")]
        if tagged and "by_owner" in spec.selectors and spec.bulk:
            calls.append(Call("list", selector="by_owner", target="type", marked="none", note="recover by markers"))
        if spec.natural_key and spec.bulk and "by_natural_key" in spec.selectors:
            calls.append(Call("list", selector="by_natural_key", target="type", marked="none",
                              note="recover by natural key"))
        if spec.idempotency == "client_token":
            calls.append(Call("find_by_token", target="type", marked="none", note="recover by client token"))
        return calls
    if op == "owned_types":
        return [Call("owned_types", target="type", marked="none")]
    return None


def labels_for(call: Call) -> list[str]:
    """A default classification of one call (a provider MAY refine it)."""
    if call.op in ("list", "find_by_token", "owned_types", "events"):
        return ["list"]
    if call.op in ("read", "poll", "get_secret", "secret_meta", "kms_wrap", "kms_unwrap", "check_permissions"):
        return ["read"]
    if call.op in ("tag", "untag") or (call.op == "update" and call.step == "tags"):
        return ["tagging"]
    if call.op == "update" and call.request_markers:
        return ["tagging", "write"]
    return ["write"]


def marker_conditions(call: Call, query: Query, marker_keys: Sequence[str], managed_by_key: str
                      ) -> list[dict[str, Any]]:
    """The ownership conditions a call can carry (18 § Ownership conditions),
    from the query's encoded markers: ``resource_tag`` on the object's markers
    (the stack's, or the source stack's in a move; ``absent`` for an adopted
    object), ``request_tag`` on the markers the request carries,
    ``request_tag_keys`` ⊆ the marker keys for a release. Lists and other
    type-wide calls never get any. Only for a cloud that evaluates them: the
    provider decides whether to use this."""
    if call.target in ("type", "uri"):
        return []
    out: list[dict[str, Any]] = []
    if call.marked == "own":
        out += [{"kind": "resource_tag", "key": k, "values": [v], "op": "equals"}
                for k, v in sorted(query.ownership_tags.items())]
    elif call.marked == "source":
        out += [{"kind": "resource_tag", "key": k, "values": [v], "op": "equals"}
                for k, v in sorted(query.source_ownership_tags.items())]
    elif call.marked == "unmarked" and managed_by_key:
        out.append({"kind": "resource_tag", "key": managed_by_key, "values": [], "op": "absent"})
    if call.request_markers == "all":
        out += [{"kind": "request_tag", "key": k, "values": [v]} for k, v in sorted(query.ownership_tags.items())]
    elif call.request_markers == "changed":
        out += [{"kind": "request_tag", "key": k, "values": [v]} for k, v in sorted(query.ownership_tags.items())
                if query.source_ownership_tags.get(k) != v]
    elif call.request_markers == "remove":
        out.append({"kind": "request_tag_keys", "keys": sorted(marker_keys), "op": "subset"})
    return out


def phase_violations(reqs: Iterable[Mapping[str, Any]]) -> list[str]:
    """18 § Operations and phases: what a read-only phase must never hold."""
    out = []
    for req in reqs:
        bad = sorted(set(req.get("labels") or []) & WRITE_LABELS)
        if req.get("phase") in READ_ONLY_PHASES and bad:
            out.append(f"{req.get('action')} labelled {', '.join(bad)} for the read-only phase {req.get('phase')}")
    return out


# --------------------------------------------------------------------------- evaluation


@lru_cache(maxsize=4096)
def _pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")), re.DOTALL)


def selector_covers(broad: Mapping[str, Any], narrow: Mapping[str, Any] | str | None) -> bool:
    """Does ``broad`` cover ``narrow`` (a selector, or a call's resource
    string; None: a call on no resource, which only ``any`` covers)?"""
    if broad.get("any"):
        return True
    if narrow is None:
        return False
    if isinstance(narrow, str):
        narrow = {"exact": narrow}
    if narrow.get("any"):
        return False
    target = str(narrow.get("exact", narrow.get("pattern")))
    if "exact" in broad:
        return "exact" in narrow and narrow["exact"] == broad["exact"]
    return _pattern(str(broad["pattern"])).fullmatch(target) is not None


def condition_holds(cond: Mapping[str, Any], *, request_tags: Mapping[str, str] | None = None,
                    request_tag_keys: Iterable[str] | None = None, resource_tags: Mapping[str, str] | None = None,
                    context: Mapping[str, str] | None = None) -> bool:
    """One condition, evaluated on what a call carries and on the object it
    acts on. A native key the call does not carry never holds."""
    kind = cond.get("kind")
    values = [str(v) for v in cond.get("values") or []]
    if kind == "request_tag":
        return (request_tags or {}).get(str(cond.get("key"))) in values
    if kind == "resource_tag":
        tags = resource_tags or {}
        if cond.get("op") == "absent":
            return str(cond.get("key")) not in tags
        return tags.get(str(cond.get("key"))) in values
    if kind == "request_tag_keys":
        keys, allowed = set(request_tag_keys or ()), {str(k) for k in cond.get("keys") or []}
        return keys <= allowed if cond.get("op", "subset") == "subset" else not keys & allowed
    if kind == "native":
        value = (context or {}).get(str(cond.get("key")))
        if value is None:
            return False
        if cond.get("operator") in ("StringLike", "like"):
            return any(_pattern(v).fullmatch(value) for v in values)
        return value in values
    return False


def allows(statements: Iterable[Mapping[str, Any]], action: str, resource: str | None,
           **facts: Any) -> Mapping[str, Any] | None:
    """The first statement (a neutral requirement) authorizing ``action`` on
    ``resource`` with every condition holding on ``facts`` (``request_tags``,
    ``request_tag_keys``, ``resource_tags``, ``context``), else None."""
    for stmt in statements:
        if stmt.get("action") != action or not selector_covers(stmt.get("resource") or {}, resource):
            continue
        if all(condition_holds(c, **facts) for c in stmt.get("conditions") or []):
            return stmt
    return None
