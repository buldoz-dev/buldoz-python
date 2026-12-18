"""go-plugin handshake, both sides, through a real subprocess."""

import base64
import os
import subprocess
import sys
import time
from pathlib import Path

import grpc
import pytest
from cryptography import x509

from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc
from buldoz_provider.goplugin import (
    MAGIC_COOKIE_KEY,
    MAGIC_COOKIE_VALUE,
    NOT_A_PLUGIN,
    STDERR_LINE_MAX,
    STDERR_TAIL_LINES,
    PluginError,
    generate_cert,
    keep_stderr_line,
    launch,
)

PLUGIN = [sys.executable, str(Path(__file__).with_name("_test_plugin.py"))]


@pytest.mark.parametrize("auto_mtls", [True, False], ids=["automtls", "insecure"])
def test_handshake_call_and_clean_shutdown(auto_mtls):
    client = launch(PLUGIN, auto_mtls=auto_mtls, timeout=20)
    try:
        assert client.protocol_version == 6
        assert client.address.startswith("unix:")
        assert client.health()
        reply = tfplugin6_pb2_grpc.ProviderStub(client.channel).GetMetadata(
            tfplugin6_pb2.GetMetadata.Request(), timeout=5
        )
        assert [r.type_name for r in reply.resources] == ["test_thing"]
        schema = tfplugin6_pb2_grpc.ProviderStub(client.channel).GetProviderSchema(
            tfplugin6_pb2.GetProviderSchema.Request(), timeout=5
        )
        assert schema.provider.version == 1
    finally:
        code = client.shutdown()
    assert code == 0
    assert "plugin starting" in client.stderr_tail()
    socket_path = client.address.removeprefix("unix:")
    assert not os.path.exists(socket_path)


def test_mtls_rejects_a_client_without_the_announced_certificate():
    client = launch(PLUGIN, auto_mtls=True, timeout=20)
    try:
        # A second client that trusts the plugin's certificate but presents
        # another client certificate must be refused by the plugin.
        other_cert, other_key = generate_cert()
        creds = grpc.ssl_channel_credentials(
            root_certificates=client.server_cert_pem, private_key=other_key, certificate_chain=other_cert
        )
        intruder = grpc.secure_channel(
            client.address, creds, options=[("grpc.ssl_target_name_override", "localhost")]
        )
        with pytest.raises(grpc.RpcError):
            tfplugin6_pb2_grpc.ProviderStub(intruder).GetMetadata(tfplugin6_pb2.GetMetadata.Request(), timeout=3)
        intruder.close()
    finally:
        client.shutdown()


def test_server_certificate_field_is_raw_base64_der():
    """go-plugin sends base64.RawStdEncoding(DER) (no padding, no newlines)."""
    cert_pem, _ = generate_cert()
    from buldoz_provider.goplugin import _pem_from_raw_b64_der, _raw_b64_der

    field = _raw_b64_der(cert_pem)
    assert "=" not in field and "\n" not in field
    der = base64.b64decode(field + "=" * (-len(field) % 4))
    cert = x509.load_der_x509_certificate(der)
    assert cert.subject.rfc4514_string().startswith("O=HashiCorp,CN=localhost") or "CN=localhost" in cert.subject.rfc4514_string()
    assert _pem_from_raw_b64_der(field) == cert_pem


def test_missing_cookie_prints_the_go_plugin_message():
    env = {k: v for k, v in os.environ.items() if k != MAGIC_COOKIE_KEY}
    proc = subprocess.run(PLUGIN, env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1
    assert proc.stderr.endswith(NOT_A_PLUGIN)
    assert proc.stdout == ""


def test_wrong_cookie_value_is_refused():
    env = dict(os.environ, **{MAGIC_COOKIE_KEY: MAGIC_COOKIE_VALUE[:-1] + "0"})
    proc = subprocess.run(PLUGIN, env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1


def test_handshake_timeout_kills_the_process():
    with pytest.raises(PluginError, match="timeout while waiting for plugin to start"):
        launch([sys.executable, "-c", "import time; time.sleep(60)"], timeout=1)


def test_unrecognized_handshake_line():
    with pytest.raises(PluginError, match="Unrecognized remote plugin message"):
        launch([sys.executable, "-c", "print('hello world')"], timeout=10)


def test_plugin_exiting_before_handshake_reports_stderr():
    with pytest.raises(PluginError, match="exited before we could connect") as info:
        launch([sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"], timeout=10)
    assert "boom" in info.value.stderr


def test_version_negotiation_picks_the_highest_common_version():
    client = launch([*PLUGIN, "5,6"], versions=(5, 6), timeout=20)
    try:
        assert client.protocol_version == 6
    finally:
        client.shutdown()


def test_no_common_version_fails_on_both_sides():
    with pytest.raises(PluginError, match="exited before we could connect") as info:
        launch([*PLUGIN, "6"], versions=(5,), timeout=10)
    assert "client offered 5" in info.value.stderr


def test_shutdown_without_waiting_for_the_exit():
    """wait=False returns once Shutdown is answered; the plugin still stops
    gracefully on its own (removes its socket, exits 0) and is reaped."""
    client = launch(PLUGIN, timeout=20)
    assert client.health()
    assert client.shutdown(wait=False) is None
    assert client.process.wait(timeout=10) == 0
    assert not os.path.exists(client.address.removeprefix("unix:"))


def test_a_plugin_that_does_not_stop_exits_after_exit_timeout():
    """A thread that never ends cannot keep a plugin alive after Shutdown: the
    client may not be waiting (wait=False) or may be gone."""
    client = launch(PLUGIN, env=dict(os.environ, TEST_PLUGIN_HANG="0.5"), timeout=20)
    started = time.monotonic()
    assert client.shutdown(timeout=10) == 1
    assert time.monotonic() - started < 5
    deadline = time.monotonic() + 5  # the stderr pump may lag behind the exit
    while "still running 0.5s after Shutdown" not in client.stderr_tail():
        assert time.monotonic() < deadline, client.stderr_tail()
        time.sleep(0.01)


def _gone(pid: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("cert", ["!!!notbase64", "QUJD"], ids=["not-base64", "not-der"])
def test_invalid_server_certificate_kills_the_plugin(tmp_path, cert):
    pid_file = tmp_path / "pid"
    script = (f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
              f"print('1|6|unix|/tmp/nonexistent.sock|grpc|{cert}', flush=True); time.sleep(60)")
    with pytest.raises(PluginError, match="invalid server certificate"):
        launch([sys.executable, "-c", script], auto_mtls=True, timeout=10)
    assert _gone(int(pid_file.read_text()), 5)


def test_sigint_does_not_stop_the_plugin():
    """Ctrl-C in a terraform/tofu terminal reaches the plugin too; the client
    decides when it stops."""
    import signal

    client = launch(PLUGIN, timeout=20)
    try:
        os.kill(client.process.pid, signal.SIGINT)
        time.sleep(0.5)
        assert client.process.poll() is None and client.health()
    finally:
        client.shutdown()


def test_messages_over_4_mib_are_received():
    from grpc_health.v1 import health_pb2, health_pb2_grpc

    client = launch(PLUGIN, timeout=20)
    try:
        with pytest.raises(grpc.RpcError) as info:
            health_pb2_grpc.HealthStub(client.channel).Check(
                health_pb2.HealthCheckRequest(service="x" * 5_000_000), timeout=20)
        assert info.value.code() == grpc.StatusCode.NOT_FOUND  # read and answered, not RESOURCE_EXHAUSTED
    finally:
        client.shutdown()


def test_plugin_stops_when_its_client_dies():
    launcher = (
        "import sys, time; from buldoz_provider.goplugin import launch; "
        f"c = launch({PLUGIN!r}, timeout=20); print(c.process.pid, flush=True); time.sleep(60)"
    )
    parent = subprocess.Popen([sys.executable, "-c", launcher], stdout=subprocess.PIPE, text=True)
    try:
        plugin_pid = int(parent.stdout.readline())
        parent.kill()
        parent.wait()
        assert _gone(plugin_pid, 10)
    finally:
        parent.kill()


# --------------------------------------------------------------------------- stderr tail


@pytest.mark.parametrize(("line", "kept"), [
    ('{"@level":"trace","@message":"HTTP Request Sent","@module":"aws"}\n', False),
    ('{"@caller":"x.go:1","@level":"debug","@message":"m"}\n', False),
    ('{"@level":"info","@message":"configured"}\n', True),
    ('{"@level":"warn","@message":"deprecated"}\n', True),
    ('{"@level":"error","@message":"boom"}\n', True),
    ("2026-12-17T10:00:00.000Z [TRACE] provider: noise\n", False),
    ("2026-12-17T10:00:00.000Z [DEBUG] provider: noise\n", False),
    ("2026-12-17T10:00:00.000Z [WARN]  provider: kept\n", True),
    ("panic: runtime error: invalid memory address\n", True),  # no level: always kept
    ('{"not":"a log line"}\n', True),
])
def test_stderr_lines_below_info_are_dropped(line, kept):
    assert (keep_stderr_line(line) is not None) == kept
    assert keep_stderr_line(line, "trace") == line  # everything kept at trace


def test_stderr_long_lines_are_cut():
    line = "x" * (STDERR_LINE_MAX * 3) + "\n"
    kept = keep_stderr_line(line)
    assert kept.startswith("x" * STDERR_LINE_MAX) and len(kept) < STDERR_LINE_MAX + 100
    assert f"{STDERR_LINE_MAX * 2 + 1} characters cut" in kept


def test_trace_logging_plugin_keeps_its_useful_stderr_lines():
    """tf-aws.md: hashicorp/aws logs at trace whatever TF_LOG says (3,391 lines
    for three small lifecycles); the 200-line tail must still hold the start
    message and the warning, not trace noise."""
    env = {**os.environ, "TEST_PLUGIN_TRACE_LINES": str(STDERR_TAIL_LINES * 5)}
    client = launch(PLUGIN, env=env, timeout=20)
    try:
        deadline = time.monotonic() + 10
        while "kept warning" not in client.stderr_tail() and time.monotonic() < deadline:
            time.sleep(0.02)
        tail = client.stderr_tail()
        assert "plugin starting" in tail and "kept warning" in tail and "noise" not in tail
        assert client.stderr_dropped == STDERR_TAIL_LINES * 5
    finally:
        client.shutdown()
    with pytest.raises(ValueError, match="stderr_min_level"):
        launch(PLUGIN, stderr_min_level="verbose")
