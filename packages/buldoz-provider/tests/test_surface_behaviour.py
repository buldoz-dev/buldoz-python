"""The registry-driven surfaces (``extension``, ``plain``) on a small in-memory
cloud: nested property paths, LROs (pending tags, plain-mode polling and
timeout), integer identifiers, configured provider-computed values, natural
keys that are not the identifier, a composite's tags step removing the owned
tags a program dropped and keeping the others (put-style tag writes), a tag
call or (plain) read-back failing after a create naming the object it made."""

from __future__ import annotations

import copy
import itertools
import json
import types
from typing import Any

import pytest

from buldoz_core.registry import write_bundle
from buldoz_provider import cty
from buldoz_provider import plain as plain_module
from buldoz_provider.errors import CloudError
from buldoz_provider.extension import Extension, from_jv, jv
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf
from buldoz_provider.plain import Provider, dv, from_dv, tf_schema
from buldoz_provider.registry import Registry

INSTANCE = {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}
TAG = {"type": "object", "additionalProperties": False, "required": ["Key", "Value"],
       "properties": {"Key": {"type": "string"}, "Value": {"type": "string"}}}


def _entry(type_name: str, **extra: Any) -> dict[str, Any]:
    entry = {
        "entry_version": "0.1", "type": type_name, "description": "t",
        "schema": {"type": "object", "additionalProperties": False, "properties": {
            "Id": {"type": "string"}, "Name": {"type": "string"},
            "Secret": {"type": "object", "properties": {"Arn": {"type": "string"}, "Kms": {"type": "string"}}},
            "Net": {"type": "object", "properties": {"Cidr": {"type": "string"}, "Desc": {"type": "string"}}},
            "Endpoint": {"type": "string"},
            "Tags": {"type": "array", "items": TAG},
        }},
        "identity": {"primary": [["Id"]], "location": "regional", "assigned": "provider", "natural_key": [["Name"]]},
        "ownership": {"strategy": "tags", "idempotency": "none", "tag_property": ["Tags"], "tag_format": "list_kv",
                      "tag_on_create": False, "tag_api": "separate"},
        "observe": {"bulk": False, "selectors": ["by_ids", "by_natural_key"]},
        "read_only": [["Id"], ["Secret", "Arn"]],
        "create_only": [["Net", "Cidr"]],
        "properties": {"/Endpoint": {"provider_computed": True}},
        "names": {"/Id": "id", "/Name": "name", "/Secret": "secret", "/Net": "net", "/Endpoint": "endpoint",
                  "/Tags": "tags"},
    }
    entry.update(extra)
    return entry


@pytest.fixture
def registry(tmp_path) -> Registry:
    numbered = _entry("fake:Numbered", identity={"primary": [["Num"]], "location": "regional", "assigned": "provider"})
    numbered["schema"]["properties"]["Num"] = {"type": "integer"}
    numbered["read_only"] = [["Num"]]
    numbered["names"]["/Num"] = "num"
    bucket = _entry("fake:Bucket", composite={"steps": [
        {"name": "create", "op": "create", "covers": [["Name"]]},
        {"name": "tags", "covers": [["Tags"]]},
        {"name": "net", "covers": [["Net"]]}], "delete_steps": [{"name": "delete"}]})
    write_bundle(tmp_path, ns="fake", version="1", entries=[
        _entry("fake:Db", lro=["create", "update"], timeouts={"create": "PT2S"}), numbered, bucket])
    return Registry(tmp_path)


class Cloud:
    """Objects in memory; ``pending`` ops answer Pending for ``polls`` polls."""

    def __init__(self, pending: tuple[str, ...] = (), polls: int = 1, put_tags: bool = False,
                 update_applied: bool = False):
        self.update_applied = update_applied  # config: its update takes `applied`
        self.objects: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pending, self.polls = pending, polls
        self.put_tags = put_tags  # the tags step replaces the whole tag set (S3 PutBucketTagging)
        # op -> the error its next call raises, or the errors its next calls raise, in turn
        self.fail: dict[str, CloudError | list[CloudError]] = {}
        self._ops: dict[str, list[Any]] = {}
        self._ids = itertools.count(1)

    def view(self, ident: str) -> dict[str, Any]:
        props = copy.deepcopy(self.objects[ident])
        return {"pid": f"fake/{ident}", "identifier": {"Id": ident}, "properties": props, "etag": ""}

    def _finish(self, op: str, ident: str) -> dict[str, Any]:
        if op in self.pending:
            token = f"t{len(self._ops)}"
            self._ops[token] = [self.polls, ident]
            return {"pending": {"token": token, "identifier": {"Id": ident}}}
        return {"done": self.view(ident)}

    def cloud(self, op: str, /, **params: Any) -> Any:
        params.pop("auth", None)
        self.calls.append((op, params))
        key = f"{op}:{params['step']}" if params.get("step") else op
        if key in self.fail:
            queued = self.fail[key]
            if not isinstance(queued, list):
                raise self.fail.pop(key)
            error = queued.pop(0)
            if not queued:
                del self.fail[key]
            raise error
        if op == "whoami":
            return {"identity": {"account": INSTANCE["account"], "partition": "fake"}, "principal": "fake:me"}
        if op == "config":
            return {"extension": True, **({"update_applied": True} if self.update_applied else {})}
        if op == "create":
            ident = f"id-{next(self._ids)}"
            props = dict(params["properties"])
            assert "Arn" not in (props.get("Secret") or {}), "a provider-assigned part was sent"
            if "Secret" in props:
                props["Secret"] = {**props["Secret"], "Arn": f"arn:{ident}"}
            self.objects[ident] = {**props, "Id": ident, "Endpoint": "e1"}
            return self._finish("create", ident)
        ident = (params.get("identifier") or {}).get("Id")
        if op == "read":
            if ident not in self.objects:
                raise CloudError({"class": "NotFound", "code": "NoSuch", "message": ident})
            return self.view(ident)
        if op == "update":
            assert "Arn" not in (params["properties"].get("Secret") or {})
            props = dict(params["properties"])
            if params.get("step") == "tags" and not self.put_tags:  # a cloud merging the tags it is sent
                tags = {t["Key"]: t["Value"] for t in self.objects[ident].get("Tags") or []}
                tags.update({t["Key"]: t["Value"] for t in props.pop("Tags") or []})
                props["Tags"] = [{"Key": k, "Value": v} for k, v in sorted(tags.items())]
            self.objects[ident].update(props)
            return self._finish("update", ident)
        if op == "tag":
            tags = {t["Key"]: t["Value"] for t in self.objects[ident].get("Tags") or []}
            tags.update({t["Key"]: t["Value"] for t in params["tags"]})
            self.objects[ident]["Tags"] = [{"Key": k, "Value": v} for k, v in sorted(tags.items())]
            return {"done": self.view(ident)}
        if op == "untag":
            self.objects[ident]["Tags"] = [t for t in self.objects[ident].get("Tags") or []
                                           if t["Key"] not in params["keys"]]
            return {"done": self.view(ident)}
        if op == "poll":
            left, ident = self._ops[params["token"]]
            if left > 0:
                self._ops[params["token"]][0] -= 1
                return {"pending": {"token": params["token"], "identifier": {"Id": ident}}}
            return {"done": self.view(ident)}
        raise AssertionError(op)


class _Ext(Extension):
    def __init__(self, registry: Registry, cloud: Cloud):
        super().__init__(registry, dict(registry.bundle.index))
        self.fake = cloud

    def _client(self) -> Cloud:
        return self.fake


class _Plain(Provider):
    identity_data_source = "fake_caller_identity"

    def __init__(self, registry: Registry, cloud: Cloud):
        super().__init__(registry)
        self.fake = cloud
        self._instance = dict(INSTANCE)

    def _cloud(self) -> Cloud:
        return self.fake


BACKEND = pb.BackendConfig(backend_id="fake.main", config=jv(INSTANCE))


def _apply(ext: _Ext, op: int, desired: dict[str, Any], **extra: Any) -> pb.OperationResult:
    request = pb.ApplyRequest(op=op, type="fake:Db", backend=BACKEND, desired=jv(desired),
                              ownership_tags={"buldoz:stack": "s"}, **extra)
    return ext.Apply(request, None)


def _poll(ext: _Ext, token: str, type_name: str = "fake:Db") -> pb.OperationResult:
    return ext.Poll(pb.PollRequest(type=type_name, backend=BACKEND, lro_token=token), None)


def _tags(cloud: Cloud, ident: str) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in cloud.objects[ident].get("Tags") or []}


def _errors(times: int, error_class: str, code: str, **extra: Any) -> list[CloudError]:
    """``times`` failures in a row (``Cloud.fail``)."""
    return [CloudError({"class": error_class, "code": code, "message": f"{code} #{n}", **extra})
            for n in range(times)]


class Clock:
    """``plain``'s clock: ``sleep`` moves ``monotonic`` on and records the pause."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """A fake clock for ``plain`` (nobody waits), its jitter at the ceiling
    (``random.uniform(0, b)`` → ``b``) so the pauses are known."""
    fake = Clock()
    monkeypatch.setattr(plain_module, "time", types.SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep))
    monkeypatch.setattr(plain_module, "random", types.SimpleNamespace(uniform=lambda a, b: b))
    return fake


# ---------------------------------------------------------------------------- finding 3: nested paths


def test_registry_top_level_classes_only_name_whole_properties(registry):
    spec = registry.get("fake:Db")
    assert spec.read_only == {"Id"} and spec.nested_read_only == [("Secret", "Arn")]
    assert spec.create_only == set() and spec.nested_create_only == [("Net", "Cidr")]


def test_extension_sends_a_property_with_a_read_only_part(registry):
    cloud = Cloud()
    ext = _Ext(registry, cloud)
    done = _apply(ext, pb.ApplyRequest.CREATE, {"Name": "n", "Secret": {"Kms": "k", "Arn": "stale"}}).done
    create = next(params for op, params in cloud.calls if op == "create")
    assert create["properties"]["Secret"] == {"Kms": "k"}  # the provider-assigned part is not sent
    assert from_jv(done.properties.value)["Secret"] == {"Kms": "k", "Arn": "arn:id-1"}


def test_plain_schema_and_plan_with_nested_paths(registry):
    attributes = {a.name: a for a in tf_schema(registry.get("fake:Db")).block.attributes}
    assert attributes["Secret"].optional and attributes["Secret"].computed  # settable, with provider parts
    assert attributes["Net"].optional and not attributes["Net"].computed
    plain = _Plain(registry, Cloud())
    prior = {"Id": "id-1", "Name": "n", "Secret": {"Kms": "k"}, "Net": {"Cidr": "10.0.0.0/16", "Desc": "a"},
             "Endpoint": "e1", "Tags": None}

    def plan(net):
        proposed = {**prior, "Net": net}
        config = {k: v for k, v in proposed.items() if k not in ("Id", "Endpoint")}
        return plain.PlanResourceChange(tf.PlanResourceChange.Request(
            type_name="fake_db", prior_state=dv(prior), proposed_new_state=dv(proposed), config=dv(config)), None)

    assert not plan({"Cidr": "10.0.0.0/16", "Desc": "b"}).requires_replace  # another part of Net: an update
    [path] = plan({"Cidr": "10.1.0.0/16", "Desc": "a"}).requires_replace  # the create-only part: a replace
    assert path.steps[0].attribute_name == "Net"


def test_plain_create_round_trips_a_property_with_a_read_only_part(registry):
    cloud = Cloud()
    plain = _Plain(registry, cloud)
    config = {"Id": None, "Name": "n", "Secret": {"Kms": "k"}, "Net": None, "Endpoint": None, "Tags": None}
    response = plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="fake_db", prior_state=dv(None), planned_state=dv(config), config=dv(config)), None)
    assert not response.diagnostics
    state = from_dv(response.new_state)
    assert state["Secret"] == {"Kms": "k"}  # equal to the configuration: Terraform's consistency check holds
    assert cloud.objects["id-1"]["Secret"]["Arn"] == "arn:id-1"


# ---------------------------------------------------------------------------- finding 11: pending tags


def test_extension_pending_create_is_tagged_when_its_poll_finishes(registry):
    cloud = Cloud(pending=("create",), polls=2)
    ext = _Ext(registry, cloud)
    result = _apply(ext, pb.ApplyRequest.CREATE, {"Name": "n", "Tags": [{"Key": "team", "Value": "a"}]})
    token = result.pending.lro_token
    assert token and _tags(cloud, "id-1") == {}
    while result.WhichOneof("result") == "pending":
        result = _poll(ext, result.pending.lro_token)
    assert result.WhichOneof("result") == "done"
    assert _tags(cloud, "id-1") == {"buldoz:stack": "s", "team": "a"}
    assert from_jv(result.done.properties.value)["Tags"] == [{"Key": "buldoz:stack", "Value": "s"},
                                                            {"Key": "team", "Value": "a"}]


def test_extension_pending_update_syncs_tags_when_its_poll_finishes(registry):
    cloud = Cloud(pending=("update",), polls=1)
    cloud.objects["id-9"] = {"Id": "id-9", "Name": "n", "Tags": [{"Key": "buldoz:stack", "Value": "s"},
                                                                 {"Key": "old", "Value": "x"}]}
    ext = _Ext(registry, cloud)
    applied = {"Name": "n", "Tags": [{"Key": "buldoz:stack", "Value": "s"}, {"Key": "old", "Value": "x"}]}
    result = _apply(ext, pb.ApplyRequest.UPDATE, {"Name": "m", "Tags": [{"Key": "new", "Value": "y"}]},
                    identifier=jv({"Id": "id-9"}), prior=pb.Prior(applied=jv(applied)))
    assert result.WhichOneof("result") == "pending"
    while result.WhichOneof("result") == "pending":
        result = _poll(ext, result.pending.lro_token)
    assert _tags(cloud, "id-9") == {"buldoz:stack": "s", "new": "y"}


def test_foreign_tokens_pass_through_poll(registry):
    cloud = Cloud(pending=("create",), polls=0)
    ext = _Ext(registry, cloud)
    result = _apply(ext, pb.ApplyRequest.CREATE, {"Name": "n"})  # only ownership tags: still wrapped
    inner = next(iter(cloud._ops))  # noqa: SLF001
    assert _poll(ext, inner).WhichOneof("result") == "done"  # a cloud token as is: polled as is
    assert _poll(ext, "bdzlro1:%%%").error.raw.code == "BadLroToken"
    assert result.pending.lro_token != inner


# ---------------------------------------------------------------------------- composite tags step


def _bucket(cloud: Cloud, tags: dict[str, str]) -> None:
    cloud.objects["id-9"] = {"Id": "id-9", "Name": "b", "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}


def _tags_step(ext: _Ext, applied: dict[str, str], wanted: dict[str, str],
               owned: list[str] | None = None) -> pb.OperationResult:
    """An UPDATE of the composite's ``tags`` step: ``applied`` the tags the
    previous apply wrote (prior.applied), ``wanted`` the program's now,
    ``owned`` the engine's owned_tags (prior.owned_tags; None: not sent)."""
    kv = lambda tags: [{"Key": k, "Value": v} for k, v in tags.items()]  # noqa: E731
    request = pb.ApplyRequest(op=pb.ApplyRequest.UPDATE, type="fake:Bucket", backend=BACKEND, step="tags",
                              identifier=jv({"Id": "id-9"}), desired=jv({"Name": "b", "Tags": kv(wanted)}),
                              prior=pb.Prior(applied=jv({"Name": "b", "Tags": kv(applied)}), owned_tags=owned or []),
                              ownership_tags={"buldoz:stack": "s"})
    return ext.Apply(request, None)


def test_composite_tags_step_removes_the_owned_tags_the_program_dropped(registry):
    """The provider keeps tags it does not know (foreign tags survive the
    step): the owned keys the program dropped (in prior.applied, no longer
    wanted) are removed after it — never a foreign key, never an ``aws:`` one."""
    cloud = Cloud()
    _bucket(cloud, {"buldoz:stack": "s", "old": "x", "kept": "1", "foreign": "f", "aws:cloudformation:id": "c"})
    ext = _Ext(registry, cloud)
    result = _tags_step(ext, applied={"old": "x", "kept": "1", "aws:cloudformation:id": "c"},
                        wanted={"kept": "2"})
    assert result.WhichOneof("result") == "done", result
    assert _tags(cloud, "id-9") == {"buldoz:stack": "s", "kept": "2", "foreign": "f", "aws:cloudformation:id": "c"}
    assert [params["keys"] for op, params in cloud.calls if op == "untag"] == [["old"]]
    assert {t["Key"] for t in from_jv(result.done.properties.value)["Tags"]} == {
        "buldoz:stack", "kept", "foreign", "aws:cloudformation:id"}


def test_pending_composite_tags_step_removes_the_dropped_tags_when_its_poll_finishes(registry):
    cloud = Cloud(pending=("update",), polls=1)
    _bucket(cloud, {"buldoz:stack": "s", "old": "x", "foreign": "f"})
    ext = _Ext(registry, cloud)
    result = _tags_step(ext, applied={"old": "x"}, wanted={})
    assert result.WhichOneof("result") == "pending"
    assert "old" in _tags(cloud, "id-9")  # not before the step is done
    while result.WhichOneof("result") == "pending":
        result = _poll(ext, result.pending.lro_token, "fake:Bucket")
    assert result.WhichOneof("result") == "done", result
    assert _tags(cloud, "id-9") == {"buldoz:stack": "s", "foreign": "f"}


def test_put_style_tags_step_keeps_foreign_tags(registry):
    """Simulation finding F8: a tags step that writes the whole tag set
    (put-style) sent the wanted tags only, so it removed the tags another
    tool had added. It sends the object's tags now, without the owned keys
    the program dropped (prior.owned_tags), plus the wanted ones."""
    cloud = Cloud(put_tags=True)
    _bucket(cloud, {"buldoz:stack": "s", "old": "x", "kept": "1", "foreign": "f"})
    ext = _Ext(registry, cloud)
    result = _tags_step(ext, applied={}, wanted={"kept": "2", "new": "n"}, owned=["buldoz:stack", "old", "kept"])
    assert result.WhichOneof("result") == "done", result
    assert _tags(cloud, "id-9") == {"buldoz:stack": "s", "kept": "2", "new": "n", "foreign": "f"}
    assert [op for op, _ in cloud.calls if op != "config"] == ["read", "update"]  # one put, no untag


def test_owned_tags_decide_what_a_tag_write_removes(registry):
    """prior.owned_tags (03 § owned_tags) wins over prior.applied's tags: a key
    the engine wrote (a marker rewritten by a move) is removed even when the
    applied inputs no longer list it; a key it never wrote stays."""
    cloud = Cloud(put_tags=True)
    _bucket(cloud, {"buldoz:stack": "s", "gone": "x", "theirs": "t"})
    ext = _Ext(registry, cloud)
    _tags_step(ext, applied={"theirs": "t"}, wanted={}, owned=["buldoz:stack", "gone"])
    assert _tags(cloud, "id-9") == {"buldoz:stack": "s", "theirs": "t"}
    cloud = Cloud()  # separate tag API: tag/untag the difference
    cloud.objects["id-9"] = {"Id": "id-9", "Name": "n", "Tags": [{"Key": "gone", "Value": "x"},
                                                                 {"Key": "theirs", "Value": "t"}]}
    _apply(_Ext(registry, cloud), pb.ApplyRequest.UPDATE, {"Name": "n"}, identifier=jv({"Id": "id-9"}),
           prior=pb.Prior(applied=jv({"Name": "n"}), owned_tags=["buldoz:stack", "gone"]))
    assert _tags(cloud, "id-9") == {"buldoz:stack": "s", "theirs": "t"}


# ---------------------------------------------------------------------------- nested members (O-20 of buldoz-aws)

SECRET_HMAC = {"$t": "hmac", "k": "k1", "v": "0" * 64}


def _updates(cloud: Cloud) -> list[dict[str, Any]]:
    return [params for op, params in cloud.calls if op == "update"]


def test_update_hands_the_cloud_the_prior_applied_inputs(registry):
    """05 § apply, Nested members: a cloud that keeps the nested members it is
    not sent tells one the program removed (in prior.applied) from one it
    never named. Such a cloud says so (config ``update_applied``); its update
    gets prior.applied as the engine sent it, HMACs included (only presence
    counts); the properties sent are unchanged."""
    cloud = Cloud(update_applied=True)
    cloud.objects["id-9"] = {"Id": "id-9", "Name": "n", "Net": {"Cidr": "10.0.0.0/16", "Desc": "d"}}
    applied = {"Name": "n", "Net": {"Cidr": "10.0.0.0/16", "Desc": "d"}, "Secret": {"Kms": SECRET_HMAC}}
    result = _apply(_Ext(registry, cloud), pb.ApplyRequest.UPDATE, {"Name": "n", "Net": {"Cidr": "10.0.0.0/16"}},
                    identifier=jv({"Id": "id-9"}), prior=pb.Prior(applied=jv(applied)))
    assert result.WhichOneof("result") in ("done", "pending"), result
    [update] = _updates(cloud)
    assert update["applied"] == applied
    assert update["properties"] == {"Name": "n", "Net": {"Cidr": "10.0.0.0/16"}, "Secret": None}


@pytest.mark.parametrize("prior", [None, pb.Prior(), pb.Prior(applied=jv({}))])
def test_update_without_applied_inputs_sends_none(registry, prior):
    """After a rebuild or an import the engine knows no applied inputs
    (applied_unknown) and sends prior.applied empty: the cloud gets no
    ``applied`` and keeps every member it is not sent, as before."""
    cloud = Cloud(update_applied=True)
    cloud.objects["id-9"] = {"Id": "id-9", "Name": "n"}
    extra = {"prior": prior} if prior is not None else {}
    _apply(_Ext(registry, cloud), pb.ApplyRequest.UPDATE, {"Name": "m"}, identifier=jv({"Id": "id-9"}), **extra)
    [update] = _updates(cloud)
    assert "applied" not in update


def test_a_cloud_that_does_not_say_update_applied_never_gets_it(registry):
    """A cloud written before ``applied`` existed (its update takes no such
    parameter) keeps working: without ``update_applied`` in its config it is
    never sent."""
    cloud = Cloud()
    cloud.objects["id-9"] = {"Id": "id-9", "Name": "n"}
    _apply(_Ext(registry, cloud), pb.ApplyRequest.UPDATE, {"Name": "m"}, identifier=jv({"Id": "id-9"}),
           prior=pb.Prior(applied=jv({"Name": "n"})))
    [update] = _updates(cloud)
    assert "applied" not in update and update["properties"] == {"Name": "m"}


def test_composite_step_update_hands_the_cloud_the_prior_applied_inputs(registry):
    cloud = Cloud(update_applied=True)
    cloud.objects["id-9"] = {"Id": "id-9", "Name": "b", "Net": {"Cidr": "10.0.0.0/16", "Desc": "d"}}
    applied = {"Name": "b", "Net": {"Cidr": "10.0.0.0/16", "Desc": "d"}}
    request = pb.ApplyRequest(op=pb.ApplyRequest.UPDATE, type="fake:Bucket", backend=BACKEND, step="net",
                              identifier=jv({"Id": "id-9"}), desired=jv({"Name": "b", "Net": {"Cidr": "10.0.0.0/16"}}),
                              prior=pb.Prior(applied=jv(applied)))
    _Ext(registry, cloud).Apply(request, None)
    [update] = _updates(cloud)
    assert update["applied"] == applied and update["step"] == "net"
    assert update["properties"] == {"Net": {"Cidr": "10.0.0.0/16"}}


# ---------------------------------------------------------------------------- finding F5: tag after create


@pytest.mark.parametrize("type_name, failing", [("fake:Db", "tag"), ("fake:Bucket", "update:tags")])
def test_failed_tag_call_after_a_create_names_the_object(registry, type_name, failing):
    """Simulation finding F5: a create-then-tag type's tag call fails after
    the create made the object. The error carries its identifier
    (``Error.identifier``): the engine keeps it, never creates a second one."""
    cloud = Cloud()
    cloud.fail[failing] = CloudError({"class": "Forbidden", "code": "AccessDenied", "message": "no tagging"})
    ext = _Ext(registry, cloud)
    request = pb.ApplyRequest(op=pb.ApplyRequest.CREATE, type=type_name, backend=BACKEND,
                              desired=jv({"Name": "n"}), ownership_tags={"buldoz:stack": "s"})
    result = ext.Apply(request, None)
    assert result.WhichOneof("result") == "error"
    assert result.error.raw.code == "AccessDenied"
    assert from_jv(result.error.identifier) == {"Id": "id-1"}
    assert cloud.objects["id-1"]["Name"] == "n"


def test_failed_tag_call_after_a_pending_create_names_the_object(registry):
    cloud = Cloud(pending=("create",), polls=0)
    cloud.fail["tag"] = CloudError({"class": "Throttled", "code": "Throttling", "message": "slow down"})
    ext = _Ext(registry, cloud)
    result = _apply(ext, pb.ApplyRequest.CREATE, {"Name": "n"})
    result = _poll(ext, result.pending.lro_token)
    assert result.WhichOneof("result") == "error" and result.error.raw.code == "Throttling"
    assert from_jv(result.error.identifier) == {"Id": "id-1"}


def test_a_create_failing_before_it_made_anything_names_nothing(registry):
    cloud = Cloud()
    cloud.fail["create"] = CloudError({"class": "Transient", "code": "InternalError", "message": "5xx"})
    result = _apply(_Ext(registry, cloud), pb.ApplyRequest.CREATE, {"Name": "n"})
    assert result.WhichOneof("result") == "error" and not result.error.HasField("identifier")


def _plain_create(plain: _Plain, tags: list[dict[str, str]] | None = None,
                  wire: str = plain_module.JSON) -> tf.ApplyResourceChange.Response:
    config = {"Id": None, "Name": "n", "Secret": None, "Net": None, "Endpoint": None, "Tags": tags}
    if wire == plain_module.MSGPACK:
        t = plain._resource_types["fake_db"]  # noqa: SLF001

        def value(v: Any) -> tf.DynamicValue:
            return tf.DynamicValue(msgpack=cty.encode_msgpack(v, t))
    else:
        value = dv
    return plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="fake_db", prior_state=value(None), planned_state=value(config), config=value(config)), None)


@pytest.mark.parametrize("wire", [plain_module.JSON, plain_module.MSGPACK])
def test_plain_create_whose_read_back_fails_keeps_the_object_in_state(registry, wire, clock):
    """Simulation (plain mode, seeds 23 and 40): the create made the object,
    the read right after it failed. The answer is the error with the
    identifier-only state, never a null state (the object outside state,
    created again on retry): Terraform and the engine's plain path take it
    as made (tainted)."""
    cloud = Cloud()  # throttled for longer than the retries inside last
    cloud.fail["read"] = _errors(100, "Throttled", "Throttling")
    plain = _Plain(registry, cloud)
    response = _plain_create(plain, wire=wire)
    assert [d.summary for d in response.diagnostics] == ["Throttled: Throttling"]
    state = cty.plain(from_dv(response.new_state, plain._resource_types["fake_db"]))  # noqa: SLF001
    assert state["Id"] == "id-1" and state["Name"] is None  # only what is known: the identifier
    assert response.HasField("new_identity")
    assert cloud.objects["id-1"]["Name"] == "n"


def test_plain_create_whose_tag_call_and_read_back_fail_keeps_the_object_in_state(registry, clock):
    cloud = Cloud()
    cloud.fail["tag"] = CloudError({"class": "Forbidden", "code": "AccessDenied", "message": "no tagging"})
    cloud.fail["read"] = _errors(4, "Transient", "InternalError")  # one more than the resends inside
    response = _plain_create(_Plain(registry, cloud), tags=[{"Key": "k", "Value": "v"}])
    assert [d.summary for d in response.diagnostics] == ["Forbidden: AccessDenied", "Transient: InternalError"]
    assert from_dv(response.new_state)["Id"] == "id-1"


def test_plain_create_whose_tag_call_fails_answers_the_object_read(registry):
    cloud = Cloud()
    cloud.fail["tag"] = CloudError({"class": "Forbidden", "code": "AccessDenied", "message": "no tagging"})
    response = _plain_create(_Plain(registry, cloud), tags=[{"Key": "k", "Value": "v"}])
    assert [d.summary for d in response.diagnostics] == ["Forbidden: AccessDenied"]
    state = from_dv(response.new_state)
    assert state["Id"] == "id-1" and state["Name"] == "n"


def test_plain_create_failing_before_it_made_anything_answers_a_null_state(registry):
    cloud = Cloud()
    cloud.fail["create"] = CloudError({"class": "Transient", "code": "InternalError", "message": "5xx"})
    response = _plain_create(_Plain(registry, cloud))
    assert [d.summary for d in response.diagnostics] == ["Transient: InternalError"]
    assert from_dv(response.new_state) is None and not cloud.objects


# ---------------------------------------------------------------------------- finding 10: plain LRO


def test_plain_lro_backs_off_and_finishes(registry, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(plain_module.time, "sleep", sleeps.append)
    cloud = Cloud(pending=("create",), polls=6)
    plain = _Plain(registry, cloud)
    config = {"Id": None, "Name": "n", "Secret": None, "Net": None, "Endpoint": None, "Tags": None}
    response = plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="fake_db", prior_state=dv(None), planned_state=dv(config), config=dv(config)), None)
    assert not response.diagnostics and from_dv(response.new_state)["Id"] == "id-1"
    assert sleeps == sorted(sleeps) and sleeps[-1] > sleeps[0]  # growing waits


def test_plain_lro_timeout_keeps_the_object_in_state(registry, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(plain_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(plain_module.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    cloud = Cloud(pending=("create",), polls=10_000)
    plain = _Plain(registry, cloud)
    config = {"Id": None, "Name": "n", "Secret": None, "Net": None, "Endpoint": None, "Tags": None}
    response = plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="fake_db", prior_state=dv(None), planned_state=dv(config), config=dv(config)), None)
    assert [d.summary for d in response.diagnostics] == ["Fatal: LroTimeout"]
    assert from_dv(response.new_state)["Id"] == "id-1"  # not orphaned: Terraform keeps (and taints) it
    assert 2.0 <= clock[0] < 10  # the entry's timeouts.create (PT2S), not a fixed poll count


# ---------------------------------------------------------------------------- finding 20: integer identifiers


def test_plain_identity_of_an_integer_identifier(registry):
    plain = _Plain(registry, Cloud())
    schema = plain.GetResourceIdentitySchemas(tf.GetResourceIdentitySchemas.Request(), None)
    assert schema.identity_schemas["fake_numbered"].identity_attributes[0].type == b'"number"'
    spec = registry.get("fake:Numbered")
    identity = plain._identity(spec, {"Num": 42}, plain_module.MSGPACK)  # noqa: SLF001
    assert identity is not None  # encoded as a number, not refused as "string is required"


# ---------------------------------------------------------------------------- lower: provider_computed configured


def test_plain_plan_keeps_a_configured_provider_computed_value(registry):
    plain = _Plain(registry, Cloud())
    prior = {"Id": "id-1", "Name": "n", "Secret": None, "Net": None, "Endpoint": "e1", "Tags": None}
    for endpoint, expect_unknown in (("mine", False), (None, True)):
        proposed = {**prior, "Name": "m", "Endpoint": endpoint if endpoint else "e1"}
        config = {**{k: None for k in prior}, "Name": "m", "Endpoint": endpoint}
        planned = plain.PlanResourceChange(tf.PlanResourceChange.Request(
            type_name="fake_db", prior_state=dv(prior), proposed_new_state=dv(proposed), config=dv(config)), None)
        unknown = json.loads(planned.planned_private or b"{}").get("unknown_paths", [])
        assert (["Endpoint"] in unknown) is expect_unknown
        if not expect_unknown:
            assert from_dv(planned.planned_state)["Endpoint"] == "mine"


# ---------------------------------------------------------------------------- lower: natural key read


def test_observe_by_natural_key_without_identifier_is_a_partial_error(registry):
    cloud = Cloud()
    ext = _Ext(registry, cloud)
    request = pb.ObserveBatchRequest(backend=BACKEND, requests=[
        pb.ObserveRequest(request_id=1, type="fake:Db", by_natural_key=pb.ByNaturalKey(keys=[jv({"Name": "n"})]))])
    responses = list(ext.ObserveBatch(request, None))
    assert [r.WhichOneof("result") for r in responses] == ["partial", "done"]
    assert responses[0].partial.error.raw.code == "NaturalKeyNotIdentifier"


# ---------------------------------------------------------------------------- finding 4: dynamic wire types


def test_plain_dynamic_values_keep_their_wire_type(tmp_path):
    """A ``list(string)`` in a dynamic attribute comes back as a ``list(string)``
    in the new state (not a tuple: Terraform refuses that, "planned value
    TupleVal does not match ListVal"), through apply and read."""
    from buldoz_provider import cty

    entry = _entry("fake:Dyn")
    entry["schema"]["properties"]["Value"] = {"type": ["string", "array"], "items": {"type": "string"}}
    entry["names"]["/Value"] = "value"
    write_bundle(tmp_path, ns="fake", version="1", entries=[entry])
    registry = Registry(tmp_path)
    cloud = Cloud()
    plain = _Plain(registry, cloud)
    t = cty.block_type(tf_schema(registry.get("fake:Dyn")).block)
    assert t.attrs["Value"] == cty.DYNAMIC
    value = cty.Typed(cty.ListType(cty.STRING), ["a", "b"])
    config = {"Id": None, "Name": "n", "Secret": None, "Net": None, "Endpoint": None, "Tags": None, "Value": value}
    planned = {**config, "Id": cty.UNKNOWN, "Endpoint": cty.UNKNOWN}

    def msgpack(v):
        return tf.DynamicValue(msgpack=cty.encode_msgpack(v, t))

    response = plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="fake_dyn", prior_state=msgpack(None), planned_state=msgpack(planned), config=msgpack(config)), None)
    assert not response.diagnostics
    state = from_dv(response.new_state, t)
    assert state["Value"] == value and state["Id"] == "id-1"
    assert cloud.objects["id-1"]["Value"] == ["a", "b"]  # the cloud sees plain JSON

    read = plain.ReadResource(tf.ReadResource.Request(type_name="fake_dyn", current_state=response.new_state), None)
    assert not read.diagnostics and from_dv(read.new_state, t)["Value"] == value


# ---------------------------------------------------------------------------- retries inside (real AWS 12-23)
# A plain ApplyResourceChange is sent once (no client token): IAM answered an
# update "Throttling (Rate exceeded)", and the kit's plain lifecycle failed on
# it. The plain surface sends a throttled (or, when safe, transient) cloud call
# again itself (plain module docstring § Retries inside).

_ROW = {"Id": "id-1", "Name": "n", "Secret": None, "Net": None, "Endpoint": "e1", "Tags": None}


def _seed(cloud: Cloud) -> None:
    cloud.objects["id-1"] = {"Id": "id-1", "Name": "n", "Endpoint": "e1"}


def _plain_update(plain: _Plain, name: str = "m") -> tf.ApplyResourceChange.Response:
    planned = {**_ROW, "Name": name}
    config = {**{k: None for k in _ROW}, "Name": name}
    return plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="fake_db", prior_state=dv(_ROW), planned_state=dv(planned), config=dv(config)), None)


def _plain_delete(plain: _Plain) -> tf.ApplyResourceChange.Response:
    return plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="fake_db", prior_state=dv(_ROW), planned_state=dv(None), config=dv(None)), None)


def _plain_read(plain: _Plain, context: Any = None) -> tf.ReadResource.Response:
    return plain.ReadResource(tf.ReadResource.Request(type_name="fake_db", current_state=dv(_ROW)), context)


def _ops(cloud: Cloud, op: str) -> int:
    return sum(1 for o, _ in cloud.calls if o == op)


def test_plain_create_throttled_is_sent_again_and_makes_one_object(registry, clock):
    cloud = Cloud()
    cloud.fail["create"] = _errors(2, "Throttled", "Throttling")
    response = _plain_create(_Plain(registry, cloud))
    assert not response.diagnostics
    assert from_dv(response.new_state)["Id"] == "id-1" and list(cloud.objects) == ["id-1"]
    assert _ops(cloud, "create") == 3
    assert clock.sleeps == [0.25, 0.5]  # the jitter's ceilings: 0.25 s doubling


def test_plain_retry_pauses_double_up_to_4_s(registry, clock):
    cloud = Cloud()
    cloud.fail["create"] = _errors(7, "Throttled", "Throttling")
    assert not _plain_create(_Plain(registry, cloud)).diagnostics
    assert clock.sleeps == [0.25, 0.5, 1.0, 2.0, 4.0, 4.0, 4.0]


def test_plain_retry_honours_retry_after(registry, clock):
    cloud = Cloud()
    cloud.fail["create"] = _errors(2, "Throttled", "RequestLimitExceeded", retry_after=1.5)
    assert not _plain_create(_Plain(registry, cloud)).diagnostics
    assert clock.sleeps == [1.5, 1.5]


def test_plain_update_throttled_is_sent_again(registry, clock):
    cloud = Cloud()
    _seed(cloud)
    cloud.fail["update"] = _errors(3, "Throttled", "Throttling")
    response = _plain_update(_Plain(registry, cloud))
    assert not response.diagnostics
    assert from_dv(response.new_state)["Name"] == "m" and cloud.objects["id-1"]["Name"] == "m"
    assert _ops(cloud, "update") == 4


def test_plain_delete_throttled_is_sent_again(registry, clock):
    cloud = Cloud()
    _seed(cloud)
    cloud.objects["id-2"] = {"Id": "id-2"}

    def delete(op: str, /, **params: Any) -> Any:  # the in-memory cloud has no delete
        params.pop("auth", None)
        cloud.calls.append((op, params))
        if op != "delete":
            raise AssertionError(op)
        if cloud.fail.get("delete"):
            queued = cloud.fail["delete"]
            raise queued.pop(0)
        if params["identifier"]["Id"] not in cloud.objects:
            raise CloudError({"class": "NotFound", "code": "NoSuch", "message": "gone"})
        del cloud.objects[params["identifier"]["Id"]]
        return {"done": {}}

    cloud.cloud = delete  # type: ignore[method-assign]
    cloud.fail["delete"] = _errors(2, "Throttled", "Throttling")
    response = _plain_delete(_Plain(registry, cloud))
    assert not response.diagnostics and from_dv(response.new_state) is None
    assert "id-1" not in cloud.objects and _ops(cloud, "delete") == 3


def test_plain_delete_transient_is_sent_again_and_a_lost_answer_is_success(registry, clock):
    """A delete carried out whose answer was lost (Transient): sent again, it
    answers NotFound — already gone is success."""
    cloud = Cloud()
    _seed(cloud)
    sent: list[str] = []

    def delete(op: str, /, **params: Any) -> Any:
        sent.append(op)
        if len(sent) == 1:  # carried out, then the connection reset
            del cloud.objects["id-1"]
            raise CloudError({"class": "Transient", "code": "ConnectionReset", "message": "reset"})
        raise CloudError({"class": "NotFound", "code": "NoSuch", "message": "gone"})

    cloud.cloud = delete  # type: ignore[method-assign]
    response = _plain_delete(_Plain(registry, cloud))
    assert not response.diagnostics and from_dv(response.new_state) is None
    assert sent == ["delete", "delete"]


def test_plain_read_throttled_or_transient_is_sent_again(registry, clock):
    cloud = Cloud()
    _seed(cloud)
    cloud.fail["read"] = [*_errors(1, "Throttled", "Throttling"), *_errors(2, "Transient", "ConnectTimeout")]
    response = _plain_read(_Plain(registry, cloud))
    assert not response.diagnostics and from_dv(response.new_state)["Name"] == "n"
    assert _ops(cloud, "read") == 4


def test_plain_import_and_data_source_throttled_are_sent_again(registry, clock):
    cloud = Cloud()
    _seed(cloud)
    plain = _Plain(registry, cloud)
    cloud.fail["read"] = _errors(2, "Throttled", "Throttling")
    imported = plain.ImportResourceState(tf.ImportResourceState.Request(type_name="fake_db", id="id-1"), None)
    assert not imported.diagnostics and from_dv(imported.imported_resources[0].state)["Name"] == "n"
    cloud.fail["whoami"] = _errors(2, "Throttled", "Throttling")
    who = plain.ReadDataSource(tf.ReadDataSource.Request(type_name="fake_caller_identity", config=dv({})), None)
    assert not who.diagnostics and from_dv(who.state)["account"] == INSTANCE["account"]


def test_plain_throttled_past_the_budget_answers_the_last_error(registry, clock):
    cloud = Cloud()
    cloud.fail["create"] = _errors(1000, "Throttled", "Throttling")
    response = _plain_create(_Plain(registry, cloud))
    [diag] = response.diagnostics
    assert diag.summary == "Throttled: Throttling"  # what the engine's table classifies, unchanged
    sent = _ops(cloud, "create")
    assert diag.detail.startswith(f"Throttling #{sent - 1} (gave up after {sent} attempts in ")
    assert from_dv(response.new_state) is None and not cloud.objects
    assert sum(clock.sleeps) <= 60.0 and sum(clock.sleeps) + 4.0 > 60.0  # the budget, spent


def test_plain_retry_after_past_the_budget_is_not_waited_for(registry, clock):
    cloud = Cloud()
    cloud.fail["create"] = _errors(1, "Throttled", "Throttling", retry_after=300)
    response = _plain_create(_Plain(registry, cloud))
    assert [d.summary for d in response.diagnostics] == ["Throttled: Throttling"]
    assert clock.sleeps == [] and _ops(cloud, "create") == 1


class _Context:
    """A gRPC server context: the caller's deadline."""

    def __init__(self, remaining: float) -> None:
        self.remaining = remaining

    def time_remaining(self) -> float:
        return self.remaining


def test_plain_retries_stop_before_the_callers_grpc_deadline(registry, clock):
    """The engine reads with a 30 s call timeout: the answer must reach it
    before it gives up on the RPC (DEADLINE_EXCEEDED says nothing)."""
    cloud = Cloud()
    _seed(cloud)
    cloud.fail["read"] = _errors(1000, "Throttled", "Throttling")
    response = _plain_read(_Plain(registry, cloud), _Context(10.0))
    assert [d.summary for d in response.diagnostics] == ["Throttled: Throttling"]
    assert sum(clock.sleeps) <= 10.0 - plain_module._DEADLINE_MARGIN_S  # noqa: SLF001
    assert plain_module._rpc.end is None  # noqa: SLF001 - reset after the RPC


def test_plain_create_transient_is_not_sent_again(registry, clock):
    """It may have made the object, and no client token reaches the plain
    surface to find it by: a second create could make a second one."""
    cloud = Cloud()
    cloud.fail["create"] = _errors(1, "Transient", "InternalError")
    response = _plain_create(_Plain(registry, cloud))
    assert [d.summary for d in response.diagnostics] == ["Transient: InternalError"]
    assert response.diagnostics[0].detail == "InternalError #0"  # sent once: no "gave up after"
    assert _ops(cloud, "create") == 1 and clock.sleeps == []


def test_plain_update_transient_is_sent_again_three_times_at_most(registry, clock):
    cloud = Cloud()
    _seed(cloud)
    cloud.fail["update"] = _errors(3, "Transient", "InternalError")
    assert not _plain_update(_Plain(registry, cloud)).diagnostics
    assert _ops(cloud, "update") == 4
    cloud.fail["update"] = _errors(4, "Transient", "InternalError")
    calls = _ops(cloud, "update")
    response = _plain_update(_Plain(registry, cloud), name="o")
    assert [d.summary for d in response.diagnostics] == ["Transient: InternalError"]
    assert "gave up after 4 attempts" in response.diagnostics[0].detail
    assert _ops(cloud, "update") - calls == 4


def test_plain_create_then_tag_transient_tag_call_is_sent_again(registry, clock):
    """The tag call after a create is put-style: sent again on Transient."""
    cloud = Cloud()
    cloud.fail["tag"] = _errors(1, "Transient", "InternalError")
    response = _plain_create(_Plain(registry, cloud), tags=[{"Key": "k", "Value": "v"}])
    assert not response.diagnostics and _tags(cloud, "id-1") == {"k": "v"}
    assert _ops(cloud, "create") == 1 and _ops(cloud, "tag") == 2


def test_plain_expired_credentials_are_not_sent_again(registry, clock):
    """Only the caller can refresh them (05 § Errors in fallback: a credential refresh)."""
    cloud = Cloud()
    _seed(cloud)
    cloud.fail["read"] = _errors(1, "Transient", "ExpiredToken")
    response = _plain_read(_Plain(registry, cloud))
    assert [d.summary for d in response.diagnostics] == ["Transient: ExpiredToken"]
    assert _ops(cloud, "read") == 1


def test_the_extension_never_retries_inside(registry, clock):
    """Its engine retries (05 § Executor details) and drives the rates (AIMD):
    a throttled call comes back as it is."""
    cloud = Cloud()
    cloud.fail["create"] = _errors(1, "Throttled", "Throttling", retry_after=0.5)
    result = _apply(_Ext(registry, cloud), pb.ApplyRequest.CREATE, {"Name": "n"})
    assert result.WhichOneof("result") == "error" and result.error.raw.code == "Throttling"
    assert _ops(cloud, "create") == 1 and clock.sleeps == []


def test_plain_list_throttled_is_sent_again(tmp_path, clock):
    write_bundle(tmp_path, ns="fake", version="1", entries=[
        _entry("fake:Listed", observe={"bulk": True, "selectors": ["by_ids", "by_owner"]})])
    sent: list[str] = []

    def cloud(op: str, /, **params: Any) -> Any:
        sent.append(op)
        if len(sent) <= 2:
            raise CloudError({"class": "Throttled", "code": "Throttling", "message": "slow down"})
        return {"items": [{"pid": "fake/id-1", "identifier": {"Id": "id-1"}, "properties": {"Id": "id-1"}}]}

    plain = _Plain(Registry(tmp_path), Cloud())
    plain.fake.cloud = cloud  # type: ignore[method-assign]
    events = list(plain.ListResource(tf.ListResource.Request(type_name="fake_listed", config=dv({})),
                                     _Context(30.0)))
    assert [e.display_name for e in events] == ["fake/id-1"] and not events[0].diagnostic
    assert sent == ["list"] * 3 and clock.sleeps == [0.25, 0.5]
    assert plain_module._rpc.end is None  # noqa: SLF001 - reset after the stream
