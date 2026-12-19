"""Compound properties (12 § A9, § B11): generated set_/add_ methods and the
handles they return. The language-neutral cases (``compound-*``) cover the
IR; these tests cover the Python surface around it."""

from __future__ import annotations

import inspect
import textwrap
from pathlib import Path

import pytest
from frontend_support import CONFIG, entry, node

from buldoz import BuldozError
from buldoz_core.registry import write_bundle

FAKE = Path(__file__).resolve().parents[3] / "vendor" / "buldoz" / "docs" / "specs" / "m0" / "fake-registry"
FAKE_CONFIG = {"fake:region": "eu-west-3", "fake:account": "000000000001"}


def _synth(tmp_path, body, registries=None, config=None):
    from buldoz.testing import synth

    path = tmp_path / "main.py"
    head = "from buldoz import *\n" + ("from buldoz.providers import fake\n" if registries is None else "\n")
    path.write_text(head + textwrap.dedent(body))
    return synth(path, config=config or FAKE_CONFIG, registries=registries or {"fake": FAKE})


def _error(tmp_path, body, **kwargs) -> BuldozError:
    with pytest.raises(BuldozError) as err:
        _synth(tmp_path, body, **kwargs)
    return err.value


def test_methods_come_from_the_entry_and_are_plain_methods(tmp_path):
    _synth(tmp_path, """
    import builtins
    builtins.BDZ_CLASSES = (fake.Composite, fake.Tagged)
    fake.Tagged("t", name="t")
    """)
    import builtins

    composite, tagged = builtins.BDZ_CLASSES
    del builtins.BDZ_CLASSES
    methods = [{n for n in dir(c) if n.startswith(("set_", "add_"))} for c in (composite, tagged)]
    seen = (*methods, inspect.signature(composite.add_lifecycle_rule))
    assert seen[0] == {"set_encryption", "set_public_access_block", "set_lifecycle", "add_lifecycle_rule",
                       "add_cors_rule"}
    assert seen[1] == {"add_label"}  # Tags: the ownership tag property has no method
    params = list(seen[2].parameters.values())
    assert [p.name for p in params] == ["self", "item", "fields"]
    assert params[1].kind is inspect.Parameter.POSITIONAL_ONLY


def test_handle_is_an_output_on_the_parents_path(tmp_path):
    ir = _synth(tmp_path, """
    b = fake.Composite("b", name="b-1")
    enc = b.set_encryption(algorithm="KMS", key_id="k")
    assert isinstance(enc, PropertyHandle) and isinstance(enc, Output)
    assert "bdz:" in repr(enc) and "bdz:" in f"{enc}"   # tokens, never a description, inside strings
    fake.Parent("p", description=f"key={enc.key_id}")
    fake.Parent("q", description=enc["KeyId"])          # registry spelling, as lifting does
    """)
    assert node(ir, "p")["properties"]["Description"] == {
        "$t": "interp", "parts": ["key=", {"$t": "ref", "address": "b", "path": ["Encryption", "KeyId"]}]}
    assert node(ir, "q")["properties"]["Description"]["path"] == ["Encryption", "KeyId"]


@pytest.mark.parametrize("body,code", [
    ("enc.nope", "fe.unknown_property"),
    ("enc.address", "fe.not_a_resource"),
    ("enc.id", "fe.not_a_resource"),
    ("fake.Parent('p', name='p', opts=ResourceOptions(parent=enc))", "fe.not_a_resource"),
    ("fake.Parent('p', name='p', opts=ResourceOptions(provider=enc))", "fe.not_a_resource"),
    ("fake.Parent('p', name='p', opts=ResourceOptions(providers=[enc]))", "fe.not_a_resource"),
])
def test_handle_is_not_a_resource(tmp_path, body, code):
    err = _error(tmp_path, f"""
    b = fake.Composite("b", name="b-1")
    enc = b.set_encryption(algorithm="KMS")
    {body}
    """)
    assert err.code == code
    assert err.origin["file"] == "main.py" and err.origin["line"] == 6


def test_a_rules_id_is_the_rules_property(tmp_path):
    ir = _synth(tmp_path, """
    b = fake.Composite("b", name="b-1")
    rule = b.add_lifecycle_rule(id="r", status="Enabled")
    fake.Parent("p", description=rule.id)
    """)
    assert node(ir, "p")["properties"]["Description"]["path"] == ["LifecycleConfiguration", "Rules", 0, "Id"]


def test_secrets_given_to_methods_mark_their_paths(tmp_path):
    ir = _synth(tmp_path, """
    b = fake.Composite("b", name="b-1", lifecycle_configuration={"rules": [{"id": "a", "status": "Enabled"}]})
    b.set_encryption(algorithm="KMS", key_id=Output.secret("k"))
    b.add_lifecycle_rule(id=Output.secret("hidden"), status="Enabled")
    """)
    assert node(ir, "b")["sensitive_paths"] == [["Encryption", "KeyId"], ["LifecycleConfiguration", "Rules", 1, "Id"]]


@pytest.mark.parametrize("body,code", [
    ('b.set_encryption(algorithm="DES")', "fe.invalid_value"),
    ('b.set_encryption(cipher="x")', "fe.unknown_property"),
    ('b.add_lifecycle_rule(id="x")', "fe.missing_required"),
    ('b.add_label("x")', None),  # not a Composite method: AttributeError below
    ('b.set_encryption("KMS")', "fe.invalid_value"),
    ('b.set_lifecycle(rules=[{"id": "a", "status": "Enabled"}]); b.set_lifecycle()', "fe.already_set"),
    ('b.add_lifecycle_rule(id="a", status="Enabled"); b.set_lifecycle()', "fe.already_set"),
])
def test_values_are_checked_at_the_call(tmp_path, body, code):
    if code is None:
        with pytest.raises(AttributeError):
            _synth(tmp_path, f'b = fake.Composite("b", name="b-1")\n{body}\n')
        return
    err = _error(tmp_path, f'b = fake.Composite("b", name="b-1")\n{body}\n')
    assert err.code == code and err.origin["line"] == 4


def test_scalar_items_take_the_value_itself(tmp_path):
    err = _error(tmp_path, 't = fake.Tagged("t", name="t")\nt.add_label(value="x")\n')
    assert err.code == "fe.invalid_value"
    ir = _synth(tmp_path, 't = fake.Tagged("t", name="t", labels=["a"])\nt.add_label("b")\n')
    assert node(ir, "t")["properties"]["Labels"] == ["a", "b"]


def test_none_fields_are_left_out(tmp_path):
    ir = _synth(tmp_path, 'b = fake.Composite("b", name="b-1")\nb.set_encryption(algorithm="KMS", key_id=None)\n')
    assert node(ir, "b")["properties"]["Encryption"] == {"Algorithm": "KMS"}


def test_reading_an_unrelated_item_does_not_block_an_add(tmp_path):
    ir = _synth(tmp_path, """
    s = fake.Composite("s", name="s-1", lifecycle_configuration={"rules": [{"id": "r0", "status": "Enabled"}]})
    fake.Parent("p", description=s.lifecycle_configuration.rules[0].id.apply(str.upper))
    s.add_lifecycle_rule(id="r1", status="Enabled")
    """)
    assert node(ir, "p")["properties"]["Description"] == "R0"
    assert len(node(ir, "s")["properties"]["LifecycleConfiguration"]["Rules"]) == 2


def test_add_creating_an_object_with_other_required_keys(tmp_path):
    def holder(e):
        e["schema"]["properties"]["Replication"] = {"type": "object", "required": ["Role", "Rules"], "properties": {
            "Role": {"type": "string"}, "Rules": {"type": "array", "items": {"type": "string"}}}}
        e["names"].update({"/Replication": "replication", "/Replication/Role": "role",
                           "/Replication/Rules": "rules"})
        e["methods"] = {"/Replication": "replication", "/Replication/Rules": "replication_rule"}

    write_bundle(tmp_path / "b", ns="aws", version="0", entries=[entry("aws:AWS::S3::Bucket", {"Name": "name"},
                                                                       holder)])
    aws = {"aws": tmp_path / "b"}
    body = "from buldoz.providers import aws\nb = aws.s3.Bucket('b', name='b')\n"
    err = _error(tmp_path, body + "b.add_replication_rule('r')\n", registries=aws, config=CONFIG)
    assert err.code == "fe.missing_required" and "set_replication" in err.message
    # set_ without the required add_ list, then add_: fine (checked when synth ends)
    ir = _synth(tmp_path, body + "b.set_replication(role='x')\nb.add_replication_rule('r')\n", registries=aws,
                config=CONFIG)
    assert node(ir, "b")["properties"]["Replication"] == {"Role": "x", "Rules": ["r"]}


def test_another_stacks_resource_has_no_methods(tmp_path):
    from buldoz.testing import synth

    path = tmp_path / "main.py"
    path.write_text("from buldoz import StackReference\n"
                    "StackReference('net').resource('b').set_encryption(algorithm='KMS')\n")
    with pytest.raises(BuldozError) as err:
        synth(path, config=FAKE_CONFIG, registries={"fake": FAKE},
              stacks={"net": {"resources": {"b": {"Name": "b-1"}}}})
    assert err.value.code == "fe.unsupported"
