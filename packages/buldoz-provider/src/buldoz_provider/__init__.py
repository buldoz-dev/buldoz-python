"""Buldoz provider SDK: the provider wire protocol (docs/specs/m0/05-backend.md
§ Wire protocol) and registry-driven provider surfaces.

- ``goplugin``: the go-plugin handshake, server side (providers) and client
  side (engine), with AutoMTLS.
- ``gen``: gRPC stubs for tfplugin6 (OpenTofu 6.10, MPL-2.0), the go-plugin
  internal services (MPL-2.0) and buldoz.v1.Extension.
- ``cty``: cty values in msgpack (tfplugin ``DynamicValue``).
- ``registry``: a provider's registry bundle as per-type facts (``TypeSpec``).
- ``extension`` / ``plain``: the ``buldoz.v1.Extension`` and plain tfplugin6
  services, driven by the registry, over a cloud operation API the provider
  implements; ``errors.CloudError`` is how that API fails; ``tags``: tag
  property values.
- ``functions``: a provider's declared functions (20), served on both
  services (``CallFunctions``; ``GetFunctions`` / ``CallFunction``), and the
  cty encoding of their values the engine's plain path shares.
- ``tfplugin5``: tfplugin6 calls over a protocol-5 provider (the kit), and a
  protocol-5 servicer over a tfplugin6 one (``v5_servicer``).
- ``permissions``: the provider half of 18 (proposal): which operation-API
  calls each engine operation makes, ownership conditions, wire forms, the
  neutral evaluation of a document.
- ``contract_kit``: the checks every provider must pass (CF-02).
- ``install`` / ``tools``: provider installation, OpenTofu for tests.
"""

from .goplugin import PluginClient, PluginError, launch, serve

__all__ = ["PluginClient", "PluginError", "launch", "serve"]
