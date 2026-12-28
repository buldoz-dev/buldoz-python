"""Components (12 § B5): ``ComponentResource`` and the ``group()`` sugar.

A component contributes one address segment (its name, ``name:key`` with
``key=``, as a resource's) to its children and has no IR node of its own; its type is kept in each child's
``origin.components`` for display. As in Pulumi, a component's options reach
its children, recursively, unless a child sets its own:

- ``providers=`` / ``provider=``: the backend of children of that namespace;
- ``protect``, ``retain_on_delete``: the children's lifecycle flags;
- ``depends_on``: added to every child's dependencies;
- ``aliases``: every child gets the matching alias (the component's previous
  prefix with the child's segment), so renaming a component moves its
  children instead of replacing them.

Options that only make sense on a node (``ignore_changes``, ``import_``,
``custom_timeouts``…) are refused on a component.

A component given in ``depends_on`` (of a resource or of a component) stands
for every resource declared under it, nested components' included, also those
declared after the dependent: the addresses are expanded when synth ends
(``expand_component_dependencies``), the IR names resources only.
``component.provider_for(ns)`` is the provider its children of namespace
``ns`` get; ``default_provider(ns)`` the one a top-level resource gets.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from typing import Any

from ._program import BuldozError, program
from .options import ResourceOptions
from .origin import node_origin

__all__ = ["ComponentResource", "group", "default_provider", "moved_from_aliases", "parent_of", "providers_of",
           "components_of", "resources_under"]

# Options of a node with no meaning on a component (it has no node).
_NODE_ONLY = ("ignore_changes", "replace_on_changes", "replacement_trigger", "delete_before_replace",
              "custom_timeouts", "import_", "additional_secret_outputs")


class ComponentResource:
    """A group of resources with a type and a name, as in Pulumi.

    ``key=`` (Buldoz, as on a resource) gives the component the address segment
    ``name:key`` (01): one instance of a repeated component, e.g. a Terraform
    module call with ``count`` or ``for_each``. A subclass forwards it:
    ``super().__init__("acme:index:Net", name, None, opts, key=key)``."""

    def __init__(self, t: str, name: str, props: Any = None, opts: ResourceOptions | None = None,
                 remote: bool = False, *, key: str | None = None):
        origin = node_origin()
        if remote:
            raise BuldozError("remote components are not supported (12 § B9)", origin, code="fe.unsupported")
        if not isinstance(t, str) or not t:
            raise BuldozError("ComponentResource needs a type string, e.g. 'acme:index:Network'", origin, code="fe.invalid_option")
        self._declare(t, name, key, opts, origin)

    def _declare(self, t: str, name: str, key: str | None, opts: ResourceOptions | None, origin: Any) -> None:
        from .resource import Resource, _check_no_token, address_segment

        _check_no_token(name, "a component name", origin)
        _check_no_token(key, "a component key", origin)
        segment = address_segment(name, key, origin)
        opts = opts or ResourceOptions()
        if not isinstance(opts, ResourceOptions):
            raise BuldozError("opts must be a ResourceOptions", origin, code="fe.invalid_option")
        for option in _NODE_ONLY:
            if getattr(opts, option) not in (None, [], False):
                raise BuldozError(f"ResourceOptions({option}=…) has no effect on a component (it has no node of "
                                  "its own): set it on the resources inside", origin, code="fe.invalid_option")
        parent = opts.parent if opts.parent is not None else current_group()
        prefix = getattr(parent, "_address_prefix", "") if parent is not None else ""
        self._type, self._name, self._origin = t, name, origin
        self._parent = parent
        self._address_prefix = f"{prefix}/{segment}" if prefix else segment
        self._providers: dict[str, Any] = dict(providers_of(parent))
        self._providers.update(_providers_option(opts, origin))
        inherited = inherited_options(parent)
        self._protect = opts.protect if opts.protect is not None else inherited["protect"]
        self._retain_on_delete = (opts.retain_on_delete if opts.retain_on_delete is not None
                                  else inherited["retain_on_delete"])
        self._depends_on = [*inherited["depends_on"], *opts.depends_on]
        for dep in opts.depends_on:
            if not isinstance(dep, (Resource, ComponentResource)):
                raise BuldozError("depends_on takes resources and components", origin, code="fe.invalid_option")
        check_not_inside(opts.depends_on, self._address_prefix, "component", origin)
        self._alias_prefixes = _alias_prefixes(self, name, key, segment, opts.aliases, parent, origin)
        state = program()
        if self._address_prefix in state.components:
            first = state.components[self._address_prefix]._origin
            raise BuldozError(
                f"component {self._address_prefix!r} is declared twice "
                f"(first at {first.get('file')}:{first.get('line')})",
                origin, code="fe.duplicate_component",
            )
        state.components[self._address_prefix] = self

    def register_outputs(self, outputs: Mapping[str, Any] | None = None) -> None:
        """Accepted for Pulumi compatibility; components have no outputs of their own."""

    def provider_for(self, ns: str) -> Any:
        """The provider of namespace ``ns`` this component's children get when
        they name none (12 § B5): the one passed down by ``providers=`` /
        ``provider=`` (here or on an enclosing component), else the program's
        default (``default_provider(ns)``)."""
        origin = node_origin()
        if not isinstance(ns, str) or not ns:
            raise BuldozError("provider_for() takes a namespace, e.g. 'aws'", origin, code="fe.invalid_option")
        return self._providers.get(ns) or _program_default(ns, origin)

    @property
    def address_prefix(self) -> str:
        return self._address_prefix

    def __repr__(self) -> str:
        return f"<component {self._type} {self._address_prefix}>"


class _Group(ComponentResource):
    """The anonymous component behind ``with buldoz.group(...)``."""

    def __init__(self, name: str, key: str | None, opts: ResourceOptions | None, moved_from: Any = None):
        from .options import Stack

        origin = node_origin()
        if moved_from is not None and not isinstance(moved_from, Stack):
            raise BuldozError("group(moved_from=) takes Stack(name, prefix)", origin, code="fe.invalid_option")
        self._moved_from = moved_from
        self._declare("buldoz:index:Group", name, key, opts, origin)


def default_provider(ns: str) -> Any:
    """The provider of namespace ``ns`` a resource declared outside any
    component gets when it names none (12 § B6): ``<ns>.default`` from the
    config keys, else the only declared provider of ``ns`` (``fe.no_provider``
    / ``fe.ambiguous_provider`` otherwise, as for the resource)."""
    origin = node_origin()
    if not isinstance(ns, str) or not ns:
        raise BuldozError("default_provider() takes a namespace, e.g. 'aws'", origin, code="fe.invalid_option")
    return _program_default(ns, origin)


def _program_default(ns: str, origin: Any) -> Any:
    from .resource import _default_provider

    return _default_provider(ns, origin)


def check_not_inside(depends_on: list[Any], address: str, what: str, origin: Any) -> None:
    """A component in ``depends_on`` cannot contain the dependent: it would
    depend on itself (12 § B5)."""
    for dep in depends_on:
        if isinstance(dep, ComponentResource) and address.startswith(dep._address_prefix + "/"):
            raise BuldozError(
                f"{what} {address!r} cannot depend on component {dep._address_prefix!r}, which contains it",
                origin, code="fe.invalid_option",
            )


def resources_under(component: ComponentResource) -> list[str]:
    """Addresses of the resources declared under ``component`` so far, nested
    components' included, sorted."""
    prefix = component._address_prefix + "/"
    return sorted(a for a in program().resources if a.startswith(prefix))


def expand_component_dependencies() -> None:
    """When synth ends: each component a resource depends on becomes the
    addresses of the resources under it (12 § B5)."""
    for resource in program().resources.values():
        components = getattr(resource, "_depends_on_components", None)
        if not components:
            continue
        lifecycle = resource._node.setdefault("lifecycle", {})
        addresses = set(lifecycle.get("depends_on", []))
        for component in components:
            addresses.update(resources_under(component))
        if addresses:
            lifecycle["depends_on"] = sorted(addresses)
        elif not lifecycle:
            del resource._node["lifecycle"]


def inherited_options(parent: Any) -> dict[str, Any]:
    """What a component passes to its children (see the module docstring)."""
    if not isinstance(parent, ComponentResource):
        return {"protect": None, "retain_on_delete": None, "depends_on": [], "alias_prefixes": []}
    return {"protect": parent._protect, "retain_on_delete": parent._retain_on_delete,
            "depends_on": list(parent._depends_on), "alias_prefixes": list(parent._alias_prefixes)}


def _alias_prefixes(component: ComponentResource, name: str, key: str | None, segment: str, aliases: list[Any],
                    parent: Any, origin: Any) -> list[tuple[str | None, str]]:
    """The previous prefixes of a component, ``(stack, prefix)``: its own
    aliases, and its segment under each previous prefix of its parent."""
    from .options import Alias
    from .resource import address_segment

    prefix = getattr(parent, "_address_prefix", "") if parent is not None else ""
    out: list[tuple[str | None, str]] = []
    for stack, previous in inherited_options(parent)["alias_prefixes"]:
        out.append((stack, f"{previous}/{segment}"))
    for alias in aliases:
        if isinstance(alias, str):
            out.append((None, alias.strip("/")))
            continue
        if not isinstance(alias, Alias):
            raise BuldozError("aliases take Alias(...) or address strings", origin, code="fe.invalid_option")
        alias_prefix = getattr(alias.parent, "_address_prefix", "") if alias.parent is not None else prefix
        old = address_segment(alias.name or name, alias.key if alias.key is not None else key, origin)
        out.append((alias.stack, f"{alias_prefix}/{old}" if alias_prefix else old))
    seen = {(None, component._address_prefix)}
    unique = []
    for entry in out:
        if entry not in seen:
            seen.add(entry)
            unique.append(entry)
    return unique


@contextlib.contextmanager
def group(name: str, key: str | None = None, opts: ResourceOptions | None = None,
          moved_from: Any = None) -> Iterator[ComponentResource]:
    """``with group("network"):`` — resources declared inside get the prefix
    ``network/`` (an anonymous component, 12 § B5). ``moved_from=Stack("legacy",
    "net")``: every resource inside gets an alias to the same address in stack
    ``legacy`` with this group's prefix replaced by ``net`` (14)."""
    scope = _Group(name, key, opts, moved_from)
    stack = program().component_stack
    stack.append(scope)
    try:
        yield scope
    finally:
        stack.pop()


def moved_from_aliases(address: str) -> list[dict[str, str]]:
    """Aliases of ``address`` from the enclosing ``group(moved_from=)`` scopes, innermost first."""
    out = []
    for scope in reversed(program().component_stack):
        source = getattr(scope, "_moved_from", None)
        prefix = scope._address_prefix
        if source is None or not address.startswith(prefix + "/"):
            continue
        rest = address[len(prefix) + 1:]
        out.append({"stack": source.name, "address": f"{source.prefix.strip('/')}/{rest}" if source.prefix else rest})
    return out


def current_group() -> ComponentResource | None:
    stack = program().component_stack
    return stack[-1] if stack else None


def parent_of(opts: ResourceOptions) -> Any:
    return opts.parent if opts.parent is not None else current_group()


def providers_of(parent: Any) -> dict[str, Any]:
    return dict(getattr(parent, "_providers", {}) or {})


def components_of(parent: Any) -> list[dict[str, str]]:
    """Component chain of a parent, outermost first, for ``origin.components``."""
    chain = []
    while isinstance(parent, ComponentResource):
        chain.append({"type": parent._type, "name": parent._name})
        parent = parent._parent
    return list(reversed(chain))


def _providers_option(opts: ResourceOptions, origin: Any) -> dict[str, Any]:
    from .resource import Provider

    out: dict[str, Any] = {}
    providers = opts.providers
    if isinstance(providers, Mapping):
        items = list(providers.values())
    elif providers is None:
        items = []
    else:
        items = list(providers)
    if opts.provider is not None:
        items.append(opts.provider)
    for provider in items:
        if not isinstance(provider, Provider):
            raise BuldozError("providers= takes Provider instances", origin, code="fe.invalid_option")
        out[provider.ns] = provider
    return out
