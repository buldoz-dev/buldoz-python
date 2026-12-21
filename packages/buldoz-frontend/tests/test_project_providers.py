"""Front-end classes from a project provider's bundle (19 § Types and the
registry, PP1): an ordinary bundle whose hello entry is marked ``project``
builds classes like any namespace, and a type used without a declared
provider emits the backend ``{"kind": <ns>, "config": {}}``."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from buldoz_core.registry import write_bundle

WEBHOOK = {
    "entry_version": "0.1",
    "type": "hooks:Webhook",
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"url": {"type": "string"}, "hook_id": {"type": "string"}},
        "required": ["url"],
    },
    "identity": {"primary": [["hook_id"]], "location": "global", "assigned": "provider"},
    "ownership": {"strategy": "state_only", "idempotency": "none"},
    "observe": {"bulk": False, "selectors": ["by_ids"]},
    "names": {"/url": "url", "/hook_id": "hook_id"},
    "read_only": [["hook_id"]],
}


@pytest.fixture
def project_bundle(tmp_path: Path) -> Path:
    write_bundle(tmp_path / "hooks-bundle", ns="hooks", version="sha256:" + "0" * 64, entries=[WEBHOOK])
    return tmp_path / "hooks-bundle"


def synth_hooks(tmp_path: Path, project_bundle: Path, src: str, **kwargs: Any) -> dict[str, Any]:
    from buldoz.testing import synth

    path = tmp_path / "main.py"
    path.write_text("from buldoz.providers import hooks\n" + textwrap.dedent(src), "utf-8")
    return synth(path, registries={"hooks": project_bundle}, **kwargs)


def test_project_namespace_emits_the_default_backend(tmp_path, project_bundle):
    ir = synth_hooks(tmp_path, project_bundle, 'hooks.Webhook("deploy", url="https://hooks.internal/x")\n',
                     project_namespaces=["hooks"])
    assert ir["backends"] == {"hooks.default": {"kind": "hooks", "config": {}}}  # 19: {} exactly
    (node,) = ir["resources"]
    assert node["type"] == "hooks:Webhook"
    assert node["backend"] == "hooks.default"
    assert node["properties"] == {"url": "https://hooks.internal/x"}
    assert ir["registries"]["hooks"].startswith("sha256:")


def test_a_declared_provider_still_wins(tmp_path, project_bundle):
    ir = synth_hooks(
        tmp_path, project_bundle,
        'mine = hooks.Provider("mine")\nhooks.Webhook("deploy", url="u")\n',
        project_namespaces=["hooks"],
    )
    assert list(ir["backends"]) == ["hooks.mine"]
    assert ir["backends"]["hooks.mine"]["config"] == {}  # no partition default for a project ns


def test_without_the_project_mark_the_namespace_still_needs_a_provider(tmp_path, project_bundle):
    from buldoz._program import BuldozError

    with pytest.raises(BuldozError) as exc:
        synth_hooks(tmp_path, project_bundle, 'hooks.Webhook("deploy", url="u")\n')
    assert exc.value.code == "fe.no_provider"
