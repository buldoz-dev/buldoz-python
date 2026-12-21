"""The project-provider worker host (19 § The worker, PP1), over the real
go-plugin machinery: ``Describe`` carries the compiled entries
(``TypeInfo.entry``), ``WhoAmI`` is static (principal ``project:<kind>``,
empty identity), ``UpdateCredentials`` stays unimplemented, and ``Apply``
answers the PP1 Fatal error."""

from __future__ import annotations

import json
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


def declaration(tmp_path: Path, source: str = BOUNDARY, kind: str = "hooks") -> Path:
    boundary = tmp_path / "providers" / kind
    boundary.mkdir(parents=True)
    (boundary / "__init__.py").write_text(source, "utf-8")
    path = tmp_path / f"{kind}.json"
    path.write_text(json.dumps({"kind": kind, "project": str(boundary), "code": [],
                                "root": str(tmp_path), "allow": {}}), "utf-8")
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


def test_apply_answers_the_pp1_fatal_error(stub):
    result = stub.Apply(pb.ApplyRequest(), timeout=10)
    assert result.WhichOneof("result") == "error"
    assert getattr(result.error, "class") == pb.Error.FATAL
    assert "PP2" in result.error.message


def test_a_boundary_without_types_is_refused(tmp_path):
    decl = declaration(tmp_path, source="x = 1\n", kind="empty")
    proc = subprocess.run([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2
    assert "no project.Resource subclass" in proc.stderr
