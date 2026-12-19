"""The provider half of 18 (permissions, M7.2): ``calls_for`` names exactly the
cloud operations the registry-driven ``Extension`` makes for each engine
operation (checked by running ``Extension`` on a recording cloud), the
ownership conditions per call, the wire forms, the neutral evaluation, and
the RPC handlers (served only with the capability, pure, one answer per
query). The checks against a real provider process run in the engine's
suite (the fake provider, CF-02) and in buldoz-aws."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import grpc
import pytest

from buldoz_provider import permissions as perm
from buldoz_provider.errors import CloudError
from buldoz_provider.extension import CloudSession, Extension, from_jv, jv
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.registry import Registry

# the engine's fake registry bundle, vendored (vendor/SOURCES.json)
REGISTRY = Path(__file__).resolve().parents[3] / "vendor" / "buldoz" / "docs" / "specs" / "m0" / "fake-registry"
INSTANCE = {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}
OWN = {"buldoz:managed-by": "store1", "buldoz:stack": "dev"}


class Recorder:
    """A cloud operation API in memory that records the operations made."""

    def __init__(self, registry: Registry):
        self.registry = registry
        self.objects: dict[str, dict[str, Any]] = {}
        self.ops: list[tuple[str, str | None]] = []
        self.counter = 0

    def _view(self, type_name: str, ident: dict[str, Any]) -> dict[str, Any]:
        props = self.objects[json.dumps(ident, sort_keys=True)]
        return {"pid": f"p/{type_name}/{json.dumps(ident, sort_keys=True)}", "identifier": ident,
                "properties": dict(props), "etag": ""}

    def cloud(self, op: str, /, **params: Any) -> Any:
        params.pop("auth", None)
        if op == "config":
            return {"extension": True, "profile": "aws"}
        self.ops.append((op, params.get("step")))
        spec = self.registry.get(params["type"]) if params.get("type") else None
        if op == "create":
            props = dict(params["properties"])
            if spec.assigned == "provider":
                self.counter += 1
                props[spec.primary[0]] = f"id-{self.counter}"
            ident = {k: props[k] for k in spec.primary}
            self.objects[json.dumps(ident, sort_keys=True)] = props
            if "create" in spec.lro:
                return {"pending": {"token": json.dumps([spec.name, ident]), "identifier": ident}}
            return {"done": self._view(spec.name, ident)}
        if op == "poll":
            type_name, ident = json.loads(params["token"])
            return {"done": self._view(type_name, ident)}
        ident = params["identifier"]
        key = json.dumps(ident, sort_keys=True)
        if op == "read":
            return self._view(spec.name, ident)
        if op == "update":
            self.objects[key].update(params["properties"])
        elif op == "tag":
            tags = {t["Key"]: t["Value"] for t in self.objects[key].get("Tags") or []}
            tags.update({t["Key"]: t["Value"] for t in params["tags"]})
            self.objects[key]["Tags"] = [{"Key": k, "Value": v} for k, v in sorted(tags.items())]
        elif op == "untag":
            self.objects[key]["Tags"] = [t for t in self.objects[key].get("Tags") or []
                                         if t["Key"] not in params["keys"]]
        elif op == "delete":
            del self.objects[key]
            return {"done": {"pid": "gone", "deleted": True}}
        return {"done": self._view(spec.name, ident)}


class Provider(Extension):
    def __init__(self, registry: Registry, recorder: Recorder, capability: pb.PermissionsCapability | None = None):
        super().__init__(registry, {})
        self.recorder = recorder
        self.capability = capability

    def _client(self):
        return self.recorder

    def pid_for(self, spec, instance, identifier):
        return f"p/{spec.name}/{json.dumps(identifier, sort_keys=True)}"

    def identifier_from_pid(self, spec, pid):
        return json.loads(pid.split(f"/{spec.name}/", 1)[1])

    def permissions_capability(self, instance=None):
        return self.capability

    def call_requirements(self, spec, call, query, instance):
        if call.op == "events":
            return None
        return [{"action": f"t:{call.op}" + (f":{call.step}" if call.step else ""), "resource": {"any": True}}]


@pytest.fixture
def registry() -> Registry:
    return Registry(REGISTRY)


def _tags(tags: dict[str, str]) -> list[dict[str, str]]:
    return [{"Key": k, "Value": v} for k, v in sorted(tags.items())]


def _apply(ext: Provider, rec: Recorder, op: int, type_name: str, *, desired: dict, identifier: dict | None = None,
           tags: dict | None = None, step: str = "", prior: pb.Prior | None = None) -> Any:
    request = pb.ApplyRequest(phase=pb.PHASE_APPLY, op=op, type=type_name, desired=jv(desired),
                              ownership_tags=tags or {}, step=step, client_token="tok")
    if identifier is not None:
        request.identifier.CopyFrom(jv(identifier))
    if prior is not None:
        request.prior.CopyFrom(prior)
    rec.ops.clear()
    result = ext._apply(ext._registry.get(type_name), INSTANCE, request, CloudSession(rec))  # noqa: SLF001
    if result.WhichOneof("result") == "pending":
        ext.Poll(pb.PollRequest(phase=pb.PHASE_APPLY, type=type_name, lro_token=result.pending.lro_token), None)
        result = None
    return result


def _expected(registry: Registry, type_name: str, *ops: str, **query: Any) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    for op in ops:
        calls = perm.calls_for(registry.get(type_name), perm.Query(0, "apply", type_name, op, **query))
        out += [(c.op, c.step) for c in calls]
    return out


def test_calls_for_names_the_calls_extension_makes(registry):
    rec = Recorder(registry)
    ext = Provider(registry, rec)
    own = {**OWN, "buldoz:address": "a"}

    # tag on create: one create carrying the markers
    _apply(ext, rec, pb.ApplyRequest.CREATE, "fake:Tagged", desired={"Name": "t", "Size": 1}, tags=own)
    assert rec.ops == _expected(registry, "fake:Tagged", "create") == [("create", None)]
    # create, then tag (05 § apply)
    _apply(ext, rec, pb.ApplyRequest.CREATE, "fake:TaggedLate", desired={"Description": "d"}, tags=own)
    assert rec.ops == _expected(registry, "fake:TaggedLate", "create") == [("create", None), ("tag", None)]
    # a composite: create step, then the tags step; an LRO: create, poll
    _apply(ext, rec, pb.ApplyRequest.CREATE, "fake:Composite", desired={"Name": "b", "Locked": False}, tags=own)
    assert rec.ops == _expected(registry, "fake:Composite", "create") == [("create", None), ("update", "tags")]
    _apply(ext, rec, pb.ApplyRequest.CREATE, "fake:Slow", desired={"Name": "s", "Capacity": 1}, tags=own)
    assert rec.ops == _expected(registry, "fake:Slow", "create") == [("create", None), ("poll", None)]

    # composite steps: one call, the tags step reads the tags first (put-style)
    bucket = {"Name": "b"}
    _apply(ext, rec, pb.ApplyRequest.UPDATE, "fake:Composite", desired={"Versioning": "Enabled"},
           identifier=bucket, step="versioning", tags=own)
    assert rec.ops == _expected(registry, "fake:Composite", "update:versioning") == [("update", "versioning")]
    _apply(ext, rec, pb.ApplyRequest.UPDATE, "fake:Composite", desired={"Tags": _tags({"team": "a"})},
           identifier=bucket, step="tags", tags=own)
    assert rec.ops == _expected(registry, "fake:Composite", "update:tags") == [("read", None), ("update", "tags")]

    # an update of a separate-tag-API type: update, read the tags back, tag what changed
    [tagged] = [json.loads(k) for k, v in rec.objects.items() if v.get("Size") == 1]
    prior = pb.Prior(applied=jv({"Name": "t", "Size": 1, "Tags": _tags(own)}), owned_tags=sorted(own))
    _apply(ext, rec, pb.ApplyRequest.UPDATE, "fake:Tagged", desired={"Name": "t", "Size": 2,
                                                                       "Tags": _tags({"team": "a"})},
           identifier=tagged, tags=own, prior=prior)
    assert rec.ops == [("update", None), ("read", None), ("tag", None)]
    assert set(rec.ops) == set(_expected(registry, "fake:Tagged", "update:attributes", "tag"))
    # a tag dropped: untag
    prior = pb.Prior(applied=jv({"Name": "t", "Size": 2, "Tags": _tags({**own, "team": "a"})}),
                     owned_tags=sorted([*own, "team"]))
    _apply(ext, rec, pb.ApplyRequest.UPDATE, "fake:Tagged", desired={"Name": "t", "Size": 2}, identifier=tagged,
           tags=own, prior=prior)
    assert set(rec.ops) == set(_expected(registry, "fake:Tagged", "untag")) == {
        ("update", None), ("read", None), ("untag", None)}

    # move and release: the engine's tags-only update (no ownership_tags, the markers in desired)
    moved = {**own, "buldoz:stack": "prod"}
    prior = pb.Prior(applied=jv({"Name": "t", "Size": 2, "Tags": _tags(own)}), owned_tags=sorted(own))
    _apply(ext, rec, pb.ApplyRequest.UPDATE, "fake:Tagged", desired={"Name": "t", "Size": 2,
                                                                       "Tags": _tags(moved)},
           identifier=tagged, prior=prior)
    assert rec.ops == _expected(registry, "fake:Tagged", "tag", action_kind="move")
    prior = pb.Prior(applied=jv({"Name": "t", "Size": 2, "Tags": _tags(moved)}), owned_tags=sorted(moved))
    _apply(ext, rec, pb.ApplyRequest.UPDATE, "fake:Tagged", desired={"Name": "t", "Size": 2, "Tags": []},
           identifier=tagged, prior=prior)
    assert rec.ops == _expected(registry, "fake:Tagged", "untag", action_kind="release")

    # inline tags: read the current tags, one update carrying them
    _apply(ext, rec, pb.ApplyRequest.CREATE, "fake:Single", desired={"Name": "one", "Value": "a"}, tags=own)
    _apply(ext, rec, pb.ApplyRequest.UPDATE, "fake:Single", desired={"Name": "one", "Value": "b"},
           identifier={"Name": "one"}, tags=own, prior=pb.Prior(applied=jv({"Name": "one", "Value": "a"})))
    assert rec.ops == _expected(registry, "fake:Single", "update:attributes") == [("read", None), ("update", None)]

    # delete, and a composite's optional delete step
    _apply(ext, rec, pb.ApplyRequest.DELETE, "fake:Tagged", desired={}, identifier=tagged)
    assert rec.ops == _expected(registry, "fake:Tagged", "delete") == [("delete", None)]
    assert _expected(registry, "fake:Composite", "delete:empty") == [("delete", "empty")]


def test_calls_for_lists_and_unsupported(registry):
    def ops(type_name: str, op: str) -> list[tuple[str, str | None, str]] | None:
        calls = perm.calls_for(registry.get(type_name), perm.Query(0, "observe", type_name, op))
        return None if calls is None else [(c.op, c.selector, c.target) for c in calls]

    assert ops("fake:Tagged", "observe:by_owner") == [("list", "by_owner", "type")]
    assert ops("fake:Single", "observe:by_ids") == [("read", None, "type")]  # no list API: reads
    assert ops("fake:Single", "observe:by_owner") is None
    assert ops("fake:Tagged", "identify:recover") == [
        ("read", None, "type"), ("list", "by_owner", "type"), ("find_by_token", None, "type")]
    assert ops("fake:Composite", "update:create") is None and ops("fake:Composite", "update:nope") is None
    assert ops("fake:Tagged", "lookup:fn") is None
    assert perm.calls_for(None, perm.Query(0, "secrets", "", "get_secret"))[0].op == "get_secret"
    [check] = perm.calls_for(None, perm.Query(0, "observe", "", "check_permissions"))  # the pre-apply check
    assert (check.op, check.target, perm.labels_for(check)) == ("check_permissions", "type", ["read"])
    assert perm.calls_for(None, perm.Query(0, "resolve", "", "lookup:caller")) is None
    # updates of a type that sends nothing: a read (Extension._apply)
    assert [c.op for c in perm.calls_for(registry.get("fake:Tagged"), perm.Query(
        0, "apply", "fake:Tagged", "update:attributes", desired={"Id": "x"}))] == ["read", "read"]


def test_marker_conditions():
    query = perm.Query(0, "apply", "fake:Tagged", "tag", ownership_tags={"k:m": "s1", "k:s": "prod"},
                       source_ownership_tags={"k:m": "s1", "k:s": "dev"})

    def conds(call: perm.Call) -> list[dict]:
        return perm.marker_conditions(call, query, ["k:m", "k:s", "k:a"], "k:m")

    assert conds(perm.Call("update")) == [{"kind": "resource_tag", "key": "k:m", "values": ["s1"], "op": "equals"},
                                          {"kind": "resource_tag", "key": "k:s", "values": ["prod"], "op": "equals"}]
    moved = conds(perm.Call("tag", marked="source", request_markers="changed"))
    assert moved == [{"kind": "resource_tag", "key": "k:m", "values": ["s1"], "op": "equals"},
                     {"kind": "resource_tag", "key": "k:s", "values": ["dev"], "op": "equals"},
                     {"kind": "request_tag", "key": "k:s", "values": ["prod"]}]
    assert conds(perm.Call("create", target="new", marked="none", request_markers="all")) == [
        {"kind": "request_tag", "key": "k:m", "values": ["s1"]}, {"kind": "request_tag", "key": "k:s",
                                                                  "values": ["prod"]}]
    assert conds(perm.Call("tag", marked="unmarked"))[0] == {"kind": "resource_tag", "key": "k:m", "values": [],
                                                             "op": "absent"}
    assert conds(perm.Call("untag", request_markers="remove"))[-1] == {
        "kind": "request_tag_keys", "keys": ["k:a", "k:m", "k:s"], "op": "subset"}
    assert conds(perm.Call("list", target="type", marked="own")) == []  # lists: never


def test_wire_forms_round_trip():
    req = {"phase": "apply", "action": "fake:TagResource", "resource": {"pattern": "fake:1:Tagged/*"},
           "conditions": [{"kind": "request_tag", "key": "k", "values": ["v"]},
                          {"kind": "resource_tag", "key": "k", "values": [], "op": "absent"},
                          {"kind": "request_tag_keys", "keys": ["a", "b"], "op": "disjoint"},
                          {"kind": "native", "key": "fake:Region", "operator": "StringEquals", "values": ["r"]}],
           "certainty": "conditional", "contingent": True, "labels": ["tagging"], "note": "why"}
    assert perm.requirement_from_pb(perm.requirement_pb(req)) == req
    for sel in ({"exact": "x"}, {"any": True}):
        assert perm.requirement_from_pb(perm.requirement_pb({**req, "resource": sel}))["resource"] == sel
    query = perm.query_from_pb(pb.PermissionQuery(query_id=3, phase=pb.PHASE_OBSERVE, type="t", operation="read",
                                                  desired=jv({"A": 1}), ownership_tags={"k": "v"}))
    assert (query.query_id, query.phase, query.desired, query.identifier, query.ownership_tags) == (
        3, "observe", {"A": 1}, None, {"k": "v"})
    assert perm.known({"$t": "lit", "v": 3}) == (True, 3) and perm.known({"$t": "unknown"}) == (False, None)


def test_allows_evaluates_neutral_statements():
    stmts = [{"action": "fake:UpdateTagged", "resource": {"pattern": "fake:1:Tagged/*"},
              "conditions": [{"kind": "resource_tag", "key": "s", "values": ["dev"], "op": "equals"}]},
             {"action": "fake:ListTaggeds", "resource": {"any": True}, "conditions": []}]
    assert perm.allows(stmts, "fake:UpdateTagged", "fake:1:Tagged/t-1", resource_tags={"s": "dev"})
    assert not perm.allows(stmts, "fake:UpdateTagged", "fake:1:Tagged/t-1", resource_tags={"s": "prod"})
    assert not perm.allows(stmts, "fake:UpdateTagged", "fake:2:Tagged/t-1", resource_tags={"s": "dev"})
    assert perm.allows(stmts, "fake:ListTaggeds", None) and not perm.allows(stmts, "fake:GetTagged", None)
    assert not perm.allows([{**stmts[0], "resource": {"exact": "x"}}], "fake:UpdateTagged", None)
    assert perm.condition_holds({"kind": "request_tag_keys", "keys": ["a"], "op": "subset"}, request_tag_keys=["a"])
    assert not perm.condition_holds({"kind": "request_tag_keys", "keys": ["a"], "op": "disjoint"},
                                    request_tag_keys=["a", "b"])
    assert not perm.condition_holds({"kind": "native", "key": "x", "operator": "StringEquals", "values": ["1"]})
    assert perm.phase_violations([{"phase": "observe", "action": "a", "labels": ["write"]},
                                  {"phase": "apply", "action": "b", "labels": ["write"]}]) == [
        "a labelled write for the read-only phase observe"]


class Aborted(Exception):
    pass


class Context:
    def abort(self, code, message):
        raise Aborted(code, message)


def test_rpcs_need_the_capability_and_answer_each_query(registry):
    rec = Recorder(registry)
    backend = pb.BackendConfig(backend_id="fake.a", config=jv(INSTANCE))
    queries = [pb.PermissionQuery(query_id=1, phase=pb.PHASE_APPLY, type="fake:TaggedLate", operation="create",
                                  ownership_tags=OWN),
               pb.PermissionQuery(query_id=2, phase=pb.PHASE_OBSERVE, type="fake:Tagged", operation="lookup:fn"),
               pb.PermissionQuery(query_id=3, phase=pb.PHASE_APPLY, type="fake:Nope", operation="create"),
               pb.PermissionQuery(query_id=4, phase=pb.PHASE_OBSERVE, type="", operation="events")]
    with pytest.raises(Aborted) as exc:  # no capability: UNIMPLEMENTED, like an older provider
        Provider(registry, rec).Permissions(pb.PermissionsRequest(backend=backend, queries=queries), Context())
    assert exc.value.args[0] == grpc.StatusCode.UNIMPLEMENTED

    cap = pb.PermissionsCapability(requirements=True, condition_kinds=[pb.REQUEST_TAG])
    ext = Provider(registry, rec, cap)
    answers = ext.Permissions(pb.PermissionsRequest(backend=backend, queries=queries), Context()).answers
    assert [a.query_id for a in answers] == [1, 2, 3, 4]
    create = [perm.requirement_from_pb(r) for r in answers[0].requirements]
    assert [(r["action"], r["phase"], r["labels"]) for r in create] == [
        ("t:create", "apply", ["write"]), ("t:tag", "apply", ["tagging"])]
    assert create[1]["note"] == "markers written after create"
    assert answers[1].unsupported and answers[3].unsupported  # the SDK makes no such call; the hook has nothing
    assert from_jv(pb.JsonValue()) is None and answers[2].HasField("error")
    assert rec.ops == []  # pure: no cloud call (config is not one)

    with pytest.raises(Aborted):  # render / check not advertised
        ext.RenderPermissionDocuments(pb.RenderPermissionDocumentsRequest(backend=backend, format="x"), Context())
    with pytest.raises(Aborted):
        ext.CheckPermissions(pb.CheckPermissionsRequest(backend=backend), Context())
    ext.capability = pb.PermissionsCapability(requirements=True, render_formats=["doc"], check=True)
    wrong = ext.RenderPermissionDocuments(pb.RenderPermissionDocumentsRequest(backend=backend, format="x"),
                                          Context())
    assert wrong.HasField("error") and "not served" in wrong.error.message

    def failing(*args):
        raise CloudError({"class": "Forbidden", "code": "AccessDenied", "message": "no"})

    ext.check_permissions = failing
    checked = ext.CheckPermissions(pb.CheckPermissionsRequest(backend=backend, phase=pb.PHASE_OBSERVE), Context())
    assert checked.error.message == "no"
