"""Registry bundles (docs/specs/m0/11-registry-format.md § Build output).

A bundle is a directory::

    manifest.json            ns, version, root, files {path: hash}, layers, engine
    index.json               {type or function ref: entry hash}, stored as its JCS bytes
    types/<hex>.json         one compiled entry per type, stored as its JCS bytes
    functions/<hex>.json     one compiled entry per function (20), stored as its JCS bytes
    normalizers/vectors.json test vectors of every referenced normalizer
    provenance.json          where each field came from
    tfmap.json               the Terraform map (11 § Terraform map), when the provider publishes one

``Bundle.open`` reads only ``manifest.json`` and ``index.json`` and checks
that the root hash is the hash of the index (and, if given, the root pinned
by the IR / lock file). Type entries are read on first use, checked against
their index hash and validated against registry-entry.schema.json, then
cached: startup cost grows with the types a program uses, not with the size
of the provider (RG-03).

``write_bundle`` produces a bundle from already-compiled entries,
deterministically. Merging layers into entries (overrides, provenance) is
the registry build tool of build-order step 16.

Function refs (``<ns>::<name>``, 20 § Function entry) share the index with
type refs (``<ns>:<name>``, even ``aws:AWS::S3::Bucket``): ``types()`` lists
the types only, ``functions()`` the functions (``is_function_ref``).
``function_entry()`` reads a function entry like ``entry()`` reads a type:
on first use, hash-checked, validated against function-entry.schema.json
and the schema's semantic rules (``function_rules``), then cached.

``Bundle.tfmap()`` reads the bundle's Terraform map (``tfmap.json``, listed
in ``manifest.files`` and outside the root, 11 § Terraform map): what
``bdz convert`` and ``bdz import terraform`` know of the Terraform types the
provider's native types replace. Never read by synth, plan or apply.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import schema
from .diagnostics import Diagnostic, ValidationFailed
from .hashing import digest, digest_bytes, is_hash
from .jcs import canonicalize

__all__ = ["TFMAP_VERSION", "Bundle", "RegistryError", "TfMap", "function_entry_schema", "function_rules",
           "is_function_ref", "registry_entry_schema", "write_bundle"]

MANIFEST_VERSION = 1
TFMAP_VERSION = 1  # the transform vocabulary this loader knows (tfmap.schema.json)
_TFMAP_KINDS = ("types", "data_sources")


def is_function_ref(key: str) -> bool:
    """A bundle index key naming a function (``<ns>::<name>``), not a type
    (``<ns>:<name>``: ``aws:AWS::S3::Bucket`` is a type)."""
    return key.partition(":")[2].startswith(":")


class RegistryError(ValidationFailed):
    """A bundle that cannot be trusted or used; carries diagnostics with codes:

    registry.manifest_invalid    manifest.json missing or malformed
    registry.root_mismatch       root != hash(index), or != the pinned root
    registry.index_invalid       index.json malformed or not stored as JCS bytes
    registry.unknown_type        the type is not in the index
    registry.unknown_function    the function ref is not in the index (20)
    registry.entry_missing       types/<hex>.json absent
    registry.entry_hash_mismatch entry content does not match its index hash
    registry.entry_invalid       entry fails registry-entry.schema.json
    registry.entry_type_mismatch entry's "type" differs from its index key
    registry.file_hash_mismatch  a side file differs from manifest.files
    registry.tfmap_invalid       tfmap.json fails tfmap.schema.json (a version this loader knows),
                                 or has no usable header
    """

    @classmethod
    def one(cls, code: str, message: str, path: tuple = ()) -> RegistryError:
        return cls([Diagnostic(code, message, path)])


@dataclass(frozen=True)
class TfMap:
    """A bundle's Terraform map (tfmap.schema.json). ``types`` and
    ``data_sources``: Terraform type → entry. ``unusable``: entries of a
    map newer than this loader (``tfmap_version`` > ``TFMAP_VERSION``) that
    fail the vocabulary it knows, ``"<kind>.<tf type>"`` → why; a converter
    treats them as absent (plain path), never guesses."""

    provider: str
    tfmap_version: int
    types: dict[str, dict[str, Any]]
    data_sources: dict[str, dict[str, Any]]
    unusable: dict[str, str] = field(default_factory=dict)
    # provider level: how a resource's own attribute names its account
    # ({attr, format}, bdz import terraform), None when the map has none
    account_from: dict[str, Any] | None = None


def registry_entry_schema() -> dict[str, Any]:
    """Packaged copy of docs/specs/m0/registry-entry.schema.json (kept identical by a test)."""
    return schema.packaged_schema("registry-entry.schema.json")


def _entry_validator() -> schema.Validator:
    return schema.validator("registry-entry")


def function_entry_schema() -> dict[str, Any]:
    """Packaged copy of docs/specs/m0/function-entry.schema.json (vendor/SOURCES.json)."""
    return schema.packaged_schema("function-entry.schema.json")


BUILTIN_FUNCTIONS_NS = "buldoz"  # its refs, and only its, carry @<v> (20 § Reference grammar, decided 12-21)
_FN_REF = re.compile(r"^(?P<ns>[a-z][a-z0-9]{0,15})::(?P<name>[a-z][a-z0-9_]*)(?:@(?P<version>[0-9]+))?$")


def function_rules(entry: Mapping[str, Any], *, ns: str | None = None) -> list[Diagnostic]:
    """The semantic rules of function-entry.schema.json a schema cannot check,
    on an entry that validates against it (the engine's rules, 20 § Function
    entry): at most the last parameter is variadic, parameter names are
    unique, ``@<v>`` on built-in (``buldoz::``) refs only and on all of them,
    and the ref is in namespace ``ns`` when given."""
    ref = entry["function"]
    match = _FN_REF.match(ref)
    if match is None:
        return [Diagnostic("registry.entry_invalid", f"{ref!r} is not a function ref <ns>::<name>[@<v>]", ("function",))]
    out: list[Diagnostic] = []
    params = entry.get("params") or []
    for i, param in enumerate(params[:-1]):
        if param.get("variadic"):
            out.append(Diagnostic("registry.entry_invalid",
                                  f"{ref}: parameter {param['name']!r} is variadic but not the last",
                                  ("params", i, "variadic")))
    seen: set[str] = set()
    for i, param in enumerate(params):
        if param["name"] in seen:
            out.append(Diagnostic("registry.entry_invalid", f"{ref}: two parameters named {param['name']!r}",
                                  ("params", i, "name")))
        seen.add(param["name"])
    builtin = match["ns"] == BUILTIN_FUNCTIONS_NS
    if builtin and match["version"] is None:
        out.append(Diagnostic("registry.entry_invalid",
                              f"{ref}: a built-in function carries its version (<name>@<v>)", ("function",)))
    elif not builtin and match["version"] is not None:
        out.append(Diagnostic("registry.entry_invalid",
                              f"{ref}: only built-in ({BUILTIN_FUNCTIONS_NS}::) functions carry a version",
                              ("function",)))
    if ns is not None and match["ns"] != ns:
        out.append(Diagnostic("registry.entry_invalid", f"{ref} is not in namespace {ns!r}", ("function",)))
    return out


def _hex(entry_hash: str) -> str:
    return entry_hash.split(":", 1)[1]


@dataclass
class Bundle:
    """An opened, root-verified bundle. Entries load lazily."""

    path: Path
    manifest: dict[str, Any]
    index: dict[str, str]
    _entries: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    _functions: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    # Test hook: called with every file path the bundle reads (RG-03 counts reads).
    on_read: Callable[[Path], None] | None = field(default=None, repr=False)

    # ------------------------------------------------------------------ opening

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
        expected_root: str | None = None,
        on_read: Callable[[Path], None] | None = None,
    ) -> Bundle:
        path = Path(path)

        def read(name: str) -> bytes:
            file = path / name
            if on_read:
                on_read(file)
            return file.read_bytes()

        try:
            manifest = json.loads(read("manifest.json"))
        except (OSError, ValueError) as exc:
            raise RegistryError.one("registry.manifest_invalid", f"{path}/manifest.json: {exc}") from None
        for key in ("ns", "version", "root"):
            if not isinstance(manifest.get(key), str):
                raise RegistryError.one("registry.manifest_invalid", f"manifest.json lacks {key!r}", (key,))

        try:
            raw_index = read("index.json")
            index = json.loads(raw_index)
        except (OSError, ValueError) as exc:
            raise RegistryError.one("registry.index_invalid", f"{path}/index.json: {exc}") from None
        if not isinstance(index, dict) or not all(isinstance(v, str) for v in index.values()):
            raise RegistryError.one("registry.index_invalid", "index.json must map type names to entry hashes")
        for type_name, entry_hash in index.items():
            if not is_hash(entry_hash):  # it names a file: never a path, never without its "sha256:"
                raise RegistryError.one(
                    "registry.index_invalid", f"index.json: {type_name!r} has no sha256:<hex> entry hash", (type_name,)
                )
        canonical = raw_index.rstrip(b"\n")
        if canonicalize(index) != canonical:
            raise RegistryError.one("registry.index_invalid", "index.json is not stored as its JCS bytes")

        root = digest_bytes(canonical)  # = digest(index): the bytes are its JCS
        if manifest["root"] != root:
            raise RegistryError.one(
                "registry.root_mismatch", f"manifest root {manifest['root']} != hash of index {root}", ("root",)
            )
        if expected_root is not None and expected_root != root:
            raise RegistryError.one(
                "registry.root_mismatch", f"bundle root {root} != pinned root {expected_root}", ("root",)
            )
        return cls(path, manifest, index, on_read=on_read)

    # ------------------------------------------------------------------ accessors

    @property
    def ns(self) -> str:
        return self.manifest["ns"]

    @property
    def version(self) -> str:
        return self.manifest["version"]

    @property
    def root(self) -> str:
        return self.manifest["root"]

    def types(self) -> list[str]:
        """The type refs of the index, sorted (function refs left out, 11 § Build output)."""
        return sorted(k for k in self.index if not is_function_ref(k))

    def functions(self) -> list[str]:
        """The function refs of the index, sorted (20 § Function entry)."""
        return sorted(k for k in self.index if is_function_ref(k))

    def function_entry(self, ref: str) -> dict[str, Any]:
        """The compiled entry of function ``ref`` (``functions/<hex>.json``,
        20 § Function entry), read on first use: its hash checked against the
        index, validated against function-entry.schema.json and
        ``function_rules`` (20 FN4, decided 12-23), then cached."""
        cached = self._functions.get(ref)
        if cached is not None:
            return cached
        expected = self.index.get(ref)
        if expected is None or not is_function_ref(ref):
            raise RegistryError.one("registry.unknown_function",
                                    f"{ref!r} is not a function in registry {self.ns}@{self.version}")
        file = self.path / "functions" / f"{_hex(expected)}.json"
        try:
            if self.on_read:
                self.on_read(file)
            raw = file.read_bytes()
        except FileNotFoundError:
            raise RegistryError.one("registry.entry_missing", f"{file} is missing") from None
        try:
            entry = json.loads(raw)
        except ValueError as exc:
            raise RegistryError.one("registry.entry_hash_mismatch", f"{ref}: {file} is not JSON ({exc})") from None
        if digest_bytes(raw) != expected and digest(entry) != expected:
            raise RegistryError.one("registry.entry_hash_mismatch", f"{ref}: entry hash {digest(entry)} != index {expected}")
        errors = sorted(schema.validator("function-entry").iter_errors(entry),
                        key=lambda e: [str(p) for p in e.absolute_path])
        if errors:
            raise RegistryError([Diagnostic("registry.entry_invalid", f"{ref}: {e.message}", tuple(e.absolute_path))
                                 for e in errors])
        if entry["function"] != ref:
            raise RegistryError.one("registry.entry_type_mismatch",
                                    f"index key {ref!r} but entry function {entry['function']!r}")
        broken = function_rules(entry, ns=self.ns)
        if broken:
            raise RegistryError(broken)
        self._functions[ref] = entry
        return entry

    def tfmap(self) -> TfMap | None:
        """The Terraform map, or None when the manifest lists no ``tfmap.json``.
        Hash-checked against ``manifest.files``; a map of a version this
        loader knows is validated whole, a newer one entry by entry (11 §
        Terraform map: an entry that fails is unusable, the rest is read)."""
        if "tfmap.json" not in self.manifest.get("files", {}):
            return None
        doc = self.side_file("tfmap.json")
        version = doc.get("tfmap_version") if isinstance(doc, dict) else None
        provider = doc.get("provider") if isinstance(doc, dict) else None
        if not isinstance(version, int) or isinstance(version, bool) or version < 1 or not isinstance(provider, str):
            raise RegistryError.one("registry.tfmap_invalid", "tfmap.json: no tfmap_version ≥ 1 and provider")
        validator = schema.validator("tfmap")
        if version <= TFMAP_VERSION:
            problems = list(validator.iter_errors(doc))
            if problems:
                raise RegistryError([Diagnostic("registry.tfmap_invalid", f"tfmap.json: {e.message}",
                                                tuple(e.absolute_path)) for e in problems])
            return TfMap(provider, version, doc.get("types", {}), doc.get("data_sources", {}),
                         account_from=doc.get("account_from"))
        neutral = {"tfmap_version": TFMAP_VERSION, "provider": provider, "types": {}}
        usable: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in _TFMAP_KINDS}
        unusable: dict[str, str] = {}
        for kind in _TFMAP_KINDS:
            entries = doc.get(kind) or {}
            if not isinstance(entries, dict):
                raise RegistryError.one("registry.tfmap_invalid", f"tfmap.json: {kind} is not an object", (kind,))
            for name, entry in entries.items():
                problems = list(validator.iter_errors({**neutral, kind: {name: entry}}))
                if problems:
                    unusable[f"{kind}.{name}"] = problems[0].message
                else:
                    usable[kind][name] = entry
        account_from = doc.get("account_from")
        if account_from is not None and list(validator.iter_errors({**neutral, "account_from": account_from})):
            unusable["account_from"] = "fails the vocabulary this loader knows"
            account_from = None
        return TfMap(provider, version, usable["types"], usable["data_sources"], unusable, account_from)

    def __contains__(self, type_name: str) -> bool:
        return type_name in self.index

    def entry(self, type_name: str) -> dict[str, Any]:
        """The compiled entry of ``type_name``, verified on first access."""
        cached = self._entries.get(type_name)
        if cached is not None:
            return cached
        expected = self.index.get(type_name)
        if expected is None:
            raise RegistryError.one(
                "registry.unknown_type", f"{type_name!r} is not in registry {self.ns}@{self.version}"
            )
        file = self.path / "types" / f"{_hex(expected)}.json"
        try:
            if self.on_read:
                self.on_read(file)
            raw = file.read_bytes()
        except FileNotFoundError:
            raise RegistryError.one("registry.entry_missing", f"{file} is missing") from None
        try:
            entry = json.loads(raw)
        except ValueError as exc:  # UnicodeDecodeError included
            raise RegistryError.one("registry.entry_hash_mismatch", f"{type_name}: {file} is not JSON ({exc})") from None
        # Entries are stored as their JCS bytes, so hashing the bytes is
        # enough: equal to the index hash, they are the bytes that were hashed
        # into it (content addressing). An entry stored otherwise (pretty-
        # printed, trailing newline) is still checked by the hash of its value.
        if digest_bytes(raw) != expected:
            actual = digest(entry)
            if actual != expected:
                raise RegistryError.one(
                    "registry.entry_hash_mismatch", f"{type_name}: entry hash {actual} != index {expected}"
                )
        errors = sorted(_entry_validator().iter_errors(entry), key=lambda e: list(e.absolute_path))
        if errors:
            raise RegistryError(
                [Diagnostic("registry.entry_invalid", f"{type_name}: {e.message}", tuple(e.absolute_path)) for e in errors]
            )
        if entry.get("type") != type_name:
            raise RegistryError.one(
                "registry.entry_type_mismatch", f"index key {type_name!r} but entry type {entry.get('type')!r}"
            )
        self._entries[type_name] = entry
        return entry

    def side_file(self, relpath: str) -> Any:
        """A side file (normalizer vectors, provenance), checked against manifest.files."""
        expected = self.manifest.get("files", {}).get(relpath)
        file = self.path / relpath
        if self.on_read:
            self.on_read(file)
        try:
            data = file.read_bytes()
            value = json.loads(data)
        except (OSError, ValueError) as exc:
            raise RegistryError.one("registry.file_hash_mismatch", f"{relpath}: {exc}") from None
        if expected is not None and expected != digest_bytes(data) and expected != digest(value):
            raise RegistryError.one("registry.file_hash_mismatch", f"{relpath} does not match manifest.files")
        return value


def write_bundle(
    out_dir: str | Path,
    *,
    ns: str,
    version: str,
    entries: Iterable[Mapping[str, Any]],
    vectors: Mapping[str, Any] | None = None,
    provenance: Mapping[str, Any] | None = None,
    layers: list[dict[str, Any]] | None = None,
) -> str:
    """Write a bundle of compiled ``entries``; return its root hash.

    Deterministic: the same entries always give byte-identical files and the
    same root (RG-01). Entries are validated against the schema first."""
    out = Path(out_dir)
    (out / "types").mkdir(parents=True, exist_ok=True)
    index: dict[str, str] = {}
    for entry in entries:
        errors = list(_entry_validator().iter_errors(entry))
        if errors:
            raise RegistryError(
                [Diagnostic("registry.entry_invalid", f"{entry.get('type')}: {e.message}", tuple(e.absolute_path)) for e in errors]
            )
        type_name = entry["type"]
        if type_name in index:
            raise RegistryError.one("registry.index_invalid", f"type {type_name!r} given twice")
        data = canonicalize(entry)
        entry_hash = digest_bytes(data)
        index[type_name] = entry_hash
        (out / "types" / f"{_hex(entry_hash)}.json").write_bytes(data)
    index = dict(sorted(index.items()))
    data = canonicalize(index)
    (out / "index.json").write_bytes(data)
    root = digest_bytes(data)

    files: dict[str, str] = {}
    side = {
        "normalizers/vectors.json": vectors or {"vectors_version": 1, "normalizers": {}},
        "provenance.json": provenance or {"provenance_version": 1, "entries": {}},
    }
    for relpath, value in side.items():
        target = out / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        data = canonicalize(value)
        target.write_bytes(data)
        files[relpath] = digest_bytes(data)
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "ns": ns,
        "version": version,
        "root": root,
        "files": files,
        "layers": layers or [],
        "engine": {"registry_entry": "0.1"},
    }
    (out / "manifest.json").write_bytes(canonicalize(manifest))
    return root
