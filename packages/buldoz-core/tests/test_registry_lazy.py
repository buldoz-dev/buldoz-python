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
