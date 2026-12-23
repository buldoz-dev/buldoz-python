"""RG-03: opening a large bundle reads only manifest + index; type entries
are read on first use, once."""

from __future__ import annotations

import json
from pathlib import Path

from buldoz_core.registry import Bundle, write_bundle

FAKE = Path(__file__).resolve().parents[3] / "vendor" / "buldoz" / "docs" / "specs" / "m0" / "fake-registry"


def _template() -> dict:
    index = json.loads((FAKE / "index.json").read_text())
    return json.loads((FAKE / "types" / (index["fake:Opaque"].split(":", 1)[1] + ".json")).read_text())


def test_rg03_only_used_entries_are_read(tmp_path):
    template = _template()
    entries = [{**template, "type": f"fake:Generated{i:04d}"} for i in range(1300)]
    write_bundle(tmp_path, ns="fake", version="big", entries=entries)
    reads: list[Path] = []
    bundle = Bundle.open(tmp_path, on_read=reads.append)
    assert [p.name for p in reads] == ["manifest.json", "index.json"]
    assert len(bundle.types()) == 1300
    for name in ("fake:Generated0001", "fake:Generated0500", "fake:Generated1299", "fake:Generated0001"):
        bundle.entry(name)
    entry_reads = [p for p in reads if p.parent.name == "types"]
    assert len(entry_reads) == 3  # three distinct types, the repeated one is cached


def test_side_files_checked_against_manifest():
    bundle = Bundle.open(FAKE)
    vectors = bundle.side_file("normalizers/vectors.json")
    assert "normalizers" in vectors


def test_entry_bytes_hash_or_value_hash(tmp_path):
    """Entries are checked by the hash of their bytes (they are stored as JCS);
    one stored otherwise is checked by the hash of its value, as before; a
    changed value is refused either way."""
    import pytest

    from buldoz_core.registry import RegistryError

    template = _template()
    write_bundle(tmp_path, ns="fake", version="1", entries=[template])
    bundle = Bundle.open(tmp_path)
    file = tmp_path / "types" / (bundle.index[template["type"]].split(":", 1)[1] + ".json")
    assert bundle.entry(template["type"]) == template

    file.write_text(json.dumps(template, indent=2) + "\n")  # same value, other bytes
    assert Bundle.open(tmp_path).entry(template["type"]) == template

    file.write_text(json.dumps({**template, "doc": "changed"}))
    with pytest.raises(RegistryError) as excinfo:
        Bundle.open(tmp_path).entry(template["type"])
    assert [d.code for d in excinfo.value.diagnostics] == ["registry.entry_hash_mismatch"]


def _bundle_with_index(tmp_path, index: dict) -> Path:
    from buldoz_core.hashing import digest_bytes
    from buldoz_core.jcs import canonicalize

    write_bundle(tmp_path, ns="fake", version="1", entries=[_template()])
    data = canonicalize(index)
    (tmp_path / "index.json").write_bytes(data)
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    manifest["root"] = digest_bytes(data)
    (tmp_path / "manifest.json").write_bytes(canonicalize(manifest))
    return tmp_path


def test_index_hashes_must_be_hashes(tmp_path):
    """An index value names a file under types/: a value without "sha256:"
    (IndexError before) or with a path (a read outside the bundle) is refused."""
    import pytest

    from buldoz_core.registry import Bundle, RegistryError

    for bad in ("nocolon", "sha256:../../../etc/passwd", "sha256:" + "A" * 64):
        with pytest.raises(RegistryError) as excinfo:
            Bundle.open(_bundle_with_index(tmp_path, {"fake:Opaque": bad}))
        assert [d.code for d in excinfo.value.diagnostics] == ["registry.index_invalid"]


def test_unreadable_entry_and_side_file_are_registry_errors(tmp_path):
    import pytest

    from buldoz_core.registry import Bundle, RegistryError

    template = _template()
    write_bundle(tmp_path, ns="fake", version="1", entries=[template])
    bundle = Bundle.open(tmp_path)
    (tmp_path / "types" / (bundle.index[template["type"]].split(":", 1)[1] + ".json")).write_bytes(b"\xff{not json")
    with pytest.raises(RegistryError, match="not JSON"):
        bundle.entry(template["type"])
    (tmp_path / "provenance.json").write_bytes(b"{")
    with pytest.raises(RegistryError):
        bundle.side_file("provenance.json")
    with pytest.raises(RegistryError):
        bundle.side_file("missing.json")


def test_function_entries_are_read_and_hash_checked(tmp_path):
    """20 § Function entry: ``Bundle.function_entry`` (what ``bdz sdk stubs`` reads)."""
    import shutil

    import pytest

    from buldoz_core.registry import RegistryError

    bundle = Bundle.open(FAKE)
    assert bundle.functions() == ["fake::coalesce", "fake::concat", "fake::echo", "fake::parse_port", "fake::split"]
    assert "fake::split" not in bundle.types()
    entry = bundle.function_entry("fake::concat")
    assert entry["function"] == "fake::concat" and entry["params"][-1]["variadic"] is True
    with pytest.raises(RegistryError) as excinfo:
        bundle.function_entry("fake::nope")
    assert excinfo.value.diagnostics[0].code == "registry.unknown_function"
    with pytest.raises(RegistryError) as excinfo:
        bundle.function_entry("fake:Tagged")  # a type is not a function
    assert excinfo.value.diagnostics[0].code == "registry.unknown_function"

    copy = tmp_path / "fake"
    shutil.copytree(FAKE, copy)
    file = copy / "functions" / (Bundle.open(copy).index["fake::split"].split(":", 1)[1] + ".json")
    doc = json.loads(file.read_text())
    doc["summary"] = "changed"
    file.write_text(json.dumps(doc))
    with pytest.raises(RegistryError) as excinfo:
        Bundle.open(copy).function_entry("fake::split")
    assert excinfo.value.diagnostics[0].code == "registry.entry_hash_mismatch"


def test_function_entries_are_validated_against_the_schema_and_its_rules(tmp_path):
    """20 FN4 (decided 12-23): buldoz-core validates a function entry it reads
    against function-entry.schema.json and the schema's semantic rules, as the
    engine does, and reads it once."""
    import shutil

    import pytest

    from buldoz_core.hashing import digest_bytes
    from buldoz_core.jcs import canonicalize
    from buldoz_core.registry import RegistryError, function_rules

    def rewrite(ref: str, change) -> Bundle:
        """A copy of the fake bundle whose ``ref`` entry is changed, its hashes redone."""
        copy = tmp_path / f"fake-{len(list(tmp_path.iterdir()))}"
        shutil.copytree(FAKE, copy)
        index = json.loads((copy / "index.json").read_text())
        old = copy / "functions" / (index[ref].split(":", 1)[1] + ".json")
        entry = json.loads(old.read_text())
        change(entry)
        old.unlink()
        data = canonicalize(entry)
        index[ref] = digest_bytes(data)
        (copy / "functions" / (index[ref].split(":", 1)[1] + ".json")).write_bytes(data)
        (copy / "index.json").write_bytes(canonicalize(index))
        manifest = json.loads((copy / "manifest.json").read_text())
        manifest["root"] = digest_bytes(canonicalize(index))
        (copy / "manifest.json").write_bytes(canonicalize(manifest))
        return Bundle.open(copy)

    reads = []
    bundle = Bundle.open(FAKE)
    bundle.on_read = reads.append
    assert bundle.function_entry("fake::split") is bundle.function_entry("fake::split") and len(reads) == 1

    with pytest.raises(RegistryError) as excinfo:  # the schema: an unknown key
        rewrite("fake::split", lambda e: e.update(extra=1)).function_entry("fake::split")
    assert [d.code for d in excinfo.value.diagnostics] == ["registry.entry_invalid"]
    assert "extra" in excinfo.value.diagnostics[0].message

    def two_variadics(entry):
        entry["params"] = [dict(entry["params"][0], variadic=True), *entry["params"]]

    with pytest.raises(RegistryError) as excinfo:  # a rule: a variadic parameter that is not the last
        rewrite("fake::concat", two_variadics).function_entry("fake::concat")
    messages = [d.message for d in excinfo.value.diagnostics]
    assert any("variadic but not the last" in m for m in messages)
    assert any("two parameters named" in m for m in messages)

    with pytest.raises(RegistryError) as excinfo:  # the entry is another function than its index key
        rewrite("fake::split", lambda e: e.update(function="fake::other")).function_entry("fake::split")
    assert excinfo.value.diagnostics[0].code == "registry.entry_type_mismatch"

    entry = bundle.function_entry("fake::split")
    assert function_rules(entry, ns="fake") == []
    assert [d.message for d in function_rules(entry, ns="aws")] == ["fake::split is not in namespace 'aws'"]
    assert function_rules({**entry, "function": "fake::split@1"})[0].message.startswith(
        "fake::split@1: only built-in")
    assert function_rules({**entry, "function": "buldoz::split"})[0].message.startswith(
        "buldoz::split: a built-in function carries its version")
