"""Provider functions (20, build-order step FN3): the SDK serves a provider's
declared functions on both services — ``CallFunctions`` (buldoz.v1) and
``GetFunctions`` / ``CallFunction`` (tfplugin6, and tfplugin5 through
``v5_servicer``) — checks every call against its signature, and the contract
kit's function checks pass a pure provider and fail an impure one."""

from __future__ import annotations

import contextlib
import itertools
import json
from concurrent import futures
from types import SimpleNamespace
from typing import Any

import grpc
import pytest

from buldoz_core.registry import Bundle, write_bundle
from buldoz_provider import cty
from buldoz_provider.contract_kit import (
    ContractViolation,
    Kit,
    PlainKit,
    check_functions,
    plain_check_functions,
)
from buldoz_provider.extension import Extension
from buldoz_provider.functions import (
    FunctionError,
    Functions,
    decode_result,
    encode_arguments,
    entry_hash,
    signature,
)
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2_grpc as tf5_grpc
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc as tf6_grpc
from buldoz_provider.plain import Provider
from buldoz_provider.tfplugin5 import v5_servicer


def _entry(name: str, params: list[tuple[str, dict, bool]], returns: dict) -> dict[str, Any]:
    return {"function": f"demo::{name}", "summary": name,
            "params": [{"name": n, "schema": s, **({"variadic": True} if v else {})} for n, s, v in params],
            "return": {"schema": returns}}


def _parse_port(text: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise FunctionError(f"text: {text!r} is not a port number (1 to 65535)", 0)
    return int(text)


ENTRIES = {
    "demo::concat": (_entry("concat", [("separator", {"type": "string"}, False),
                                       ("parts", {"type": "string"}, True)], {"type": "string"}),
                     lambda sep, *parts: sep.join(parts)),
    "demo::parse_port": (_entry("parse_port", [("text", {"type": "string"}, False)], {"type": "number"}),
                         _parse_port),
    "demo::echo": (_entry("echo", [("value", {}, False)], {}), lambda v: v),
    "demo::split": (_entry("split", [("separator", {"type": "string"}, False), ("text", {"type": "string"}, False)],
                           {"type": "array", "items": {"type": "string"}}), lambda sep, text: text.split(sep)),
    "demo::coalesce": (_entry("coalesce", [("value", {"type": ["string", "null"]}, False),
                                           ("fallback", {"type": "string"}, False)], {"type": "string"}),
                       lambda v, f: f if v is None else v),
}
VECTORS = {"demo::concat": [["-", "a", "b"], [","]], "demo::parse_port": [["443"]],
           "demo::echo": [[{"k": [1, "x", None, True]}], ["s"], [2.5]], "demo::split": [[",", "a,b,,c"]],
           "demo::coalesce": [[None, "fb"], ["v", "fb"]]}
REFUSALS = {"demo::parse_port": [["70000"], ["http"]]}


def functions() -> Functions:
    return Functions(ENTRIES)


class _Cloud:
    def cloud(self, op: str, /, **params: Any) -> Any:
        assert op == "config", op  # functions call nothing else: no credentials, no cloud
        return {"extension": True, "profile": "aws"}


class _Ext(Extension):
    def __init__(self, fns: Functions | None, impure: bool = False):
        super().__init__(SimpleNamespace(), {}, functions=fns)
        self._count = itertools.count()
        self.impure = impure

    def _client(self) -> _Cloud:
        return _Cloud()

    def call_function(self, function, args):
        result = super().call_function(function, args)
        if self.impure and isinstance(result, str):
            return f"{result}#{next(self._count)}"  # depends on call order: not pure
        return result

    def Describe(self, request, context):  # noqa: N802
        return pb.DescribeResponse(kind="demo", functions=self.describe_functions())


class _Plain(Provider):
    identity_data_source = "demo_identity"

    def __init__(self, fns: Functions | None, impure: bool = False):
        super().__init__(SimpleNamespace(types={}), functions=fns)
        self._count = itertools.count()
        self.impure = impure
        self.configured = False

    def ConfigureProvider(self, request, context):  # noqa: N802
        self.configured = True
        return tf6.ConfigureProvider.Response()

    def call_function(self, function, args):
        result = super().call_function(function, args)
        if self.impure and isinstance(result, str):
            return f"{result}#{next(self._count)}"
        return result


def _batch(ext: _Ext, *calls: tuple[str, list[Any]]) -> list[Any]:
    request = pb.CallFunctionsRequest(calls=[
        pb.CallFunctionsRequest.Call(call_id=i + 7, function=name,
                                     args=[pb.JsonValue(json=json.dumps(a).encode()) for a in args])
        for i, (name, args) in enumerate(calls)])
    return list(ext.CallFunctions(request, None).results)


# --------------------------------------------------------------------------- the signature checks


def test_describe_names_each_function_with_its_entry_hash():
    infos = _Ext(functions()).describe_functions()
    assert sorted(infos) == sorted(ENTRIES)
    assert infos["demo::concat"].registry_entry_hash == entry_hash(ENTRIES["demo::concat"][0])
    assert entry_hash(ENTRIES["demo::concat"][0]).startswith("sha256:")
    assert _Ext(None).describe_functions() == {}


def test_call_functions_answers_each_call_id():
    results = _batch(_Ext(functions()), ("concat", ["-", "a", "b"]), ("parse_port", ["70000"]),
                     ("split", [",", "a,b"]), ("echo", [{"x": [1, None]}]))
    assert [r.call_id for r in results] == [7, 8, 9, 10]
    assert json.loads(results[0].value.json) == "a-b"
    assert getattr(results[1].error, "class") == pb.Error.INVALID
    assert results[1].error.message == "text: '70000' is not a port number (1 to 65535)"
    assert json.loads(results[2].value.json) == ["a", "b"]
    assert json.loads(results[3].value.json) == {"x": [1, None]}


@pytest.mark.parametrize(("name", "args", "message"), [
    ("concat", [], "concat(separator, parts...) takes at least 1 argument, 0 given"),
    ("split", [","], "split(separator, text) takes 2 arguments, 1 given"),
    ("concat", ["-", 3], "parts: 3 is not of type 'string'"),
    ("coalesce", [1, "x"], "value: 1 is not of type 'string', 'null'"),
    ("nope", [], "no function 'nope' (this provider declares coalesce, concat, echo, parse_port, split)"),
])
def test_a_call_outside_its_signature_is_refused_invalid(name, args, message):
    [result] = _batch(_Ext(functions()), (name, args))
    assert getattr(result.error, "class") == pb.Error.INVALID and result.error.message == message


def test_a_result_failing_its_return_schema_is_the_providers_bug():
    bad = Functions({"demo::split": (ENTRIES["demo::split"][0], lambda sep, text: 3)})
    [result] = _batch(_Ext(bad), ("split", [",", "a"]))
    assert getattr(result.error, "class") == pb.Error.FATAL and "return schema" in result.error.message


def test_call_functions_without_functions_is_unimplemented():
    context = SimpleNamespace(abort=lambda code, message: (_ for _ in ()).throw(RuntimeError(code)))
    with pytest.raises(RuntimeError, match="UNIMPLEMENTED"):
        _Ext(None).CallFunctions(pb.CallFunctionsRequest(), context)


# --------------------------------------------------------------------------- tfplugin


def _tf_call(provider: Any, tf: Any, name: str, args: list[Any]) -> Any:
    entry = ENTRIES[f"demo::{name}"][0]
    return provider.CallFunction(tf.CallFunction.Request(name=name, arguments=[
        tf.DynamicValue(msgpack=m) for m in encode_arguments(entry, args)]), None)


def test_plain_get_functions_and_call_function():
    provider = _Plain(functions())
    declared = provider.GetFunctions(tf6.GetFunctions.Request(), None).functions
    assert sorted(declared) == ["coalesce", "concat", "echo", "parse_port", "split"]
    assert declared["concat"].variadic_parameter.name == "parts"
    assert declared["coalesce"].parameters[0].allow_null_value
    meta = provider.GetMetadata(tf6.GetMetadata.Request(), None)
    assert sorted(f.name for f in meta.functions) == sorted(declared)
    for name, args, want in [("concat", ["-", "a", "b", "c"], "a-b-c"), ("parse_port", ["8080"], 8080),
                             ("echo", [{"a": [1, "x"]}], {"a": [1, "x"]}), ("split", [",", "a,b"], ["a", "b"]),
                             ("coalesce", [None, "fb"], "fb")]:
        response = _tf_call(provider, tf6, name, args)
        assert not response.error.text, response.error
        assert decode_result(ENTRIES[f"demo::{name}"][0], response.result.msgpack) == want
    assert not provider.configured  # served before and without ConfigureProvider


def test_plain_refusals_name_the_argument():
    provider = _Plain(functions())
    response = _tf_call(provider, tf6, "parse_port", ["0"])
    assert response.error.text == "text: '0' is not a port number (1 to 65535)"
    assert response.error.function_argument == 0
    null = provider.CallFunction(tf6.CallFunction.Request(name="split", arguments=[
        tf6.DynamicValue(msgpack=cty.encode_msgpack(None, cty.STRING)),
        tf6.DynamicValue(msgpack=cty.encode_msgpack("a", cty.STRING))]), None)
    assert null.error.text == "separator: null is not allowed" and null.error.function_argument == 0
    unknown = provider.CallFunction(tf6.CallFunction.Request(name="echo", arguments=[
        tf6.DynamicValue(msgpack=cty.encode_msgpack(cty.UNKNOWN, cty.DYNAMIC))]), None)
    assert "unknown" in unknown.error.text
    too_many = provider.CallFunction(tf6.CallFunction.Request(name="split", arguments=[
        tf6.DynamicValue(msgpack=cty.encode_msgpack(x, cty.STRING)) for x in (",", "a", "b")]), None)
    assert too_many.error.text == "split(separator, text) takes 2 arguments, 3 given"


def test_plain_provider_without_functions():
    provider = _Plain(None)
    assert not provider.GetFunctions(tf6.GetFunctions.Request(), None).functions
    assert "declares none" in provider.CallFunction(tf6.CallFunction.Request(name="x"), None).error.text


def test_signature_types():
    sig = signature(ENTRIES["demo::concat"][0])
    assert sig.params == (("separator", cty.STRING, False),) and sig.variadic == ("parts", cty.STRING, False)
    assert signature(ENTRIES["demo::split"][0]).returns == cty.ListType(cty.STRING)
    assert signature(ENTRIES["demo::echo"][0]).returns == cty.DYNAMIC
    # {} admits any value, null too (as JSON Schema does): allow_null_value on the tfplugin side
    assert signature(ENTRIES["demo::echo"][0]).params == (("value", cty.DYNAMIC, True),)
    response = _tf_call(_Plain(functions()), tf6, "echo", [None])
    assert not response.error.text and decode_result(ENTRIES["demo::echo"][0], response.result.msgpack) is None
    with pytest.raises(FunctionError):
        encode_arguments(ENTRIES["demo::split"][0], [",", "a", "b"])


def test_v5_servicer_serves_the_v6_surface():
    v5 = v5_servicer(_Plain(functions()))
    assert isinstance(v5, tf5_grpc.ProviderServicer)
    declared = v5.GetFunctions(tf5.GetFunctions.Request(), None).functions
    assert isinstance(declared["concat"], tf5.Function) and declared["concat"].variadic_parameter.name == "parts"
    response = v5.CallFunction(tf5.CallFunction.Request(name="concat", arguments=[
        tf5.DynamicValue(msgpack=m) for m in encode_arguments(ENTRIES["demo::concat"][0], ["+", "x", "y"])]), None)
    assert isinstance(response, tf5.CallFunction.Response)
    assert decode_result(ENTRIES["demo::concat"][0], response.result.msgpack) == "x+y"
    assert v5.Configure(tf5.Configure.Request(), None) == tf5.Configure.Response()  # renamed RPCs too


# --------------------------------------------------------------------------- the contract kit


@contextlib.contextmanager
def _served(ext: _Ext, plain: _Plain, protocol: int = 6):
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    pb_grpc.add_ExtensionServicer_to_server(ext, server)
    if protocol == 5:
        tf5_grpc.add_ProviderServicer_to_server(v5_servicer(plain), server)
    else:
        tf6_grpc.add_ProviderServicer_to_server(plain, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    try:
        yield channel
    finally:
        channel.close()
        server.stop(None)


class _Driver:
    backend_id, config, store_id = "demo.main", {}, "kit"

    def __init__(self, impure: bool = False, protocol: int = 6, entries: dict | None = None):
        self.impure, self.protocol = impure, protocol
        self.entries = entries if entries is not None else {ref: e for ref, (e, _) in ENTRIES.items()}
        self.fresh: list[Any] = []

    def function_entries(self):
        return self.entries

    def function_vectors(self):
        return VECTORS

    def function_refusals(self):
        return REFUSALS

    @contextlib.contextmanager
    def fresh_channel(self):
        plain = _Plain(functions(), self.impure)
        self.fresh.append(plain)
        with _served(_Ext(functions(), self.impure), plain, self.protocol) as channel:
            yield channel


@pytest.mark.parametrize("protocol", [6, 5])
def test_kit_function_checks_pass_a_pure_provider(protocol):
    driver = _Driver(protocol=protocol)
    with _served(_Ext(functions()), _Plain(functions()), protocol) as channel:
        check_functions(Kit(channel, driver))
        plain_check_functions(PlainKit(channel, driver, protocol=protocol))
    assert driver.fresh and not any(p.configured for p in driver.fresh)


@pytest.mark.parametrize("check", [check_functions, plain_check_functions])
def test_kit_function_checks_fail_an_impure_function(check):
    driver = _Driver(impure=True)
    make = Kit if check is check_functions else PlainKit
    with _served(_Ext(functions(), impure=True), _Plain(functions(), impure=True)) as channel:
        with pytest.raises(ContractViolation, match=r"function demo::\w+.*not pure"):
            check(make(channel, driver))


def test_kit_function_checks_compare_with_the_bundle():
    other = {**_Driver().entries, "demo::concat": {**ENTRIES["demo::concat"][0], "summary": "another"}}
    with _served(_Ext(functions()), _Plain(functions())) as channel:
        with pytest.raises(ContractViolation, match="demo::concat: Describe serves registry_entry_hash"):
            check_functions(Kit(channel, _Driver(entries=other)))
        missing = {k: v for k, v in other.items() if k != "demo::echo"}
        with pytest.raises(ContractViolation, match="the bundle's entries"):
            plain_check_functions(PlainKit(channel, _Driver(entries=missing)))
        retyped = {**_Driver().entries, "demo::split": {**ENTRIES["demo::split"][0], "return": {"schema": {}}}}
        with pytest.raises(ContractViolation, match="demo::split: GetFunctions return type differs"):
            plain_check_functions(PlainKit(channel, _Driver(entries=retyped)))


def test_kit_function_checks_pass_a_provider_without_functions():
    driver = _Driver(entries={})
    driver.function_vectors = dict
    with _served(_Ext(None), _Plain(None)) as channel:
        check_functions(Kit(channel, driver))
        plain_check_functions(PlainKit(channel, driver))


# --------------------------------------------------------------------------- bundles


def test_bundle_types_leave_function_refs_out(tmp_path):
    from buldoz_provider.registry import Registry

    fake = Bundle.open(_fake_registry())
    write_bundle(tmp_path, ns="fake", version="0", entries=[fake.entry(t) for t in fake.types()[:2]])
    index = json.loads((tmp_path / "index.json").read_text())
    fn = {"function": "fake::echo", "params": [{"name": "value", "schema": {}}], "return": {"schema": {}}}
    _add_function(tmp_path, index, fn)
    bundle = Bundle.open(tmp_path)
    assert bundle.types() == fake.types()[:2] and bundle.functions() == ["fake::echo"]
    registry = Registry(tmp_path)
    assert len(registry.types) == 2 and "fake::echo" not in registry.types and list(registry.types) == bundle.types()


def _fake_registry():
    from pathlib import Path

    return Path(__file__).resolve().parents[3] / "vendor" / "buldoz" / "docs" / "specs" / "m0" / "fake-registry"


def _add_function(out, index: dict, entry: dict) -> None:
    from buldoz_core import canonicalize
    from buldoz_core.hashing import digest

    data = canonicalize(entry)
    h = digest(entry)
    (out / "functions").mkdir(exist_ok=True)
    (out / "functions" / f"{h.split(':', 1)[1]}.json").write_bytes(data)
    index[entry["function"]] = h
    raw = canonicalize(dict(sorted(index.items())))
    (out / "index.json").write_bytes(raw)
    manifest = json.loads((out / "manifest.json").read_text())
    manifest["root"] = digest(dict(sorted(index.items())))
    (out / "manifest.json").write_text(json.dumps(manifest))
