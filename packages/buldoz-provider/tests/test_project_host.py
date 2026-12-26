"""The project-provider worker host (19 § The worker; PP1 surface, PP2
operations), over the real go-plugin machinery: ``Describe`` carries the
compiled entries (``TypeInfo.entry``), ``WhoAmI`` is static (principal
``project:<kind>``, empty identity), ``UpdateCredentials`` stays
unimplemented; ``Apply`` / ``ObserveBatch`` / ``Identify`` / ``Import`` run
the project's classes (prior on delete, markers in the tag map, not
observable types refused reads), errors keep their taxonomy class (anything
else Fatal, redacted), and tfplugin6 ``UpgradeResourceState`` runs
``upgrade(state, from_version)``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import grpc
import pytest

from buldoz_core.hashing import digest
from buldoz_provider import launch
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc

BOUNDARY = '''
from buldoz_provider import project

class Webhook(project.Resource):
    url: project.Input[str]
    hook_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx): ...
    def read(self, identifier, ctx): ...

class Marker(project.Resource):
    note: project.Input[str]
    marker_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx): ...
'''


def declaration(tmp_path: Path, source: str = BOUNDARY, kind: str = "hooks", allow: dict | None = None,
                code: list[str] | None = None) -> Path:
    boundary = tmp_path / "providers" / kind
    boundary.mkdir(parents=True)
    (boundary / "__init__.py").write_text(source, "utf-8")
    path = tmp_path / f"{kind}.json"
    path.write_text(json.dumps({"kind": kind, "project": str(boundary),
                                "code": [str(tmp_path / c) for c in code or []],
                                "root": str(tmp_path), "allow": allow or {}}), "utf-8")
    return path


@pytest.fixture
def stub(tmp_path):
    client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(declaration(tmp_path))],
                    timeout=30)
    try:
        yield pb_grpc.ExtensionStub(client.channel)
    finally:
        assert client.shutdown() == 0


def test_describe_carries_the_compiled_entries(stub):
    resp = stub.Describe(pb.DescribeRequest(), timeout=10)
    assert resp.kind == "hooks"
    assert resp.contract == 1
    assert not resp.identity_config  # no account/region parts in pids (19)
    assert resp.concurrency.max_inflight == 8
    assert resp.capabilities.observe_progress  # 05 § observe, silence timeout (Antoine 12-26)
    assert sorted(resp.types) == ["hooks:Marker", "hooks:Webhook"]
    for name, info in resp.types.items():
        entry = json.loads(info.entry.json)
        assert entry["type"] == name
        assert info.registry_entry_hash == digest(entry)  # 05 § describe: hash of the entry it serves
    marker = json.loads(resp.types["hooks:Marker"].entry.json)
    assert marker["observe"]["selectors"] == []  # not observable: no read


def test_whoami_is_static_and_credentials_stay_unimplemented(stub):
    who = stub.WhoAmI(pb.WhoAmIRequest(), timeout=10)
    assert who.principal == "project:hooks"
    assert not dict(who.identity)
    with pytest.raises(grpc.RpcError) as exc:
        stub.UpdateCredentials(pb.UpdateCredentialsRequest(), timeout=10)
    assert exc.value.code() == grpc.StatusCode.UNIMPLEMENTED  # 19: never sent, never served


STORED = '''
import json, os, uuid
from pathlib import Path
from buldoz_provider import project

STORE = Path(os.environ["STORE"])

def _load():
    return json.loads(STORE.read_text()) if STORE.is_file() else {}

def _save(data):
    STORE.write_text(json.dumps(data))

class Webhook(project.Resource):
    schema_version = 2
    ownership = "tags"
    url: project.Input[str]
    token: project.Input[str] = project.input(sensitive=True, required=False)
    labels: project.Input[dict] = project.input(required=False, tags=True)
    hook_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx):
        if desired["url"] == "boom":
            raise RuntimeError("cannot reach " + desired.get("token", ""))
        if desired["url"] == "slow":
            raise project.Throttled("slow down", retry_after=1.5)
        ident = "wh-" + uuid.uuid4().hex[:8]
        data = _load(); data[ident] = {**desired, "hook_id": ident, "phase": ctx.phase}; _save(data)
        return {"hook_id": ident}

    def read(self, identifier, ctx):
        found = _load().get(identifier["hook_id"])
        return None if found is None else {k: v for k, v in found.items() if k not in ("token", "phase")}

    def list(self, ctx):
        return [{k: v for k, v in v.items() if k not in ("token", "phase")} for v in _load().values()]

    def update(self, identifier, desired, prior, ctx):
        data = _load(); data[identifier["hook_id"]] = {**desired, "hook_id": identifier["hook_id"]}; _save(data)

    def delete(self, identifier, prior, ctx):
        data = _load(); data.pop(identifier["hook_id"], None); data["deleted"] = prior; _save(data)

    def upgrade(self, state, from_version):
        return {**state, "url": state["url"] + "/v2"}

class Marker(project.Resource):
    note: project.Input[str]
    marker_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx):
        return {"marker_id": "mk-1"}

    def delete(self, identifier, prior, ctx):
        data = _load(); data["marker_deleted"] = {"identifier": identifier, "prior": prior}; _save(data)
'''


@pytest.fixture
def worker(tmp_path):
    store = tmp_path / "store.json"
    decl = declaration(tmp_path, STORED, allow={"write": ["store.json"]})  # 19 § Allowances: its one file
    client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)],
                    env={**os.environ, "STORE": str(store)}, versions=(6,), timeout=30)
    try:
        yield client, store
    finally:
        assert client.shutdown() == 0


BACKEND = pb.BackendConfig(backend_id="hooks.default", config=pb.JsonValue(json=b"{}"))


def _jv(value):
    return pb.JsonValue(json=json.dumps(value).encode())


def _apply(stub, op, type_name, **fields):
    return stub.Apply(pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=BACKEND, op=op, type=type_name, **fields),
                      timeout=10)


def test_create_read_update_delete_with_markers_and_prior(worker):
    client, store = worker
    stub = pb_grpc.ExtensionStub(client.channel)
    markers = {"buldoz:managed-by": "s1", "buldoz:stack": "dev", "buldoz:address": "hook"}
    done = _apply(stub, pb.ApplyRequest.CREATE, "hooks:Webhook",
                  desired=_jv({"url": "https://x", "token": "s3cret", "labels": {"team": "a"}}),
                  ownership_tags=markers).done
    identifier = json.loads(done.identifier.json)
    assert done.pid == f"hooks/hooks:Webhook/{json.dumps(identifier, separators=(',', ':'))}"
    props = json.loads(done.properties.value.json)
    assert props["labels"] == {"team": "a", **markers}  # markers written in the tag map with the create
    assert "token" not in props  # a sensitive input never comes back (the engine keeps its HMAC)
    saved = json.loads(store.read_text())[identifier["hook_id"]]
    assert saved["token"] == "s3cret" and saved["phase"] == "apply"

    # by_owner (tags ownership): the markers find it; by_ids reads it; a missing one is Absent
    found = list(stub.ObserveBatch(pb.ObserveBatchRequest(phase=pb.PHASE_OBSERVE, backend=BACKEND, requests=[
        pb.ObserveRequest(request_id=0, type="hooks:Webhook",
                          by_owner=pb.ByOwner(encoded_store_id="s1", encoded_stack="dev")),
        pb.ObserveRequest(request_id=1, type="hooks:Webhook", by_ids=pb.ByIds(identifiers=[
            done.identifier, _jv({"hook_id": "wh-missing"})]))]), timeout=10))
    kinds = [(r.request_id, r.WhichOneof("result")) for r in found]
    assert kinds.count((0, "observation")) == 1 and (1, "absent") in kinds and kinds.count((1, "observation")) == 1
    # 05 § observe, silence timeout: a Progress after each call of the project's code, before the Done
    for rid in (0, 1):
        mine = [k for r, k in kinds if r == rid]
        assert "progress" in mine and mine.index("progress") < mine.index("done")
    who = stub.Identify(pb.IdentifyRequest(phase=pb.PHASE_OBSERVE, backend=BACKEND, type="hooks:Webhook",
                                           mode=pb.IdentifyRequest.RECOVER, ownership_tags=markers), timeout=10)
    assert who.WhichOneof("result") == "found" and who.found.pid == done.pid
    plan = stub.Identify(pb.IdentifyRequest(phase=pb.PHASE_OBSERVE, backend=BACKEND, type="hooks:Webhook",
                                            mode=pb.IdentifyRequest.PLAN, desired=_jv({"url": "u"})), timeout=10)
    assert plan.WhichOneof("result") == "unknown_until_create"  # provider-assigned identity

    updated = _apply(stub, pb.ApplyRequest.UPDATE, "hooks:Webhook", identifier=done.identifier,
                     desired=_jv({"url": "https://y", "labels": {}}), ownership_tags=markers,
                     prior=pb.Prior(applied=_jv({"url": "https://x", "labels": {"team": "a"}}),
                                    observed=done.properties.value, owned_tags=["team"])).done
    after = json.loads(updated.properties.value.json)
    assert after["url"] == "https://y" and after["labels"] == markers  # the dropped owned key removed
    assert after["hook_id"] == identifier["hook_id"]

    gone = _apply(stub, pb.ApplyRequest.DELETE, "hooks:Webhook", identifier=done.identifier,
                  prior=pb.Prior(applied=_jv({"url": "https://y"}), observed=updated.properties.value)).done
    assert gone.pid == done.pid
    data = json.loads(store.read_text())
    assert identifier["hook_id"] not in data
    assert data["deleted"]["url"] == "https://y"  # prior: the inputs as applied over the observed values


def test_not_observable_type(worker):
    client, store = worker
    stub = pb_grpc.ExtensionStub(client.channel)
    [partial, done] = list(stub.ObserveBatch(pb.ObserveBatchRequest(
        phase=pb.PHASE_OBSERVE, backend=BACKEND, requests=[pb.ObserveRequest(
            request_id=0, type="hooks:Marker", by_ids=pb.ByIds(identifiers=[_jv({"marker_id": "mk-1"})]))]),
        timeout=10))
    assert partial.WhichOneof("result") == "partial" and partial.partial.error.raw.code == "NotObservable"
    imported = stub.Import(pb.ImportRequest(phase=pb.PHASE_APPLY, backend=BACKEND, type="hooks:Marker",
                                            identifier=_jv({"marker_id": "mk-1"})), timeout=10)
    assert getattr(imported.error, "class") == pb.Error.INVALID
    no_update = _apply(stub, pb.ApplyRequest.UPDATE, "hooks:Marker", identifier=_jv({"marker_id": "mk-1"}),
                       desired=_jv({"note": "b"}))
    assert no_update.error.raw.code == "NoUpdate"
    # an interrupted create left no identifier: the delete still runs, with the applied inputs
    gone = _apply(stub, pb.ApplyRequest.DELETE, "hooks:Marker", prior=pb.Prior(applied=_jv({"note": "a"})))
    assert gone.WhichOneof("result") == "done" and gone.done.pid == ""
    assert json.loads(store.read_text())["marker_deleted"] == {"identifier": None, "prior": {"note": "a"}}


def test_errors_keep_their_class_and_others_are_fatal_redacted(worker):
    client, _ = worker
    stub = pb_grpc.ExtensionStub(client.channel)
    slow = _apply(stub, pb.ApplyRequest.CREATE, "hooks:Webhook", desired=_jv({"url": "slow"}))
    assert getattr(slow.error, "class") == pb.Error.THROTTLED and slow.error.raw.code == "Throttled"
    assert slow.error.retry_after.seconds == 1
    boom = _apply(stub, pb.ApplyRequest.CREATE, "hooks:Webhook", desired=_jv({"url": "boom", "token": "hunter2"}))
    assert getattr(boom.error, "class") == pb.Error.FATAL and boom.error.raw.code == "ProviderException"
    assert "RuntimeError" in boom.error.message and "hunter2" not in boom.error.message
    assert "<redacted>" in boom.error.message


def test_upgrade_resource_state(worker):
    from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf
    from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

    client, _ = worker
    stub = tf_grpc.ProviderStub(client.channel)

    def upgrade(type_name, version, state):
        return stub.UpgradeResourceState(tf.UpgradeResourceState.Request(
            type_name=type_name, version=version, raw_state=tf.RawState(json=json.dumps(state).encode())),
            timeout=10)

    older = upgrade("hooks:Webhook", 1, {"url": "u", "hook_id": "wh-1"})
    assert json.loads(older.upgraded_state.json) == {"url": "u/v2", "hook_id": "wh-1"}
    same = upgrade("hooks:Webhook", 2, {"url": "u"})
    assert json.loads(same.upgraded_state.json) == {"url": "u"}  # current version: as is
    newer = upgrade("hooks:Webhook", 3, {"url": "u"})
    assert newer.diagnostics[0].summary == "Invalid: StateNewerThanCode"
    assert "older than its state" in newer.diagnostics[0].detail
    no_upgrade = upgrade("hooks:Marker", 0, {"note": "n"})
    assert no_upgrade.diagnostics[0].summary == "Invalid: NoUpgrade"


def test_a_boundary_without_types_is_refused(tmp_path):
    decl = declaration(tmp_path, source="x = 1\n", kind="empty")
    proc = subprocess.run([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2
    assert "no project.Resource subclass" in proc.stderr
