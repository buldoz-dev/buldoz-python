"""The engine's language-neutral front-end cases (12 § A8, 07 § B′), run
against this front-end: ``vendor/buldoz/conformance/fixtures/frontend-cases``
(copied from buldoz, vendor/SOURCES.json) describes each scenario and its
expected IR or error code; ``conformance/frontend/<case>/main.py`` is the
Python program for it. Runs in process with ``buldoz.testing.synth`` (no
engine, no sandbox): the engine's suite runs the same programs through its
real synth host at the commit it pins.

A case without a program fails unless it is listed in ``SKIPS`` with the
reason.
"""

from __future__ import annotations

import json
import traceback
from pathlib import Path

import pytest

from conftest import FIXTURES, ROOT, SPECS, load_json

CASES_DIR = FIXTURES / "frontend-cases"
PROGRAMS = ROOT / "conformance" / "frontend"
FAKE_BUNDLE = SPECS / "fake-registry"
# a case's `registries`: the fake bundle, and the engine's built-in one (`buldoz`, 20) shipped in buldoz
BUILTIN_BUNDLE = ROOT / "packages" / "buldoz-frontend" / "src" / "buldoz" / "_builtin_registry"
# `cmd`: the `buldoz:command` built-in's bundle (19 § bdz.Command), marked as such in hello
COMMAND_BUNDLE = CASES_DIR / "_registries" / "cmd"
REGISTRIES = {"fake": FAKE_BUNDLE, "buldoz": BUILTIN_BUNDLE, "cmd": COMMAND_BUNDLE}
CASES = sorted(p.name for p in CASES_DIR.iterdir() if (p / "case.json").is_file())

# case -> why this front-end does not run it (none for Python: the cases were written from it)
SKIPS: dict[str, str] = {}


def strip_call_origins(value):
    """A function call's ``origin`` (its call site, 20 § IR: the call node) is
    language-specific like a node's; a ``lit`` is data and keeps its keys."""
    if isinstance(value, list):
        return [strip_call_origins(v) for v in value]
    if not isinstance(value, dict) or value.get("$t") == "lit":
        return value
    return {k: strip_call_origins(v) for k, v in value.items() if not (k == "origin" and value.get("$t") == "fn")}


def semantic(ir: dict) -> dict:
    out = {k: v for k, v in ir.items() if k not in ("program", "diagnostics")}
    out["resources"] = [{k: v for k, v in n.items() if k != "origin"} for n in ir.get("resources", [])]
    return strip_call_origins(out)


def canonical(ir: dict) -> bytes:
    from buldoz_core.jcs import canonicalize

    return canonicalize(ir)


def user_origin(exc: BaseException, program: Path) -> dict | None:
    """The error's origin, else the innermost traceback frame in the program."""
    origin = getattr(exc, "origin", None)
    if origin and origin.get("file") not in (None, "<unknown>"):
        return origin
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if Path(f.filename).parent == program]
    return {"file": Path(frames[-1].filename).name, "line": frames[-1].lineno} if frames else None


def test_every_case_has_a_program_or_a_skip():
    missing = [c for c in CASES if c not in SKIPS and not (PROGRAMS / c / "main.py").is_file()]
    assert missing == []
    assert sorted(set(SKIPS) - set(CASES)) == []  # no stale skip


def test_no_program_without_a_case():
    assert sorted(p.name for p in PROGRAMS.iterdir() if p.is_dir() and p.name not in CASES
                  and p.name != "__pycache__") == []


@pytest.mark.parametrize("name", CASES)
def test_case(name):
    from buldoz import BuldozError
    from buldoz.synth import RpcError
    from buldoz.testing import synth

    if name in SKIPS:
        pytest.skip(SKIPS[name])
    case = load_json(CASES_DIR / name / "case.json")
    program = PROGRAMS / name
    hello = case["hello"]
    kwargs = {"config": hello.get("config", {}), "stack": hello["stack"], "project": hello["project"],
              "registries": {ns: REGISTRIES[ns] for ns in case.get("registries", ["fake"])},
              "answers": case.get("answers", {}),
              "previous_stacks": hello.get("previous_stacks")}
    if "cmd" in kwargs["registries"]:  # hello's marks of the cmd registry (the engine's HELLO_MARKS)
        kwargs["builtins"], kwargs["code"] = {"cmd": "command"}, {"cmd": []}
    if "lock" in case:
        kwargs["lock"] = CASES_DIR / name / case["lock"]
    expect = case["expect"]
    runs = []
    for _ in range(case.get("repeat", 1)):
        try:
            ir = synth(program / "main.py", **kwargs)
        except (BuldozError, RpcError) as exc:
            assert "error" in expect, f"{type(exc).__name__}: {exc}"
            assert exc.code == expect["error"]["code"], str(exc)
            if expect["error"].get("origin") == "entry":
                origin = user_origin(exc, program)
                assert origin is not None and origin["file"] == "main.py", (origin, str(exc))
            return
        assert "ir" in expect, f"expected {expect['error']['code']}, got an IR"
        assert semantic(ir) == load_json(CASES_DIR / name / expect["ir"])
        runs.append(canonical(ir))
    assert len(set(runs)) == 1  # repeat: byte-identical (SY-01)


def test_lookup_case_consumes_one_entry():
    """SY-10 seen from the front-end: the lock file of `lookup` holds two
    entries; the IR's lock_hash covers the consumed one only."""
    from buldoz_core.hashing import digest

    lock = load_json(CASES_DIR / "lookup" / "lock.json")
    expected = load_json(CASES_DIR / "lookup" / "expected.ir.json")
    consumed = {k: e["value"] for k, e in lock["entries"].items() if e["args"] == {"env": "dev"}}
    assert expected["lock_hash"] == digest(consumed)
    assert len(lock["entries"]) == 2 and json.dumps(lock)  # the other entry is there


def test_fn_inspect_case_consumes_the_inspected_calls_only():
    """20 § Synth-time results: the calls the program inspects are `fn:`
    entries it consumes; the call it passes on lazily (`lazy`) is not."""
    from buldoz_core.hashing import digest

    lock = load_json(CASES_DIR / "fn-inspect" / "lock.json")
    expected = load_json(CASES_DIR / "fn-inspect" / "expected.ir.json")
    unused = {"fn:buldoz::cidrhost@1": ["10.0.0.0/24", 6]}
    consumed = {k: e["value"] for k, e in lock["entries"].items() if unused.get(e["kind"]) != e["args"]["args"]}
    assert len(consumed) == 2 and expected["lock_hash"] == digest(consumed)
