"""The json.dumps fast path of buldoz_core.jcs gives the reference's bytes.

For every value: ``canonical_str`` (fast path when it applies) equals the
pure-Python reference ``_reference``, or both refuse the value. The RFC 8785
vectors (conformance/test_jcs.py) run through the same ``canonicalize``.
"""

import json
import struct
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from buldoz_core import jcs
from buldoz_core.jcs import CanonicalizationError

VECTORS = Path(__file__).resolve().parents[3] / "vendor/buldoz/conformance/fixtures/jcs/rfc8785.json"

# Everything: lone surrogates, supplementary characters, controls, U+E000..U+FFFF.
any_text = st.text(st.characters(codec=None), max_size=8)
key_text = any_text | st.sampled_from(["", "a", "", "￿", "\U0001f600", "\U00010000", "€", "\r"])
numbers = (
    st.integers(-(2**80), 2**80)
    | st.integers(-(2**53) - 2, 2**53 + 2)
    | st.floats()
    | st.sampled_from([0.0, -0.0, 1.0, 1e16, 1e21, 1e-6, 1e-7, 5e-324, 1.7976931348623157e308, 0.1, 1e-4, 123.456])
)
values = st.recursive(
    st.none() | st.booleans() | numbers | any_text,
    lambda kids: st.lists(kids, max_size=4) | st.dictionaries(key_text, kids, max_size=5),
    max_leaves=30,
)


def outcome(fn, value):
    try:
        return fn(value)
    except CanonicalizationError:
        return CanonicalizationError


@settings(max_examples=1000, deadline=None)
@given(values)
def test_same_as_reference(value):
    assert outcome(jcs.canonical_str, value) == outcome(jcs._reference, value)


@settings(max_examples=1000, deadline=None)
@given(st.recursive(
    st.none() | st.booleans() | st.integers(-(2**53), 2**53) | st.text(st.characters(max_codepoint=0xFFFF,
                                                                                     exclude_categories=("Cs",))),
    lambda kids: st.lists(kids, max_size=4) | st.dictionaries(st.text(st.characters(
        max_codepoint=0xFFFF, exclude_categories=("Cs",))), kids, max_size=5),
    max_leaves=30,
))
def test_fast_path_taken_for_bmp_ints_strings(value):
    """The common case (BMP text, safe ints) does take the fast path."""
    assert jcs._fast(value) == jcs._reference(value)


@pytest.mark.parametrize("value", [
    {"\U0001f600": 1, "": 2},  # code point order != UTF-16 order
    1.0, -0.0, 1e16, 1e-5, 1e-7, 1e20, 2**53 + 1, -(2**53) - 1,
    "\ud800", {"\udc00": 1},
    (1, 2), {1: "a"}, float("nan"), float("inf"),
])
def test_falls_back(value):
    assert jcs._fast(value) is None
    assert outcome(jcs.canonical_str, value) == outcome(jcs._reference, value)


def test_cycles_still_refused():
    loop: list = []
    loop.append(loop)
    with pytest.raises(RecursionError):
        jcs.canonicalize(loop)


def test_rfc8785_vectors_through_both_paths():
    """The vectors themselves are asserted in conformance/test_jcs.py (through
    canonicalize, hence the fast path); here both paths agree on them."""
    vectors = json.loads(VECTORS.read_text("utf-8"))
    values = [struct.unpack(">d", bytes.fromhex(row["ieee754"]))[0] for row in vectors["numbers"]]
    values += [json.loads(vectors[k]["input_json_text"]) for k in ("sample", "sorting")]
    for value in values:
        assert outcome(jcs.canonical_str, value) == outcome(jcs._reference, value), value


def test_repr_and_es_agree_on_these_floats():
    """Exponent forms both spellings share take the fast path."""
    for value in (1e21, 1.5e300, 5e-324, 0.1, 123.456):
        assert jcs._fast(value) == jcs._reference(value)
