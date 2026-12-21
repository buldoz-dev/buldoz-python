"""The worker host's enforcement (19 § Allowances, § Import boundary,
§ Secrets; PP3), over a real worker process:

- deny-all allowances: a process, a socket, a write outside the worker's temp
  dir are refused (``PermissionError`` naming the ``allow`` key, reaching
  the engine as the operation's ``Fatal``); the temp dir is writable;
  declared allowances are accepted; a refusal at import time stops the host;
- import boundary: a project file outside the boundary is refused at load,
  naming the importing file, the module and both ways out; the standard
  library and installed packages pass; a ``code`` dir's modules import by
  their path under the root;
- the worker's output is redacted: a sensitive input or output the provider
  prints or logs comes out as ``<redacted>``."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_project_host import BACKEND, _jv, declaration

from buldoz_provider import launch
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc

PROBE = '''
import os, socket, subprocess, sys, tempfile
from pathlib import Path
from buldoz_provider import project

class Probe(project.Resource):
    action: project.Input[str]
    target: project.Input[str] = project.input(required=False)
    token: project.Input[str] = project.input(sensitive=True, required=False)
    probe_id: project.Output[str] = project.output(identifier=True)
    secret: project.Output[str] = project.output(sensitive=True)

    def create(self, desired, ctx):
        action = desired["action"]
        if action == "run":
            subprocess.run(["true"], check=True)
        elif action == "net":
            socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
        elif action == "write":
            Path(desired["target"]).write_text("x")
        elif action == "tmp":
            (ctx.tmp / "scratch").write_text("x")
            fd, name = tempfile.mkstemp()
            os.close(fd)
            assert name.startswith(str(ctx.tmp)), name
        elif action == "late":
            import late_helper  # noqa: F401 - a project file outside the boundary, imported lazily
        elif action == "log":
            ctx.log.info("token is %s", desired["token"])
            print("printed token", desired["token"])
            GENERATED.append("gen-" + desired["token"][::-1])
            return {"probe_id": "p-log", "secret": GENERATED[-1]}
        return {"probe_id": "p-" + action, "secret": "s"}

    def read(self, identifier, ctx):
        print("generated", GENERATED[-1], file=sys.stderr)  # a sensitive output, once returned
        return None

GENERATED = []
'''


def _create(stub, desired):
    return stub.Apply(pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=BACKEND, op=pb.ApplyRequest.CREATE,
                                      type="probe:Probe", desired=_jv(desired)), timeout=20)


@pytest.fixture
def probe(tmp_path):
    """``probe(allow=..., code=...)`` -> (stub, stderr lines); workers stopped at teardown."""
    clients = []

    def start(allow=None):
        lines: list[str] = []
        decl = declaration(tmp_path / f"w{len(clients)}", PROBE, kind="probe", allow=allow)
        client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)], versions=(6,),
                        timeout=30, on_stderr=lines.append)
        clients.append(client)
        return pb_grpc.ExtensionStub(client.channel), lines

    try:
        yield start
    finally:
        for client in clients:
            assert client.shutdown() == 0


def test_default_allowances_refuse_processes_sockets_and_writes(probe, tmp_path):
    stub, _ = probe()
    outside = tmp_path / "outside.txt"
    for action, key in (("run", "allow = { run = true }"), ("net", "`allow.net`"), ("write", "`allow.write`")):
        result = _create(stub, {"action": action, "target": str(outside)})
        assert getattr(result.error, "class") == pb.Error.FATAL, (action, result)
        assert "PermissionError" in result.error.message and key in result.error.message, result.error.message
        assert "[providers] probe" in result.error.message
    assert not outside.exists()
    # the worker's own temp dir (ctx.tmp, tempfile) stays writable
    assert _create(stub, {"action": "tmp"}).WhichOneof("result") == "done"


def test_declared_allowances_are_accepted(probe, tmp_path):
    allowed = tmp_path / "out"
    allowed.mkdir()
    stub, _ = probe(allow={"run": True, "net": ["example.internal"], "write": [str(allowed)],
                           "read": ["data"], "env": ["X_*"]})
    for action in ("run", "net", "write"):
        result = _create(stub, {"action": action, "target": str(allowed / "f.txt")})
        assert result.WhichOneof("result") == "done", (action, result)
    assert (allowed / "f.txt").read_text() == "x"


def test_write_paths_are_relative_to_the_root(probe, tmp_path):
    stub, _ = probe(allow={"write": ["state"]})  # the declaration's root is tmp_path/w0
    (tmp_path / "w0" / "state").mkdir()
    ok = _create(stub, {"action": "write", "target": str(tmp_path / "w0" / "state" / "a")})
    assert ok.WhichOneof("result") == "done"
    refused = _create(stub, {"action": "write", "target": str(tmp_path / "w0" / "elsewhere")})
    assert getattr(refused.error, "class") == pb.Error.FATAL


def _host(decl: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)],
                          capture_output=True, text=True, timeout=60)


def test_a_refusal_at_import_time_stops_the_host(tmp_path):
    source = f"open({str(tmp_path / 'side-effect')!r}, 'w').write('x')\n" + PROBE
    proc = _host(declaration(tmp_path, source, kind="probe"))
    assert proc.returncode == 2
    assert "`allow.write`" in proc.stderr
    assert not (tmp_path / "side-effect").exists()


# ---------------------------------------------------------------------- import boundary


def test_a_print_at_import_does_not_break_the_handshake(tmp_path):
    lines: list[str] = []
    decl = declaration(tmp_path, 'print("loading the probe provider")\n' + PROBE, kind="probe")
    client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)], versions=(6,), timeout=30,
                    on_stderr=lines.append)
    try:
        pb_grpc.ExtensionStub(client.channel).Describe(pb.DescribeRequest(), timeout=10)
    finally:
        assert client.shutdown() == 0
    assert "loading the probe provider\n" in lines  # on stderr, not in the handshake channel


def test_import_outside_the_boundary_is_refused_naming_the_file_and_both_ways_out(tmp_path):
    (tmp_path / "helpers").mkdir()
    (tmp_path / "helpers" / "shared.py").write_text("RAN = open('/dev/null')\nVALUE = 1\n")
    source = "import json, grpc  # stdlib and installed: fine\nfrom helpers import shared\n" + PROBE
    proc = _host(declaration(tmp_path, source, kind="probe"))
    assert proc.returncode == 2
    message = proc.stderr
    assert "ProviderImportOutsideBoundary" in message
    assert "providers/probe/__init__.py" in message  # the importing file
    assert "helpers.shared" in message and "helpers/shared.py" in message  # the module, its file
    assert "Move it into providers/probe" in message and 'code = ["helpers"]' in message  # both ways out


def test_a_code_dir_makes_its_modules_importable(tmp_path):
    (tmp_path / "pp_lib").mkdir()
    (tmp_path / "pp_lib" / "util.py").write_text("def ident(x):\n    return 'p-' + x\n")
    source = PROBE + "\nfrom pp_lib import util\nassert util.ident('a') == 'p-a'\n"
    decl = declaration(tmp_path, source, kind="probe", code=["pp_lib"])
    client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)], versions=(6,), timeout=30)
    try:
        resp = pb_grpc.ExtensionStub(client.channel).Describe(pb.DescribeRequest(), timeout=10)
        assert sorted(resp.types) == ["probe:Probe"]
    finally:
        assert client.shutdown() == 0


def test_a_late_import_outside_the_boundary_is_refused_too(probe, tmp_path):
    stub, _ = probe()
    (tmp_path / "w0" / "late_helper.py").write_text("X = 1\n")
    result = _create(stub, {"action": "late"})  # imported inside an operation: its Fatal
    assert getattr(result.error, "class") == pb.Error.FATAL
    assert "ProviderImportOutsideBoundary" in result.error.message and "late_helper.py" in result.error.message


# ---------------------------------------------------------------------- redaction


def test_the_worker_output_is_redacted(probe):
    stub, lines = probe()
    token = "hunter2-very-secret"
    done = _create(stub, {"action": "log", "token": token})
    assert done.WhichOneof("result") == "done"
    stub.ObserveBatch(pb.ObserveBatchRequest(phase=pb.PHASE_OBSERVE, backend=BACKEND, requests=[
        pb.ObserveRequest(request_id=0, type="probe:Probe", by_ids=pb.ByIds(identifiers=[_jv({"probe_id": "x"})]))]),
        timeout=10).__next__()
    stub.Describe(pb.DescribeRequest(), timeout=10)  # a round trip: the lines above are flushed
    text = "".join(lines)
    generated = "gen-" + token[::-1]
    assert "token is <redacted>" in text and "printed token <redacted>" in text, text
    assert "generated <redacted>" in text
    assert token not in text and generated not in text
    assert json.loads(done.done.properties.value.json).get("token") is None
