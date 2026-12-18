"""The example programs stay valid.

Offline (always): each example synthesizes to a valid IR (``buldoz.testing``:
no engine, no cloud) against ``_registry/aws``, the subset of the AWS
registry they use, or a full bundle named by ``BULDOZ_AWS_BUNDLE``.

On Floci (optional): ``BULDOZ_EXAMPLES_FLOCI=http://127.0.0.1:19566`` runs
each example's lifecycle with the real CLI (``bdz`` on PATH, or
``BULDOZ_BDZ``, in an environment where ``buldoz_aws`` is installed): plan,
apply, plan again (no changes), a config change, apply, plan again (no
changes), destroy. Copies of the examples run in a temporary directory.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness  # noqa: E402


def _nodes(ir):
    return {n["address"]: n for n in ir["resources"]}


def test_minimal():
    ir = harness.synth("minimal")
    nodes = _nodes(ir)
    assert set(nodes) == {"uploads", "jobs", "jobs-dlq"}
    assert nodes["jobs"]["properties"]["RedrivePolicy"]["deadLetterTargetArn"] == {
        "$t": "ref", "address": "jobs-dlq", "path": ["Arn"]}
    assert nodes["uploads"]["properties"]["BucketName"]["$t"] == "autoname"
    assert ir["outputs"]["bucket_name"] == {"$t": "ref", "address": "uploads", "path": ["BucketName"]}


def test_app():
    ir = harness.synth("app")
    nodes = _nodes(ir)
    assert {"net/vpc", "net/private-0", "net/private-1", "net/worker-sg", "net/worker-https"} <= set(nodes)
    assert nodes["net/vpc"]["origin"]["components"] == [{"type": "app:network:Network", "name": "net"}]
    assert nodes["net/private-0"]["properties"]["VpcId"] == {"$t": "ref", "address": "net/vpc", "path": ["VpcId"]}
    worker = nodes["worker"]["properties"]
    assert worker["Code"]["ZipFile"].startswith("def handler(event, context):")
    assert worker["Environment"]["Variables"]["QUEUE_URL"] == {"$t": "ref", "address": "jobs", "path": ["QueueUrl"]}
    assert len(nodes) == 12


def test_stacks_network():
    nodes = _nodes(harness.synth("stacks/network"))
    assert [nodes[f"private-{az}"]["properties"]["CidrBlock"] for az in "ab"] == ["10.20.0.0/24", "10.20.1.0/24"]


def test_stacks_app_reads_the_network_and_a_secret():
    ir = harness.synth("stacks/app")
    nodes = _nodes(ir)
    assert nodes["orders-sg"]["properties"]["VpcId"] == "vpc-0a1b2c3d"  # a stack read: known at plan
    assert [r["export"] for r in ir["stack_reads"]] == ["vpc_id", "vpc_cidr"]
    worker = nodes["orders-worker"]
    assert worker["properties"]["Environment"]["Variables"]["API_TOKEN"] == {
        "$t": "secret", "ref": "ssm:/buldoz-examples/api-token"}
    assert ["Environment", "Variables", "API_TOKEN"] in worker["sensitive_paths"]


# ---------------------------------------------------------------------------- Floci (optional)

FLOCI = os.environ.get("BULDOZ_EXAMPLES_FLOCI", "")
PASSPHRASE = "buldoz-examples"  # local SQLite stores of a throwaway copy
# example -> (needs store keys: inline Lambda code and secrets travel sealed, -c of the change)
LIFECYCLES = {
    "minimal": (False, ["-c", "visibility_timeout=120"]),
    "app": (True, ["-c", "memory_size=256", "-c", "batch_size=5"]),
    "stacks/network": (True, ["-c", "owner=dx"]),
    "stacks/app": (True, ["-c", "batch_size=20"]),
}
# Plans that are not empty after an apply because of an engine issue (docs/dx-audit.md).
KNOWN_DRIFT = {"stacks/app": "engine: a secret inside a map (Lambda environment) is reported as drift on "
                             "every plan, and its observed value is stored in clear (docs/dx-audit.md E1)"}


@pytest.fixture(scope="module")
def floci(tmp_path_factory):
    if not FLOCI:
        pytest.skip("set BULDOZ_EXAMPLES_FLOCI=http://127.0.0.1:19566 to run the examples on Floci")
    if not FLOCI.startswith(("http://127.0.0.1:", "http://localhost:")):
        pytest.fail(f"BULDOZ_EXAMPLES_FLOCI must be a local Floci URL, got {FLOCI!r}")
    bdz = os.environ.get("BULDOZ_BDZ") or shutil.which("bdz")
    if not bdz:
        pytest.skip("no bdz on PATH (BULDOZ_BDZ)")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_ENDPOINT_URL=FLOCI, AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
               AWS_DEFAULT_REGION="eu-west-3", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true", BULDOZ_PASSPHRASE=PASSPHRASE)
    # stacks/app's secret: put it in Floci's SSM with bdz's own interpreter (botocore comes with buldoz_aws)
    python = Path(bdz).read_text("utf-8").splitlines()[0].removeprefix("#!").strip()
    subprocess.run([python, "-c", (
        "import botocore.session as s; c = s.Session().create_client('ssm', region_name='eu-west-3'); "
        "c.put_parameter(Name='/buldoz-examples/api-token', Value='floci-token', Type='SecureString', "
        "Overwrite=True)")], env=env, check=True)
    root = tmp_path_factory.mktemp("examples")
    for name in ("minimal", "app", "stacks"):
        shutil.copytree(harness.EXAMPLES / name, root / name, ignore=shutil.ignore_patterns(".buldoz", "typings"))
    return bdz, env, root


def _lifecycle(bdz: str, env: dict[str, str], root: Path, name: str) -> list[str]:
    """plan, apply, plan, plan with the change, apply it, plan: the texts of
    the two plans that follow an apply (they should say "No changes.")."""
    keys, change = LIFECYCLES[name]

    def run(*args: str) -> str:
        proc = subprocess.run([bdz, *args], cwd=root / name, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, f"{name}: bdz {' '.join(args)}:\n{proc.stdout}\n{proc.stderr}"
        return proc.stdout

    if keys:
        store = root / name.split("/")[0] / ".buldoz" / "state.db"  # stacks/*: one store for both
        if not store.exists():
            run("state", "init", "--kek", "passphrase")
        run("state", "keys", "init")
    assert "Plan:" in run("plan")
    assert "Apply finished." in run("apply", "--yes")
    after = [run("plan")]
    assert "Plan:" in run("plan", *change)
    assert "Apply finished." in run("apply", "--yes", *change)
    after.append(run("plan", *change))
    return after


def _destroy(bdz: str, env: dict[str, str], root: Path, name: str) -> None:
    subprocess.run([bdz, "apply", "--destroy", "--yes", *LIFECYCLES[name][1]], cwd=root / name, env=env,
                   capture_output=True, text=True, check=True)


@pytest.mark.parametrize("names", [["minimal"], ["app"], ["stacks/network", "stacks/app"]], ids=str)
def test_lifecycle_on_floci(floci, names):
    bdz, env, root = floci
    done: list[str] = []
    leftovers: dict[str, list[str]] = {}
    try:
        for name in names:  # stacks/app reads stacks/network: in this order, destroyed in reverse
            done.append(name)
            leftovers[name] = [t for t in _lifecycle(bdz, env, root, name) if "No changes." not in t]
    finally:
        for name in reversed(done):
            _destroy(bdz, env, root, name)
    unexpected = {n: t for n, t in leftovers.items() if t and n not in KNOWN_DRIFT}
    assert not unexpected, unexpected
    known = [KNOWN_DRIFT[n] for n, t in leftovers.items() if t]
    if known:
        pytest.xfail("; ".join(known))
