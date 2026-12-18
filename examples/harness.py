"""Synthesize the example programs offline (no engine, no cloud): what
``test_examples.py`` and ``scripts/examples_registry.py`` share.

Each example is synthesized with ``buldoz.testing.synth`` and the
``[config]`` of its ``buldoz.toml``; the stack a ``StackReference`` reads
gets the values in ``STACK_READS``.
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path
from typing import Any

EXAMPLES = Path(__file__).resolve().parent
# Registry bundle with only the types the examples use (scripts/examples_registry.py).
SUBSET = EXAMPLES / "_registry" / "aws"
PROGRAMS = ["minimal", "app", "stacks/network", "stacks/app"]
# What stacks/app reads from stacks/network, as the engine would answer at plan.
STACK_READS = {"network-dev": {"exports": {"vpc_id": "vpc-0a1b2c3d", "vpc_cidr": "10.20.0.0/16",
                                           "private_subnet_ids": ["subnet-0a", "subnet-0b"]}}}


def bundle_dir() -> Path:
    """``BULDOZ_AWS_BUNDLE`` (a full AWS bundle), else the examples' subset."""
    return Path(os.environ.get("BULDOZ_AWS_BUNDLE") or SUBSET)


def project(name: str) -> dict[str, Any]:
    """``buldoz.toml`` of an example, with ``stack`` formatted from its config."""
    doc = tomllib.loads((EXAMPLES / name / "buldoz.toml").read_text("utf-8"))
    config = dict(doc.get("config", {}))  # TOML values as they are, as the engine passes them
    stack = doc["project"]["stack"].format(**{k: v for k, v in config.items() if not isinstance(v, (dict, list))})
    return {"name": doc["project"]["name"], "stack": stack, "config": config,
            "entry": EXAMPLES / name / doc["project"].get("entry", "main.py")}


def synth(name: str, bundle: Path | None = None) -> dict[str, Any]:
    from buldoz.testing import synth as run

    info = project(name)
    before = set(sys.modules)
    try:
        return run(info["entry"], config=info["config"], stack=info["stack"], project=info["name"],
                   registries={"aws": bundle or bundle_dir()}, stacks=STACK_READS)
    finally:  # an example's own modules (app/network.py) must not leak into the next one
        for module in set(sys.modules) - before:
            if getattr(sys.modules[module], "__file__", "") and str(EXAMPLES) in str(sys.modules[module].__file__):
                del sys.modules[module]
