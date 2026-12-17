"""RFC 8785 JSON Canonicalization Scheme (JCS).

Every hash in Buldoz is computed over the bytes produced here
(docs/specs/m0/README.md, "Conventions"). The input is the Python form of a
JSON value: dict (str keys), list/tuple, str, int, float, bool, None.

Rules implemented (RFC 8785 section 3):
- object members sorted by their names as arrays of UTF-16 code units;
- strings serialized like ECMAScript JSON.stringify: only ", \\ and control
  characters are escaped (\\b \\t \\n \\f \\r, others as lowercase \\u00hh);
- numbers serialized like ECMAScript Number.prototype.toString (shortest
  round-trip digits, fixed or exponent notation by magnitude);
- input must be I-JSON (RFC 7493): no lone surrogates, no NaN/Infinity.
  JSON numbers are IEEE-754 doubles, so a Python int is taken as the nearest
  double, exactly as JSON.parse would read its text, and formatted like it
  (2**68 -> 295147905179352830000, as RFC 8785 Appendix B). This keeps
  canonicalize(json.loads(canonicalize(x))) == canonicalize(x). Values are
  never rounded in practice because IR validation refuses integers outside
  +-(2**53 - 1) (ir.number_out_of_range).

Fast path. ``json.dumps(sort_keys=True, separators=(",", ":"),
ensure_ascii=False)`` (C code, ~10x faster) produces exactly these bytes
when the value passes ``_fast_ok``, and the reference implementation below
runs otherwise:

- types are exactly dict (str keys), list, str, int, float, bool, None, so
  json emits nothing but the JSON forms above;
- no key holds a character above U+FFFF: json sorts keys by code point,
  which is the UTF-16 code unit order for BMP-only strings (the two orders
  differ only between a supplementary character and U+E000..U+FFFF);
- every int is within +-2**53, where the double is exact and int's repr is
  its ES spelling; every float is spelled by repr exactly as ``_number``
  spells it (checked per float: 1.0, -0.0, 1e+16, 1e-05 fall back);
- json escapes strings as JCS does with ensure_ascii=False (", \\, \\b
  \\t \\n \\f \\r, other controls as lowercase \\u00hh, nothing else);
  a lone surrogate (json would copy it) falls back, and the reference
  refuses it.

tests/test_jcs_fast.py checks the equivalence on random values and the
RFC 8785 vectors.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

__all__ = ["MAX_SAFE_INTEGER", "CanonicalizationError", "canonical_str", "canonicalize"]

# Largest integer range every JSON implementation reads back exactly (I-JSON);
# used by IR validation, not by canonicalization itself.
MAX_SAFE_INTEGER = 2**53 - 1

_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


class CanonicalizationError(ValueError):
    """The value is not I-JSON and therefore has no canonical form."""


def canonicalize(value: Any) -> bytes:
    """Return the RFC 8785 canonical UTF-8 bytes of a JSON value."""
    return canonical_str(value).encode("utf-8")


def canonical_str(value: Any) -> str:
    """Return the canonical form as a str (canonicalize() is this, encoded)."""
    text = _fast(value)
    if text is not None:
        return text
    return _reference(value)


def _reference(value: Any) -> str:
    out: list[str] = []
    _write(value, out, ())
    return "".join(out)


# --------------------------------------------------------------------------- fast path

_SAFE = 2**53  # integers up to here are exact doubles: repr(int) is the ES spelling
_ENCODE = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode
_SURROGATE = re.compile("[\ud800-\udfff]")
_ABOVE_BMP = re.compile("[\U00010000-\U0010ffff]")


def _fast(value: Any) -> str | None:
    """The canonical form through json.dumps, or None where it could differ
    (module docstring)."""
    try:
        text = _ENCODE(value)  # first: refuses cycles, which _fast_ok would walk forever
    except (TypeError, ValueError, RecursionError):
        return None
    if not _fast_ok(value):
        return None
    if not text.isascii() and _SURROGATE.search(text):
        return None
    return text


def _fast_ok(value: Any) -> bool:
    stack = [value]
    pop, extend = stack.pop, stack.extend
    while stack:
        item = pop()
        kind = type(item)
        if kind is str or kind is bool or item is None:
            continue
        if kind is dict:
            for key in item:
                if type(key) is not str or (not key.isascii() and _ABOVE_BMP.search(key)):
                    return False
            extend(item.values())
        elif kind is list:
            extend(item)
        elif kind is int:
            if not -_SAFE <= item <= _SAFE:
                return False
        elif kind is float:
            if not math.isfinite(item) or float.__repr__(item) != _number(item, ()):
                return False
        else:
            return False
    return True


# --------------------------------------------------------------------------- reference


def _write(value: Any, out: list[str], path: tuple) -> None:
    # bool before int: bool is a subclass of int in Python.
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        try:
            as_double = float(value)
        except OverflowError:
            raise CanonicalizationError(
                f"integer at {_fmt(path)} is beyond the IEEE-754 double range"
            ) from None
        out.append(_number(as_double, path))
    elif isinstance(value, float):
        out.append(_number(value, path))
    elif isinstance(value, str):
        out.append(_string(value, path))
    elif isinstance(value, Mapping):
        _object(value, out, path)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            _write(item, out, path + (i,))
        out.append("]")
    else:
        raise CanonicalizationError(
            f"unsupported type {type(value).__name__} at {_fmt(path)}"
        )


def _object(value: Mapping, out: list[str], path: tuple) -> None:
    keys = list(value.keys())
    for key in keys:
        if not isinstance(key, str):
            raise CanonicalizationError(
                f"object key {key!r} at {_fmt(path)} is not a string"
            )
        _check_surrogates(key, path)
    # UTF-16BE bytes compare in the same order as UTF-16 code units.
    keys.sort(key=lambda k: k.encode("utf-16-be"))
    out.append("{")
    for i, key in enumerate(keys):
        if i:
            out.append(",")
        out.append(_string(key, path))
        out.append(":")
        _write(value[key], out, path + (key,))
    out.append("}")


def _check_surrogates(s: str, path: tuple) -> None:
    # A Python str decoded from valid UTF-8 never holds surrogate code points,
    # so any surrogate here is a lone one (RFC 8785 3.2.2.2: MUST fail).
    for ch in s:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            raise CanonicalizationError(
                f"lone surrogate U+{ord(ch):04X} in string at {_fmt(path)}"
            )


def _string(s: str, path: tuple) -> str:
    parts = ['"']
    for ch in s:
        code = ord(ch)
        if ch in _ESCAPES:
            parts.append(_ESCAPES[ch])
        elif code < 0x20:
            parts.append(f"\\u{code:04x}")
        elif 0xD800 <= code <= 0xDFFF:
            raise CanonicalizationError(
                f"lone surrogate U+{code:04X} in string at {_fmt(path)}"
            )
        else:
            parts.append(ch)
    parts.append('"')
    return "".join(parts)


def _number(x: float, path: tuple) -> str:
    """ECMAScript Number::toString for a finite double (ES2020 7.1.12.1)."""
    if math.isnan(x) or math.isinf(x):
        raise CanonicalizationError(f"{x} at {_fmt(path)} is not a JSON number")
    if x == 0:
        return "0"  # covers -0.0 as well
    # repr() yields the shortest digit string that round-trips, like ES.
    text = repr(x)
    sign = ""
    if text[0] == "-":
        sign, text = "-", text[1:]
    mantissa, _, exp = text.partition("e")
    exponent = int(exp) if exp else 0
    int_part, _, frac_part = mantissa.partition(".")
    digits = int_part + frac_part
    # Position of the decimal point within `digits` (ES's n).
    point = len(int_part) + exponent
    stripped = digits.lstrip("0")
    point -= len(digits) - len(stripped)
    digits = stripped.rstrip("0")
    k, n = len(digits), point

    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        mant = digits[0] + ("." + digits[1:] if k > 1 else "")
        body = f"{mant}e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + body


def _fmt(path: tuple) -> str:
    return "/" + "/".join(str(p) for p in path) if path else "/"
