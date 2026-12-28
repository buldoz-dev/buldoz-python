"""Buldoz: the Python front-end (docs/specs/m0/12-frontend.md).

Pulumi-style surface (12 § B): ``ResourceOptions``, ``Output``, ``Config``,
``export``, ``get_stack``, ``get_project``, ``secret_ref``, ``cel``,
``nonsensitive``, ``ComponentResource``, ``group``, ``default_provider``, ``StackReference``,
``Input``/``Inputs`` (type aliases), ``log``, ``fn`` (the built-in
functions, 20); resources live in ``buldoz.providers.<ns>``, a namespace's
provider functions in ``buldoz.providers.<ns>.fn``.

Attributes load lazily (PEP 562): ``import buldoz.synth`` — what every
synth subprocess does first — must not pay for the API, and using the API
is what arms the end-of-program ``emit``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # what editors and type checkers see; at run time the names load lazily (below)
    from . import command as command
    from . import fn as fn
    from . import log as log
    from ._program import BuldozError as BuldozError
    from ._program import UnknownAtSynth as UnknownAtSynth
    from .api import data_source as data_source
    from .api import export as export
    from .api import inventory as inventory
    from .api import lookup as lookup
    from .api import moved_out as moved_out
    from .components import ComponentResource as ComponentResource
    from .components import default_provider as default_provider
    from .components import group as group
    from .compound import PropertyHandle as PropertyHandle
    from .config import Config as Config
    from .config import ConfigMissingError as ConfigMissingError
    from .config import get_project as get_project
    from .config import get_stack as get_stack
    from .options import Adopt as Adopt
    from .options import Alias as Alias
    from .options import CustomTimeouts as CustomTimeouts
    from .options import ResourceOptions as ResourceOptions
    from .options import Stack as Stack
    from .output import Input as Input
    from .output import Inputs as Inputs
    from .output import Output as Output
    from .output import cel as cel
    from .output import nonsensitive as nonsensitive
    from .output import secret_ref as secret_ref
    from .resource import Provider as Provider
    from .resource import Resource as Resource
    from .stackref import StackReference as StackReference
    from .stackref import StackReferenceOutputDetails as StackReferenceOutputDetails

_EXPORTS = {
    "Output": ("output", "Output"),
    "cel": ("output", "cel"),
    "secret_ref": ("output", "secret_ref"),
    "nonsensitive": ("output", "nonsensitive"),
    "ResourceOptions": ("options", "ResourceOptions"),
    "CustomTimeouts": ("options", "CustomTimeouts"),
    "Alias": ("options", "Alias"),
    "Adopt": ("options", "Adopt"),
    "Config": ("config", "Config"),
    "ConfigMissingError": ("config", "ConfigMissingError"),
    "get_stack": ("config", "get_stack"),
    "get_project": ("config", "get_project"),
    "export": ("api", "export"),
    "moved_out": ("api", "moved_out"),
    "Stack": ("options", "Stack"),
    "lookup": ("api", "lookup"),
    "data_source": ("api", "data_source"),
    "inventory": ("api", "inventory"),
    "Resource": ("resource", "Resource"),
    "PropertyHandle": ("compound", "PropertyHandle"),
    "Provider": ("resource", "Provider"),
    "ComponentResource": ("components", "ComponentResource"),
    "group": ("components", "group"),
    "default_provider": ("components", "default_provider"),
    "StackReference": ("stackref", "StackReference"),
    "StackReferenceOutputDetails": ("stackref", "StackReferenceOutputDetails"),
    "BuldozError": ("_program", "BuldozError"),
    "UnknownAtSynth": ("_program", "UnknownAtSynth"),
    "Input": ("output", "Input"),
    "Inputs": ("output", "Inputs"),
    "log": ("log", None),
    "command": ("command", None),
    "fn": ("fn", None),
}

# Pulumi names Buldoz does not have, with the Buldoz way (12 § A7, § B9): a
# program written from Pulumi habits (or by a model trained on Pulumi code)
# gets the way out instead of a bare AttributeError.
_PULUMI_ONLY = {
    "AssetArchive": "Buldoz has no assets yet: inline Lambda source with code={'zip_file': source} "
                    "(zipped as index.py / index.js), or upload a package and pass code={'s3_bucket': …, 's3_key': …}",
    "FileArchive": "Buldoz has no assets yet: inline Lambda source with code={'zip_file': open(path).read()}, "
                   "or upload the archive and pass code={'s3_bucket': …, 's3_key': …}",
    "StringAsset": "Buldoz has no assets yet: pass the text itself (Lambda: code={'zip_file': text})",
    "FileAsset": "Buldoz has no assets yet: read the file in the program (open(path).read()) and pass its text",
    "RemoteAsset": "Buldoz has no assets yet: pass the URL or the content itself",
    "RemoteArchive": "Buldoz has no assets yet: upload the archive and reference it (Lambda: code={'s3_bucket': …})",
    "CustomResource": "resource classes come from the registry: buldoz.providers.<ns>.<service>.<Type>",
    "ProviderResource": "use buldoz.providers.<ns>.Provider(...)",
    "InvokeOptions": "lookups take provider= directly: buldoz.lookup(kind, args, provider=...)",
    "dynamic": "Buldoz has no dynamic providers: write a project provider — a project.Resource class next to the "
               "program, declared in buldoz.toml ([providers] hooks = { project = \"providers/hooks\" }), run by "
               "the engine with create/read/update/delete and pinned by its code fingerprint (19, 12 § B9); "
               "to run a command, buldoz.command.Command",
    "automation": "the Automation API is not supported: drive `bdz plan` / `bdz apply --json` instead (12 § B9)",
    "runtime": "Buldoz programs have no runtime module: synth runs the program once, values come from Output/Config",
    "get_organization": "Buldoz has no organization: stacks are named by buldoz.toml [project] stack",
    "export_secret": "export(name, secret_ref(...)) or a sensitive resource attribute; exports are pointers (16)",
    "ResourceTransformationArgs": "Buldoz has no transformations: build the properties in Python before the call",
    "ResourceTransformArgs": "Buldoz has no transforms: build the properties in Python before the call",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        hint = _PULUMI_ONLY.get(name)
        if hint:
            # Not an AttributeError: ``from buldoz import FileArchive`` would turn it into
            # an ImportError without the hint. Using the name raises it, with the origin.
            return _Unsupported(name, hint)
        from ._hints import did_you_mean

        raise AttributeError(f"module 'buldoz' has no attribute {name!r}" + did_you_mean(name, _EXPORTS))
    if target[1] is None:  # a submodule
        import importlib

        value = importlib.import_module(f".{target[0]}", __name__)
        globals()[name] = value
        return value
    import importlib

    value = getattr(importlib.import_module(f".{target[0]}", __name__), target[1])
    globals()[name] = value
    return value


class _Unsupported:
    """A Pulumi name Buldoz does not have: any use raises a ``BuldozError`` with the Buldoz way."""

    def __init__(self, name: str, hint: str):
        self._name, self._hint = name, hint

    def _fail(self) -> Any:
        from ._program import BuldozError
        from .origin import capture

        raise BuldozError(f"buldoz.{self._name} does not exist (a Pulumi name): {self._hint}", capture()[0], code="fe.unsupported")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._fail()

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__"):
            raise AttributeError(attr)
        return self._fail()

    def __repr__(self) -> str:
        return f"<not in buldoz: {self._name}>"


def __dir__() -> list[str]:
    return sorted([*globals(), *_EXPORTS])
