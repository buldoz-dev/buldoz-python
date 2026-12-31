"""A bundle's Terraform map (buldoz's 11 § Terraform map, tfmap.schema.json):
``Bundle.tfmap()`` on the vendored fake bundle (the map of the fake's plain
twin), hash-checked, validated whole at the known version and entry by
entry for a newer one; the address map's packaged validator."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from buldoz_core import canonicalize
from buldoz_core.hashing import digest_bytes
from buldoz_core.registry import TFMAP_VERSION, Bundle, RegistryError, write_bundle
from buldoz_core.schema import validator

FAKE = Path(__file__).resolve().parents[3] / "vendor" / "buldoz" / "docs" / "specs" / "m0" / "fake-registry"


def _copy_with_tfmap(tmp_path: Path, doc) -> Path:
    """The fake bundle with ``doc`` as its tfmap.json, listed in manifest.files."""
    out = tmp_path / "fake"
    shutil.copytree(FAKE, out)
    data = canonicalize(doc)
    (out / "tfmap.json").write_bytes(data)
    manifest = json.loads((out / "manifest.json").read_bytes())
    manifest["files"]["tfmap.json"] = digest_bytes(data)
    (out / "manifest.json").write_bytes(canonicalize(manifest))
    return out


def test_fake_bundle_carries_the_twins_map():
    tfmap = Bundle.open(FAKE).tfmap()
    assert tfmap.provider == "buldoz/fake" and tfmap.tfmap_version == TFMAP_VERSION == 1
    assert tfmap.types["fake_tagged"]["target"] == {"type": "fake:Tagged"}
    assert tfmap.types["fake_member"]["import"]["id"] == {"json": ["GroupId", "MemberName"]}
    assert tfmap.data_sources["fake_caller_identity"]["target"]["backend"] == {"account": "account",
                                                                               "partition": "partition"}
    assert tfmap.unusable == {}
    assert {e["target"]["type"] for e in tfmap.types.values()} == set(Bundle.open(FAKE).types())
    assert tfmap.account_from == {"attr": "Arn", "format": "arn:$partition:$service:$region:$account:$resource"}


def test_a_bundle_without_a_map(tmp_path):
    write_bundle(tmp_path / "b", ns="x", version="0", entries=[])
    assert Bundle.open(tmp_path / "b").tfmap() is None


def test_the_map_is_hash_checked_and_outside_the_root(tmp_path):
    doc = json.loads((FAKE / "tfmap.json").read_bytes())
    out = _copy_with_tfmap(tmp_path, doc)
    bundle = Bundle.open(out, expected_root=Bundle.open(FAKE).root)  # same root: tfmap.json is not covered
    assert bundle.tfmap().types == doc["types"]
    (out / "tfmap.json").write_bytes(canonicalize({**doc, "provider": "buldoz/other"}))
    with pytest.raises(RegistryError) as exc:
        Bundle.open(out).tfmap()
    assert exc.value.diagnostics[0].code == "registry.file_hash_mismatch"


def test_a_known_version_is_validated_whole(tmp_path):
    doc = json.loads((FAKE / "tfmap.json").read_bytes())
    doc["types"]["fake_tagged"]["attrs"]["Name"]["codec"] = "gzip"
    with pytest.raises(RegistryError) as exc:
        Bundle.open(_copy_with_tfmap(tmp_path, doc)).tfmap()
    assert {d.code for d in exc.value.diagnostics} == {"registry.tfmap_invalid"}
    with pytest.raises(RegistryError):
        Bundle.open(_copy_with_tfmap(tmp_path / "2", {"types": {}})).tfmap()


def test_a_newer_version_is_read_entry_by_entry(tmp_path):
    """A transform this loader does not know makes that entry unusable, not the map."""
    doc = json.loads((FAKE / "tfmap.json").read_bytes())
    doc["tfmap_version"] = TFMAP_VERSION + 1
    doc["types"]["fake_tagged"]["attrs"]["Size"] = {"path": ["Size"], "codec": "base32_string"}
    doc["data_sources"]["fake_caller_identity"]["target"]["backend"]["principal"] = "principal"
    tfmap = Bundle.open(_copy_with_tfmap(tmp_path, doc)).tfmap()
    assert tfmap.tfmap_version == TFMAP_VERSION + 1
    assert sorted(tfmap.unusable) == ["data_sources.fake_caller_identity", "types.fake_tagged"]
    assert "fake_tagged" not in tfmap.types and "fake_named" in tfmap.types
    assert tfmap.data_sources == {}
    assert tfmap.account_from == {"attr": "Arn", "format": "arn:$partition:$service:$region:$account:$resource"}
    doc["account_from"]["exclude"] = ["fake_target"]  # types that are no answer (buldoz a4dcae4)
    tfmap = Bundle.open(_copy_with_tfmap(tmp_path / "exclude", doc)).tfmap()
    assert tfmap.account_from["exclude"] == ["fake_target"] and "account_from" not in tfmap.unusable
    doc["account_from"]["pattern"] = "arn:.*"  # a key this loader does not know: the rule is unusable
    tfmap = Bundle.open(_copy_with_tfmap(tmp_path / "again", doc)).tfmap()
    assert tfmap.account_from is None and "account_from" in tfmap.unusable


def test_address_map_validator():
    doc = {"address_map_version": 1, "source": {"root": "..", "sources_hash": "sha256:" + "0" * 64},
           "stack": "demo", "entries": [
               {"tf": "fake_tagged.this[<k>]", "key": "slug",
                "nodes": [{"address": "this:<k>", "type": "fake:Tagged", "backend": "fake.default"}]},
               {"tf": "data.fake_caller_identity.current", "skip": "data source"}]}
    assert validator("tf-address-map").is_valid(doc)
    doc["state"] = {"backend": "s3", "bucket": "example-state", "key": "demo/app", "region": "eu-west-3"}
    doc["accounts"] = {"fake.default": "default_account"}
    assert validator("tf-address-map").is_valid(doc)
    doc["entries"][0]["nodes"] = []
    assert not validator("tf-address-map").is_valid(doc)
