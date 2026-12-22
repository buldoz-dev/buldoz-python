"""The JSON schemas buldoz-core ships load and are valid Draft 2020-12.

They are copies of buldoz's canonical schemas (docs/specs/m0/*.schema.json,
copied by scripts/sync_contracts.py); buldoz checks the copies match its
sources, so this repository only checks that what it ships is usable."""

import json
from importlib import resources

import pytest
from jsonschema import Draft202012Validator


@pytest.mark.parametrize("name", ["ir.schema.json", "registry-entry.schema.json", "plan.schema.json",
                                  "permissions.schema.json", "tfmap.schema.json", "tf-address-map.schema.json"])
def test_packaged_schema_loads_and_is_valid(name):
    schema = json.loads(resources.files("buldoz_core").joinpath("schemas", name).read_bytes())
    Draft202012Validator.check_schema(schema)
    assert schema["$id"].startswith("https://buldoz.dev/schemas/")
