"""tfplugin6 calls over a tfplugin5 provider (the contract kit's plain mode).

``contract_kit.PlainKit`` speaks tfplugin6; most Terraform providers
(hashicorp/aws among them) serve protocol 5 only. The two protocols carry the
same operations under other names (``GetSchema``, ``Configure``,
``PrepareProviderConfig``…) with messages that differ in a few field numbers
(``Schema.Attribute``: v6 ``nested_type`` is field 10 where v5 has
``write_only``), so bytes cannot be relayed: ``V5Channel`` converts each
message field by field, **by name**, both ways; a field the other side lacks
is dropped (v5 ``prepared_config``, v6 ``nested_type``).

``PlainKit(channel, driver, protocol=5)`` wraps its channel in a
``V5Channel`` itself: a driver of a protocol-5 provider needs no adapter of
its own (found driving hashicorp/aws 6.75.0, buldoz-aws ``conformance/tfaws``).
The engine has its own facade for the two protocols; this one serves the
kit, which takes a channel.

``v5_servicer(provider)`` is the other direction: a tfplugin5 ``Provider``
servicer over a tfplugin6 one, each request and answer converted the same
way — a provider (the fake, for FN-10's protocol-5 path) serving protocol 5
from its tfplugin6 surface.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from google.protobuf.message_factory import GetMessageClass

from .gen.tfplugin5 import tfplugin5_pb2 as tf5
from .gen.tfplugin5 import tfplugin5_pb2_grpc as tf5_grpc
from .gen.tfplugin6 import tfplugin6_pb2 as tf6

__all__ = ["RENAMED", "V5Channel", "convert", "v5_servicer"]

# tfplugin6 method → tfplugin5 method, where the name differs
RENAMED = {
    "GetProviderSchema": "GetSchema",
    "ValidateProviderConfig": "PrepareProviderConfig",
    "ValidateResourceConfig": "ValidateResourceTypeConfig",
    "ValidateDataResourceConfig": "ValidateDataSourceConfig",
    "ConfigureProvider": "Configure",
    "StopProvider": "Stop",
}
_V5 = tf5.DESCRIPTOR.services_by_name["Provider"]
_V6 = tf6.DESCRIPTOR.services_by_name["Provider"]


def convert(message: Any, target: type) -> Any:
    """``message`` as an instance of ``target`` (the other protocol's message
    of the same name), field by field by name; fields ``target`` lacks are
    dropped. Enums keep their numbers (the same in both protocols)."""
    out = target()
    fields = out.DESCRIPTOR.fields_by_name
    for field, value in message.ListFields():
        mine = fields.get(field.name)
        if mine is None:
            continue
        holder = getattr(out, field.name)
        if mine.message_type is not None and mine.message_type.GetOptions().map_entry:
            value_field = mine.message_type.fields_by_name["value"]
            for key, item in value.items():
                if value_field.message_type is not None:
                    holder[key].CopyFrom(convert(item, GetMessageClass(value_field.message_type)))
                else:
                    holder[key] = item
        elif mine.is_repeated:
            if mine.message_type is not None:
                cls = GetMessageClass(mine.message_type)
                for item in value:
                    holder.add().CopyFrom(convert(item, cls))
            else:
                holder.extend(value)
        elif mine.message_type is not None:
            holder.CopyFrom(convert(value, GetMessageClass(mine.message_type)))
        else:
            setattr(out, field.name, value)
    return out


def _missing(name: str) -> Callable[..., Any]:
    def call(*_: Any, **__: Any) -> Any:
        raise NotImplementedError(f"tfplugin5 has no {name}")
    return call


class V5Channel:
    """What ``tfplugin6_pb2_grpc.ProviderStub`` needs of a channel, over a
    tfplugin5 channel. A v6-only RPC (state stores) is bound, as the stub
    binds every method, and raises ``NotImplementedError`` if called."""

    def __init__(self, channel: Any):
        self._channel = channel

    def _method(self, path: str, streaming: bool) -> Callable[..., Any]:
        name = path.rsplit("/", 1)[-1]
        v6, v5 = _V6.methods_by_name[name], _V5.methods_by_name.get(RENAMED.get(name, name))
        if v5 is None:
            return _missing(name)
        req5, resp5 = GetMessageClass(v5.input_type), GetMessageClass(v5.output_type)
        resp6 = GetMessageClass(v6.output_type)
        make = self._channel.unary_stream if streaming else self._channel.unary_unary
        call = make(f"/tfplugin5.Provider/{v5.name}", request_serializer=req5.SerializeToString,
                    response_deserializer=resp5.FromString)
        if streaming:
            def stream(request: Any, timeout: float | None = None, **kwargs: Any) -> Iterator[Any]:
                for item in call(convert(request, req5), timeout=timeout, **kwargs):
                    yield convert(item, resp6)
            return stream

        def unary(request: Any, timeout: float | None = None, **kwargs: Any) -> Any:
            return convert(call(convert(request, req5), timeout=timeout, **kwargs), resp6)
        return unary

    def unary_unary(self, path: str, request_serializer: Any = None, response_deserializer: Any = None,
                    **_: Any) -> Callable[..., Any]:
        return self._method(path, streaming=False)

    def unary_stream(self, path: str, request_serializer: Any = None, response_deserializer: Any = None,
                     **_: Any) -> Callable[..., Any]:
        return self._method(path, streaming=True)

    def stream_unary(self, path: str, *_: Any, **__: Any) -> Callable[..., Any]:
        """Client-streaming RPCs (v6 state-store uploads): bound, never called by the kit."""
        return _missing(path.rsplit("/", 1)[-1])

    stream_stream = stream_unary


def v5_servicer(provider: Any) -> Any:
    """A ``tfplugin5.Provider`` servicer answering each v5 RPC with the
    tfplugin6 servicer ``provider``'s method of the same operation, the
    messages converted by field name (``convert``). A v5 RPC with no v6
    counterpart answers UNIMPLEMENTED (the generated default)."""
    inverse = {v5: v6 for v6, v5 in RENAMED.items()}
    methods: dict[str, Callable[..., Any]] = {}
    for m5 in _V5.methods:
        m6 = _V6.methods_by_name.get(inverse.get(m5.name, m5.name))
        if m6 is None or m5.client_streaming:
            continue
        methods[m5.name] = _v5_method(provider, m6.name, GetMessageClass(m6.input_type),
                                      GetMessageClass(m5.output_type), m5.server_streaming)
    return type("V5Provider", (tf5_grpc.ProviderServicer,), methods)()


def _v5_method(provider: Any, name6: str, req6: type, resp5: type, streaming: bool) -> Callable[..., Any]:
    if streaming:
        def stream(self: Any, request: Any, context: Any) -> Iterator[Any]:
            for item in getattr(provider, name6)(convert(request, req6), context):
                yield convert(item, resp5)
        return stream

    def unary(self: Any, request: Any, context: Any) -> Any:
        return convert(getattr(provider, name6)(convert(request, req6), context), resp5)
    return unary
