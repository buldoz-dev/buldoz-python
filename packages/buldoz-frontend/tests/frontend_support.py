"""Registry entries and IR lookups shared by the synth-level tests (a module
of its own: ``conftest`` is ambiguous when the whole repository runs)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

CONFIG = {"aws:region": "eu-west-1", "aws:account": "123456789012"}


def entry(type_name: str, props: dict[str, str], extra: Callable[[dict[str, Any]], None] | None = None):
    """A minimal registry entry: string properties ``{registry name: snake}``."""
    schema = {"type": "object", "properties": {p: {"type": "string"} for p in props}}
    out = {
        "entry_version": "0.1", "type": type_name, "description": "t", "schema": schema,
        "identity": {"primary": [["Name"]], "location": "regional", "assigned": "derived",
                     "natural_key": [["Name"]]},
        "ownership": {"strategy": "natural_key", "idempotency": "none"},
        "observe": {"bulk": False, "selectors": ["by_ids"]},
        "names": {f"/{p}": s for p, s in props.items()},
    }
    if extra:
        extra(out)
    return out


def _bucket(e: dict[str, Any]) -> None:
    props, names = e["schema"]["properties"], e["names"]
    props["Config"] = {"type": "object", "additionalProperties": False,
                       "properties": {"InnerKey": {"type": "string"}, "Pw": {"type": "string"}}}
    names.update({"/Config": "config", "/Config/InnerKey": "inner_key", "/Config/Pw": "pw"})
    props["Env"] = {"type": "object", "additionalProperties": {"type": "string"}}
    names["/Env"] = "env"
    props["Items"] = {"type": "array", "items": {"type": "object", "properties": {"Value": {"type": "string"}}}}
    names.update({"/Items": "items", "/Items/*/Value": "value"})
    props["Tags"] = {"type": "object", "additionalProperties": {"type": "string"}}
    names["/Tags"] = "tags"
    props["Count"] = {"type": "integer"}
    names["/Count"] = "count"
    props["Any"] = {}
    names["/Any"] = "any"
    e["ownership"]["tag_property"] = ["Tags"]
    e["ownership"].update(tag_format="map", tag_on_create=True, tag_api="inline")


def node(ir: dict[str, Any], address: str) -> dict[str, Any]:
    return next(n for n in ir["resources"] if n["address"] == address)
