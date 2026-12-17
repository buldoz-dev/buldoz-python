"""Output values (12 § A3, § B3): arithmetic of known values, JSON with
unknown values, tokens hidden by an encoding, resources used as values,
``Output.secret`` of ``Output.all``."""

from __future__ import annotations

import json

import pytest
from frontend_support import node

from buldoz import BuldozError

REF = {"$t": "ref", "address": "a", "path": ["Arn"]}


def secret_of(ir, address="b"):
    return node(ir, address)["properties"].get("Secret")


# ---------------------------------------------------------------------------- finding 15: arithmetic


def test_known_outputs_combine_their_values(run):
    ir = run('''
    aws.s3.Bucket("b", name="x", count=Output.from_input(1) + Output.from_input(2),
                  any=Output.from_input(["a"]) + Output.from_input(["b"]),
                  secret=Output.from_input("a") + Output.from_input("b"))
    ''')
    props = node(ir, "b")["properties"]
    assert (props["Count"], props["Any"], props["Secret"]) == (3, ["a", "b"], "ab")


def test_concat_writes_non_text_parts_as_json(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", secret=Output.concat("x", None, 1.0, {"a": 1}, True, Output.from_input(False)))
    aws.s3.Bucket("c", name="x", secret=Output.concat(a.arn, None, [1]))
    ''')
    assert secret_of(ir) == 'xnull1.0{"a": 1}truefalse'
    assert secret_of(ir, "c") == {"$t": "interp", "parts": [REF, "null[1]"]}


# ---------------------------------------------------------------------------- finding 16: secret(all(...))


def test_secret_of_output_all_keeps_its_inputs(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", any=Output.secret(Output.all(a.arn, "k")))
    aws.s3.Bucket("c", name="x", secret=Output.secret(Output.all(a.arn, a.name)).apply(lambda v: v[0] + v[1]))
    ''')
    assert node(ir, "b")["properties"]["Any"] == [REF, "k"]
    assert node(ir, "b")["sensitive_paths"] == [["Any"]]
    assert secret_of(ir, "c") == {"$t": "interp", "parts": [REF, "a"]}


def test_output_all_in_a_string_is_refused(run):
    with pytest.raises(BuldozError, match="Output.all"):
        run('''
        a = aws.s3.Bucket("a", name="a")
        aws.s3.Bucket("b", name="x", secret=f"{Output.all(a.arn, a.name)}")
        ''')


# ---------------------------------------------------------------------------- finding 7: resource as a value


def test_resource_as_a_value_is_its_identifier_ref(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", secret=a)
    aws.s3.Bucket("c", name="x", secret=Output.all(a, a.arn).apply(lambda v: f"{v[1]}"))
    aws.s3.Bucket("d", name="x", secret=cel("r", r=a))
    ''')
    ident = {"$t": "ref", "address": "a", "path": []}
    assert secret_of(ir) == ident
    assert secret_of(ir, "c") == REF
    assert secret_of(ir, "d") == {"$t": "cel", "src": "r", "env": {"r": ident}}


# ---------------------------------------------------------------------------- finding 8: json_dumps


def test_json_dumps_encodes_unknown_values_at_apply(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", secret=Output.json_dumps({"n": a.arn, "s": f"arn={a.arn}", "k": [1, "q\\""]}))
    ''')
    parts = secret_of(ir)["parts"]
    assert [p if isinstance(p, str) else p["$t"] for p in parts] == [r'{"k": [1, "q\""], "n": ', "cel",
                                                                     ', "s": "arn=', "cel", '"}']
    whole, inside = parts[1], parts[3]
    assert whole["env"] == {"v": REF} and inside["env"] == {"v": REF}
    assert whole["src"].startswith("type(v) == string ? '\"' + ")  # quotes and escapes a string
    assert not inside["src"].startswith("type(v)")  # escapes only: the quotes are in the text


def test_json_dumps_of_known_values_is_plain_json(run):
    ir = run('''
    aws.s3.Bucket("b", name="x", secret=Output.json_dumps({"a": Output.from_input([1, 2]), "b": Output.from_input('"q')},
                                                          separators=(",", ":")))
    ''')
    assert json.loads(secret_of(ir)) == {"a": [1, 2], "b": '"q'}
    assert secret_of(ir) == r'{"a":[1,2],"b":"\"q"}'


def test_json_dumps_ensure_ascii(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", secret=Output.json_dumps({"é": a.arn}, ensure_ascii=True))
    ''')
    assert secret_of(ir)["parts"][0] == r'{"\u00e9": '


# ---------------------------------------------------------------------------- finding 5: hidden tokens


@pytest.mark.parametrize("expr", [
    'base64.b64encode(f"#!/bin/sh\\necho {a.arn}".encode()).decode()',
    'base64.b64encode(f"x{a.arn}".encode()).decode()',
    'base64.b64encode(f"xy{a.arn}".encode()).decode()',
    'base64.urlsafe_b64encode(f"{a.arn}".encode()).decode()',
    'base64.encodebytes(("x" * 100 + f"echo {a.arn}").encode()).decode()',
    'urllib.parse.quote(f"{a.arn}")',
    'urllib.parse.quote(f"{a.arn}", safe=":")',
    'urllib.parse.quote_plus(f"a b {a.arn}")',
    'json.dumps(f"{a.arn}")',
    'a.arn.apply(lambda v: base64.b64encode(v.encode()).decode())',
])
def test_encoded_tokens_are_refused(run, expr):
    with pytest.raises(BuldozError, match="mangled token"):
        run(f'''
        import base64, json, urllib.parse
        a = aws.s3.Bucket("a", name="a")
        aws.s3.Bucket("b", name="x", secret={expr})
        ''')


def test_plain_base64_is_untouched(run):
    ir = run('''
    import base64
    a = aws.s3.Bucket("a", name="a")
    text = f"{a.arn}"  # a token was issued: the scan is on
    aws.s3.Bucket("b", name="x", secret=base64.b64encode(b"#!/bin/sh\\necho hello world, long enough").decode())
    ''')
    assert secret_of(ir) == "IyEvYmluL3NoCmVjaG8gaGVsbG8gd29ybGQsIGxvbmcgZW5vdWdo"


def test_repr_of_an_unknown_output_is_its_token(run):
    ir = run('''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", secret=f"x{a.arn!r}", any=repr(a.arn))
    ''')
    assert secret_of(ir) == {"$t": "interp", "parts": ["x", REF]}
    assert node(ir, "b")["properties"]["Any"] == REF


def test_synth_is_byte_identical_across_runs(run):
    src = '''
    a = aws.s3.Bucket("a", name="a")
    aws.s3.Bucket("b", name="x", secret=f"x{a.arn!r}", any=Output.json_dumps({"k": a.arn}))
    '''
    assert json.dumps(run(src), sort_keys=True) == json.dumps(run(src), sort_keys=True)
