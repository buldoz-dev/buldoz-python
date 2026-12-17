"""A newer minor IR (01 README conventions): fields this reader does not know
are dropped before validation, inside tagged values too."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from buldoz_core.ir import validate_ir

FULL = Path(__file__).resolve().parents[3] / "vendor/buldoz/conformance/fixtures/ir/base/full.json"


def newer(doc):
    doc = copy.deepcopy(doc)
    doc["ir_version"] = "0.99"
    return doc


def test_unknown_fields_are_dropped_everywhere():
    doc = newer(json.loads(FULL.read_text()))
    doc["new_top"] = 1
    fn = doc["resources"][0]
    fn["new_node_field"] = {"x": 1}
    fn["properties"]["Role"]["optional"] = True  # in a ref
    queue = fn["properties"]["Environment"]["Variables"]["QUEUE"]
    queue["fmt"] = "x"  # in an interp
    next(p for p in queue["parts"] if isinstance(p, dict))["new"] = 1  # in an interp part
    fn["properties"]["Environment"]["Variables"]["DB_PASSWORD"]["version"] = 3  # in a secret
    doc["resources"][4]["properties"]["QueueName"]["why"] = "x"  # in a nonsensitive
    assert validate_ir(doc) == []


def test_user_data_and_unknown_tags_are_not_touched():
    doc = newer(json.loads(FULL.read_text()))
    props = doc["resources"][1]["properties"]
    props["Map"] = {"anything": {"deep": 1}}  # a map value: user data, kept and valid
    props["Lit"] = {"$t": "lit", "v": {"$t": "x", "extra": 1}}
    assert validate_ir(doc) == []
    props["New"] = {"$t": "newtag", "a": 1}  # a tag this reader does not know stays an error
    assert [d.code for d in validate_ir(doc)] == ["ir.schema"]


def test_same_minor_keeps_unknown_fields_an_error():
    doc = json.loads(FULL.read_text())
    doc["resources"][0]["properties"]["Role"]["optional"] = True
    assert [d.code for d in validate_ir(doc)] == ["ir.schema"]
