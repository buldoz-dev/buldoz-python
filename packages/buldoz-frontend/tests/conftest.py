"""A small registry bundle and a ``run(src)`` helper for synth-level tests."""

from __future__ import annotations

import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from buldoz_core.registry import write_bundle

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


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    write_bundle(tmp_path / "bundle", ns="aws", version="0",
                 entries=[entry("aws:AWS::S3::Bucket", {"Name": "name", "Arn": "arn", "Secret": "secret"}, _bucket)])
    return tmp_path / "bundle"


@pytest.fixture
def run(tmp_path: Path, bundle: Path):
    """``run(src)`` synthesizes ``src`` (dedented, with ``aws``, ``buldoz`` and
    ``from buldoz import *`` imported) against the small bundle."""
    from buldoz.testing import synth

    def go(src: str, **kwargs: Any) -> dict[str, Any]:
        path = tmp_path / "main.py"
        path.write_text("from buldoz.providers import aws\nimport buldoz\nfrom buldoz import *\n"
                        + textwrap.dedent(src))
        return synth(path, config=CONFIG, registries={"aws": bundle}, **kwargs)

    return go


def node(ir: dict[str, Any], address: str) -> dict[str, Any]:
    return next(n for n in ir["resources"] if n["address"] == address)
