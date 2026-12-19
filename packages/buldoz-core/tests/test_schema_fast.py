"""jsonschema-rs decides validity, jsonschema words the errors (buldoz_core.schema).

Equivalence evidence: on the IR conformance cases, on every fake-registry
entry and on random mutations of them, the diagnostics are the ones the
pure-``jsonschema`` path gives (the module before jsonschema-rs). The known,
documented divergences (ECMA-262 ``pattern``) are pinned separately.
"""

import copy
import json
from pathlib import Path

import jsonpatch
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from buldoz_core import schema
from buldoz_core.ir import validate as ir_validate
from buldoz_core.ir import validate_ir

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "vendor/buldoz/conformance/fixtures/ir"
FAKE_REGISTRY = ROOT / "vendor/buldoz/docs/specs/m0/fake-registry"

BASES = {p.stem: json.loads(p.read_text("utf-8")) for p in (FIXTURES / "base").glob("*.json")}
CASES = json.loads((FIXTURES / "cases.json").read_text("utf-8"))["cases"]
ENTRIES = [json.loads(p.read_bytes()) for p in sorted((FAKE_REGISTRY / "types").glob("*.json"))]

pytestmark = pytest.mark.skipif(not schema.FAST, reason="no jsonschema-rs wheel on this platform")


def python_only(name: str) -> schema.Validator:
    """The packaged validator without jsonschema-rs: the reference."""
    file_name, refs = schema._PACKAGED[name]
    validator = schema.Validator(schema.packaged_schema(file_name),
                                 resources=[schema.packaged_schema(r) for r in refs])
    validator._rs = None
    return validator


_REFERENCE = {name: python_only(name) for name in schema._PACKAGED}


def reference(doc):
    """validate_ir as it was: jsonschema decides and words everything, the
    token and integer walks run on every document."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(schema, "validator", _REFERENCE.__getitem__)
        m.setattr(ir_validate, "_values", lambda d: (
            list(ir_validate._mangled_tokens(d)) + list(ir_validate._unsafe_integers(d)), False))
        return validate_ir(doc)


def errors(validator: schema.Validator, instance) -> list[tuple[list, str]]:
    return sorted((list(map(str, e.absolute_path)), e.message) for e in validator.iter_errors(instance))


# --------------------------------------------------------------------------- vectors


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_ir_cases_same_diagnostics(case):
    doc = jsonpatch.apply_patch(copy.deepcopy(BASES[case["base"]]), case["patch"])
    assert validate_ir(doc) == reference(doc)


def test_fake_registry_entries_valid_in_both():
    fast, slow = schema.validator("registry-entry"), python_only("registry-entry")
    assert ENTRIES
    for entry in ENTRIES:
        assert fast.is_valid(entry) and slow.is_valid(entry), entry["type"]


def test_plan_schema_refs_resolve_offline():
    """plan.schema.json $refs ir, registry-entry and permissions by $id: resolved locally."""
    fast, slow = schema.validator("plan"), python_only("plan")
    assert errors(fast, {}) == errors(slow, {})
    assert errors(fast, {"plan_version": 1, "actions": [{"after": 3}]}) == errors(
        slow, {"plan_version": 1, "actions": [{"after": 3}]})


# --------------------------------------------------------------------------- mutations

# Strings without the documented divergences: no newline, no non-ASCII digit.
_text = st.text(st.characters(min_codepoint=0x20, max_codepoint=0x2FF, exclude_categories=("Nd",)), max_size=6) | \
    st.sampled_from(["", "a", "aws", "aws.default", "app/fn", "ref", "lit", "PT1M", "sha256:" + "0" * 64])
_json = st.recursive(
    st.none() | st.booleans() | st.integers(-5, 2**40) | st.floats(-10, 10) | _text,
    lambda kids: st.lists(kids, max_size=3) | st.dictionaries(_text, kids, max_size=3),
    max_leaves=8,
)


def _paths(value, path=()):
    yield path
    if isinstance(value, dict):
        for key, sub in value.items():
            yield from _paths(sub, path + (key,))
    elif isinstance(value, list):
        for i, sub in enumerate(value):
            yield from _paths(sub, path + (i,))


def _mutate(data, doc):
    doc = copy.deepcopy(doc)
    for _ in range(data.draw(st.integers(1, 3))):
        path = data.draw(st.sampled_from(list(_paths(doc))))
        if not path:
            continue
        parent = doc
        for step in path[:-1]:
            parent = parent[step]
        op = data.draw(st.sampled_from(["replace", "delete", "add"]))
        if op == "replace":
            parent[path[-1]] = data.draw(_json)
        elif op == "delete":
            del parent[path[-1]]
        elif isinstance(parent, dict):
            parent[data.draw(_text)] = data.draw(_json)
        else:
            parent.insert(path[-1], data.draw(_json))
    return doc


@settings(max_examples=300, deadline=None)
@given(st.data())
def test_mutated_ir_same_diagnostics(data):
    doc = _mutate(data, BASES[data.draw(st.sampled_from(sorted(BASES)))])
    assert validate_ir(doc) == reference(doc)


@settings(max_examples=300, deadline=None)
@given(st.data())
def test_mutated_registry_entry_same_errors(data):
    entry = _mutate(data, data.draw(st.sampled_from(ENTRIES)))
    fast, slow = schema.validator("registry-entry"), python_only("registry-entry")
    assert fast.is_valid(entry) == slow.is_valid(entry)
    assert errors(fast, entry) == errors(slow, entry)


# --------------------------------------------------------------------------- divergences


def test_pattern_follows_ecma262():
    """``$`` does not match before a final newline, ``\\d`` is ASCII: what
    jsonschema-rs (and the Rust engine) do. Only jsonschema accepts these;
    the error is then worded by jsonschema-rs, at the same path."""
    doc = copy.deepcopy(BASES["full"])
    doc["stack"] += "\n"
    [diag] = validate_ir(doc)
    assert (diag.code, diag.path) == ("ir.schema", ("stack",))
    assert "does not match" in diag.message
    lifecycle = BASES["full"]["resources"][0]["lifecycle"]
    assert schema.validator("ir").is_valid(BASES["full"]) and lifecycle["timeouts"]["create"] == "PT30M"
    doc = copy.deepcopy(BASES["full"])
    doc["resources"][0]["lifecycle"]["timeouts"]["create"] = "PT٣M"  # ARABIC-INDIC DIGIT THREE
    assert [d.path for d in validate_ir(doc)] == [("resources", 0, "lifecycle", "timeouts", "create")]


def test_values_that_are_not_plain_json_are_decided_by_jsonschema():
    """Tuples (an array for jsonschema-rs, not for jsonschema), NaN, lone surrogates."""
    for patch in (("stack", "\ud800"), ("resources", tuple(BASES["full"]["resources"])),
                  ("registries", {"aws": float("nan")})):
        doc = copy.deepcopy(BASES["full"])
        doc[patch[0]] = patch[1]
        assert validate_ir(doc) == reference(doc) != []


def test_tokens_and_unsafe_integers_found_through_the_prefilter():
    doc = copy.deepcopy(BASES["full"])
    doc["resources"][1]["properties"]["UserName"] = "x-bdz:1:0123abcd"
    doc["resources"][1]["properties"]["bdz:12:deadbeef"] = 2**60
    codes = sorted(d.code for d in validate_ir(doc))
    assert codes == ["ir.mangled_token", "ir.mangled_token", "ir.number_out_of_range"]


@settings(max_examples=300, deadline=None)
@given(st.data())
def test_prefilter_equals_the_walks(data):
    token = st.sampled_from(["", "", "bdz:1:0123abcd", "bdz:42:ffffffff", "bdz:x:0123abcd", "\\"])
    doc = copy.deepcopy(BASES["full"])
    for _ in range(data.draw(st.integers(0, 3))):
        doc["resources"][0]["properties"][data.draw(_text | token)] = data.draw(
            _json | token | st.integers(-(2**60), 2**60) | st.lists(token))
    expected = list(ir_validate._mangled_tokens(doc)) + list(ir_validate._unsafe_integers(doc))
    assert ir_validate._values(doc) == (expected, True)


def test_no_jsonschema_import_while_valid():
    """jsonschema (≈40 ms of imports) is only needed to word errors."""
    import subprocess
    import sys

    code = ("import sys, json; from buldoz_core.ir import validate_ir; "
            f"doc = json.load(open({str(FIXTURES / 'base/full.json')!r})); "
            "assert validate_ir(doc) == []; print('jsonschema' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_without_jsonschema_rs(monkeypatch):
    """No wheel for the platform: jsonschema does everything."""
    monkeypatch.setattr(schema, "jsonschema_rs", None)
    validator = schema.Validator(schema.packaged_schema("ir.schema.json"))
    assert validator._rs is None
    assert validator.is_valid(BASES["full"])
    doc = copy.deepcopy(BASES["full"])
    del doc["stack"]
    assert [e.message for e in validator.iter_errors(doc)] == ["'stack' is a required property"]
