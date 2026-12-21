"""The project-provider worker host (19 § The worker, PP1).

Launched by the engine as ``python -P -m buldoz_provider.host
<declaration.json>``: it loads the declared boundary package, compiles its
``project.Resource`` subclasses into registry entries and serves them over
the ordinary wire protocol (go-plugin handshake, tfplugin6 **plus**
``buldoz.v1``, AutoMTLS) through ``goplugin.serve``.

The declaration file is written by the engine::

    {"kind": "hooks", "project": "/abs/providers/hooks", "code": ["/abs/ops"],
     "root": "/abs/project", "allow": {...}}

PP1 serves ``Describe`` (the compiled entries in ``TypeInfo.entry``,
05 § describe) and the static ``WhoAmI`` (principal ``project:<kind>``,
empty identity, 19 § The worker: the worker holds no cloud identity and
``UpdateCredentials`` is never sent). The operations (``Apply``,
``ObserveBatch``…) land with the engine's planner/executor integration in
PP2; until then ``Apply`` answers a Fatal error saying so. The allowance
guard and the import boundary (``allow``, 19 § Allowances / § Import
boundary) land in PP3: the declaration already carries them.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

__all__ = ["ProjectHost", "collect_types", "load_boundary", "main"]

NOT_IMPLEMENTED = ("project provider operations are not implemented yet (PP1, 19 § Build order): "
                   "planning and applying project types lands in PP2")


def load_declaration(path: str) -> dict[str, Any]:
    try:
        declaration = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"buldoz_provider.host: cannot read declaration {path}: {exc}") from None
    for key in ("kind", "project"):
        if not isinstance(declaration.get(key), str) or not declaration[key]:
            raise SystemExit(f"buldoz_provider.host: declaration {path} lacks {key!r}")
    return declaration


def load_boundary(kind: str, boundary: Path) -> Any:
    """Import the boundary directory as the package ``buldoz_project_<kind>``.

    The package is loaded by file location (never through ``sys.path``), with
    submodule search inside the boundary so relative imports work."""
    init = boundary / "__init__.py"
    if not init.is_file():
        raise SystemExit(f"buldoz_provider.host: {boundary} is not a Python package (no __init__.py)")
    name = f"buldoz_project_{kind}"
    spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[str(boundary)])
    if spec is None or spec.loader is None:
        raise SystemExit(f"buldoz_provider.host: cannot load {init}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def collect_types(module: Any) -> list[type]:
    """Every ``project.Resource`` subclass the boundary package defined."""
    from .project import Resource

    prefix = module.__name__
    found: list[type] = []

    def walk(cls: type) -> None:
        for sub in cls.__subclasses__():
            if sub.__module__ == prefix or sub.__module__.startswith(prefix + "."):
                found.append(sub)
            walk(sub)

    walk(Resource)
    return found


class ProjectHost:
    """The ``buldoz.v1`` servicer of a project provider (PP1 surface)."""

    def __init__(self, kind: str, entries: dict[str, dict[str, Any]]):
        from .gen.buldoz.v1 import extension_pb2_grpc as pb_grpc

        self.kind = kind
        self.entries = entries

        host = self

        class _Servicer(pb_grpc.ExtensionServicer):
            def Describe(self, request, context):  # noqa: N802
                return host.describe()

            def WhoAmI(self, request, context):  # noqa: N802
                return host.whoami()

            def Apply(self, request, context):  # noqa: N802
                return host.not_implemented()

        self.servicer = _Servicer()

    def describe(self) -> Any:
        from buldoz_core.hashing import digest

        from .extension import jv
        from .gen.buldoz.v1 import extension_pb2 as pb

        return pb.DescribeResponse(
            kind=self.kind,
            contract=1,
            config_schema=jv({"type": "object"}),  # provider config fields: a later step
            identity_config=[],  # no account/region parts in pids (19 § Plan and apply semantics)
            types={name: pb.TypeInfo(registry_entry_hash=digest(entry), entry=jv(entry))
                   for name, entry in sorted(self.entries.items())},
            capabilities=pb.Capabilities(),
            concurrency=pb.Concurrency(max_inflight=8),  # 19 § The worker (default)
        )

    def whoami(self) -> Any:
        """Static (19 § The worker): the worker holds no cloud identity."""
        from .gen.buldoz.v1 import extension_pb2 as pb

        return pb.WhoAmIResponse(principal=f"project:{self.kind}", identity={})

    def not_implemented(self) -> Any:
        from .gen.buldoz.v1 import extension_pb2 as pb

        return pb.OperationResult(error=pb.Error(message=NOT_IMPLEMENTED, **{"class": pb.Error.FATAL}))

    def register(self, server: Any) -> None:
        from .gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
        from .gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

        pb_grpc.add_ExtensionServicer_to_server(self.servicer, server)
        # tfplugin6 is part of the wire pairing (19 § The worker); its RPCs
        # (UpgradeResourceState for 19 § State) are served from PP2.
        tf_grpc.add_ProviderServicer_to_server(tf_grpc.ProviderServicer(), server)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -P -m buldoz_provider.host <declaration.json>", file=sys.stderr)
        return 2
    declaration = load_declaration(argv[0])
    kind = declaration["kind"]
    module = load_boundary(kind, Path(declaration["project"]))
    from .project import ProjectError, compile_entries

    try:
        entries = compile_entries(collect_types(module), kind)
    except ProjectError as exc:
        print(f"buldoz_provider.host: {exc}", file=sys.stderr)
        return 2
    if not entries:
        print(f"buldoz_provider.host: {declaration['project']} declares no project.Resource subclass",
              file=sys.stderr)
        return 2
    host = ProjectHost(kind, entries)
    from .goplugin import serve

    return serve(host.register, versions=(6,))


if __name__ == "__main__":
    sys.exit(main())
