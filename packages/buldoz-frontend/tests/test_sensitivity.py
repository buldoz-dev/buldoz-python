"""Sensitivity never gets lost (15 § Sensitivity, 12 § B8): every way a
program uses a secret keeps the mark on the node's ``sensitive_paths``, and
no plaintext reaches an export or a lifecycle value."""

from __future__ import annotations

import json

import pytest
from frontend_support import node

from buldoz import BuldozError

PW = "hunter2"


def marked(n: dict, *paths: list) -> bool:
    return all(list(p) in n.get("sensitive_paths", []) for p in paths)


@pytest.mark.parametrize(("expr", "paths"), [
    # top level, known and unknown
    ('secret=Output.secret("hunter2")', [["Secret"]]),
    ('secret=Output.secret(a.arn)', [["Secret"]]),
    ('secret=secret_ref("ssm:/pw")', [["Secret"]]),
    # nested in a structure
    ('config={"pw": Output.secret("hunter2")}', [["Config", "Pw"]]),
    ('config={"inner_key": "x", "pw": Output.secret(a.arn)}', [["Config", "Pw"]]),
    ('env={"DB_PW": Output.secret("hunter2")}', [["Env", "DB_PW"]]),
    ('items=[{"value": "x"}, {"value": Output.secret("hunter2")}]', [["Items", 1, "Value"]]),
    ('any={"deep": [{"x": Output.secret("hunter2")}]}', [["Any", "deep", 0, "x"]]),
    # concatenation, both orders, known and unknown
    ('secret=Output.secret("hunter2") + "-x"', [["Secret"]]),
    ('secret="x-" + Output.secret("hunter2")', [["Secret"]]),
    ('secret=Output.secret("hunter2") + a.arn', [["Secret"]]),
    ('secret=a.arn + Output.secret("hunter2")', [["Secret"]]),
    ('secret=Output.concat("u:", Output.secret("hunter2"), "@h")', [["Secret"]]),
    ('secret=Output.from_input("a") + Output.secret("hunter2")', [["Secret"]]),
    # f-strings, str(), format, %, repr
    ('secret=f"u:{Output.secret(\'hunter2\')}@h"', [["Secret"]]),
    ('secret=f"u:{Output.secret(a.arn)}@h"', [["Secret"]]),
    ('secret=f"{Output.secret(a.arn)}"', [["Secret"]]),
    ('secret=f"{Output.secret(\'hunter2\'):>12}"', [["Secret"]]),
    ('secret=f"{Output.secret(\'hunter2\')!r}"', [["Secret"]]),
    ('secret="u:" + str(Output.secret("hunter2"))', [["Secret"]]),
    ('secret="u:%s" % Output.secret("hunter2")', [["Secret"]]),
    ('secret="u:{}".format(Output.secret("hunter2"))', [["Secret"]]),
    ('secret=Output.format("u:{}@{}", Output.secret("hunter2"), a.arn)', [["Secret"]]),
    ('env={"URL": f"pg://u:{Output.secret(\'hunter2\')}@{a.arn}"}', [["Env", "URL"]]),
    # Output.all / apply / cel / json
    ('secret=Output.all(Output.secret("hunter2"), "x").apply(lambda v: v[0] + v[1])', [["Secret"]]),
    ('secret=Output.all(a.arn, Output.secret("hunter2")).apply(lambda v: v[0] + v[1])', [["Secret"]]),
    ('secret=Output.all(x={"k": Output.secret("hunter2")}).apply(lambda d: d["x"]["k"])', [["Secret"]]),
    ('secret=Output.secret(Output.all(a.arn, a.name)).apply(lambda v: v[0] + v[1])', [["Secret"]]),
    ('secret=Output.secret("hunter2").apply(lambda v: v.upper())', [["Secret"]]),
    ('secret=Output.secret(a.arn).apply(lambda v: "x-" + v)', [["Secret"]]),
    ('secret=a.arn.apply(lambda v: v + str(Output.secret("hunter2")))', [["Secret"]]),
    ('secret=cel("p + \'x\'", p=Output.secret("hunter2"))', [["Secret"]]),
    ('secret=cel("p", p={"k": Output.secret(a.arn)})', [["Secret"]]),
    ('secret=Output.json_dumps({"pw": Output.secret("hunter2")})', [["Secret"]]),
    ('secret=Output.json_dumps({"pw": Output.secret(a.arn)})', [["Secret"]]),
    ('secret=Output.json_dumps({"pw": f"x{Output.secret(a.arn)}"})', [["Secret"]]),
    # tags
    ('tags={"owner": Output.secret("hunter2")}', [["Tags", "owner"]]),
])
def test_secret_is_marked(run, expr, paths):
    ir = run(f'''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", {expr})
    ''')
    b = node(ir, "b")
    assert marked(b, *paths), b
    assert "sensitive_paths" not in node(ir, "a")


def test_plain_values_are_not_marked(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", secret=f"u:{a.arn}" + "x", config={"pw": "p"},
                  env={"X": Output.unsecret(Output.secret("hunter2"))})
    ''')
    assert "sensitive_paths" not in node(ir, "b")


def test_marks_are_minimal_and_sorted(run):
    ir = run('''
    s = Output.secret("hunter2")
    aws.s3.Bucket("b", name="x", config=Output.secret({"pw": s}), secret=s, env={"A": s, "B": s})
    ''')
    assert node(ir, "b")["sensitive_paths"] == [["Config"], ["Env", "A"], ["Env", "B"], ["Secret"]]


def test_apply_cache_keeps_sensitivity_apart(run):
    ir = run('''
    f = lambda v: "pw=" + v
    plain = Output.from_input("same").apply(f)
    secret = Output.secret("same").apply(f)
    aws.s3.Bucket("p", name="p", secret=plain)
    aws.s3.Bucket("s", name="s", secret=secret)
    ''')
    assert "sensitive_paths" not in node(ir, "p")
    assert marked(node(ir, "s"), ["Secret"])


def test_str_of_a_known_secret_never_holds_the_plaintext(run):
    ir = run('''
    s = Output.secret("hunter2")
    assert "hunter2" not in str(s) and "hunter2" not in f"{s}" and "hunter2" not in repr(s)
    aws.s3.Bucket("b", name="x", secret=str(s))
    ''')
    assert node(ir, "b")["properties"]["Secret"] == PW
    assert marked(node(ir, "b"), ["Secret"])


@pytest.mark.parametrize("value", [
    'Output.secret("hunter2")',
    '{"k": Output.secret("hunter2")}',
    '[Output.secret("hunter2")]',
    'Output.secret("hunter2") + "-x"',
    'f"u:{Output.secret(\'hunter2\')}"',
    'f"u:{Output.secret(\'hunter2\')}@{a.arn}"',
    'Output.secret("hunter2") + a.arn',
    'cel("p", p=Output.secret("hunter2"))',
    'Output.secret("hunter2").apply(lambda v: v + "x")',
    'Output.all(a.arn, Output.secret("hunter2")).apply(lambda v: v[0] + v[1])',
    'Output.json_dumps({"k": Output.secret("hunter2")})',
])
def test_export_refuses_sensitive_literals(run, value):
    with pytest.raises(BuldozError, match="sensitive literal"):
        run(f'''
        a = aws.s3.Bucket("a", name="a")
        buldoz.export("e", {value})
        ''')


def test_export_of_sensitive_refs_is_kept(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    buldoz.export("r", secret_ref("ssm:/pw"))
    buldoz.export("s", {"arn": Output.secret(a.arn)})
    ''')
    assert "hunter2" not in json.dumps(ir)
    assert ir["outputs"]["r"] == {"$t": "secret", "ref": "ssm:/pw"}


def test_replacement_trigger_refuses_sensitive_literals(run):
    with pytest.raises(BuldozError, match="replacement_trigger"):
        run('''
        aws.s3.Bucket("b", name="x", opts=ResourceOptions(replacement_trigger=Output.secret("hunter2") + "x"))
        ''')


def test_no_plaintext_outside_marked_paths(run):
    """The plaintext appears only at marked paths of resource properties."""
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    s = Output.secret("hunter2")
    aws.s3.Bucket("b", name="x", secret=f"{s}@{a.arn}", config={"pw": s + "!"}, env={"J": Output.json_dumps([s])},
                  tags={"t": s})
    ''')
    b = node(ir, "b")
    rest = {k: v for k, v in ir.items() if k != "resources"}
    assert PW not in json.dumps(rest) and PW not in json.dumps(node(ir, "a"))
    for prop, value in b["properties"].items():
        if PW in json.dumps(value):
            assert any(p[0] == prop for p in b["sensitive_paths"]), prop
