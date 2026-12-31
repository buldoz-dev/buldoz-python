"""``bdz.Command`` in the worker host (19 § bdz.Command, PP4): the
``buldoz:command`` built-in served by ``python -m buldoz_provider.host`` —
its compiled entry (not observable, ``timeouts``), argv / shell / callable
commands, the environment and working directory, the delete command from
``prior`` (its secrets resolved again by the engine; a marker refused), outputs as digests, the text in the worker's
log (hidden when marked), a non-zero exit and the deadline as ``Fatal``, a
callable outside the ``code`` dirs refused."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

from buldoz_provider import launch
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc

BACKEND = pb.BackendConfig(backend_id="cmd.default", config=pb.JsonValue(json=b"{}"))
TYPE = "cmd:Command"


def _jv(value):
    return pb.JsonValue(json=json.dumps(value).encode())


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def seen(lines: list[str], *needles: str, timeout: float = 10.0) -> bool:
    """Whether every needle shows in one captured stderr line, waiting for it: the worker's log lines come
    on its stderr, read by another thread, and nothing orders them before the Apply reply (an engine waits
    for the action's end line instead, `[bdz:<token>]`)."""
    deadline = time.monotonic() + timeout
    while True:
        if any(all(n in line for n in needles) for line in list(lines)):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


@pytest.fixture
def worker(tmp_path):
    root = tmp_path / "project"
    (root / "ops").mkdir(parents=True)
    (root / "ops" / "__init__.py").write_text("")
    (root / "ops" / "tasks.py").write_text(
        "def seed(call):\n"
        "    call.log.info('seeding in %s', call.dir.name)\n"
        "    return f\"{call.op} {call.environment.get('STAGE')} {(call.prior or {}).get('dir')}\"\n"
        "def boom(call):\n"
        "    raise RuntimeError('seed failed')\n")
    (root / "elsewhere.py").write_text("def nope(call):\n    return 'no'\n")
    (root / "sub").mkdir()
    decl = tmp_path / "cmd.json"
    decl.write_text(json.dumps({"kind": "cmd", "project": "buldoz:command", "code": [str(root / "ops")],
                                "root": str(root), "allow": {}}), "utf-8")
    lines: list[str] = []
    env = {**os.environ, "BULDOZ_CMD_REGISTRY": "/nowhere", "KEPT": "yes"}
    client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)], env=env, versions=(6,),
                    timeout=30, on_stderr=lines.append)
    try:
        yield pb_grpc.ExtensionStub(client.channel), root, lines
    finally:
        assert client.shutdown() == 0


def apply(stub, op, *, desired=None, identifier=None, prior=None, deadline=None):
    req = pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=BACKEND, op=op, type=TYPE)
    if desired is not None:
        req.desired.CopyFrom(_jv(desired))
    if identifier is not None:
        req.identifier.CopyFrom(_jv(identifier))
    if prior is not None:
        req.prior.CopyFrom(pb.Prior(applied=_jv(prior)))
    if deadline is not None:
        req.deadline.FromDatetime(deadline)
    return stub.Apply(req, timeout=30)


def props(result) -> dict:
    assert result.WhichOneof("result") == "done", result
    return json.loads(result.done.properties.value.json)


def test_the_entry_is_not_observable_with_ten_minute_timeouts(worker):
    stub, _, _ = worker
    entry = json.loads(stub.Describe(pb.DescribeRequest(), timeout=10).types[TYPE].entry.json)
    assert entry["observe"]["selectors"] == []  # 19: not observable
    assert entry["timeouts"] == {"create": "PT10M", "delete": "PT10M", "update": "PT10M"}
    assert entry["identity"]["primary"] == [["id"]]
    assert sorted(entry["read_only"]) == [["id"], ["stderr"], ["stdout"]]
    assert entry["schema"]["required"] == ["create"]
    assert "create_only" not in entry  # update exists: the front-end decides what replaces
    assert entry["cbd_default"] is False  # a replace runs the delete command first
    assert set(entry["schema"]["properties"]) == {"create", "update", "delete", "environment", "dir",
                                                  "interpreter", "secret_outputs", "id", "stdout", "stderr"}


def test_argv_runs_without_a_shell_with_environment_and_dir(worker):
    stub, root, lines = worker
    created = props(apply(stub, pb.ApplyRequest.CREATE, desired={
        "create": ["sh", "-c", 'echo "$STAGE $KEPT ${BULDOZ_CMD_REGISTRY:-none} ${PLUGIN_PROTOCOL_VERSIONS:-none}"; '
                   'pwd; echo warn >&2', "$HOME"], "environment": {"STAGE": "dev", "N": 3}, "dir": "sub"}))
    out = f"dev yes none none\n{root / 'sub'}\n".encode()
    assert created["stdout"] == sha(out) and created["stderr"] == sha(b"warn\n")
    assert len(created["id"]) == 32
    assert seen(lines, "create `sh -c", "stdout: dev yes none none")
    assert seen(lines, "stderr: warn")
    # argv: no shell around it — the "$HOME" item is passed as is
    probe = props(apply(stub, pb.ApplyRequest.CREATE, desired={"create": ["printf", "%s", "$HOME"]}))
    assert probe["stdout"] == sha(b"$HOME")


def test_string_form_goes_through_the_interpreter(worker):
    stub, _, _ = worker
    shell = props(apply(stub, pb.ApplyRequest.CREATE, desired={"create": "printf '%s' a | tr a b"}))
    assert shell["stdout"] == sha(b"b")
    custom = props(apply(stub, pb.ApplyRequest.CREATE, desired={
        "create": "print('py', end='')", "interpreter": [sys.executable, "-c"]}))
    assert custom["stdout"] == sha(b"py")


def test_update_and_delete_run_their_commands_from_desired_and_prior(worker, tmp_path):
    stub, root, lines = worker
    log = tmp_path / "ran.log"
    inputs = {"create": f"echo create >> {log}", "update": f"echo update $STAGE >> {log}",
              "delete": f"echo delete $STAGE $PGPASSWORD. >> {log}"}
    created = props(apply(stub, pb.ApplyRequest.CREATE, desired={**inputs, "environment": {"STAGE": "a"}}))
    ident = {"id": created["id"]}
    updated = props(apply(stub, pb.ApplyRequest.UPDATE, identifier=ident,
                          desired={**inputs, "environment": {"STAGE": "b"}}, prior={**inputs}))
    assert updated["id"] == created["id"]
    # the delete runs the row's command (the node may be gone): prior, its secret refs resolved
    # again by the engine (19 § Secrets, decided 12-23)
    gone = apply(stub, pb.ApplyRequest.DELETE, identifier=ident,
                 prior={**inputs, "environment": {"STAGE": "b", "PGPASSWORD": "s3cret"}})
    assert gone.WhichOneof("result") == "done"
    assert log.read_text().splitlines() == ["create", "update b", "delete b s3cret."]
    # a marker the engine could not give back (a value derived from a secret): refused, never run without it
    hmac = {"$t": "hmac", "k": "k1", "v": "abc", "refs": ["env:PGPASSWORD"]}
    refused = apply(stub, pb.ApplyRequest.DELETE, identifier=ident,
                    prior={**inputs, "environment": {"STAGE": "b", "PGPASSWORD": hmac}})
    assert refused.WhichOneof("result") == "error"
    assert refused.error.raw.code == "SecretUnavailable" and "PGPASSWORD" in refused.error.raw.message
    assert log.read_text().splitlines() == ["create", "update b", "delete b s3cret."]
    # no delete command: state-only
    assert apply(stub, pb.ApplyRequest.DELETE, identifier=ident, prior={"create": "true"}).WhichOneof(
        "result") == "done"


def test_update_without_an_update_command_runs_nothing(worker, tmp_path):
    stub, _, lines = worker
    marker = tmp_path / "m"
    result = apply(stub, pb.ApplyRequest.UPDATE, identifier={"id": "x"}, desired={"create": f"touch {marker}"},
                   prior={"create": "true"})
    assert result.WhichOneof("result") == "done" and not marker.exists()
    assert seen(lines, "nothing runs")


def test_a_non_zero_exit_is_fatal_with_the_stderr_tail(worker):
    stub, _, _ = worker
    result = apply(stub, pb.ApplyRequest.CREATE, desired={"create": "echo first >&2; echo last >&2; exit 3"})
    error = result.error
    assert getattr(error, "class") == pb.Error.FATAL and error.raw.code == "CommandFailed"
    assert "exited with 3" in error.raw.message and "first\nlast" in error.raw.message
    missing = apply(stub, pb.ApplyRequest.CREATE, desired={"create": ["/no/such/program"]}).error
    assert getattr(missing, "class") == pb.Error.FATAL and missing.raw.code == "CommandNotStarted"


def test_the_deadline_kills_the_process_group(worker, tmp_path):
    stub, _, _ = worker
    pidfile = tmp_path / "pid"
    started = time.monotonic()
    result = apply(stub, pb.ApplyRequest.CREATE, desired={"create": f"sleep 30 & echo $! > {pidfile}; wait"},
                   deadline=datetime.now(UTC) + timedelta(seconds=1.5))
    assert time.monotonic() - started < 15
    assert getattr(result.error, "class") == pb.Error.FATAL and result.error.raw.code == "DeadlineExceeded"
    pid = int(pidfile.read_text())
    for _ in range(50):  # the shell's child went with it (its own process group)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"sleep {pid} survived the deadline")


def test_callables_run_in_the_worker_from_a_code_dir(worker):
    stub, _, lines = worker
    created = props(apply(stub, pb.ApplyRequest.CREATE, desired={
        "create": {"call": "ops.tasks:seed"}, "environment": {"STAGE": "dev"}, "dir": "sub"}))
    assert created["stdout"] == sha(b"create dev None") and created["stderr"] == sha(b"")
    assert seen(lines, "seeding in sub")
    updated = props(apply(stub, pb.ApplyRequest.UPDATE, identifier={"id": created["id"]},
                          desired={"create": "true", "update": {"call": "ops.tasks:seed"}}, prior={"dir": "sub"}))
    assert updated["stdout"] == sha(b"update None sub")
    failed = apply(stub, pb.ApplyRequest.CREATE, desired={"create": {"call": "ops.tasks:boom"}}).error
    assert getattr(failed, "class") == pb.Error.FATAL and "seed failed" in failed.raw.message


@pytest.mark.parametrize(("ref", "code"), [
    ("elsewhere:nope", "CallableRefused"),    # a project file outside the code dirs: the import boundary
    ("os:getcwd", "CallableOutsideCode"),     # installed or stdlib: not the project's code
    ("ops.tasks:missing", "CallableNotFound"),
])
def test_callables_outside_the_code_dirs_are_refused(worker, ref, code):
    stub, _, _ = worker
    error = apply(stub, pb.ApplyRequest.CREATE, desired={"create": {"call": ref}}).error
    assert getattr(error, "class") == pb.Error.FATAL and error.raw.code == code, error.raw
    if code == "CallableRefused":
        assert "List its directory in `code`" in error.raw.message


def test_secret_outputs_are_not_shown(worker):
    stub, _, lines = worker
    created = props(apply(stub, pb.ApplyRequest.CREATE, desired={
        "create": "echo hidden-$((40+2)); echo shown-text >&2", "secret_outputs": ["stdout"]}))
    assert created["stdout"] == sha(b"hidden-42\n")
    result = apply(stub, pb.ApplyRequest.CREATE, desired={"create": "true", "secret_outputs": ["stdout"]})
    marked = [[s.attribute_name for s in path.steps] for path in result.done.properties.sensitive_paths]
    assert marked == [["stdout"]]  # project.Secret: the engine seals it (generated), this object only
    assert seen(lines, "<redacted> (10 bytes, sensitive)") and seen(lines, "shown-text")
    text = "\n".join(lines)
    assert "hidden-42" not in text and "<redacted> (10 bytes, sensitive)" in text and "shown-text" in text
    failed = apply(stub, pb.ApplyRequest.CREATE, desired={
        "create": "echo very-$((40+2)) >&2; exit 1", "secret_outputs": ["stderr"]}).error
    assert "very-42" not in failed.raw.message and "<redacted>" in failed.raw.message


def test_dir_outside_the_root_is_invalid(worker):
    stub, _, _ = worker
    error = apply(stub, pb.ApplyRequest.CREATE, desired={"create": "true", "dir": "../.."}).error
    assert getattr(error, "class") == pb.Error.INVALID and "outside the project root" in error.raw.message


def test_an_unknown_builtin_stops_the_worker(tmp_path):
    from buldoz_provider.goplugin import PluginError

    decl = tmp_path / "x.json"
    decl.write_text(json.dumps({"kind": "x", "project": "buldoz:nope", "root": str(tmp_path)}), "utf-8")
    lines: list[str] = []
    with pytest.raises(PluginError):
        launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)], versions=(6,), timeout=30,
               on_stderr=lines.append)
    assert any("names no SDK built-in" in line and "buldoz:command" in line for line in lines)


def test_builtins_resolve_their_package():
    from buldoz_provider.builtins import BuiltinError, builtin, names

    assert names() == ["buldoz:command"]
    found = builtin("buldoz:command")
    assert found is not None and found.allow == {"run": True}
    assert (found.directory / "__init__.py").is_file()
    assert builtin("providers/hooks") is None
    with pytest.raises(BuiltinError):
        builtin("buldoz:other")


def test_action_tags_fold_an_applys_lines_when_the_engine_asks(tmp_path):
    """19 § The worker (decided 12-23): with ``action_tags`` in the
    declaration, the lines written while serving an ``Apply`` carry its tag
    (the client token's first 16 characters) and its end is the bare tag line,
    written before the answer; without a client token nothing is tagged."""
    root = tmp_path / "project"
    root.mkdir()
    decl = tmp_path / "cmd.json"
    decl.write_text(json.dumps({"kind": "cmd", "project": "buldoz:command", "code": [], "root": str(root),
                                "allow": {}, "action_tags": True}), "utf-8")
    lines: list[str] = []
    client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(decl)],
                    env={**os.environ, "BULDOZ_CMD_REGISTRY": "/nowhere"}, versions=(6,), timeout=30,
                    on_stderr=lines.append)
    try:
        stub = pb_grpc.ExtensionStub(client.channel)
        req = pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=BACKEND, op=pb.ApplyRequest.CREATE, type=TYPE,
                              desired=_jv({"create": "echo one; echo two >&2; printf partial"}),
                              client_token="0123456789abcdef0123456789abcdef")
        assert stub.Apply(req, timeout=30).WhichOneof("result") == "done"
        deadline = time.monotonic() + 5
        while "[bdz:0123456789abcdef]" not in [line.rstrip("\n") for line in lines] and time.monotonic() < deadline:
            time.sleep(0.01)
        mine = [line.rstrip("\n") for line in lines if line.startswith("[bdz:0123456789abcdef]")]
        assert mine[-1] == "[bdz:0123456789abcdef]"  # the end line, last
        body = [line.removeprefix("[bdz:0123456789abcdef] ") for line in mine[:-1]]
        assert any(line.endswith("stdout: one") for line in body)
        assert any(line.endswith("stderr: two") for line in body)
        assert any(line.endswith("stdout: partial") for line in body)
        lines.clear()
        untagged = pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=BACKEND, op=pb.ApplyRequest.CREATE, type=TYPE,
                                   desired=_jv({"create": "echo three"}))
        assert stub.Apply(untagged, timeout=30).WhichOneof("result") == "done"
        assert seen(lines, "stdout: three")
        assert not any(line.startswith("[bdz:") for line in lines)
    finally:
        assert client.shutdown() == 0
