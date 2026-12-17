"""Python bindings of registry types (12 § B2, ``buldoz_core.naming``):
keyword services and reserved property names, lazy service modules, and the
stubs ``bdz sdk stubs`` writes for them."""

from __future__ import annotations

import ast
import textwrap

import pytest

from buldoz.testing import synth
from buldoz_core.naming import binding, property_name, service_module
from buldoz_core.registry import write_bundle


def _entry(type_name: str, props: dict[str, str], description: str = "test type") -> dict:
    names = {f"/{p}": snake for p, snake in props.items()}
    return {
        "entry_version": "0.1", "type": type_name, "description": description,
        "schema": {"type": "object", "properties": {p: {"type": "string"} for p in props}},
        "identity": {"primary": [["Name"]], "location": "regional", "assigned": "derived",
                     "natural_key": [["Name"]]},
        "ownership": {"strategy": "natural_key", "idempotency": "none"},
        "observe": {"bulk": False, "selectors": ["by_ids"]},
        "names": names,
    }


@pytest.fixture
def bundle(tmp_path):
    entries = [
        _entry("aws:AWS::Lambda::Function", {"Name": "name", "Key": "key_", "Lambda": "lambda_"}),
        _entry("aws:AWS::S3::Bucket", {"Name": "name"}, description='Ends with a backslash \\ and """quotes'),
        _entry("aws:AWS::Route53Resolver::Rule", {"Name": "name"}, description=""),
        _entry("aws:AWS::S3::AccessPoint", {"Name": "name"}, description='Ends with a "quote"'),
        _entry("aws:AWS::S3::BucketPolicy", {"Name": "name"}, description="nul \x00, bell \x07, \\x41 and \u2028x"),
    ]
    write_bundle(tmp_path / "bundle", ns="aws", version="0", entries=entries)
    return tmp_path / "bundle"


def test_naming_rules():
    assert binding("aws:AWS::Lambda::Function") == ("lambda_", "Function")
    assert binding("aws:AWS::EC2::VPC") == ("ec2", "VPC")
    assert binding("fake:Tagged") == (None, "Tagged")
    assert binding("aws:AWS::S3::Bucket@2") == ("s3", "Bucket")
    assert service_module("Route53Resolver") == "route53resolver" and service_module("3D") == "x_3d"
    assert [property_name(n) for n in ("key", "address", "lambda", "self", "name", "key_id")] == [
        "key_", "address_", "lambda_", "self_", "name", "key_id"]


def test_keyword_service_and_reserved_names_in_a_program(tmp_path, bundle):
    program = tmp_path / "main.py"
    program.write_text(textwrap.dedent('''
        from buldoz.providers import aws
        fn = aws.lambda_.Function("fn", name="f-1", key_="k", lambda_="l")
        fn.key_  # an Output, not the resource key
        aws.s3.Bucket("b", name="b-1", opts=None, key="blue")
    '''))
    ir = synth(program, config={"aws:region": "eu-west-1", "aws:account": "123456789012"},
               registries={"aws": bundle})
    nodes = {n["address"]: n for n in ir["resources"]}
    assert nodes["fn"]["properties"] == {"Name": "f-1", "Key": "k", "Lambda": "l"}
    assert "b:blue" in nodes


def test_service_modules_are_built_on_first_access(tmp_path, bundle):
    program = tmp_path / "main.py"
    program.write_text(textwrap.dedent('''
        import sys
        from buldoz.providers import aws
        before = sorted(vars(aws))
        aws.s3.Bucket("b", name="b-1")
        assert "s3" not in before and "lambda_" not in before, before
        assert "s3" in vars(aws) and "lambda_" not in vars(aws)
        assert {"s3", "lambda_", "route53resolver", "Provider"} <= set(dir(aws))
        try:
            aws.nope
        except AttributeError as exc:
            assert "nope" in str(exc)
        else:
            raise AssertionError("aws.nope")
    '''))
    synth(program, config={"aws:region": "eu-west-1", "aws:account": "123456789012"}, registries={"aws": bundle})


def test_stubs_compile_for_keyword_services_and_odd_descriptions(tmp_path, bundle):
    from buldoz.stubs import write_stubs

    written = write_stubs({"aws": str(bundle)}, tmp_path / "typings")
    names = sorted(p.name for p in written)
    assert names == ["__init__.pyi", "lambda_.pyi", "route53resolver.pyi", "s3.pyi"]
    for file in written:
        ast.parse(file.read_text("utf-8"), filename=str(file))
    docs = {node.name: ast.get_docstring(node, clean=False)
            for node in ast.parse((tmp_path / "typings" / "buldoz" / "providers" / "aws" / "s3.pyi").read_text())
            .body if isinstance(node, ast.ClassDef)}
    assert docs["AccessPoint"] == 'Ends with a "quote"'
    assert docs["Bucket"] == 'Ends with a backslash \\ and """quotes'
    assert docs["BucketPolicy"] == "nul \x00, bell \x07, \\x41 and "  # first line: U+2028 ends it
    lam = (tmp_path / "typings" / "buldoz" / "providers" / "aws" / "lambda_.pyi").read_text()
    assert "key_: Any = ..." in lam and "lambda_: Any = ..." in lam
    assert "from . import lambda_ as lambda_" in (tmp_path / "typings" / "buldoz" / "providers" / "aws"
                                                  / "__init__.pyi").read_text()


def test_stubs_module_runs_as_the_engine_calls_it(tmp_path, bundle):
    """``bdz sdk stubs`` runs ``python -m buldoz.stubs`` in the project's interpreter."""
    import json
    import subprocess
    import sys

    out = tmp_path / "typings"
    proc = subprocess.run([sys.executable, "-m", "buldoz.stubs", "--out", str(out), f"aws={bundle}"],
                          capture_output=True, text=True, check=True)
    written = json.loads(proc.stdout.strip().splitlines()[-1])
    assert sorted(written) == sorted(str(p) for p in out.rglob("*.pyi")) and len(written) == 4
