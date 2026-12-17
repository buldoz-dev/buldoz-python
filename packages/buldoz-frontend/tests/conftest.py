"""A small registry bundle and a ``run(src)`` helper for synth-level tests."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest
from frontend_support import CONFIG, _bucket, entry

from buldoz_core.registry import write_bundle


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
