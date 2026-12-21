"""A provider's backend config defaults come from its namespace's bundle
(12 § B6, 11 § Build output ``backend_defaults``; buldoz#40): a plain AWS
kind (``tfaws``) gets ``partition: aws``, never its namespace."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from buldoz_core import canonicalize
from buldoz_core.registry import write_bundle

# a type of each kind: tfplugin-style for tfaws (tfaws.aws_iam_group), CloudFormation-style for aws (aws.iam.Group)
TYPES = {"tfaws": ("tfaws:aws_iam_group", "tfaws.aws_iam_group"), "aws": ("aws:AWS::IAM::Group", "aws.iam.Group")}


def _entry(ns: str) -> dict[str, Any]:
    return {
        "entry_version": "0.1",
        "type": TYPES[ns][0],
        "schema": {"type": "object", "additionalProperties": False,
                   "properties": {"name": {"type": "string"}}, "required": ["name"]},
        "identity": {"primary": [["name"]], "location": "global", "assigned": "derived"},
        "ownership": {"strategy": "state_only", "idempotency": "none"},
        "observe": {"bulk": False, "selectors": ["by_ids"]},
        "names": {"/name": "name"},
    }


def _bundle(tmp_path: Path, ns: str, defaults: dict[str, Any] | None) -> Path:
    out = tmp_path / f"{ns}-bundle"
    write_bundle(out, ns=ns, version="1", entries=[_entry(ns)])
    if defaults is not None:  # what `bdz-registry build` records (the generated layer of hashicorp/aws)
        manifest = json.loads((out / "manifest.json").read_bytes())
        manifest["backend_defaults"] = defaults
        (out / "manifest.json").write_bytes(canonicalize(manifest))
    return out


def _synth(tmp_path: Path, ns: str, defaults: dict[str, Any] | None, src: str, **kwargs: Any) -> dict[str, Any]:
    from buldoz.testing import synth

    path = tmp_path / "main.py"
    path.write_text(f"from buldoz.providers import {ns}\n" + textwrap.dedent(src), "utf-8")
    return synth(path, registries={ns: _bundle(tmp_path, ns, defaults)}, **kwargs)


SANDBOX = """\
sandbox = {ns}.Provider("sandbox", region="eu-west-1", allowed_account_ids=["992382842455"]{extra})
{cls}("admins", name="admins", opts=ResourceOptions(provider=sandbox))
"""


def _program(ns: str, extra: str = "") -> str:
    return "from buldoz import ResourceOptions\n" + SANDBOX.format(ns=ns, cls=TYPES[ns][1], extra=extra)


def test_a_plain_aws_kind_gets_the_partition_its_bundle_names(tmp_path):
    ir = _synth(tmp_path, "tfaws", {"partition": "aws"}, _program("tfaws"))
    assert ir["backends"]["tfaws.sandbox"]["config"] == {
        "partition": "aws", "account": "992382842455", "region": "eu-west-1"}


def test_the_program_still_wins(tmp_path):
    ir = _synth(tmp_path, "tfaws", {"partition": "aws"}, _program("tfaws", ', partition="aws-cn"'))
    assert ir["backends"]["tfaws.sandbox"]["config"]["partition"] == "aws-cn"


def test_the_default_provider_from_config_gets_it_too(tmp_path):
    ir = _synth(tmp_path, "tfaws", {"partition": "aws"}, 'tfaws.aws_iam_group("admins", name="admins")\n',
                config={"tfaws:region": "eu-west-1", "tfaws:account": "992382842455"})
    assert ir["backends"]["tfaws.default"]["config"]["partition"] == "aws"


@pytest.mark.parametrize("ns,expected", [("tfaws", None), ("aws", "aws")])
def test_a_bundle_without_defaults_gives_no_namespace_partition(tmp_path, ns, expected):
    """Bundles built before ``backend_defaults``: ``aws`` keeps ``partition:
    aws``; any other namespace gets none (it got itself: ``"tfaws"``)."""
    ir = _synth(tmp_path, ns, None, _program(ns))
    assert ir["backends"][f"{ns}.sandbox"]["config"].get("partition") == expected
