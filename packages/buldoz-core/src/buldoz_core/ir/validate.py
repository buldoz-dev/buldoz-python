"""IR validation: the "Shape" and "Graph" layers of docs/specs/m0/01-ir.md.

``validate_ir(doc)`` returns every diagnostic found (empty list = valid).
The registry, backend and policy layers need a registry bundle and run later
(build-order steps 5 and 7), e.g. type pinning (IR-11).

Diagnostic codes are stable; conformance fixtures assert on them:

=============================  ====================================================
ir.not_object                  the document is not a JSON object
ir.version_unsupported         ``ir_version`` major is not 0 (or not "M.m")
ir.schema                      shape error against ir.schema.json
ir.mangled_token               a front-end token survived into the IR
ir.number_out_of_range         an integer outside +-(2**53 - 1) (I-JSON; JCS hashes doubles)
ir.duplicate_address           two nodes share an address
ir.unsorted_resources          ``resources`` not sorted by address
ir.backend_unknown             node.backend is not a key of ``backends``
ir.backend_kind_mismatch       backend kind differs from the type namespace
ir.ref_unknown_address         ref / known_reads to an address absent from the IR
ir.depends_on_unknown_address  depends_on names an address absent from the IR
ir.depends_on_self             a node depends_on itself
ir.cycle                       cycle through refs and depends_on (CEL env included)
ir.alias_is_live_address       alias equal to a live address of this IR
ir.alias_claimed_twice         the same (stack, address) alias on two nodes
ir.moved_out_is_node           a moved_out address is also a node
ir.moved_out_same_stack        moved_out.to_stack equals the IR's stack
ir.secret_backend_unknown      store secret ref names a backend that is absent
ir.secret_backend_missing      store secret ref without backend and no aws backend
ir.secret_backend_ambiguous    store secret ref without backend, several aws
                               backends and no ``aws.default``
=============================  ====================================================
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from .. import schema
from ..diagnostics import Diagnostic, ValidationFailed
from ..hashing import digest
from ..jcs import MAX_SAFE_INTEGER

if TYPE_CHECKING:
    from jsonschema.exceptions import ValidationError

__all__ = [
    "SUPPORTED_IR_VERSION",
    "TOKEN_BARE",
    "TOKEN_SENTINELS",
    "check_ir",
    "ir_schema",
    "semantic_hash",
    "validate_ir",
]

SUPPORTED_IR_VERSION = (0, 1)

# Front-end token format (12-frontend.md § A3): U+E000 "bdz:" index ":" check U+E001.
TOKEN_SENTINELS = ("", "")
TOKEN_BARE = re.compile(r"bdz:\d+:[0-9a-f]{8}")

_VERSION = re.compile(r"^(\d+)\.(\d+)$")
_STORE_REF = re.compile(r"^(ssm|secretsmanager):(?:([a-z][a-z0-9_.-]{0,63})@)?")

Path = tuple[str | int, ...]


def ir_schema() -> dict[str, Any]:
    """The IR JSON Schema shipped with the package (a copy of
    docs/specs/m0/ir.schema.json, kept identical by a test)."""
    return schema.packaged_schema("ir.schema.json")


def check_ir(doc: Any) -> None:
    """Raise ``ValidationFailed`` with every diagnostic if ``doc`` is not valid."""
    diags = validate_ir(doc)
    if diags:
        raise ValidationFailed(diags)


def semantic_hash(doc: dict[str, Any]) -> str:
    """Hash of the IR without ``program``, ``diagnostics`` and node ``origin``
    (01-ir.md, "Document envelope"). Two synths with the same semantic hash
    must produce the same plan."""
    core = {k: v for k, v in doc.items() if k not in ("program", "diagnostics")}
    core["resources"] = [
        {k: v for k, v in node.items() if k != "origin"} for node in doc.get("resources", [])
    ]
    return digest(core)


def validate_ir(doc: Any) -> list[Diagnostic]:
    """Validate an IR document (parsed JSON). Returns all diagnostics."""
    if not isinstance(doc, dict):
        return [Diagnostic("ir.not_object", "the IR must be a JSON object")]

    work, version_diags = _normalize_version(doc)
    if version_diags:
        return version_diags

    diags, plain = _values(work)
    shape = _shape(work, plain)
    diags.extend(shape)
    if not shape:  # graph rules assume a well-formed document
        diags.extend(_graph(work))
    return sorted(diags, key=lambda d: (d.code, [str(p) for p in d.path]))


# --------------------------------------------------------------------------- version


def _normalize_version(doc: dict[str, Any]) -> tuple[dict[str, Any], list[Diagnostic]]:
    """Refuse unknown majors; for a newer minor of the same major, drop the
    fields this reader does not know before validating (README conventions)."""
    raw = doc.get("ir_version")
    match = _VERSION.match(raw) if isinstance(raw, str) else None
    if match is None:
        return doc, []  # the schema reports a missing or malformed version
    major, minor = int(match[1]), int(match[2])
    if major != SUPPORTED_IR_VERSION[0]:
        return doc, [
            Diagnostic(
                "ir.version_unsupported",
                f"IR major version {major} is not supported "
                f"(this reader supports {SUPPORTED_IR_VERSION[0]}.x)",
                ("ir_version",),
            )
        ]
    if minor <= SUPPORTED_IR_VERSION[1]:
        return doc, []
    work = _strip_unknown(copy.deepcopy(doc), ir_schema(), ir_schema())
    work["ir_version"] = "{}.{}".format(*SUPPORTED_IR_VERSION)
    return work, []


def _strip_unknown(instance: Any, schema: dict[str, Any], root: dict[str, Any]) -> Any:
    """Remove object members a closed schema object does not declare.

    Inside a ``oneOf``/``anyOf`` the branch the instance stands for (its JSON
    type, the members it must or must not have, its ``const`` members such as
    a tagged value's ``$t``) is followed, so a newer minor's field inside a
    ``ref`` or an ``interp`` part is dropped too. Map values (``$defs/value``
    objects without ``$t``) and ``lit`` contents are user data: never stripped."""
    schema = _deref(schema, root)
    if schema is None:
        return instance
    for keyword in ("oneOf", "anyOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            branch = _branch_for(instance, branches, root)
            if branch is not None:
                instance = _strip_unknown(instance, branch, root)
    if isinstance(instance, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            if schema.get("additionalProperties") is False:
                for key in [k for k in instance if k not in props]:
                    del instance[key]
            for key, sub in props.items():
                if key in instance and isinstance(sub, dict):
                    instance[key] = _strip_unknown(instance[key], sub, root)
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict) and not isinstance(props, dict):
            for key in instance:
                instance[key] = _strip_unknown(instance[key], extra, root)
    elif isinstance(instance, list) and isinstance(schema.get("items"), dict):
        return [_strip_unknown(item, schema["items"], root) for item in instance]
    return instance


def _deref(schema: Any, root: dict[str, Any]) -> dict[str, Any] | None:
    while isinstance(schema, dict) and "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            return None
        node: Any = root
        for part in ref[2:].split("/"):
            node = node[part]
        schema = node
    return schema if isinstance(schema, dict) else None


_JSON_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _branch_for(instance: Any, branches: list[Any], root: dict[str, Any]) -> dict[str, Any] | None:
    """The one branch ``instance`` stands for, judged on its shape only (not on
    the members a newer minor may add); None when none or several fit."""
    fits = [b for b in (_deref(b, root) for b in branches) if b is not None and _fits(instance, b, root)]
    return fits[0] if len(fits) == 1 else None


def _fits(instance: Any, schema: dict[str, Any], root: dict[str, Any]) -> bool:
    kinds = schema.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not any(_is_type(instance, k) for k in kinds):
            return False
    if "const" in schema and instance != schema["const"]:
        return False
    if isinstance(instance, dict):
        if any(key not in instance for key in schema.get("required", [])):
            return False
        negated = schema.get("not")
        if isinstance(negated, dict) and set(negated) == {"required"} and all(k in instance for k in negated["required"]):
            return False
        for key, sub in (schema.get("properties") or {}).items():
            sub = _deref(sub, root)
            if key in instance and sub is not None and "const" in sub and instance[key] != sub["const"]:
                return False
    for keyword in ("oneOf", "anyOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list) and _branch_for(instance, branches, root) is None:
            return False
    return True


def _is_type(instance: Any, kind: str) -> bool:
    if kind == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if kind == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    expected = _JSON_TYPES.get(kind)
    return expected is not None and isinstance(instance, expected) and not (
        expected is not bool and isinstance(instance, bool))


# --------------------------------------------------------------------------- shape


def _shape(doc: dict[str, Any], plain: bool) -> list[Diagnostic]:
    """Schema errors. ``plain``: ``doc`` holds only JSON values (see ``_values``),
    which ``jsonschema-rs`` may decide on; otherwise ``jsonschema`` decides."""
    validator = schema.validator("ir")
    errors = validator.iter_errors(doc) if plain else validator.python_errors(doc)
    diags = []
    for error in errors:
        detail = _most_relevant(error)
        diags.append(Diagnostic("ir.schema", detail.message, tuple(detail.absolute_path)))
    return diags


def _most_relevant(error: ValidationError) -> ValidationError:
    # oneOf/anyOf failures carry the useful message in their context.
    if error.context:
        from jsonschema.exceptions import best_match

        return best_match(error.context) or error
    return error


# --------------------------------------------------------------------------- values


def _values(doc: dict[str, Any]) -> tuple[list[Diagnostic], bool]:
    """Mangled tokens and unsafe integers, and whether ``doc`` is plain JSON.

    The per-value walks that locate the culprits run only when a cheap check
    says there is one: one ``json.dumps`` of the document (no token can hide
    in it: sentinels, ``bdz:``, digits and hex digits are never escaped, and
    ``bdz:`` can only occur inside a string) and one type walk without paths.
    Documents that are not plain JSON (or cyclic) take the walks directly."""
    try:
        text = json.dumps(doc, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return list(_mangled_tokens(doc)) + list(_unsafe_integers(doc)), False
    plain, unsafe = _plain_json(doc)
    if not plain:
        return list(_mangled_tokens(doc)) + list(_unsafe_integers(doc)), False
    diags = []
    if any(s in text for s in TOKEN_SENTINELS) or TOKEN_BARE.search(text):
        diags.extend(_mangled_tokens(doc))
    if unsafe:
        diags.extend(_unsafe_integers(doc))
    return diags, True


def _plain_json(doc: Any) -> tuple[bool, bool]:
    """``(plain, unsafe)``: every value is a dict with str keys, list, str, int,
    finite float, bool or None (exact types: what ``json.loads`` returns);
    some int is beyond +-(2**53 - 1). ``doc`` must be acyclic."""
    unsafe = False
    stack = [doc]
    pop, extend = stack.pop, stack.extend
    while stack:
        value = pop()
        kind = type(value)
        if kind is str or kind is bool or value is None:
            continue
        if kind is dict:
            for key in value:
                if type(key) is not str:
                    return False, unsafe
            extend(value.values())
        elif kind is list:
            extend(value)
        elif kind is int:
            if not -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
                unsafe = True
        elif kind is float:
            if not math.isfinite(value):
                return False, unsafe
        else:
            return False, unsafe
    return True, unsafe


# --------------------------------------------------------------------------- tokens


def _mangled_tokens(doc: dict[str, Any]) -> Iterator[Diagnostic]:
    """Tokens never belong in an IR: well-formed ones must have been turned
    into ``interp`` by the front-end, anything else is a mangled token."""
    origins = _origin_lookup(doc)
    for path, text, is_key in _strings(doc, ()):
        if any(s in text for s in TOKEN_SENTINELS) or TOKEN_BARE.search(text):
            where = "map key" if is_key else "string"
            yield Diagnostic(
                "ir.mangled_token",
                f"{where} contains a front-end token (sentinel or 'bdz:<n>:<check>'): "
                "tokens must be re-parsed into interp before emission",
                path,
                origins(path),
            )


def _unsafe_integers(doc: dict[str, Any]) -> Iterator[Diagnostic]:
    """Integers beyond +-(2**53 - 1) would be rounded by every JSON reader and
    by the canonical hash: they must be strings (01-ir.md, "Values")."""
    origins = _origin_lookup(doc)

    def walk(value: Any, path: Path) -> Iterator[Diagnostic]:
        if isinstance(value, bool):
            return
        if isinstance(value, int) and abs(value) > MAX_SAFE_INTEGER:
            yield Diagnostic(
                "ir.number_out_of_range",
                f"integer {value} is outside +-(2**53-1); use a string",
                path,
                origins(path),
            )
        elif isinstance(value, dict):
            for key, sub in value.items():
                yield from walk(sub, path + (key,))
        elif isinstance(value, list):
            for i, sub in enumerate(value):
                yield from walk(sub, path + (i,))

    yield from walk(doc, ())


def _strings(value: Any, path: Path) -> Iterator[tuple[Path, str, bool]]:
    if isinstance(value, str):
        yield path, value, False
    elif isinstance(value, dict):
        for key, sub in value.items():
            if isinstance(key, str):
                yield path + (key,), key, True
            yield from _strings(sub, path + (key,))
    elif isinstance(value, list):
        for i, sub in enumerate(value):
            yield from _strings(sub, path + (i,))


def _origin_lookup(doc: dict[str, Any]):
    resources_ = doc.get("resources")

    def origin_of(path: Path) -> dict[str, Any] | None:
        if (
            len(path) >= 2
            and path[0] == "resources"
            and isinstance(path[1], int)
            and isinstance(resources_, list)
            and path[1] < len(resources_)
            and isinstance(resources_[path[1]], dict)
        ):
            origin = resources_[path[1]].get("origin")
            return origin if isinstance(origin, dict) else None
        return None

    return origin_of


# --------------------------------------------------------------------------- graph


def _graph(doc: dict[str, Any]) -> list[Diagnostic]:
    nodes: list[dict[str, Any]] = doc["resources"]
    stack: str = doc["stack"]
    backends: dict[str, Any] = doc["backends"]
    diags: list[Diagnostic] = []

    index: dict[str, int] = {}
    for i, node in enumerate(nodes):
        addr = node["address"]
        if addr in index:
            first = nodes[index[addr]]
            diags.append(
                Diagnostic(
                    "ir.duplicate_address",
                    f"address {addr!r} is declared twice",
                    ("resources", i, "address"),
                    node.get("origin"),
                    (first.get("origin"),),
                )
            )
        else:
            index[addr] = i

    addresses = [n["address"] for n in nodes]
    if addresses != sorted(addresses):
        diags.append(
            Diagnostic("ir.unsorted_resources", "resources must be sorted by address", ("resources",))
        )

    diags += _backends(nodes, backends)
    diags += _references(doc, nodes, index)
    diags += _cycles(nodes, index)
    diags += _aliases(nodes, index, stack)
    diags += _moved_out(doc, index, stack)
    diags += _secret_refs(doc, backends)
    return diags


def _backends(nodes, backends) -> list[Diagnostic]:
    diags = []
    for i, node in enumerate(nodes):
        backend_id = node["backend"]
        if backend_id not in backends:
            diags.append(
                Diagnostic(
                    "ir.backend_unknown",
                    f"backend {backend_id!r} is not declared in backends",
                    ("resources", i, "backend"),
                    node.get("origin"),
                )
            )
            continue
        namespace = node["type"].split(":", 1)[0]
        kind = backends[backend_id]["kind"]
        if kind != namespace:
            diags.append(
                Diagnostic(
                    "ir.backend_kind_mismatch",
                    f"type namespace {namespace!r} does not match backend kind {kind!r}",
                    ("resources", i, "backend"),
                    node.get("origin"),
                )
            )
    return diags


def _refs(value: Any, path: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Every ``ref`` inside a Value (``lit`` contents are literal, skipped)."""
    if isinstance(value, dict):
        tag = value.get("$t")
        if tag == "ref":
            yield path, value
            return
        if tag == "lit":
            return
        for key, sub in value.items():
            yield from _refs(sub, path + (key,))
    elif isinstance(value, list):
        for i, sub in enumerate(value):
            yield from _refs(sub, path + (i,))


def _node_refs(node: dict[str, Any], i: int) -> Iterator[tuple[Path, dict[str, Any]]]:
    yield from _refs(node.get("properties", {}), ("resources", i, "properties"))
    lifecycle = node.get("lifecycle", {})
    yield from _refs(lifecycle.get("replace_on", []), ("resources", i, "lifecycle", "replace_on"))


def _references(doc, nodes, index) -> list[Diagnostic]:
    diags = []
    for i, node in enumerate(nodes):
        for path, ref in _node_refs(node, i):
            if ref["address"] not in index:
                diags.append(
                    Diagnostic(
                        "ir.ref_unknown_address",
                        f"ref to {ref['address']!r}, which is not in this IR",
                        path,
                        node.get("origin"),
                    )
                )
        for j, target in enumerate(node.get("lifecycle", {}).get("depends_on", [])):
            path = ("resources", i, "lifecycle", "depends_on", j)
            if target == node["address"]:
                diags.append(
                    Diagnostic("ir.depends_on_self", "a node cannot depend on itself", path, node.get("origin"))
                )
            elif target not in index:
                diags.append(
                    Diagnostic(
                        "ir.depends_on_unknown_address",
                        f"depends_on {target!r}, which is not in this IR",
                        path,
                        node.get("origin"),
                    )
                )
    for path, ref in _refs(doc.get("outputs", {}), ("outputs",)):
        if ref["address"] not in index:
            diags.append(
                Diagnostic("ir.ref_unknown_address", f"output refers to {ref['address']!r}, not in this IR", path)
            )
    for k, read in enumerate(doc.get("known_reads", [])):
        if read["address"] not in index:
            diags.append(
                Diagnostic(
                    "ir.ref_unknown_address",
                    f"known_reads entry for {read['address']!r}, not in this IR",
                    ("known_reads", k, "address"),
                )
            )
    return diags


def _cycles(nodes, index) -> list[Diagnostic]:
    """Cycles through refs (CEL env included) and depends_on. A node referring
    to its own attributes is not a cycle at this layer: whether the value is
    derivable or needs a later composite step is the planner's call."""
    edges: dict[int, set[int]] = {i: set() for i in range(len(nodes))}
    for i, node in enumerate(nodes):
        targets = [ref["address"] for _, ref in _node_refs(node, i)]
        targets += node.get("lifecycle", {}).get("depends_on", [])
        for target in targets:
            j = index.get(target)
            if j is not None and j != i:
                edges[i].add(j)

    diags = []
    for component in _strongly_connected(edges):
        if len(component) < 2:
            continue
        cycle = _cycle_in(component, edges)
        names = [nodes[i]["address"] for i in cycle]
        first = cycle[0]
        diags.append(
            Diagnostic(
                "ir.cycle",
                "dependency cycle: " + " -> ".join(names + [names[0]]),
                ("resources", first),
                nodes[first].get("origin"),
                tuple(nodes[i].get("origin") for i in cycle[1:]),
            )
        )
    return diags


def _strongly_connected(edges: dict[int, set[int]]) -> list[list[int]]:
    """Tarjan's algorithm, iterative (deep graphs must not hit the recursion limit)."""
    counter = 0
    indices: dict[int, int] = {}
    low: dict[int, int] = {}
    on_stack: set[int] = set()
    stack: list[int] = []
    result: list[list[int]] = []
    for root in sorted(edges):
        if root in indices:
            continue
        work = [(root, iter(sorted(edges[root])))]
        indices[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in indices:
                    indices[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(sorted(edges[w]))))
                    advanced = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], indices[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
            if low[v] == indices[v]:
                component = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    component.append(w)
                    if w == v:
                        break
                result.append(sorted(component))
    return sorted(result)


def _cycle_in(component: list[int], edges: dict[int, set[int]]) -> list[int]:
    """One simple cycle through the smallest node of a strongly connected component."""
    members = set(component)
    start = component[0]
    parents: dict[int, int] = {}
    frontier = [start]
    seen = {start}
    while frontier:
        nxt = []
        for v in frontier:
            for w in sorted(edges[v] & members):
                if w == start:
                    path = [v]
                    while path[-1] != start:
                        path.append(parents[path[-1]])
                    return list(reversed(path))
                if w not in seen:
                    seen.add(w)
                    parents[w] = v
                    nxt.append(w)
        frontier = nxt
    return component  # unreachable for a real SCC


def _aliases(nodes, index, stack) -> list[Diagnostic]:
    diags = []
    claims: dict[tuple[str, str], int] = {}
    for i, node in enumerate(nodes):
        for j, alias in enumerate(node.get("aliases", [])):
            path = ("resources", i, "aliases", j)
            alias_stack = alias.get("stack", stack)
            key = (alias_stack, alias["address"])
            if alias_stack == stack and alias["address"] in index:
                diags.append(
                    Diagnostic(
                        "ir.alias_is_live_address",
                        f"alias {alias['address']!r} is a live address of this IR",
                        path,
                        node.get("origin"),
                    )
                )
            if key in claims and claims[key] != i:
                other = nodes[claims[key]]
                diags.append(
                    Diagnostic(
                        "ir.alias_claimed_twice",
                        f"alias {key[0]}/{key[1]} is also claimed by {other['address']!r}",
                        path,
                        node.get("origin"),
                        (other.get("origin"),),
                    )
                )
            else:
                claims.setdefault(key, i)
    return diags


def _moved_out(doc, index, stack) -> list[Diagnostic]:
    diags = []
    for k, entry in enumerate(doc.get("moved_out", [])):
        if entry["address"] in index:
            diags.append(
                Diagnostic(
                    "ir.moved_out_is_node",
                    f"{entry['address']!r} is declared moved out and is still a node",
                    ("moved_out", k, "address"),
                )
            )
        if entry["to_stack"] == stack:
            diags.append(
                Diagnostic(
                    "ir.moved_out_same_stack",
                    "moved_out.to_stack must differ from the IR's stack",
                    ("moved_out", k, "to_stack"),
                )
            )
    return diags


def _secret_refs(doc, backends) -> list[Diagnostic]:
    """Store secret refs (``ssm:``/``secretsmanager:``) must resolve to one
    backend: the one named before ``@`` (any backend of this IR: whether its
    provider serves the scheme is its ``Describe.capabilities.sink_schemes``,
    checked at apply), else the only aws backend, else ``aws.default``
    (01-ir.md, "Secret refs")."""
    aws = sorted(b for b, spec in backends.items() if spec["kind"] == "aws")
    diags = []
    for path, ref in _secret_strings(doc):
        match = _STORE_REF.match(ref)
        if not match:
            continue
        named = match[2]
        if named is not None:
            if named not in backends:
                diags.append(
                    Diagnostic(
                        "ir.secret_backend_unknown",
                        f"secret ref names backend {named!r}, which is not a backend of this IR",
                        path,
                    )
                )
        elif not aws:
            diags.append(
                Diagnostic("ir.secret_backend_missing", "store secret ref but no aws backend in this IR", path)
            )
        elif len(aws) > 1 and "aws.default" not in aws:
            diags.append(
                Diagnostic(
                    "ir.secret_backend_ambiguous",
                    "several aws backends and no aws.default: name the backend (ssm:<backend>@/path)",
                    path,
                )
            )
    return diags


def _secret_strings(doc) -> Iterator[tuple[Path, str]]:
    def walk(value: Any, path: Path) -> Iterator[tuple[Path, str]]:
        if isinstance(value, dict):
            if value.get("$t") == "secret" and isinstance(value.get("ref"), str):
                yield path + ("ref",), value["ref"]
                return
            if value.get("$t") == "lit":
                return
            for key, sub in value.items():
                yield from walk(sub, path + (key,))
        elif isinstance(value, list):
            for i, sub in enumerate(value):
                yield from walk(sub, path + (i,))

    for i, node in enumerate(doc["resources"]):
        yield from walk(node.get("properties", {}), ("resources", i, "properties"))
        for attr, uri in node.get("sinks", {}).items():
            yield ("resources", i, "sinks", attr), uri
    yield from walk(doc.get("outputs", {}), ("outputs",))
