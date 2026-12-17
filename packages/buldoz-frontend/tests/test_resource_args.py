"""Resource arguments: None means unset; registry patterns Python's re cannot
read (ECMA-262 syntax) do not crash synth (12 § B2)."""

from __future__ import annotations

import textwrap

import pytest
from frontend_support import CONFIG, entry, node

from buldoz import BuldozError
from buldoz_core.registry import write_bundle


def test_none_keyword_means_unset(run):
    ir = run('''
    aws.s3.Bucket("b", name="x", secret=None, any=None, tags=None)
    aws.s3.Bucket("c", {"name": "y", "secret": None})
    ''')
    assert node(ir, "b")["properties"] == {"Name": "x"}
    assert node(ir, "c")["properties"] == {"Name": "y"}


def test_none_naming_property_gets_its_autoname(tmp_path):
    def autonamed(e):
        e["properties"] = {"/Name": {"autoname": {"charset": "[a-z0-9-]", "max_len": 63, "case": "lower"}}}

    write_bundle(tmp_path / "b", ns="aws", version="0", entries=[entry("aws:AWS::S3::Bucket", {"Name": "name"},
                                                                       autonamed)])
    ir = _synth(tmp_path, "aws.s3.Bucket('orders', name=None)\n")
    assert node(ir, "orders")["properties"]["Name"]["$t"] == "autoname"


@pytest.mark.parametrize("pattern", [
    r"^[^\p{C}]*$",  # Unicode property class
    r"^[\p{L}\d_-]{1,64}$",
    r"^[a-z]*{1,1000}$",  # a quantified quantifier
    r"^[a-z]+(?i)abc$",  # a mid-pattern flag
])
def test_patterns_python_cannot_read_are_skipped(tmp_path, pattern):
    def with_pattern(e):
        e["schema"]["properties"]["Name"]["pattern"] = pattern

    write_bundle(tmp_path / "b", ns="aws", version="0",
                 entries=[entry("aws:AWS::S3::Bucket", {"Name": "name"}, with_pattern)])
    ir = _synth(tmp_path, "aws.s3.Bucket('b', name='élan')\n")
    assert node(ir, "b")["properties"]["Name"] == "élan"


def test_patterns_python_reads_are_checked(tmp_path):
    def with_pattern(e):
        e["schema"]["properties"]["Name"]["pattern"] = r"^[a-z]+$"

    write_bundle(tmp_path / "b", ns="aws", version="0",
                 entries=[entry("aws:AWS::S3::Bucket", {"Name": "name"}, with_pattern)])
    _synth(tmp_path, "aws.s3.Bucket('b', name='abc')\n")
    with pytest.raises(BuldozError, match="does not match"):
        _synth(tmp_path, "aws.s3.Bucket('b', name='a b')\n")


def _synth(tmp_path, body):
    from buldoz.testing import synth

    path = tmp_path / "main.py"
    path.write_text("from buldoz.providers import aws\n" + textwrap.dedent(body))
    return synth(path, config=CONFIG, registries={"aws": tmp_path / "b"})
