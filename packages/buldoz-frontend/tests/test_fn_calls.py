"""Provider functions in the program (20, FN5): ``ns.fn.<name>(…)`` builds
the IR call node; inspecting a result is a lock-backed ``fn:`` lookup;
``bdz sdk stubs`` writes the ``fn`` modules. Against the fake bundle (whose
functions are ``fake::concat``, ``coalesce``, ``echo``, ``parse_port``,
``split``) and the built-in ``buldoz`` bundle shipped in this package."""

from __future__ import annotations

import ast
import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from buldoz_core.hashing import digest

ROOT = Path(__file__).resolve().parents[3]
FAKE = ROOT / "vendor" / "buldoz" / "docs" / "specs" / "m0" / "fake-registry"
BUILTIN = ROOT / "packages" / "buldoz-frontend" / "src" / "buldoz" / "_builtin_registry"
CONFIG = {"fake:region": "eu-west-3", "fake:account": "000000000001"}


def _lock(tmp_path: Path, *calls: tuple[str, list[Any], Any]) -> Path:
    entries = {f"sha256:{i:064x}": {"kind": f"fn:{ref}", "args": {"args": args}, "value": value,
                                    "resolved_at": "2026-12-21T00:00:00Z"}
               for i, (ref, args, value) in enumerate(calls)}
    path = tmp_path / "buldoz.lock"
    path.write_text(json.dumps({"lock_version": "0.1", "registries": {}, "entries": entries}))
    return path


@pytest.fixture
def run(tmp_path: Path):
    """``run(src, lock=…)``: synthesize ``src`` (``buldoz`` and ``fake`` imported)."""
    from buldoz.testing import synth

    def go(src: str, *calls: tuple[str, list[Any], Any], **kwargs: Any) -> dict[str, Any]:
        path = tmp_path / "main.py"
        path.write_text("import buldoz\nfrom buldoz.providers import fake\n" + textwrap.dedent(src))
        lock = _lock(tmp_path, *calls) if calls else None
        config = {**CONFIG, **kwargs.pop("config", {})}
        return synth(path, config=config, registries={"fake": FAKE}, lock=lock, **kwargs)

    return go


def _props(ir: dict[str, Any], address: str) -> dict[str, Any]:
    return next(n for n in ir["resources"] if n["address"] == address)["properties"]


def _error(run, src: str, *calls) -> Any:
    from buldoz import BuldozError
    from buldoz.synth.runtime import RpcError

    with pytest.raises((BuldozError, RpcError)) as excinfo:
        run(src, *calls)
    return excinfo.value


# --------------------------------------------------------------------------- the call node


def test_a_builtin_call_is_a_pinned_node_and_records_the_builtin_registry(run):
    ir = run('fake.Named("n", name="n", target=buldoz.fn.cidrsubnet("10.0.0.0/16", 8, 3))\n')
    target = _props(ir, "n")["Target"]
    assert {k: v for k, v in target.items() if k != "origin"} == {
        "$t": "fn", "fn": "buldoz::cidrsubnet@1", "args": ["10.0.0.0/16", 8, 3]}
    assert target["origin"]["file"] == "main.py" and target["origin"]["line"] == 3
    root = json.loads((BUILTIN / "manifest.json").read_text())["root"]
    assert ir["registries"]["buldoz"] == root  # resolve pins the built-in bundle like any other


def test_a_provider_call_takes_refs_and_is_variadic(run):
    ir = run('''
        web = fake.Tagged("web", name="web")
        fake.Named("hook", name="hook", target=fake.fn.concat("-", "a", web.endpoint))
        fake.Named("plain", name="plain", target=fake.fn.concat("-"))
    ''')
    target = _props(ir, "hook")["Target"]
    assert target["fn"] == "fake::concat"  # a provider function has no version
    assert target["args"] == ["-", "a", {"$t": "ref", "address": "web", "path": ["Endpoint"]}]
    assert _props(ir, "plain")["Target"]["args"] == ["-"]
    assert "buldoz" not in ir["registries"]  # no built-in called


def test_keyword_arguments_bind_by_parameter_name(run):
    ir = run('''
        fake.Named("a", name="a", target=buldoz.fn.cidrsubnet("10.0.0.0/16", netnum=3, newbits=8))
        fake.Named("b", name="b", target=buldoz.fn.cidrsubnet(prefix="10.0.0.0/16", newbits=8, netnum=3))
    ''')
    assert _props(ir, "a")["Target"]["args"] == _props(ir, "b")["Target"]["args"] == ["10.0.0.0/16", 8, 3]


def test_calls_nest_and_sit_inside_strings(run):
    ir = run('fake.Named("n", name="n", policy={"d": f"x-{buldoz.fn.sha256(buldoz.fn.jsonencode({\'a\': 1}))}"})\n')
    interp = _props(ir, "n")["Policy"]["d"]
    assert interp["$t"] == "interp" and interp["parts"][0] == "x-"
    outer = interp["parts"][1]
    assert outer["fn"] == "buldoz::sha256@1" and outer["args"][0]["fn"] == "buldoz::jsonencode@1"


@pytest.mark.parametrize("call, message", [
    ('buldoz.fn.cidrsubnet("10.0.0.0/16", 8)', "takes 3 arguments, 2 given"),
    ('buldoz.fn.cidrsubnet("10.0.0.0/16", 8, 3, 4)', "takes 3 arguments, 4 given"),
    ('buldoz.fn.cidrsubnet("10.0.0.0/16", 8, bits=3)', "has no parameter 'bits'"),
    ('buldoz.fn.cidrsubnet("10.0.0.0/16", 8, prefix="x")', "'prefix' given twice"),
    ('buldoz.fn.cidrsubnet("10.0.0.0/16", netnum=3)', "'newbits' is missing"),
    ('fake.fn.concat()', "takes at least 1 argument, 0 given"),
])
def test_a_wrong_call_is_invalid_value_at_the_call_site(run, call, message):
    exc = _error(run, f"{call}\n")
    assert exc.code == "fe.invalid_value" and message in str(exc)
    assert exc.origin["file"] == "main.py" and exc.origin["line"] == 3


def test_an_unknown_function_names_the_registry():
    with pytest.raises(AttributeError, match="registry fake has no function 'splt'"):
        _module_attr("fake", "splt")


def _module_attr(ns: str, name: str) -> Any:
    from buldoz._bundle import Bundle
    from buldoz._functions import function_module

    module = function_module(ns, f"_test_{ns}_fn", Bundle(ns, "", str(FAKE)))
    assert "split" in dir(module) and "parse_port" in dir(module)
    return getattr(module, name)


# --------------------------------------------------------------------------- templatefile (FN6)


def test_templatefile_reads_the_file_and_calls_over_its_text(run, tmp_path):
    (tmp_path / "templates").mkdir()
    text = "\ufeffport=${port}\r\n%{ for n in names ~}\n${n} \u00e9\n%{ endfor ~}\n"
    (tmp_path / "templates" / "web.tftpl").write_bytes(text.encode("utf-8"))
    ir = run('''
        web = fake.Tagged("web", name="web")
        fake.Named("a", name="a", target=buldoz.fn.templatefile("templates/web.tftpl", port=80, names=["x"]))
        fake.Named("b", name="b", target=buldoz.fn.templatefile(__import__("pathlib").Path("templates/web.tftpl"),
                                                                {"port": web.endpoint}, names=[]))
    ''')
    a, b = _props(ir, "a")["Target"], _props(ir, "b")["Target"]
    assert a["fn"] == "buldoz::templatefile@1" and a["origin"] == {"file": "main.py", "line": 5}
    assert a["args"] == [text, {"port": 80, "names": ["x"]}]  # byte for byte: BOM and CR LF kept
    assert b["args"] == [text, {"port": {"$t": "ref", "address": "web", "path": ["Endpoint"]}, "names": []}]
    assert "tftpl" not in json.dumps(ir) and str(tmp_path) not in json.dumps(ir)  # no path in the IR
    assert ir["registries"]["buldoz"]


def test_templatefile_takes_an_absolute_path(run, tmp_path):
    other = tmp_path.parent / f"{tmp_path.name}-elsewhere.tftpl"
    other.write_text("x=${x}")
    ir = run(f'fake.Named("a", name="a", target=buldoz.fn.templatefile({str(other)!r}, x=1))\n')
    assert _props(ir, "a")["Target"]["args"] == ["x=${x}", {"x": 1}]


@pytest.mark.parametrize("call, message", [
    ('buldoz.fn.templatefile("missing.tftpl")', "cannot read 'missing.tftpl'"),
    ('buldoz.fn.templatefile(".")', "cannot read '.'"),
    ('buldoz.fn.templatefile("latin1.tftpl")', "'latin1.tftpl' is not UTF-8 (byte 0)"),
    ('buldoz.fn.templatefile("ok.tftpl", {"a": 1}, a=2)', "variable 'a' given twice"),
    ('buldoz.fn.templatefile("ok.tftpl", ["a"])', "vars must be a mapping"),
    ('buldoz.fn.templatefile("ok.tftpl", {1: "a"})', "variable names are strings"),
    ('buldoz.fn.templatefile(fake.Tagged("w", name="w").endpoint)', "known at synth"),
])
def test_templatefile_refusals_are_invalid_value_at_the_call(run, tmp_path, call, message):
    (tmp_path / "latin1.tftpl").write_bytes(b"\xe9t\xe9")
    (tmp_path / "ok.tftpl").write_text("ok")
    exc = _error(run, f"{call}\n")
    assert exc.code == "fe.invalid_value" and message in str(exc), str(exc)
    assert exc.origin["file"] == "main.py" and exc.origin["line"] == 3


def test_templatefile_refuses_a_sensitive_variable(run, tmp_path):
    from buldoz import BuldozError

    (tmp_path / "t.tftpl").write_text("${pw}")
    with pytest.raises(BuldozError) as excinfo:
        run('buldoz.fn.templatefile("t.tftpl", pw=buldoz.secret_ref("ssm:/prod/db"))\n')
    assert excinfo.value.code == "fe.sensitive_function_arg" and "'vars' is sensitive" in str(excinfo.value)


# --------------------------------------------------------------------------- sensitivity


@pytest.mark.parametrize("arg", [
    'buldoz.secret_ref("ssm:/prod/db")',
    '["a", buldoz.secret_ref("ssm:/prod/db")]',
    'buldoz.Config().require_secret("pw")',
    'buldoz.Output.secret("s3cret").apply(str.upper)',  # a value derived from a sensitive one
])
def test_a_sensitive_argument_is_refused_at_the_call(run, arg):
    from buldoz import BuldozError

    with pytest.raises(BuldozError) as excinfo:
        run(f"buldoz.fn.jsonencode({arg})\n", config={"pw": {"secret": "ssm:/prod/pw"}})
    assert excinfo.value.code == "fe.sensitive_function_arg"
    assert "'v' is sensitive" in str(excinfo.value) and excinfo.value.origin["line"] == 3


def test_a_registry_sensitive_attribute_is_left_to_resolve(run):
    # the front-end refuses the sensitivity marks it carries; a ref to an
    # attribute the registry marks sensitive is refused at resolve
    # (ir.fn_sensitive_arg, FN-02 engine half), where the registry is authoritative
    ir = run('fake.Named("n", name="n", target=buldoz.fn.sha256(fake.Secretive("s", owner="o").secret))\n')
    assert _props(ir, "n")["Target"]["args"] == [{"$t": "ref", "address": "s", "path": ["Secret"]}]


# --------------------------------------------------------------------------- inspection at synth


def test_inspecting_a_result_is_a_locked_fn_lookup(run):
    ir = run('''
        for part in fake.fn.split(",", "a,b"):
            fake.Tagged(f"item-{part}", name=f"item-{part}")
        host = buldoz.fn.cidrhost("10.0.0.0/24", 5)
        if host == "10.0.0.5" and len(host) == 8 and host[0] == "1" and f"{host:>9}" == " 10.0.0.5":
            fake.Tagged("host", name="host")
        port = fake.fn.parse_port("80")
        fake.Tagged("port", name="port", size=int(port) + 1)
    ''', ("fake::split", [",", "a,b"], ["a", "b"]), ("buldoz::cidrhost@1", ["10.0.0.0/24", 5], "10.0.0.5"),
        ("fake::parse_port", ["80"], 80))
    assert {n["address"] for n in ir["resources"]} == {"item-a", "item-b", "host", "port"}
    assert _props(ir, "port")["Size"] == 81
    # every inspected call consumed once (lock_hash), however often it was inspected
    assert ir["lock_hash"] == digest({f"sha256:{i:064x}": v for i, v in enumerate((["a", "b"], "10.0.0.5", 80))})


def test_a_nested_call_is_inspected_with_its_arguments(run):
    ir = run('''
        if buldoz.fn.base64encode(buldoz.fn.jsonencode({"a": 1})):
            fake.Tagged("yes", name="yes")
    ''', ("buldoz::jsonencode@1", [{"a": 1}], '{"a":1}'), ("buldoz::base64encode@1", ['{"a":1}'], "eyJhIjoxfQ=="))
    assert [n["address"] for n in ir["resources"]] == ["yes"]


def test_a_result_not_in_the_lock_is_a_lock_miss_with_the_origin(run):
    exc = _error(run, 'list(fake.fn.split(",", "a,b"))\n')
    assert exc.code == "LockMiss" and "fn:fake::split" in str(exc)


def test_inspecting_a_call_over_an_unknown_is_unknown_at_synth(run):
    exc = _error(run, '''
        web = fake.Tagged("web", name="web")
        list(fake.fn.split(",", web.endpoint))
    ''')
    assert exc.code == "fe.unknown_at_synth" and "argument 2" in str(exc) and "fake::split" in str(exc)


def test_apply_over_a_result_runs_for_real_when_its_arguments_are_known(run):
    ir = run('''
        host = buldoz.fn.cidrhost("10.0.0.0/24", 5)
        fake.Tagged("t", name=host.apply(lambda h: "host-" + h.split(".")[3]))
    ''', ("buldoz::cidrhost@1", ["10.0.0.0/24", 5], "10.0.0.5"))
    assert _props(ir, "t")["Name"] == "host-5"


def test_apply_over_a_result_asks_the_engine_for_its_arguments(run):
    ir = run('''
        web = fake.Tagged("web", name="web")
        joined = fake.fn.concat("-", "a", web.endpoint)
        fake.Tagged("t", name=joined.apply(lambda j: j.replace(".", "-")))
    ''', ("fake::concat", ["-", "a", "e.example"], "a-e.example"), known={"web#Endpoint": "e.example"})
    assert _props(ir, "t")["Name"] == "a-e-example"


def test_a_result_passed_on_is_not_looked_up(run):
    ir = run('fake.Named("n", name="n", target=buldoz.fn.cidrhost("10.0.0.0/24", 6))\n',
             ("buldoz::cidrhost@1", ["10.0.0.0/24", 6], "10.0.0.6"))
    assert ir["lock_hash"] == digest({})


# --------------------------------------------------------------------------- stubs


def test_write_stubs_writes_fn_modules(tmp_path):
    from buldoz.stubs import write_stubs

    written = write_stubs({"fake": str(FAKE), "buldoz": str(BUILTIN)}, tmp_path)
    names = sorted(str(p.relative_to(tmp_path)) for p in written)
    assert names == ["buldoz/fn.pyi", "buldoz/providers/fake/__init__.pyi", "buldoz/providers/fake/fn.pyi"]
    fake_fn = (tmp_path / "buldoz" / "providers" / "fake" / "fn.pyi").read_text()
    assert "def concat(separator: _Input[str], *parts: _Input[str]) -> _Output[str]:" in fake_fn
    assert "def coalesce(value: _Input[str | None], fallback: _Input[str]) -> _Output[str]:" in fake_fn
    assert '"""Splits a string at each separator. (fake::split)"""' in fake_fn
    assert "from . import fn as fn" in (tmp_path / "buldoz" / "providers" / "fake" / "__init__.pyi").read_text()
    builtin = (tmp_path / "buldoz" / "fn.pyi").read_text()
    assert "def cidrsubnet(prefix: _Input[str], newbits: _Input[int], netnum: _Input[int]) -> _Output[str]:" in builtin
    assert "(buldoz::cidrsubnet@1)" in builtin
    # templatefile is the file sugar (20 § templatefile@1), not the entry's (template, vars)
    assert ("def templatefile(path: str | _PathLike[str], vars: _Mapping[str, _Any] | None = None, /, "
            "**kwargs: _Any) -> _Output[str]:") in builtin
    assert "from os import PathLike as _PathLike" in builtin
    for path in written:
        ast.parse(path.read_text(), str(path))  # valid Python
