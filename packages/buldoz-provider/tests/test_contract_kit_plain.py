"""The plain-mode contract kit against what a Terraform provider does and a
buldoz.v1 provider's tfplugin6 surface does not (found driving hashicorp/aws,
buldoz-aws tf-aws step 6): an identity schema for some types only, provider
attributes all optional, identity attributes that are not resource attributes
(``account_id``), an importer answering the identity alone, a list schema
without ``tags``, protocol 5.

``TerraformLike`` is a tfplugin6 provider in memory, served over gRPC on a
Unix socket (and as tfplugin5 through ``V5Servicer``)."""

from __future__ import annotations

import itertools
import tempfile
from concurrent import futures
from pathlib import Path
from typing import Any

import grpc
import pytest

from buldoz_provider import cty
from buldoz_provider.contract_kit import (
    ContractViolation,
    PlainKit,
    Sample,
    plain_check_configure,
    plain_check_identity_data_source,
    plain_check_lifecycle,
    plain_check_schema,
    plain_check_unknowns,
)
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2_grpc as tf5_grpc
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc
from buldoz_provider.tfplugin5 import RENAMED, V5Channel, convert

ACCOUNT, REGION = "123456789012", "eu-west-1"
S, M = b'"string"', b'["map","string"]'


def _attr(name: str, t: bytes = S, **flags: bool) -> tf.Schema.Attribute:
    return tf.Schema.Attribute(name=name, type=t, **flags)


BUS = tf.Schema(version=0, block=tf.Schema.Block(attributes=[
    _attr("id", optional=True, computed=True), _attr("arn", computed=True), _attr("name", required=True),
    _attr("description", optional=True), _attr("tags", M, optional=True)],
    # a nested block, as hashicorp/aws's event bus has (dead_letter_config): the
    # kit's comparisons must not look blocks up among the plain attributes
    block_types=[tf.Schema.NestedBlock(type_name="dead_letter_config", nesting=tf.Schema.NestedBlock.LIST,
                                       block=tf.Schema.Block(attributes=[_attr("arn", optional=True)]))]))
OTHER = tf.Schema(version=0, block=tf.Schema.Block(attributes=[_attr("id", optional=True, computed=True)]))
PROVIDER = tf.Schema(block=tf.Schema.Block(attributes=[_attr("region", optional=True),
                                                       _attr("access_key", optional=True)]))
LIST = tf.Schema(block=tf.Schema.Block(attributes=[_attr("region", optional=True)]))  # no tag filter
CALLER = tf.Schema(block=tf.Schema.Block(attributes=[_attr("account_id", computed=True)]))
IDENTITY = tf.ResourceIdentitySchema(version=0, identity_attributes=[
    tf.ResourceIdentitySchema.IdentityAttribute(name="account_id", type=S, optional_for_import=True),
    tf.ResourceIdentitySchema.IdentityAttribute(name="region", type=S, optional_for_import=True),
    tf.ResourceIdentitySchema.IdentityAttribute(name="name", type=S, required_for_import=True)])
T_BUS, T_ID = cty.block_type(BUS.block), cty.object_type({"account_id": cty.STRING, "region": cty.STRING,
                                                          "name": cty.STRING})


def _dec(value: tf.DynamicValue, t: cty.Type) -> Any:
    return cty.decode_msgpack(value.msgpack, t) if value.msgpack else None


def _dv(value: Any, t: cty.Type) -> tf.DynamicValue:
    return tf.DynamicValue(msgpack=cty.encode_msgpack(value, t))


def _error(summary: str) -> tf.Diagnostic:
    return tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary=summary)


class TerraformLike(tf_grpc.ProviderServicer):
    """Two resource types (``tfl_other`` without an identity schema), every
    provider attribute optional (``strict``: ``region`` required), a bus
    identity of ``account_id``/``region``/``name`` (two are not attributes),
    an SDKv2-like passthrough importer (the id alone), lists of every object
    (no tag filter)."""

    def __init__(self, strict: bool = False):
        self.strict = strict
        self.objects: dict[str, dict[str, Any]] = {}
        self._ids = itertools.count(1)

    def GetMetadata(self, request, context):  # noqa: N802
        return tf.GetMetadata.Response(
            resources=[tf.GetMetadata.ResourceMetadata(type_name=n) for n in ("tfl_bus", "tfl_other")],
            list_resources=[tf.GetMetadata.ListResourceMetadata(type_name="tfl_bus")],
            data_sources=[tf.GetMetadata.DataSourceMetadata(type_name="tfl_caller_identity")])

    def GetProviderSchema(self, request, context):  # noqa: N802
        return tf.GetProviderSchema.Response(provider=PROVIDER, resource_schemas={"tfl_bus": BUS, "tfl_other": OTHER},
                                             list_resource_schemas={"tfl_bus": LIST},
                                             data_source_schemas={"tfl_caller_identity": CALLER})

    def GetResourceIdentitySchemas(self, request, context):  # noqa: N802
        return tf.GetResourceIdentitySchemas.Response(identity_schemas={"tfl_bus": IDENTITY})

    def ValidateProviderConfig(self, request, context):  # noqa: N802
        config = _dec(request.config, cty.block_type(PROVIDER.block)) or {}
        if self.strict and not config.get("region"):
            return tf.ValidateProviderConfig.Response(diagnostics=[_error("region is required")])
        return tf.ValidateProviderConfig.Response()

    def ConfigureProvider(self, request, context):  # noqa: N802
        return tf.ConfigureProvider.Response()

    def ValidateResourceConfig(self, request, context):  # noqa: N802
        return tf.ValidateResourceConfig.Response()

    def PlanResourceChange(self, request, context):  # noqa: N802
        prior, proposed = _dec(request.prior_state, T_BUS), _dec(request.proposed_new_state, T_BUS)
        if proposed is None:
            return tf.PlanResourceChange.Response(planned_state=_dv(None, T_BUS))
        planned = dict(proposed)
        replace = []
        if prior is None or prior.get("name") != proposed.get("name"):
            planned["id"] = planned["arn"] = cty.UNKNOWN
            if prior is not None:
                replace = [tf.AttributePath(steps=[tf.AttributePath.Step(attribute_name="name")])]
        return tf.PlanResourceChange.Response(planned_state=_dv(planned, T_BUS), requires_replace=replace)

    def _identity(self, obj: dict[str, Any]) -> tf.ResourceIdentityData:
        return tf.ResourceIdentityData(identity_data=_dv({"account_id": ACCOUNT, "region": REGION,
                                                           "name": obj["name"]}, T_ID))

    def ApplyResourceChange(self, request, context):  # noqa: N802
        prior, planned = _dec(request.prior_state, T_BUS), _dec(request.planned_state, T_BUS)
        if planned is None:
            self.objects.pop(prior["id"], None)
            return tf.ApplyResourceChange.Response(new_state=_dv(None, T_BUS))
        ident = prior["id"] if prior else f"bus-{next(self._ids)}"
        obj = {**planned, "id": ident, "arn": f"arn:tfl:{ident}"}
        self.objects[ident] = obj
        return tf.ApplyResourceChange.Response(new_state=_dv(obj, T_BUS), new_identity=self._identity(obj))

    def ReadResource(self, request, context):  # noqa: N802
        current = _dec(request.current_state, T_BUS) or {}
        obj = self.objects.get(current.get("id") or "")
        return tf.ReadResource.Response(new_state=_dv(obj, T_BUS))

    def ImportResourceState(self, request, context):  # noqa: N802
        name = _dec(request.identity.identity_data, T_ID)["name"]
        [ident] = [i for i, o in self.objects.items() if o["name"] == name]
        state = dict.fromkeys(T_BUS.attrs) | {"id": ident}  # a passthrough importer: the id alone
        return tf.ImportResourceState.Response(imported_resources=[tf.ImportResourceState.ImportedResource(
            type_name=request.type_name, state=_dv(state, T_BUS), identity=request.identity)])

    def ListResource(self, request, context):  # noqa: N802
        for obj in self.objects.values():
            yield tf.ListResource.Event(identity=self._identity(obj), resource_object=_dv(obj, T_BUS),
                                        display_name=obj["name"])

    def ReadDataSource(self, request, context):  # noqa: N802
        return tf.ReadDataSource.Response(state=_dv({"account_id": ACCOUNT}, cty.block_type(CALLER.block)))


class V5Servicer(tf5_grpc.ProviderServicer):
    """The same provider as tfplugin5: each call converted by field name."""

    def __init__(self, inner: TerraformLike):
        self.inner = inner
        back = {v5: v6 for v6, v5 in RENAMED.items()}
        v5_service = tf5.DESCRIPTOR.services_by_name["Provider"]
        v6_service = tf.DESCRIPTOR.services_by_name["Provider"]
        from google.protobuf.message_factory import GetMessageClass

        for method in v5_service.methods:
            v6 = v6_service.methods_by_name.get(back.get(method.name, method.name))
            if v6 is None or not hasattr(inner, v6.name):
                continue
            req6, resp5 = GetMessageClass(v6.input_type), GetMessageClass(method.output_type)
            impl = getattr(inner, v6.name)
            if method.server_streaming:
                def call(request, context, impl=impl, req6=req6, resp5=resp5):
                    for item in impl(convert(request, req6), context):
                        yield convert(item, resp5)
            else:
                def call(request, context, impl=impl, req6=req6, resp5=resp5):
                    return convert(impl(convert(request, req6), context), resp5)
            setattr(self, method.name, call)


class Driver:
    backend_id = "tfl.main"
    config = {"account": ACCOUNT, "region": REGION}
    store_id = "kitstore01"
    lag_s = 0.0

    def samples(self) -> dict[str, Sample]:
        return {"tagged": Sample("tfl:tfl_bus", lambda s: {"name": f"bus-{s}", "description": "v1"},
                                 update={"description": "v2"}, replace={"name": "renamed"})}

    def expected_identity(self) -> dict[str, str]:
        return {"account_id": ACCOUNT}

    def injectable_classes(self) -> list[str]:
        return []

    def inject(self, op: str, type_name: str, error_class: str) -> str | None:
        raise AssertionError("no injection")

    def provider_config(self) -> dict[str, Any]:
        return {"region": REGION, "access_key": None}

    def tf_type(self, type_name: str) -> str:
        return type_name.split(":", 1)[1]

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict[str, Any]:
        return {"tags": dict(tags)}

    def identity_data_source(self) -> str:
        return "tfl_caller_identity"


class Hooked(Driver):
    identity_schemas = "samples"

    def __init__(self, invalid: dict[str, Any] | None = None):
        self.invalid = invalid

    def invalid_provider_config(self) -> dict[str, Any]:
        return dict(self.invalid or {"region": None, "access_key": None})

    def list_config(self, type_name: str, tags: dict[str, str]) -> dict[str, Any]:
        return {"region": REGION}


def _serve(servicer: Any, add: Any) -> tuple[grpc.Server, grpc.Channel, Path]:
    sock = Path(tempfile.mkdtemp(prefix="tfk-", dir="/tmp")) / "p.sock"
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    add(servicer, server)
    server.add_insecure_port(f"unix:{sock}")
    server.start()
    return server, grpc.insecure_channel(f"unix:{sock}"), sock


@pytest.fixture(params=[6, 5], ids=["tfplugin6", "tfplugin5"])
def served(request):
    """(channel, protocol, provider) — a protocol-5 provider is driven with ``protocol=5``."""
    provider = TerraformLike()
    if request.param == 6:
        server, channel, sock = _serve(provider, tf_grpc.add_ProviderServicer_to_server)
    else:
        server, channel, sock = _serve(V5Servicer(provider), tf5_grpc.add_ProviderServicer_to_server)
    try:
        yield channel, request.param, provider
    finally:
        channel.close()
        server.stop(None)
        sock.unlink(missing_ok=True)
        sock.parent.rmdir()


def _kit(served, driver: Any) -> PlainKit:
    channel, protocol, _ = served
    return PlainKit(channel, driver, encoding="msgpack", protocol=protocol)


# ---------------------------------------------------------------------------- schema


def test_identity_schemas_for_every_type_unless_the_driver_says_samples(served):
    with pytest.raises(ContractViolation, match="tfl_other: no identity schema"):
        plain_check_schema(_kit(served, Driver()))
    plain_check_schema(_kit(served, Hooked()))


def test_a_sample_type_without_an_identity_schema_fails_even_with_samples(served):
    class OtherSample(Hooked):
        def samples(self) -> dict[str, Sample]:
            return {"tagged": Sample("tfl:tfl_other", lambda s: {})}

    with pytest.raises(ContractViolation, match="tfl_other: no identity schema"):
        plain_check_schema(_kit(served, OtherSample()))


# ---------------------------------------------------------------------------- configure


def test_the_refusal_step_needs_the_driver_hook(served):
    plain_check_configure(_kit(served, Driver()))  # every attribute optional: nothing to refuse, not checked
    with pytest.raises(ContractViolation, match="an invalid provider config must be refused"):
        plain_check_configure(_kit(served, Hooked()))  # the hook's config is accepted: the provider is wrong


def test_a_provider_refusing_the_hook_config_passes(tmp_path):
    server, channel, sock = _serve(TerraformLike(strict=True), tf_grpc.add_ProviderServicer_to_server)
    try:
        plain_check_configure(PlainKit(channel, Hooked(), encoding="msgpack"))
    finally:
        channel.close()
        server.stop(None)


# ---------------------------------------------------------------------------- lifecycle


def test_lifecycle_identity_from_new_identity_import_read_and_driver_list_config(served):
    """account_id and region are not attributes (identity from the create's
    answer); the import answers the id alone (read before comparing); the
    list has no tag filter (the driver's config, the object among those listed)."""
    _, _, provider = served
    provider.objects["bus-99"] = {"id": "bus-99", "arn": "arn:tfl:bus-99", "name": "someone-else's",
                                  "description": None, "tags": None}
    plain_check_lifecycle(_kit(served, Hooked()))
    assert list(provider.objects) == ["bus-99"]  # the kit's object deleted, the other kept


def test_lifecycle_without_a_list_hook_skips_a_list_schema_without_tags(served):
    _, _, provider = served
    plain_check_lifecycle(_kit(served, Driver()))
    assert provider.objects == {}


def test_other_plain_checks_pass_on_protocol_5_too(served):
    plain_check_unknowns(_kit(served, Driver()))
    plain_check_identity_data_source(_kit(served, Driver()))


# ---------------------------------------------------------------------------- protocol 5


def test_convert_maps_fields_by_name_and_drops_what_the_other_side_lacks():
    v6 = tf.Schema.Attribute(name="secret", type=S, optional=True, sensitive=True, write_only=True,
                             nested_type=tf.Schema.Object(nesting=tf.Schema.Object.SINGLE))
    v5 = convert(v6, tf5.Schema.Attribute)
    assert v5.write_only and v5.sensitive and v5.optional and v5.name == "secret"
    assert tf5.Schema.Attribute.DESCRIPTOR.fields_by_name["write_only"].number == \
        tf.Schema.Attribute.DESCRIPTOR.fields_by_name["nested_type"].number  # why bytes cannot be relayed
    back = convert(v5, tf.Schema.Attribute)
    assert back.write_only and not back.HasField("nested_type")
    schema = convert(tf.GetProviderSchema.Response(resource_schemas={"tfl_bus": BUS}), tf5.GetProviderSchema.Response)
    assert [a.name for a in schema.resource_schemas["tfl_bus"].block.attributes] == \
        [a.name for a in BUS.block.attributes]


def test_v5_channel_refuses_a_v6_only_rpc():
    class Channel:
        def unary_unary(self, *a, **k):
            return lambda *x, **y: None

        unary_stream = unary_unary

    stub = tf_grpc.ProviderStub(V5Channel(Channel()))
    with pytest.raises(NotImplementedError, match="tfplugin5 has no"):
        stub.GetStates(tf.GetStates.Request())


def test_plainkit_protocol_must_be_5_or_6():
    with pytest.raises(ValueError, match="protocol must be 5 or 6"):
        PlainKit(None, Driver(), protocol=4)
