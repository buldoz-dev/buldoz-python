"""Resources and providers (12 § A2, § A6, § B2, § B4, § B6).

Resource classes are built at runtime from the registry bundle the engine
names in ``hello`` (``_bundle.py``): one class per type, keyword arguments in
snake_case mapped through the entry's ``names`` (JSON Pointer → snake name),
validated at construction with the caller's origin. The IR node is built at
construction too, so errors point at the user's line.
"""

from __future__ import annotations

import copy
import functools
import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ._hints import did_you_mean
from ._program import BuldozError, arm, program
from .options import Alias, CustomTimeouts, ResourceOptions
from .origin import node_origin
from .output import Marks, Output, to_ir

__all__ = ["Provider", "Resource", "address_segment"]

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_KEY = re.compile(r"^[A-Za-z0-9_.@+=-]+$")
_CREDENTIAL_ARGS = {
    "profile", "access_key", "secret_key", "token", "assume_role", "assume_roles", "shared_credentials_files",
    "shared_config_files", "assume_role_with_web_identity", "credentials",
}


def address_segment(name: Any, key: Any, origin: dict[str, Any]) -> str:
    if not isinstance(name, str) or not _NAME.match(name):
        raise BuldozError(
            f"invalid resource name {name!r}: use letters, digits, '_', '.', '-' and start with a letter or digit "
            "(12 § A2; names are never rewritten)",
            origin, code="fe.invalid_name",
        )
    if key is None:
        return name
    if not isinstance(key, str) or not _KEY.match(key):
        raise BuldozError(f"invalid key {key!r}: allowed characters are letters, digits and _.@+=- (01)", origin, code="fe.invalid_name")
    return f"{name}:{key}"


def _check_no_token(value: Any, what: str, origin: dict[str, Any]) -> None:
    from .output import END, START

    if isinstance(value, Output) or (isinstance(value, str) and (START in value or END in value)):
        raise BuldozError(f"{what} cannot depend on a value known only at apply (12 § A3)", origin, code="fe.unknown_in_name")


# ============================================================================ providers


class Provider:
    """A backend instance of one namespace (12 § B6); emitted as IR backend ``<ns>.<name>``."""

    ns: str = ""

    def __init__(self, resource_name: str, opts: ResourceOptions | None = None, **config: Any):
        origin = node_origin()
        _check_no_token(resource_name, "a provider name", origin)
        address_segment(resource_name, None, origin)
        for arg in sorted(set(config) & _CREDENTIAL_ARGS):
            raise BuldozError(
                f"{self.ns}.Provider({arg}=…): credentials are not part of the program; configure them per "
                "phase in buldoz.toml (10, 12 § B6)",
                origin, code="fe.unsupported",
            )
        default_tags = config.pop("default_tags", None) or {}
        if isinstance(default_tags, Mapping) and set(default_tags) == {"tags"}:
            default_tags = default_tags["tags"]
        allowed = config.pop("allowed_account_ids", None)
        if allowed is not None:
            if not isinstance(allowed, (list, tuple)) or len(allowed) != 1:
                raise BuldozError(
                    "allowed_account_ids must name exactly one account (it becomes the backend's account)", origin, code="fe.invalid_option"
                )
            config.setdefault("account", allowed[0])
        for key, value in config.items():
            _check_no_token(value, f"provider config {key!r}", origin)
        from ._bundle import backend_defaults

        # 12 § B6: the bundle's defaults (partition: aws for aws and tfaws), never the namespace (buldoz#40)
        for key, value in backend_defaults(self.ns).items():
            config.setdefault(key, value)
        self.backend_id = f"{self.ns}.{resource_name}"
        self.config = dict(config)
        self.default_tags = dict(default_tags)
        self.origin = origin
        state = program()
        if self.backend_id in state.providers:
            raise BuldozError(f"provider {self.backend_id} is declared twice", origin, code="fe.duplicate_provider")
        state.providers[self.backend_id] = self
        arm()

    def ir(self) -> dict[str, Any]:
        return {"kind": self.ns, "config": dict(sorted(self.config.items()))}


def _default_provider(ns: str, origin: dict[str, Any]) -> Provider:
    from .config import Config

    state = program()
    default_id = f"{ns}.default"
    if default_id in state.providers:
        return state.providers[default_id]
    config = Config(ns)
    region, account = config.get("region"), config.get("account")
    if region is not None or account is not None:
        provider_cls = type("Provider", (Provider,), {"ns": ns})
        values = {k: v for k, v in (("region", region), ("account", account)) if v is not None}
        partition = config.get("partition")
        if partition is not None:
            values["partition"] = partition
        tags = config.get_object("default_tags")
        if tags:
            values["default_tags"] = tags
        provider = provider_cls.__new__(provider_cls)
        Provider.__init__(provider, "default", **values)
        return provider
    declared = [p for p in state.providers.values() if p.ns == ns]
    if len(declared) == 1:
        return declared[0]
    if not declared:
        from ._bundle import is_project

        if is_project(ns):
            # A project provider needs no declaration: the front-end emits
            # the backend {"kind": ns, "config": {}} (19 § Types and the registry).
            provider_cls = type("Provider", (Provider,), {"ns": ns})
            provider = provider_cls.__new__(provider_cls)
            Provider.__init__(provider, "default")
            return provider
        raise BuldozError(
            f"no {ns} provider: declare {ns}.Provider(...) or set config keys {ns}:region/{ns}:account (12 § B6)",
            origin, code="fe.no_provider",
        )
    raise BuldozError(
        f"several {ns} providers ({', '.join(sorted(p.backend_id for p in declared))}) and no default "
        f"({ns}:region / {ns}:account): pass opts=ResourceOptions(provider=…) (12 § B6)",
        origin, code="fe.ambiguous_provider",
    )


# ============================================================================ schema helpers


class _TypeInfo:
    """Facts about one registry type the front-end needs."""

    def __init__(self, type_name: str, entry: dict[str, Any]):
        self.type_name = type_name
        self.ns = type_name.split(":", 1)[0]
        self.entry = entry
        self.schema = entry.get("schema", {})
        self.names: dict[str, str] = entry.get("names", {})
        self.read_only = {tuple(p) for p in entry.get("read_only", [])}
        self.meta: dict[str, dict[str, Any]] = entry.get("properties", {})
        ownership = entry.get("ownership", {})
        tag_property = ownership.get("tag_property")
        self.tag_property: str | None = tag_property[0] if tag_property else None
        self.tag_format: str | None = ownership.get("tag_format")
        self.primary_paths: list[list[str]] = [list(p) for p in entry.get("identity", {}).get("primary", []) if p]
        self.primary = [p[0] for p in self.primary_paths]
        top = self.schema.get("properties", {})
        # snake -> registry name, top level
        self.top: dict[str, str] = {}
        for prop in top:
            snake = self.names.get(f"/{prop}")
            if snake:
                self.top[snake] = prop
        self.aliases: dict[str, str] = {}
        self.naming: str | None = None  # snake name of the naming property (autoname), for hints
        for pointer, meta in self.meta.items():
            if pointer.count("/") == 1:
                for alias in meta.get("classic_aliases", []):
                    self.aliases[alias] = pointer[1:]
                if "autoname" in meta:
                    self.naming = self.names.get(pointer)
        # 12 § A9: generated set_/add_ methods, name -> (kind, registry path)
        self.methods: dict[str, tuple[str, tuple[str, ...]]] = {}
        self.add_pointers: set[str] = set()
        self.deferred_required: list[tuple[tuple[str, ...], str]] = []  # (parent path, required add_ list)
        for pointer, stem in (entry.get("methods") or {}).items():
            path = tuple(p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:])
            node = self.schema_at(list(path))
            kind = "set" if len(path) == 1 and "properties" in node else "add"
            self.methods[f"{kind}_{stem}"] = (kind, path)
            if kind == "add":
                self.add_pointers.add(pointer)
                holder = self.schema_at(list(path[:-1])) if len(path) > 1 else self.resolve(self.schema)
                if path[-1] in holder.get("required", []):
                    self.deferred_required.append((path[:-1], path[-1]))

    def hint(self, word: str, candidates: list[str] | None = None) -> str:
        """``"; did you mean 'queue_name'?"`` for a top-level name, or ``""``."""
        return did_you_mean(word, self.top if candidates is None else candidates, naming=self.naming)

    def display(self, path: list[Any]) -> str:
        """A registry path in the program's spelling: ``redrive_policy.max_receive_count``, ``tags[0].key``."""
        out = ""
        for i, part in enumerate(path):
            if isinstance(part, int):
                out += f"[{part}]"
                continue
            snake = self.names.get(self.pointer([*path[:i], part]), part)
            out += f".{snake}" if out else snake
        return out

    # pointer helpers ---------------------------------------------------------

    @staticmethod
    def pointer(path: list[Any]) -> str:
        return "".join("/" + ("*" if isinstance(p, int) else str(p)) for p in path)

    def child_name(self, path: list[Any], snake: str) -> str | None:
        prefix = self.pointer(path) + "/"
        for pointer, name in self.names.items():
            if name == snake and pointer.startswith(prefix) and "/" not in pointer[len(prefix):]:
                return pointer[len(prefix):]
        return None

    def resolve(self, schema: dict[str, Any]) -> dict[str, Any]:
        seen = 0
        while "$ref" in schema and seen < 32:
            ref = schema["$ref"]
            node: Any = self.schema
            for part in ref.lstrip("#/").split("/"):
                node = node.get(part, {})
            schema = node
            seen += 1
        return schema

    def snake_path(self, dotted: str, origin: dict[str, Any]) -> list[Any]:
        """``"redrive_policy.max_receive_count"`` → registry path list."""
        path: list[Any] = []
        for part in dotted.split("."):
            if part.isdigit():
                path.append(int(part))
                continue
            name = self.child_name(path, part)
            if name is None:
                schema = self.schema_at(path)
                if part in schema.get("properties", {}):
                    name = part
                else:
                    candidates = [n for p, n in self.names.items()
                                  if p.startswith(self.pointer(path) + "/") and "/" not in p[len(self.pointer(path)) + 1:]]
                    raise BuldozError(f"{self.type_name}: no property {dotted!r} (at {part!r})"
                                      + did_you_mean(part, candidates), origin, code="fe.unknown_property")
            path.append(name)
        return path

    def mark_path(self, path: tuple | list) -> list[Any]:
        """A sensitive part's ``to_ir`` path (registry top-level name, then the
        program's keys) as a ``sensitive_paths`` entry: snake keys mapped to
        registry names, cut where the schema stops describing it (the engine
        accepts any rest below a free-form object, and nothing below an
        undeclared key), so the mark covers at least the part."""
        out: list[Any] = [path[0]]
        schema = self.resolve(self.schema.get("properties", {}).get(path[0], {}))
        for part in path[1:]:
            if isinstance(part, int):
                items = schema.get("items")
                if items is None:
                    if _free_form(schema):
                        out.append(part)
                        schema = {}
                        continue
                    break
                out.append(part)
                schema = self.resolve(items)
                continue
            declared = schema.get("properties")
            if declared is None:
                if _free_form(schema):
                    out.append(part)
                    schema = {}
                    continue
                break
            name = self.child_name(out, part)
            if name is None and part in declared:
                name = part
            if name is None or name not in declared:
                break
            out.append(name)
            schema = self.resolve(declared[name])
        return out

    def schema_at(self, path: list[Any]) -> dict[str, Any]:
        schema = self.resolve(self.schema)
        for part in path:
            if isinstance(part, int):
                schema = self.resolve(schema.get("items", {}))
            else:
                schema = self.resolve(schema.get("properties", {}).get(part, {}))
        return schema


def _check_property_names(info: _TypeInfo, given: Mapping[str, Any], origin: Any) -> None:
    """Every unknown property in one error, each with its hint (a program
    ported from Pulumi often has several), and the properties one can set."""
    problems = []
    unexplained = False
    declared = info.schema.get("properties", {})
    for snake in given:
        if snake in info.top or snake in declared:
            continue
        if snake in info.aliases:
            hint = f"; did you mean {info.names.get('/' + info.aliases[snake])!r}? (Pulumi-classic name)"
        else:
            hint = info.hint(snake)
        unexplained = unexplained or not hint
        problems.append(f"{snake!r}{hint}")
    if not problems:
        return
    settable = sorted(s for s, name in info.top.items() if (name,) not in info.read_only)
    if len(problems) == 1:
        message = f"{info.type_name} has no property {problems[0]}\n  properties: {', '.join(settable)}"
    else:
        message = "\n".join([f"{info.type_name} has no properties:", *(f"  - {p}" for p in problems),
                              f"  properties: {', '.join(settable)}"])
    # The type's description says what a provider does not serve (a property
    # CloudFormation has, left out of this registry): worth reading when no
    # spelling explains the name.
    description = info.entry.get("description")
    if unexplained and isinstance(description, str) and description and description != info.type_name:
        message += f"\n  type notes: {description}"
    raise BuldozError(message, origin, code="fe.unknown_property")


def _check_derived_identity(info: _TypeInfo, properties: Mapping[str, Any], origin: Any) -> None:
    """A type whose identifier is derived from its properties (``assigned:
    derived``) cannot be created without them: say so at synth, not as a
    provider error halfway through the apply. A naming property with
    ``autoname`` metadata is filled before this check."""
    if info.entry.get("identity", {}).get("assigned") != "derived":
        return
    derived = info.entry.get("derive") or {}
    for path in info.primary_paths:
        name = path[0]
        if len(path) != 1 or name in properties or name in derived or (name,) in info.read_only:
            continue
        raise BuldozError(
            f"{info.type_name}: set {info.names.get('/' + name, name)!r}: the identifier is derived from it and the "
            "registry declares no autoname for it (e.g. a name built from buldoz.get_stack())", origin, code="fe.missing_required")


def _json_text_as_structure(info: _TypeInfo, name: str, value: Any) -> Any:
    """A JSON text given for a property the schema types as an object (or
    array) is decoded: Pulumi-classic programs write
    ``assume_role_policy=json.dumps({...})`` where CloudFormation takes the
    document itself. Applies to a literal string (tokens inside JSON strings
    survive, ``f'{{"Resource": "{queue.arn}"}}'``) and to a text built by
    ``.apply()``/``Output.format``/``Output.concat`` whose unknown parts sit
    inside JSON strings. Anything else is left as is (and the type check
    says what to pass)."""
    expected = info.resolve(info.schema.get("properties", {}).get(name, {})).get("type")
    if expected not in ("object", "array"):
        return value  # a string is acceptable, or the schema says nothing
    text, sensitive = value, False
    if isinstance(value, Output):
        sensitive = value._sensitive
        if value._known:
            text = value._value
        elif isinstance(value._value, dict) and value._value.get("$t") == "interp":
            text = "".join(_json_part(part) for part in value._value["parts"])
        else:
            return value
    if not isinstance(text, str) or text.lstrip()[:1] != ("{" if expected == "object" else "["):
        return value
    try:
        decoded = json.loads(text)
    except ValueError:
        return value
    if not isinstance(decoded, dict if expected == "object" else list):
        return value
    return Output.secret(decoded) if sensitive else decoded


def _json_part(part: Any) -> str:
    """A part of a JSON text built at synth, as text json.loads can read back:
    text as is, a value as a token. The parts ``Output.json_dumps`` (and a
    traced ``json.dumps``) add to JSON-encode a value at apply are undone, as
    decoding the text undoes that encoding: the token of the value itself,
    quoted when it stood for a whole JSON value."""
    from .output import _CEL_JSON_ESCAPE, _CEL_JSON_VALUE, _strip_private

    if isinstance(part, str):
        return part
    part = _strip_private(part)
    if isinstance(part, dict) and part.get("$t") == "cel" and part.get("src") in (_CEL_JSON_ESCAPE, _CEL_JSON_VALUE):
        token = Output(part["env"]["v"], known=False)._token()
        return token if part["src"] == _CEL_JSON_ESCAPE else f'"{token}"'
    return Output(part, known=False)._token()


def _free_form(schema: Any) -> bool:
    """Same rule as the engine's sensitive/lifecycle path check (resolve.py)."""
    if not isinstance(schema, Mapping):
        return True
    kind = schema.get("type")
    return kind in (None, "object", "array") or (isinstance(kind, list) and ("object" in kind or "array" in kind))


@functools.lru_cache(maxsize=4096)
def _pattern(pattern: str) -> Any:
    """A matcher for a registry ``pattern``, or None to skip the check.

    Registry patterns are ECMA-262 (JSON Schema); Python's ``re`` reads most
    of them. The others (``\\p{L}``, a mid-pattern ``(?i)``, ``*{1,1000}``…,
    92 top-level properties of the AWS bundle) are not checked here: this is
    an early, best-effort literal check and the provider still validates, so
    a pattern read differently (or wrongly, for the invalid ones) must not
    refuse a good value."""
    try:
        return re.compile(pattern).search
    except (re.error, OverflowError, RecursionError):
        return None


def _pattern_matches(pattern: str, value: str) -> bool | None:
    matcher = _pattern(pattern)
    return None if matcher is None else bool(matcher(value))


def _check_literal(info: _TypeInfo, schema: dict[str, Any], value: Any, path: list[Any], origin: Any) -> None:
    """Literal checks of the schema subset (12 § B2): type, enum, pattern,
    lengths, bounds. Values that are not literals at synth are skipped."""
    from .output import END, START

    if isinstance(value, dict) and "$t" in value:
        return
    where = info.display(path)
    expected = schema.get("type")
    kinds = {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "array": lambda v: isinstance(v, list),
        "object": lambda v: isinstance(v, dict),
    }
    if isinstance(expected, str) and expected in kinds and not kinds[expected](value):
        hint = ""
        if expected in ("object", "array") and isinstance(value, str):
            hint = (f": pass the {'dict' if expected == 'object' else 'list'} itself (CloudFormation JSON properties "
                    "take the structure; a JSON text is only decoded when it is a literal or built with .apply())")
        elif expected == "array" and not isinstance(value, (list, str, Mapping)):
            hint = f": wrap it in a list ([{where.rsplit('.', 1)[-1]}])"
        raise BuldozError(f"{info.type_name}: {where} must be {expected}, got {type(value).__name__}{hint}", origin, code="fe.invalid_value")
    if "enum" in schema and value not in schema["enum"]:
        raise BuldozError(f"{info.type_name}: {where} must be one of {schema['enum']}, got {value!r}", origin, code="fe.invalid_value")
    if isinstance(value, str) and not (START in value or END in value):
        if "pattern" in schema and _pattern_matches(schema["pattern"], value) is False:
            raise BuldozError(f"{info.type_name}: {where} {value!r} does not match {schema['pattern']}", origin, code="fe.invalid_value")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise BuldozError(f"{info.type_name}: {where} is longer than {schema['maxLength']}", origin, code="fe.invalid_value")
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise BuldozError(f"{info.type_name}: {where} is shorter than {schema['minLength']}", origin, code="fe.invalid_value")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "maximum" in schema and value > schema["maximum"]:
            raise BuldozError(f"{info.type_name}: {where} must be <= {schema['maximum']}", origin, code="fe.invalid_value")
        if "minimum" in schema and value < schema["minimum"]:
            raise BuldozError(f"{info.type_name}: {where} must be >= {schema['minimum']}", origin, code="fe.invalid_value")


def _convert(info: _TypeInfo, value: Any, path: list[Any], origin: Any) -> Any:
    """IR value with snake keys mapped to registry names, checked against the schema."""
    schema = info.schema_at(path)
    if isinstance(value, Mapping) and "$t" not in value:
        declared = schema.get("properties", {})
        closed = schema.get("additionalProperties") is False and declared
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = info.child_name(path, key)
            if name is None and key in declared:
                name = key
            if name is None:
                if closed:
                    prefix = info.pointer(path) + "/"
                    candidates = [n for p, n in info.names.items()
                                  if p.startswith(prefix) and "/" not in p[len(prefix):]]
                    raise BuldozError(
                        f"{info.type_name}: unknown key {key!r} in {info.display(path)}"
                        + did_you_mean(key, candidates),
                        origin, code="fe.unknown_property",
                    )
                name = key
            out[name] = _convert(info, item, [*path, name], origin)
        for required in schema.get("required", []) if path else []:
            if required not in out and info.pointer([*path, required]) not in info.add_pointers:
                raise BuldozError(
                    f"{info.type_name}: missing {info.display([*path, required]).rsplit('.', 1)[-1]!r} "
                    f"in {info.display(path)}", origin, code="fe.missing_required"
                )
        return out
    if isinstance(value, list):
        return [_convert(info, item, [*path, i], origin) for i, item in enumerate(value)]
    _check_literal(info, schema, value, path, origin)
    return value


# ============================================================================ resources


class Resource:
    """Base of every resource class (``buldoz.providers.<ns>.<Type>``)."""

    _info: _TypeInfo

    def __init__(
        self,
        resource_name: str,
        args: Any = None,
        opts: ResourceOptions | None = None,
        *,
        key: str | None = None,
        sinks: Mapping[str, str] | None = None,
        **props: Any,
    ):
        origin = node_origin()
        info = self._info
        state = program()
        _check_no_token(resource_name, "a resource name", origin)
        _check_no_token(key, "a key", origin)
        if opts is not None and not isinstance(opts, ResourceOptions):
            raise BuldozError("opts must be a ResourceOptions", origin, code="fe.invalid_option")
        opts = opts or ResourceOptions()

        from .components import components_of, inherited_options, parent_of, providers_of

        segment = address_segment(resource_name, key, origin)
        parent = parent_of(opts)
        inherited = inherited_options(parent)  # protect, retain_on_delete, depends_on, aliases (12 § B5)
        opts = _inherit(opts, inherited)
        prefix = _prefix_of(parent)
        chain = components_of(parent)
        if chain:
            origin = {**origin, "components": chain}
        address = f"{prefix}/{segment}" if prefix else segment
        if len(address) > 256:
            raise BuldozError(f"address {address!r} is longer than 256 characters", origin, code="fe.invalid_name")
        if address in state.resources:
            first_resource = state.resources[address]
            first = first_resource._origin
            hint = ""
            if first_resource._info.type_name != info.type_name:
                # Pulumi's URN holds the type, so a role and a function can both be "worker" there.
                from ._hints import camel_to_snake

                suggestion = f"{resource_name}-{camel_to_snake(info.type_name.rsplit(':', 1)[-1]).replace('_', '-')}"
                hint = f"; an address does not include the type (unlike a Pulumi URN): name this one e.g. {suggestion!r}"
            raise BuldozError(
                f"address {address!r} is declared twice (first at {first.get('file')}:{first.get('line')}, "
                f"{first_resource._info.type_name}){hint}", origin, code="fe.duplicate_address"
            )
        self._name, self._key, self._address, self._origin = resource_name, key, address, origin
        self._filled: dict[str, str] | None = None  # 12 § A9: property -> what filled it (set_/add_)

        # None means "not set", as in Pulumi: the property is left out (and a
        # naming property gets its autoname), whichever way it is passed.
        given: dict[str, Any] = {}
        if args is not None:
            given.update(args if isinstance(args, Mapping) else vars(args))
        given.update(props)
        given = {k: v for k, v in given.items() if v is not None}

        provider = opts.provider
        if provider is None:
            provider = providers_of(parent).get(info.ns) or _default_provider(info.ns, origin)
        if not isinstance(provider, Provider) or provider.ns != info.ns:
            raise BuldozError(f"provider of {info.type_name} must be a {info.ns}.Provider", origin, code="fe.wrong_provider")

        properties: dict[str, Any] = {}
        sensitive_paths: list[list[Any]] = []
        tags = None
        _check_property_names(info, given, origin)
        for snake, value in given.items():
            name = info.top.get(snake)
            if name is None:
                name = snake  # a registry name (checked above)
            if (name,) in info.read_only:
                raise BuldozError(f"{info.type_name}.{snake} is read-only (assigned by the provider)", origin, code="fe.read_only")
            if name == info.tag_property:
                tags = value
                continue
            value = _json_text_as_structure(info, name, value)
            marks: Marks = []
            properties[name] = _convert(info, to_ir(value, (name,), marks), [name], origin)
            sensitive_paths += [info.mark_path(path) for path, _ in marks]

        if info.tag_property:
            tag_marks: Marks = []
            merged = _merge_tags(provider.default_tags, tags, origin, tag_marks)
            if merged:
                keys = sorted(merged)
                if info.tag_format == "list_kv":
                    properties[info.tag_property] = [{"Key": k, "Value": merged[k]} for k in keys]
                    tag_paths = [[info.tag_property, keys.index(p[1]), "Value"] for p, _ in tag_marks]
                else:
                    properties[info.tag_property] = {k: merged[k] for k in keys}
                    tag_paths = [[info.tag_property, p[1]] for p, _ in tag_marks]
                sensitive_paths += [info.mark_path(p) for p in tag_paths]
        elif tags is not None:
            raise BuldozError(f"{info.type_name} has no tags", origin, code="fe.unknown_property")

        for pointer, meta in info.meta.items():  # 12 § A5: omitted naming property → autoname
            if "autoname" in meta and pointer.count("/") == 1 and pointer[1:] not in properties:
                properties[pointer[1:]] = autoname_value(resource_name, meta["autoname"], origin)

        _check_derived_identity(info, properties, origin)
        for required in info.schema.get("required", []):
            if required not in properties and f"/{required}" not in _autonamed(info) \
                    and f"/{required}" not in info.add_pointers:  # 12 § A9: checked when synth ends
                raise BuldozError(
                    f"{info.type_name}: missing required property {info.names.get('/' + required, required)!r}",
                    origin, code="fe.missing_required",
                )

        node: dict[str, Any] = {
            "address": address,
            "type": info.type_name,
            "backend": provider.backend_id,
            "properties": dict(sorted(properties.items())),
            "origin": origin,
        }
        lifecycle = _lifecycle(info, opts, origin)
        if lifecycle:
            node["lifecycle"] = lifecycle
        # 12 § B5: a component in depends_on stands for the resources under it, expanded when synth ends
        from .components import ComponentResource, check_not_inside

        check_not_inside(opts.depends_on, address, "resource", origin)
        self._depends_on_components = [d for d in opts.depends_on if isinstance(d, ComponentResource)]
        aliases = _aliases(opts.aliases, resource_name, key, prefix, origin)
        for stack, previous in inherited["alias_prefixes"]:  # the parent component's previous prefixes
            alias = {"address": f"{previous}/{segment}", **({"stack": stack} if stack is not None else {})}
            if alias not in aliases:
                aliases.append(alias)
        aliases += _implicit_aliases(address, aliases)
        if aliases:
            node["aliases"] = aliases
        if opts.import_ is not None:
            node["adopt"] = _adopt(info, opts.import_, origin)
        for snake in opts.additional_secret_outputs:
            sensitive_paths.append(info.snake_path(snake, origin))
        if sensitive_paths:
            node["sensitive_paths"] = _minimal_paths(sensitive_paths)
        if sinks:
            node["sinks"] = {".".join(map(str, info.snake_path(k, origin))): uri for k, uri in sorted(sinks.items())}
        self._node = node
        self._provider = provider
        state.resources[address] = self
        state.registries_used.add(info.ns)
        arm()

    # ------------------------------------------------------------------ attributes

    def _ref(self, path: list[Any]) -> dict[str, Any]:
        info = self._info

        def names(current: list[Any], snake: str) -> str:
            name = info.child_name(current, snake)
            return name if name is not None else snake

        return {"$t": "ref", "address": self._address, "path": list(path), "_names": names}

    if TYPE_CHECKING:
        # Typed per class by `bdz sdk stubs`; Pulumi's `id` is the primary identifier.
        id: Output[Any]
    else:  # hidden from type checkers, so the generated stubs can flag unknown attributes
        def __getattr__(self, snake: str) -> Output:
            if snake.startswith("_"):
                raise AttributeError(snake)
            info = self._info
            name = info.top.get(snake)
            if name is None and snake in info.schema.get("properties", {}):
                name = snake
            if name is None:
                if snake == "id":
                    return self._identifier()
                raise AttributeError(f"{info.type_name} has no attribute {snake!r}{info.hint(snake)}\n"
                                     f"  attributes: id, {', '.join(sorted(info.top))}")
            return Output(self._ref([name]), known=False)

    def _identifier(self) -> Output:
        """``resource.id``, as in Pulumi: the type's primary identifier (the
        bucket name, the queue URL, the VPC id), known as soon as it is (an
        autoname is known at plan). A composite identifier is its parts
        joined with ``|``, Cloud Control's format; a type without one, the
        whole identifier (``ref`` with an empty path, 01)."""
        paths = self._info.primary_paths
        if not paths:
            return Output(self._ref([]), known=False)
        parts: list[Any] = []
        for path in paths:
            if parts:
                parts.append("|")
            parts.append(Output(self._ref(path), known=False))
        return parts[0] if len(parts) == 1 else Output.concat(*parts)

    @property
    def address(self) -> str:
        return self._address

    def __repr__(self) -> str:
        return f"<{self._info.type_name} {self._address}>"


def _inherit(opts: ResourceOptions, inherited: dict[str, Any]) -> ResourceOptions:
    """``opts`` with the parent component's protect / retain_on_delete (when
    unset) and depends_on (added), as Pulumi children inherit them."""
    if inherited["protect"] is None and inherited["retain_on_delete"] is None and not inherited["depends_on"]:
        return opts
    out = copy.copy(opts)
    if out.protect is None:
        out.protect = inherited["protect"]
    if out.retain_on_delete is None:
        out.retain_on_delete = inherited["retain_on_delete"]
    out.depends_on = [*inherited["depends_on"], *opts.depends_on]
    return out


def _autonamed(info: _TypeInfo) -> set[str]:
    return {p for p, meta in info.meta.items() if "autoname" in meta}


def autoname_value(name: str, spec: Mapping[str, Any], origin: Any) -> dict[str, Any]:
    """``{"$t": "autoname", "prefix", "suffix_len"}`` (01, 12 § A5).

    The prefix is the logical name sanitized to the naming property's rules:
    case applied, characters outside ``charset`` replaced by ``-`` (or dropped
    when ``-`` is not allowed), truncated so that ``prefix + "-" + suffix
    [+ ending]`` fits ``max_len`` — the prefix is cut, never the suffix. Room
    for ``ending`` (``.fifo``) is always reserved when the registry declares
    one: its CEL ``when`` is evaluated by the engine at plan, and a prefix one
    ending shorter than possible is always valid. The engine resolves the full
    name (``prefix-<suffix>[ending]``) at plan."""
    charset = re.compile(spec["charset"])
    case = spec.get("case", "any")
    suffix_len = int(spec.get("suffix_len", 7))
    ending = len(spec["ending"]["text"]) if isinstance(spec.get("ending"), Mapping) else 0
    text = name.lower() if case == "lower" else name.upper() if case == "upper" else name
    dash = "-" if charset.fullmatch("-") else ""
    prefix = "".join(c if charset.fullmatch(c) else dash for c in text)
    if dash:
        prefix = re.sub("-{2,}", "-", prefix)
    room = int(spec["max_len"]) - suffix_len - len(dash) - ending
    prefix = prefix[: max(room, 0)].strip("-_.")
    if not prefix:
        raise BuldozError(
            f"cannot autoname from {name!r}: nothing left after sanitizing to {spec['charset']} "
            f"(max {spec['max_len']}); set the name explicitly",
            origin, code="fe.invalid_name",
        )
    return {"$t": "autoname", "prefix": prefix, "suffix_len": suffix_len}


def _prefix_of(parent: Any) -> str:
    if parent is None:
        return ""
    prefix = getattr(parent, "_address_prefix", None)  # ComponentResource (6c)
    return prefix or ""


def _minimal_paths(paths: list[list[Any]]) -> list[list[Any]]:
    """Sorted, without duplicates and without paths below another one."""
    unique = sorted({tuple(p) for p in paths}, key=lambda p: (len(p), str(p)))
    kept: list[tuple] = []
    for path in unique:
        if not any(path[:len(k)] == k for k in kept):
            kept.append(path)
    return sorted((list(p) for p in kept), key=str)


def _merge_tags(defaults: Mapping[str, Any], given: Any, origin: Any, marks: Marks | None = None) -> dict[str, Any]:
    tags: dict[str, Any] = dict(defaults or {})
    if isinstance(given, Mapping):
        tags.update(given)
    elif isinstance(given, list):
        for item in given:
            if not isinstance(item, Mapping):
                raise BuldozError("tags must be a mapping or a list of {key, value}", origin, code="fe.invalid_value")
            k = item.get("key", item.get("Key"))
            v = item.get("value", item.get("Value"))
            tags[k] = v
    elif given is not None:
        raise BuldozError("tags must be a mapping", origin, code="fe.invalid_value")
    for k in tags:
        _check_no_token(k, "a tag key", origin)
        if not isinstance(k, str) or k.startswith(("buldoz:", "buldoz-")):
            raise BuldozError(
                f"tag key {k!r}: buldoz: / buldoz- tags are ownership markers managed by the engine (03)", origin, code="fe.ownership_tag"
            )
    return {k: to_ir(v, ("Tags", k), marks) for k, v in tags.items()}


def _lifecycle(info: _TypeInfo, opts: ResourceOptions, origin: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if opts.protect:
        out["protect"] = True
    if opts.retain_on_delete:
        out["retain_on_delete"] = True
    if opts.ignore_changes:
        out["ignore_changes"] = [info.snake_path(p, origin) for p in opts.ignore_changes]
    if opts.replace_on_changes:
        out["replace_on_paths"] = [info.snake_path(p, origin) for p in opts.replace_on_changes]
    if opts.replacement_trigger is not None:
        marks: Marks = []
        out["replace_on"] = [to_ir(opts.replacement_trigger, ("lifecycle", "replace_on"), marks)]
        if any(literal for _, literal in marks):
            # lifecycle values have no sensitive_paths: the plaintext would sit unmarked in the IR (15)
            raise BuldozError("replacement_trigger holds a sensitive value: use a secret_ref(...), a resource "
                              "attribute, or nonsensitive(...) of a digest of it", origin, code="fe.sensitive_literal")
    if opts.delete_before_replace:
        out["create_before_destroy"] = False
    if opts.depends_on:
        from .components import ComponentResource

        addresses = []
        for dep in opts.depends_on:
            if isinstance(dep, ComponentResource):
                continue  # its resources, when synth ends (components.expand_component_dependencies)
            if not isinstance(dep, Resource):
                raise BuldozError("depends_on takes resources and components", origin, code="fe.invalid_option")
            addresses.append(dep.address)
        if addresses:
            out["depends_on"] = sorted(set(addresses))
    if opts.custom_timeouts is not None:
        timeouts = opts.custom_timeouts
        if isinstance(timeouts, Mapping):
            timeouts = CustomTimeouts(**timeouts)
        ir = timeouts.to_ir()
        if ir:
            out["timeouts"] = ir
    return out


def _aliases(aliases: list[Any], name: str, key: str | None, prefix: str, origin: Any) -> list[dict[str, Any]]:
    out = []
    for alias in aliases:
        if isinstance(alias, str):
            out.append({"address": alias})
            continue
        if not isinstance(alias, Alias):
            raise BuldozError("aliases take Alias(...) or address strings", origin, code="fe.invalid_option")
        alias_prefix = _prefix_of(alias.parent) if alias.parent is not None else prefix
        segment = address_segment(alias.name or name, alias.key if alias.key is not None else key, origin)
        entry = {"address": f"{alias_prefix}/{segment}" if alias_prefix else segment}
        if alias.stack is not None:
            entry["stack"] = alias.stack
        out.append(entry)
    return out


def _implicit_aliases(address: str, explicit: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aliases from ``group(moved_from=)`` and the engine's ``previous_stacks``
    (a stack rename, 14 § Declaring a move), after the explicit ones."""
    from .components import moved_from_aliases
    from .synth import runtime

    seen = {(a.get("stack"), a["address"]) for a in explicit}
    out = []
    renamed = [{"stack": s, "address": address} for s in runtime.hello().get("previous_stacks") or []]
    for alias in moved_from_aliases(address) + renamed:
        if (alias["stack"], alias["address"]) not in seen:
            seen.add((alias["stack"], alias["address"]))
            out.append(alias)
    return out


def _adopt(info: _TypeInfo, import_: Any, origin: Any) -> dict[str, Any]:
    from .options import Adopt

    extra: dict[str, Any] = {}
    if isinstance(import_, Adopt):
        if import_.if_missing not in ("fail", "create"):
            raise BuldozError(f"Adopt(if_missing={import_.if_missing!r}): use 'fail' or 'create'", origin, code="fe.invalid_option")
        if import_.if_missing != "fail":
            extra["if_missing"] = import_.if_missing
        if import_.takeover:
            extra["takeover"] = True
        import_ = import_.identifier
    if isinstance(import_, Mapping):
        identifier = {info.top.get(k, k): v for k, v in import_.items()}
    elif len(info.primary) == 1:
        identifier = {info.primary[0]: import_}
    else:
        raise BuldozError(
            f"{info.type_name} has a composite identifier {info.primary}: pass import_ as a dict", origin, code="fe.invalid_option"
        )
    _check_no_token(identifier, "import_", origin)
    return {"identifier": identifier, **extra}


def resource_class(type_name: str, entry: dict[str, Any]) -> type[Resource]:
    class_name = re.split(r"[:/]", type_name)[-1].split("@")[0]
    info = _TypeInfo(type_name, entry)
    doc = entry.get("description") or f"{type_name} (built from the registry)."
    namespace: dict[str, Any] = {"_info": info, "__doc__": doc, "__module__": f"buldoz.providers.{info.ns}"}
    if info.methods:
        from .compound import add_methods

        add_methods(namespace, info)
    return type(class_name, (Resource,), namespace)
