"""The provider surfaces load registry entries on first use (a provider of
thousands of types starts in the time it takes to read its index), and tag
property values work in both registry formats."""

from __future__ import annotations

from pathlib import Path

import pytest

from buldoz_provider.plain import Provider
from buldoz_provider.registry import Registry
from buldoz_provider.tags import tag_map, tags_in_format, tags_list

# the engine's fake registry bundle, vendored (vendor/SOURCES.json)
REGISTRY = Path(__file__).resolve().parents[3] / "vendor" / "buldoz" / "docs" / "specs" / "m0" / "fake-registry"


class _Plain(Provider):
    identity_data_source = "fake_caller_identity"


def test_registry_and_plain_surface_read_entries_on_first_use():
    registry = Registry(REGISTRY)
    plain = _Plain(registry)
    assert registry.bundle._entries == {}  # noqa: SLF001 - nothing read but the index
    assert "fake:Tagged" in registry.types and len(registry.types) == len(registry.bundle.types())
    assert registry.get("fake:Tagged").primary == ["Id"]
    assert set(registry.bundle._entries) == {"fake:Tagged"}  # noqa: SLF001
    assert plain._spec("fake_tagged").name == "fake:Tagged"  # noqa: SLF001
    assert plain._resource_types["fake_tagged"] is plain._resource_types["fake_tagged"]  # noqa: SLF001 - cached
    assert plain._resource_types.get("fake_nope") is None  # noqa: SLF001
    with pytest.raises(KeyError):
        registry.get("fake:Nope")
    assert registry.children_of("fake:Parent") == [("fake:Rule", "ParentId")]


def test_entry_validator_is_built_on_first_use():
    """A plain provider process (one per backend and phase) never validates:
    ``jsonschema`` stays out of its start."""
    spec = Registry(REGISTRY).get("fake:Tagged")
    assert spec._validator is None  # noqa: SLF001
    assert spec.validator is spec.validator
    assert not spec.validator.is_valid({"Size": "not a number"}) and spec.validator.is_valid({"Size": 2})


def test_tag_values_in_both_formats():
    assert tag_map([{"Key": "a", "Value": "1"}]) == tag_map({"a": "1"}) == {"a": "1"}
    assert tag_map(None) == {}
    assert tags_in_format({"b": "2", "a": "1"}, "map") == {"a": "1", "b": "2"}
    assert tags_in_format({"a": "1"}, "list_kv") == tags_list({"a": "1"}) == [{"Key": "a", "Value": "1"}]


def test_plain_schema_union_types_are_dynamic():
    """CloudFormation schemas have properties typed ``["string", "object"]``: dynamic in tfplugin6."""
    import dataclasses

    from buldoz_provider.plain import tf_schema

    spec = Registry(REGISTRY).get("fake:Tagged")
    schema = {**spec.entry["schema"], "properties": {**spec.entry["schema"]["properties"],
                                                     "Union": {"type": ["string", "object"]}}}
    union = dataclasses.replace(spec, entry={**spec.entry, "schema": schema})
    attributes = {a.name: a.type for a in tf_schema(union).block.attributes}
    assert attributes["Union"] == b'"dynamic"' and attributes["Id"] == b'"string"'
