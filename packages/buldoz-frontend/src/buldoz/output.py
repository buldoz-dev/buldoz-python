"""``Output``: the Python face of IR refs and known values (12 § A3, § B3).

An ``Output`` holds an IR value (01 § Values) that is *unknown* at synth
(``ref``, ``interp``, ``cel``, ``secret``) or *known* (a literal). Combining:

- ``a + b`` with an unknown Output → ``interp`` directly (no token); two known
  Outputs combine their values (``Output(1) + Output(2)`` is ``3``);
- f-strings, ``str()``, ``repr()``, ``format``, ``%`` → a **token** in the
  string, turned back into an ``interp`` when the value is converted to IR
  (``to_ir``);
- indexing / attribute access → a longer ``ref`` path (lifting);
- ``bool``/``==``/``int``/``len``/iteration of an unknown Output →
  ``UnknownAtSynth``; on a known Output they act on the value.

Sensitivity (15 § Sensitivity) follows the value through all of these: a
known sensitive Output also becomes a token in a string (never its
plaintext), and ``to_ir(value, path, marks)`` reports every path that holds
a sensitive part, so the resource can list it in ``sensitive_paths``.

Token format (12 § A3)::

    U+E000 "bdz:" index ":" check U+E001     check = HMAC-SHA256(run_key, index)[:4] hex
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from ._program import BuldozError, UnknownAtSynth, program

__all__ = ["Input", "Inputs", "Output", "cel", "nonsensitive", "secret_ref", "to_ir", "TOKEN_RE"]

START, END = "", ""
TOKEN_RE = re.compile("bdz:(\\d+):([0-9a-f]{8})")
_BARE_RE = re.compile(r"bdz:\d+:[0-9a-f]{8}")
# A token that went through an encoding the sentinel check cannot see (12 § A3):
# percent-encoding (``urllib.parse.quote``) and base64 (standard or URL-safe).
_PERCENT_RE = re.compile(r"%EE%80%8[01]|bdz%3A\d+%3A[0-9a-f]{8}", re.IGNORECASE)
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/_-]{24,}")
_BARE_BYTES = re.compile(rb"bdz:\d+:[0-9a-f]{8}")
# A token in json.dumps output, raw (ensure_ascii=False) or escaped (ensure_ascii=True).
_JSON_TOKEN_RE = re.compile(r"(?:|\\ue000)bdz:(\d+):([0-9a-f]{8})(?:|\\ue001)")

# Sensitivity marks collected by ``to_ir(..., marks)``: ``(path, literal)``
# where ``literal`` says the IR at ``path`` holds the plaintext of a sensitive
# value (not only refs to it). Resources turn the paths into
# ``sensitive_paths``; exports refuse literals (15, 16 § B).
Marks = list[tuple[tuple, bool]]


def _check(index: int) -> str:
    return hmac.new(program().run_key, str(index).encode(), hashlib.sha256).hexdigest()[:8]


class Output[T]:
    """A value from the infrastructure graph (12 § B3). ``Output[str]`` in
    annotations, as in Pulumi."""

    __slots__ = ("_value", "_known", "_sensitive", "_inputs", "_secret_text")

    def __init__(self, value: Any, *, known: bool, sensitive: bool = False, inputs: Any = None,
                 secret_text: bool = False):
        self._value = value  # an IR value (tagged dict) when unknown, a Python literal when known
        self._known = known
        self._sensitive = sensitive
        self._inputs = inputs  # Output.all(): the combined inputs (list or dict), else None
        # An unknown value whose IR embeds the plaintext of a known sensitive
        # value (``Output.secret("pw") + a.arn``): an export must refuse it.
        self._secret_text = secret_text

    # ------------------------------------------------------------------ constructors

    @staticmethod
    def from_input(value: Any) -> Output[Any]:
        if isinstance(value, Output):
            return value
        return Output(value, known=True)

    @staticmethod
    def secret(value: Any) -> Output[Any]:
        """Mark a value sensitive (15 § Sensitivity); the IR carries the mark on
        the resource's ``sensitive_paths`` where it is used."""
        out = Output.from_input(value)
        return Output(out._value, known=out._known, sensitive=True, inputs=out._inputs,
                      secret_text=out._secret_text)

    @staticmethod
    def unsecret(value: Any) -> Output[Any]:
        """Explicit removal of the mark: ``{"$t": "nonsensitive"}`` in the IR,
        listed in the plan with its origin (15)."""
        out = Output.from_input(value)
        return Output({"$t": "nonsensitive", "v": to_ir(out)}, known=False, sensitive=False)

    @staticmethod
    def concat(*parts: Any) -> Output[str]:
        return _interp(list(parts))

    @staticmethod
    def format(template: str, *args: Any, **kwargs: Any) -> Output[str]:
        return Output._from_text(template.format(*args, **kwargs))

    @staticmethod
    def json_dumps(obj: Any, **kwargs: Any) -> Output[str]:
        """``json.dumps`` where Outputs are JSON-encoded when their value is known.

        A known Output is encoded now. An unknown one becomes a ``cel`` part
        that JSON-encodes its value at apply (a string quoted and escaped, a
        number/boolean/null as is; a list or map fails there), so the text
        stays valid JSON whatever the value holds. A token already inside a
        string of ``obj`` (``f"arn={a.arn}"``) is escaped the same way,
        without the quotes."""
        whole: set[int] = set()

        def default(o: Any) -> Any:
            if isinstance(o, Output):
                token = o._token()  # a placeholder, replaced by the encoded value below
                whole.add(int(TOKEN_RE.search(token)[1]))
                return token
            raise TypeError(f"{type(o).__name__} is not JSON serializable")

        options = {"sort_keys": True, "ensure_ascii": False, **kwargs}
        try:
            text = json.dumps(obj, default=default, **options)
        except (TypeError, ValueError) as exc:
            raise BuldozError(f"Output.json_dumps: {exc}", _origin(), code="fe.invalid_value") from None
        return Output._from_text(_encode_json_tokens(text, whole, options))

    @staticmethod
    def all(*outputs: Any, **named: Any) -> Output[Any]:
        """Combine values: ``Output.all(a, b).apply(lambda args: …)`` (a list) or
        ``Output.all(a=x, b=y).apply(lambda d: …)`` (a dict), as in Pulumi."""
        if outputs and named:
            raise BuldozError("Output.all takes positional or keyword values, not both", code="fe.invalid_option")
        inputs: Any = dict(named) if named else list(outputs)
        values = inputs.values() if isinstance(inputs, dict) else inputs
        known = all(not isinstance(v, Output) or v._known for v in values)
        sensitive = _any_sensitive(inputs)
        if known:
            plain = ({k: (v._value if isinstance(v, Output) else v) for k, v in inputs.items()}
                     if isinstance(inputs, dict) else [v._value if isinstance(v, Output) else v for v in inputs])
            return Output(plain, known=True, sensitive=sensitive, inputs=inputs)
        return Output(None, known=False, sensitive=sensitive, inputs=inputs)

    @staticmethod
    def _from_text(text: str) -> Output:
        if START not in text and END not in text and _BARE_RE.search(text) is None:
            return Output(text, known=True)
        marks: Marks = []
        ir = _split_tokens(text, (), marks)
        if isinstance(ir, str):
            return Output(ir, known=True, sensitive=bool(marks))
        return Output(ir, known=False, sensitive=bool(marks), secret_text=any(lit for _, lit in marks))

    # ------------------------------------------------------------------ deferred functions

    def apply[U](self, fn: Callable[[T], U]) -> Output[U]:
        """Run ``fn`` on the value (12 § A4): for real when it is known at plan
        (a literal, or answered by the engine's ``known``), traced with tokens
        otherwise. See ``buldoz.apply``."""
        from .apply import apply

        return apply(self, fn)

    # ------------------------------------------------------------------ lifting

    def __getitem__(self, key: Any) -> Output[Any]:
        if self._known:
            return Output(self._value[key], known=True, sensitive=self._sensitive)
        value = self._value
        if _is_call(value):  # 20: indexing a function result inspects it
            return Output(self._inspect("indexing")[key], known=True)
        if isinstance(value, dict) and value.get("$t") == "ref":
            return Output({**value, "path": [*value["path"], key]}, known=False, sensitive=self._sensitive)
        raise BuldozError("only resource attributes can be indexed at synth; use cel() for computed values", code="fe.unknown_at_synth")

    def __getattr__(self, name: str) -> Output[Any]:
        if name.startswith("_"):
            raise AttributeError(name)
        resolver = _attribute_resolver(self._value)
        if resolver is not None:
            return self[resolver(self._value["path"], name)]
        return self[name]

    # ------------------------------------------------------------------ combining

    def __add__(self, other: Any) -> Output:
        if self._known and (not isinstance(other, Output) or other._known):
            value = other._value if isinstance(other, Output) else other
            return Output(self._value + value, known=True, sensitive=self._sensitive or _any_sensitive(other))
        return _interp([self, other])

    def __radd__(self, other: Any) -> Output:
        if self._known and not isinstance(other, Output):
            return Output(other + self._value, known=True, sensitive=self._sensitive or _any_sensitive(other))
        return _interp([other, self])

    def __str__(self) -> str:
        if self._known:
            if self._sensitive:  # the plaintext never enters a string; the token keeps the mark
                return Output(str(self._value), known=True, sensitive=True)._token()
            return str(self._value)
        return self._token()

    def __format__(self, spec: str) -> str:
        if self._known:
            if self._sensitive:
                return Output(format(self._value, spec), known=True, sensitive=True)._token()
            return format(self._value, spec)
        if spec:
            if _is_call(self._value):
                return format(self._inspect("a format spec"), spec)
            raise UnknownAtSynth("an unknown Output cannot be formatted with a format spec")
        return self._token()

    def __repr__(self) -> str:
        # ``f"{out!r}"`` and ``repr()`` inside a string must not embed a
        # description of the Output (it would land in the IR, and differ run to
        # run): unknown and sensitive values give a token, as ``str()`` does.
        if self._known and not self._sensitive:
            return f"Output(known {self._value!r})"
        if self._known:
            return Output(repr(self._value), known=True, sensitive=True)._token()
        return self._token()

    # ------------------------------------------------------------------ inspection

    def _inspect(self, what: str) -> Any:
        """The value an inspection needs at synth: the known value, or a
        function result computed over literal arguments through the
        lock-backed ``fn:`` lookup (20 § Synth-time results); else refused."""
        if self._known:
            return self._value
        if _is_call(self._value):
            from ._functions import call_value

            return call_value(self._value, what)[1]
        return self._refuse(what)

    def _refuse(self, what: str) -> Any:
        raise UnknownAtSynth(
            f"{what} of a value only known at apply ({_describe(self._value)}); "
            "use cel() for a lazy expression (12 § B3)",
            _origin(),
        )

    def __bool__(self) -> bool:
        return bool(self._inspect("truth value"))

    def __eq__(self, other: object) -> bool:  # type: ignore[override]
        if isinstance(other, Output) and (other._known or _is_call(other._value)):
            other = other._inspect("comparison")
        return self._inspect("comparison") == other

    def __ne__(self, other: object) -> bool:  # type: ignore[override]
        return not self.__eq__(other)

    __hash__ = object.__hash__  # identity: Outputs can live in sets and dict values

    def __int__(self) -> int:
        return int(self._inspect("int()"))

    def __float__(self) -> float:
        return float(self._inspect("float()"))

    def __len__(self) -> int:
        return len(self._inspect("len()"))

    def __iter__(self):
        return iter(self._inspect("iteration"))

    def __contains__(self, item: Any) -> bool:
        return item in self._inspect("'in'")

    # ------------------------------------------------------------------ tokens

    def _token(self) -> str:
        if not self._known and self._inputs is not None:
            raise BuldozError("Output.all(...) cannot be turned into a string: combine the values with "
                              ".apply(...) (12 § A4)", _origin(), code="fe.not_a_string")
        state = program()
        index = len(state.tokens)
        state.tokens.append(self)
        return f"{START}bdz:{index}:{_check(index)}{END}"

    def _literal(self) -> bool:
        """Does this Output's IR hold the plaintext of a sensitive value?"""
        return self._sensitive and (self._known or self._secret_text)


# Pulumi's input types: a property accepts a plain value or an Output of it
# (``Input[str]``), and ``Inputs`` is a property map.
type Input[V] = V | Output[V]
type Inputs = Mapping[str, Input[Any]]


def _attribute_resolver(value: Any):
    """Attribute access on a resource attribute: ``(path, snake) -> registry
    name``, attached by resource.py as the private ``_names`` key of the ref."""
    if isinstance(value, dict) and value.get("$t") == "ref":
        hook = value.get("_names")
        return hook
    return None


def _is_call(value: Any) -> bool:
    """An IR provider-function call (20): computable at synth over literal arguments."""
    return isinstance(value, dict) and value.get("$t") == "fn"


def _describe(value: Any) -> str:
    if isinstance(value, dict) and value.get("$t") == "ref":
        return f"{value['address']}.{'.'.join(str(p) for p in value['path']) or '<identifier>'}"
    if _is_call(value):
        return f"a {value.get('fn')}(…) call"
    if isinstance(value, dict):
        return f"a {value.get('$t')} expression"
    return "a computed value"


def _origin() -> dict[str, Any] | None:
    from .origin import capture

    return capture()[0]


# ---------------------------------------------------------------------------- sensitivity


def _token_output(match: re.Match) -> Output | None:
    tokens = program().tokens
    index = int(match[1])
    if index < len(tokens) and match[2] == _check(index):
        return tokens[index]
    return None


def _any_sensitive(value: Any, depth: int = 0) -> bool:
    """Is any part of ``value`` (Outputs, containers, strings carrying tokens) sensitive?"""
    if depth > 100:
        return False
    if isinstance(value, Output):
        if value._sensitive:
            return True
        if value._inputs is not None:
            return _any_sensitive(value._inputs, depth + 1)
        return value._known and _any_sensitive(value._value, depth + 1)
    if isinstance(value, str):
        if START not in value:
            return False
        for match in TOKEN_RE.finditer(value):
            out = _token_output(match)
            if out is not None and _any_sensitive(out, depth + 1):
                return True
        return False
    if isinstance(value, Mapping):
        return any(_any_sensitive(v, depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_any_sensitive(v, depth + 1) for v in value)
    return False


# ---------------------------------------------------------------------------- strings


def _text(value: Any) -> str:
    """The text of a known non-string part of a string: JSON, as the engine
    writes a non-string ``interp`` part (``true``, ``null``, ``1.5``, ``[1]``)."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        raise BuldozError(f"cannot use a {type(value).__name__} in a string", _origin(), code="fe.not_a_string") from None


def _is_tagged(ir: Any) -> bool:
    """A value the engine computes (``ref``, ``interp``, ``cel``, ``secret``…), not a ``lit``."""
    return isinstance(ir, dict) and "$t" in ir and ir["$t"] != "lit"


def _piece(ir: Any) -> Any:
    """An IR value as a part of a string: text, or a value the engine computes."""
    if isinstance(ir, str) or _is_tagged(ir):
        return ir
    if isinstance(ir, dict) and ir.get("$t") == "lit":
        ir = ir["v"]
    if _has_tag(ir):
        raise _not_a_string(ir)
    return _text(ir)


def _not_a_string(ir: Any) -> BuldozError:
    return BuldozError(
        f"{_describe(ir) if _is_tagged(ir) else 'a structure'} cannot be part of a string: only text and single "
        "values can be concatenated; build structures with .apply(...) (12 § A4)",
        _origin(), code="fe.not_a_string",
    )


def _interp(parts: list[Any]) -> Output:
    """Concatenation of ``parts`` (text, Outputs, other values) as one string."""
    flat: list[Any] = []
    marks: Marks = []
    for part in parts:
        if isinstance(part, Output):
            if part._known:
                if part._sensitive:
                    marks.append(((), True))
                flat.append(_piece(to_ir(part._value, (), marks)))
                continue
            if part._inputs is not None:
                raise _not_a_string({"$t": "Output.all"})
            if part._sensitive:
                marks.append(((), part._secret_text))
            ir = _strip_private(part._value)
            if not _is_tagged(ir):
                raise _not_a_string(ir)
            flat.append(ir)
        else:
            flat.append(_piece(to_ir(part, (), marks)))
    merged = _merge_parts(flat)
    sensitive = bool(marks)
    if all(isinstance(p, str) for p in merged):
        return Output("".join(merged), known=True, sensitive=sensitive)
    if len(merged) == 1:
        return Output(merged[0], known=False, sensitive=sensitive, secret_text=any(lit for _, lit in marks))
    return Output({"$t": "interp", "parts": merged}, known=False, sensitive=sensitive,
                  secret_text=any(lit for _, lit in marks))


def _merge_parts(pieces: list[Any]) -> list[Any]:
    """Flatten nested ``interp``s and join adjacent text; drop empty text."""
    merged: list[Any] = []
    for piece in pieces:
        subparts = piece["parts"] if isinstance(piece, dict) and piece.get("$t") == "interp" else [piece]
        for part in subparts:
            if isinstance(part, str):
                if part == "":
                    continue
                if merged and isinstance(merged[-1], str):
                    merged[-1] += part
                    continue
            merged.append(part)
    return merged


def _split_tokens(text: str, path: tuple, marks: Marks | None = None) -> Any:
    """Split a string carrying tokens into an IR value (12 § A3): the text
    itself when every token stood for known text, a single value when the
    string is one token, else an ``interp``."""
    pieces: list[Any] = []
    position = 0
    single = None
    for match in TOKEN_RE.finditer(text):
        out = _token_output(match)
        if out is None:
            raise _mangled(path)
        if match.start() > position:
            pieces.append(text[position:match.start()])
        if out._sensitive and marks is not None:
            marks.append((path, out._literal()))
        if out._known:
            pieces.append(_piece(to_ir(out._value, path, marks)))
        else:
            ir = _strip_private(out._value)
            pieces.append(ir)
            single = ir
        position = match.end()
    if position < len(text):
        pieces.append(text[position:])
    leftover = "".join(p for p in pieces if isinstance(p, str))
    if START in leftover or END in leftover or _BARE_RE.search(leftover):
        raise _mangled(path)
    if len(pieces) == 1 and single is not None and pieces[0] is single:
        return single  # the whole string is one value: keep its type (a ref to a list stays a list)
    merged = _merge_parts(pieces)
    for part in merged:
        if not isinstance(part, str) and not _is_tagged(part):
            raise _not_a_string(part)
    if all(isinstance(p, str) for p in merged):
        return "".join(merged)
    if len(merged) == 1:
        return merged[0]
    return {"$t": "interp", "parts": merged}


def _hidden_token(text: str) -> bool:
    """Does ``text`` carry a token under an encoding (percent or base64)?"""
    if _PERCENT_RE.search(text):
        return True
    if len(text) < 24:
        return False
    for run in _BASE64_RUN.findall(text.replace("\r", "").replace("\n", "")):
        standard = run.replace("-", "+").replace("_", "/")
        for shift in range(4):
            chunk = standard[shift:]
            chunk = chunk[: len(chunk) // 4 * 4]
            try:
                raw = base64.b64decode(chunk)
            except (binascii.Error, ValueError):
                continue
            if b"bdz:" in raw and _BARE_BYTES.search(raw):
                return True
    return False


def _mangled(path: tuple) -> BuldozError:
    where = "/" + "/".join(str(p) for p in path) if path else "a value"
    return BuldozError(
        f"mangled token in {where}: an Output was converted to a string and then altered "
        "(upper/lower/slicing/encoding). Use cel() for computed values (12 § A3)", code="fe.mangled_token"
    )


# ---------------------------------------------------------------------------- JSON


def _cel_literal(text: str) -> str:
    out = []
    for char in text:
        if char == "\\":
            out.append("\\\\")
        elif char == "'":
            out.append("\\'")
        elif ord(char) < 0x20:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return "'" + "".join(out) + "'"


# JSON string escapes (what json.dumps writes with ensure_ascii=False), as a CEL map.
_JSON_ESCAPES = "{" + ", ".join(
    f"{_cel_literal(c)}: {_cel_literal(json.dumps(c)[1:-1])}" for c in ["\\", '"', *map(chr, range(0x20))]
) + "}"
# CEL (standard library + the ``strings`` extension the engine enables): ``v``
# as the text of a JSON string's contents, and as a whole JSON value.
_CEL_JSON_ESCAPE = f"string(v).split('').map(c, c in {_JSON_ESCAPES} ? {_JSON_ESCAPES}[c] : c).join('')"
_CEL_JSON_VALUE = (
    f"type(v) == string ? '\"' + {_CEL_JSON_ESCAPE} + '\"' : "
    "type(v) == null_type ? 'null' : "
    "type(v) == bool || type(v) == int || type(v) == uint || type(v) == double ? string(v) : "
    "v.json_dumps_takes_only_strings_numbers_booleans_and_null"
)


def _encode_json_tokens(text: str, whole: set[int], options: dict[str, Any]) -> str:
    """Replace the tokens of ``json.dumps`` output by tokens of their JSON
    encoding: a whole value (``"<token>"`` from an Output in ``obj``) loses
    its quotes and is encoded as a JSON value; a token inside a string is
    escaped as string contents."""
    out: list[str] = []
    position = 0
    for match in _JSON_TOKEN_RE.finditer(text):
        source = _token_output(match)
        if source is None:
            raise _mangled(("json_dumps",))
        start, end = match.start(), match.end()
        is_whole = (int(match[1]) in whole and text[start - 1:start] == '"' and text[end:end + 1] == '"')
        if is_whole:
            start, end = start - 1, end + 1
        out.append(text[position:start])
        out.append(_json_encoded(source, is_whole, options)._token())
        position = end
    out.append(text[position:])
    return "".join(out)


def _json_encoded(source: Output, whole: bool, options: dict[str, Any]) -> Output:
    if source._known:
        value = to_ir(source)  # nested Outputs of a known structure: refuse below if any is unknown
        if _has_tag(value):
            raise BuldozError("Output.json_dumps: a known structure holding values unknown at synth; pass the "
                              "unknown values directly in the object", _origin(), code="fe.not_a_string")
        encoded = json.dumps(value, **options)
        return Output(encoded if whole else encoded[1:-1] if isinstance(value, str) else encoded,
                      known=True, sensitive=_any_sensitive(source))
    if source._inputs is not None:
        raise _not_a_string({"$t": "Output.all"})
    ir = _strip_private(source._value)
    if not _is_tagged(ir):
        raise _not_a_string(ir)
    src = _CEL_JSON_VALUE if whole else _CEL_JSON_ESCAPE
    return Output({"$t": "cel", "src": src, "env": {"v": ir}}, known=False, sensitive=source._sensitive,
                  secret_text=source._secret_text)


def _has_tag(value: Any) -> bool:
    if isinstance(value, dict):
        return "$t" in value or any(_has_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_tag(v) for v in value)
    return False


# ---------------------------------------------------------------------------- public helpers


def cel(expr: str, **env: Any) -> Output:
    """A lazy CEL expression evaluated by the engine (01 § Values); sensitive
    when any ``env`` binding is (15 § Sensitivity)."""
    marks: Marks = []
    ir_env = {k: to_ir(v, ("cel", k), marks) for k, v in env.items()}
    return Output({"$t": "cel", "src": expr, "env": ir_env}, known=False, sensitive=bool(marks),
                  secret_text=any(lit for _, lit in marks))


def secret_ref(ref: str) -> Output:
    """A reference to a secret, resolved at apply, never stored (01 § Secret refs)."""
    return Output({"$t": "secret", "ref": ref}, known=False, sensitive=True)


def nonsensitive(value: Any) -> Output:
    return Output.unsecret(value)


def is_sensitive(value: Any) -> bool:
    """Is ``value``, or any part of it, sensitive?"""
    return _any_sensitive(value)


def to_ir(value: Any, path: tuple = (), marks: Marks | None = None) -> Any:
    """Convert a Python value (possibly containing Outputs, tokens, resources)
    into an IR value (01 § Values). ``marks`` collects ``(path, literal)`` for
    every sensitive part met (see ``Marks``)."""
    from .resource import Resource

    if isinstance(value, Output):
        if value._sensitive and marks is not None:
            marks.append((path, value._literal()))
        if value._inputs is not None:
            return to_ir(value._inputs, path, marks)
        if value._known:
            return to_ir(value._value, path, marks)
        return _strip_private(value._value)
    if isinstance(value, Resource):
        return _strip_private(value._ref([]))
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if START in value or END in value or _BARE_RE.search(value):
            return _split_tokens(value, path, marks)
        if program().tokens and _hidden_token(value):
            raise _mangled(path)
        return value
    if isinstance(value, Mapping):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise BuldozError(f"map keys must be strings, got {key!r} at /{'/'.join(map(str, path))}", code="fe.invalid_value")
            if START in key or END in key or _BARE_RE.search(key):
                raise BuldozError(
                    "a value known only at apply cannot be a map key (12 § A3)", _origin(), code="fe.token_in_map_key"
                )
            out[key] = to_ir(item, (*path, key), marks)
        if "$t" in out:
            return {"$t": "lit", "v": out}
        return out
    if isinstance(value, (list, tuple)):
        return [to_ir(item, (*path, i), marks) for i, item in enumerate(value)]
    if isinstance(value, (set, frozenset)):
        raise BuldozError(
            f"unordered collection at /{'/'.join(map(str, path))}: use a list (sorted) — set iteration order "
            "is not deterministic (12 § B10)", code="fe.unordered_collection"
        )
    raise BuldozError(f"cannot use a {type(value).__name__} as a property value", code="fe.invalid_value")


def _strip_private(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_private(v) for k, v in value.items() if not k.startswith("_")}
    if isinstance(value, list):
        return [_strip_private(v) for v in value]
    return value
