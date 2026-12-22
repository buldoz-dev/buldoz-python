"""Provider namespace modules, built at runtime from the registry bundles of
this synth (12 § B2)::

    from buldoz.providers import fake        # fake.Tagged, fake.Provider, …
    from buldoz.providers import aws         # aws.s3.Bucket, aws.sqs.Queue, …

Type ``ns:Name`` becomes ``<ns>.Name``; CloudFormation-style types
``ns:Org::Service::Name`` become ``<ns>.<service>.Name`` (a keyword service
gets a trailing ``_``: ``aws.lambda_.Function``; ``buldoz_core.naming``).
Every namespace module also has a ``Provider`` class (12 § B6) and an
``fn`` module: the namespace's provider functions (``fake.fn.concat``,
``aws.fn.arn_parse``; 20, ``buldoz._functions``).

Only the bundle's index is read here: a service module is created on its
first attribute access and each class from its entry on first use, so
``from buldoz.providers import aws`` costs one index line per type, not
their schemas (thousands of AWS types).

Naming note: 12 § B2 shows ``import buldoz_aws as aws`` (mirroring
``pulumi_aws``). Distributions named ``buldoz_<ns>`` will be thin shims
re-exporting ``buldoz.providers.<ns>`` for real providers; the canonical
path is ``buldoz.providers.<ns>``, and ``buldoz_fake`` is already the
fake cloud daemon package.
"""

from __future__ import annotations

import sys
import types
from typing import Any


def _build(ns: str) -> types.ModuleType:
    from buldoz_core.naming import binding

    from .._bundle import bundle
    from ..resource import Provider

    loaded = bundle(ns)
    module = types.ModuleType(f"buldoz.providers.{ns}", f"Resources of the {ns} registry ({loaded.root}).")
    module.Provider = type("Provider", (Provider,), {"ns": ns, "__module__": module.__name__})
    services: dict[str, list[tuple[str, str]]] = {}
    for type_name in loaded.types():  # function refs (20) are not classes
        service, cls = binding(type_name)
        if service is None:
            setattr(module, cls, _LazyType(type_name, loaded))
        else:  # e.g. AWS::S3::Bucket -> aws.s3.Bucket, built on first access to aws.s3
            services.setdefault(service, []).append((cls, type_name))

    def service_module(name: str) -> types.ModuleType:
        members = services.get(name)
        if members is None:
            if name.startswith("__"):
                raise AttributeError(name)
            from .._hints import did_you_mean

            raise AttributeError(f"module {module.__name__!r} has no attribute {name!r}"
                                 + did_you_mean(name, [*services, *(n for n in vars(module) if not n.startswith("_"))]))
        sub = types.ModuleType(f"{module.__name__}.{name}")
        for cls, type_name in members:
            setattr(sub, cls, _LazyType(type_name, loaded))
        sub.__getattr__ = lambda attr: _other_spelling(sub, attr, services)  # PEP 562
        setattr(module, name, sub)
        return sub

    if "fn" not in services:  # 20: the namespace's provider functions (fake.fn.concat), from the same bundle
        from .._functions import function_module

        module.fn = function_module(ns, f"{module.__name__}.fn", loaded)
    module.__getattr__ = service_module  # PEP 562
    module.__dir__ = lambda: sorted({*vars(module), *services})
    from .._bundle import builtin_namespaces

    if ns in builtin_namespaces("command"):
        # 19 § bdz.Command: the namespace of `project = "buldoz:command"` serves
        # the typed wrapper, the same class as buldoz.command.Command
        from ..command import command_class

        module.Command = command_class(ns)
    return module


def _other_spelling(sub: types.ModuleType, attr: str, services: dict[str, list[tuple[str, str]]]) -> Any:
    """A class asked for under another spelling. Pulumi's (aws-native and
    classic) ``Vpc``, ``DbInstance``, ``VpcGatewayAttachment`` are the
    registry's ``VPC``, ``DBInstance``, ``VPCGatewayAttachment``: a name equal
    up to case is that class. Otherwise the error names the closest class of
    this service, or the services holding a class of that name
    (``aws.cloudwatch.LogGroup`` → ``aws.logs.LogGroup``)."""
    if attr.startswith("__"):
        raise AttributeError(attr)
    from .._hints import did_you_mean

    classes = {n: v for n, v in vars(sub).items() if isinstance(v, _LazyType)}
    folded = list({id(v): v for n, v in classes.items() if n.lower() == attr.lower()}.values())
    if len(folded) == 1:
        setattr(sub, attr, folded[0])
        return folded[0]
    namespace, _, service = sub.__name__.rpartition(".")
    ns = namespace.rsplit(".", 1)[-1]
    elsewhere = sorted(f"{ns}.{other}.{cls}" for other, members in services.items() if other != service
                       for cls, _ in members if cls.lower() == attr.lower())
    if elsewhere:
        hint = f"; did you mean {' or '.join(elsewhere[:3])}?"
    else:
        hint = did_you_mean(attr, classes)
    raise AttributeError(f"module {sub.__name__!r} has no class {attr!r}{hint}")


class _LazyType:
    """Placeholder that builds the resource class on first use (one entry read)."""

    def __init__(self, type_name: str, loaded: Any):
        self._type_name, self._bundle, self._cls = type_name, loaded, None

    def _resolve(self):
        if self._cls is None:
            from ..resource import resource_class

            self._cls = resource_class(self._type_name, self._bundle.entry(self._type_name))
        return self._cls

    def __call__(self, *args: Any, **kwargs: Any):
        return self._resolve()(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)

    def __dir__(self) -> list[str]:  # the class's members, generated set_/add_ methods included (12 § A9)
        return dir(self._resolve())

    def __repr__(self) -> str:
        return f"<buldoz type {self._type_name}>"


def __getattr__(ns: str) -> types.ModuleType:
    if ns.startswith("_"):
        raise AttributeError(ns)
    module = _build(ns)
    sys.modules[module.__name__] = module
    globals()[ns] = module
    return module
