"""The project-provider authoring surface (19 § Authoring, PP1/PP2): declared
``project.Resource`` classes compile into valid registry entries — the
not-observable flag, create_only without ``update``, per-property metadata,
``schema_version``, ``tags`` ownership — deterministically; the error
classes carry the 05 taxonomy."""

from __future__ import annotations

from typing import Any

import pytest

from buldoz_core.hashing import digest
from buldoz_core.schema import validator
from buldoz_provider import project


class Webhook(project.Resource):
    """A webhook registered on the internal hooks API."""

    schema_version = 2
    url: project.Input[str]
    token: project.Input[str] = project.input(sensitive=True, required=False)
    retries: project.Input[int] = project.input(default=3)
    pinned: project.Input[bool] = project.input(create_only=True)
    hook_id: project.Output[str] = project.output(identifier=True)
    etag: project.Output[str] = project.output()

    def create(self, desired, ctx): ...

    def read(self, identifier, ctx): ...

    def update(self, identifier, desired, prior, ctx): ...

    def delete(self, identifier, prior, ctx): ...


class Marker(project.Resource):
    note: project.Input[str]
    marker_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx): ...


def test_compiled_entry_is_a_valid_registry_entry():
    entry = project.compile_entry(Webhook, "hooks")
    assert not list(validator("registry-entry").iter_errors(entry))
    assert entry["type"] == "hooks:Webhook"
    assert entry["identity"] == {"primary": [["hook_id"]], "location": "global", "assigned": "provider"}
    assert entry["ownership"] == {"strategy": "state_only", "idempotency": "none"}
    assert entry["observe"] == {"bulk": False, "selectors": ["by_ids"]}  # read -> observable
    assert entry["read_only"] == [["etag"], ["hook_id"]]
    assert entry["schema"]["required"] == ["pinned", "url"]  # a default fills retries, token is optional
    assert entry["schema"]["properties"]["retries"] == {"type": "integer"}
    assert entry["names"]["/hook_id"] == "hook_id"
    assert entry["properties"] == {"/retries": {"default": 3}, "/token": {"sensitive": True}}
    assert entry["create_only"] == [["pinned"]]  # update exists: only the flagged input
    assert entry["description"] == "A webhook registered on the internal hooks API."
    assert entry["schema_version"] == 2  # 19 § State: the engine upgrades older rows
    assert project.compile_entry(Marker, "hooks")["schema_version"] == 1


class Tagged(project.Resource):
    ownership = "tags"
    name: project.Input[str]
    labels: project.Input[dict] = project.input(required=False, tags=True)
    tagged_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx): ...

    def read(self, identifier, ctx): ...

    def list(self, ctx): ...


def test_tags_ownership_compiles_to_by_owner_observe():
    entry = project.compile_entry(Tagged, "hooks")
    assert not list(validator("registry-entry").iter_errors(entry))
    assert entry["ownership"] == {"strategy": "tags", "tag_property": [["labels"][0]], "tag_format": "map",
                                  "tag_on_create": True, "tag_api": "inline", "idempotency": "none"}
    assert entry["observe"]["selectors"] == ["by_ids", "by_owner"] and entry["observe"]["bulk"] is True
    assert "labels" in entry["schema"]["properties"] and entry["schema"]["properties"]["labels"]["type"] == "object"


@pytest.mark.parametrize(
    ("attrs", "message"),
    [
        ({"ownership": "markers"}, "ownership is"),
        ({"ownership": "tags", "list": None}, r"needs read\(\) and list\(\)"),
        ({"ownership": "state_only"}, "tags=True needs ownership"),
    ],
)
def test_tags_ownership_errors(attrs, message):
    namespace = {"__annotations__": dict(Tagged.__annotations__), "labels": project.input(tags=True),
                 "tagged_id": project.output(identifier=True), "create": Tagged.create, "read": Tagged.read,
                 "list": Tagged.list, **attrs}
    cls = type("Bad", (project.Resource,), namespace)
    with pytest.raises(project.ProjectError, match=message):
        project.compile_entry(cls, "hooks")


def test_tags_field_must_be_a_dict_input():
    cls = type("Bad", (project.Resource,), {
        "__annotations__": {"labels": project.Input[str], "i": project.Output[str]}, "ownership": "tags",
        "labels": project.input(tags=True), "i": project.output(identifier=True),
        "create": Tagged.create, "read": Tagged.read, "list": Tagged.list})
    with pytest.raises(project.ProjectError, match="tags=True is for a dict input"):
        project.compile_entry(cls, "hooks")


def test_error_classes_carry_the_taxonomy():
    assert project.Throttled("slow down", retry_after=2.0).error_class == "Throttled"
    err = project.NotFound("gone")
    assert (err.error_class, err.code, err.message) == ("NotFound", "NotFound", "gone")
    assert project.Invalid("x", code="BadUrl").code == "BadUrl"
    assert issubclass(project.Fatal, project.Error)


def test_no_read_is_the_not_observable_flag_and_no_update_replaces():
    entry = project.compile_entry(Marker, "hooks")
    assert not list(validator("registry-entry").iter_errors(entry))
    assert entry["observe"]["selectors"] == []  # 19 § Not observable resources
    assert entry["create_only"] == [["note"]]  # no update: every input is create_only


def test_compilation_is_deterministic():
    one, two = (project.compile_entries([Webhook, Marker], "hooks") for _ in range(2))
    assert one == two
    assert [digest(e) for e in one.values()] == [digest(e) for e in two.values()]
    assert list(one) == ["hooks:Marker", "hooks:Webhook"]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"create": lambda self, d, c: None}, "identifier=True"),  # no identifier output
        ({"x": project.Input[str]}, "implements create"),  # annotation via namespace below
        ({"create": lambda self, d, c: None, "i": project.output(identifier=True),
          "__annotations__": {"i": project.Output[str], "j": str}}, "project.Input"),
    ],
)
def test_declaration_errors(body, message):
    namespace = {"__annotations__": {}, **body}
    cls = type("Bad", (project.Resource,), namespace)
    with pytest.raises(project.ProjectError, match=message):
        project.compile_entry(cls, "hooks")


def test_mismatched_annotation_and_options_are_refused():
    cls = type("Bad", (project.Resource,), {
        "__annotations__": {"name": project.Input[str]},
        "name": project.output(identifier=True),
    })
    with pytest.raises(project.ProjectError, match=r"annotation with project\.output"):
        project.compile_entry(cls, "hooks")


def test_unsupported_type_is_refused():
    cls = type("Bad", (project.Resource,), {
        "__annotations__": {"when": project.Input[complex], "i": project.Output[str]},
        "i": project.output(identifier=True),
        "create": lambda self, d, c: None,
    })
    with pytest.raises(project.ProjectError, match="unsupported type"):
        project.compile_entry(cls, "hooks")


def test_duplicate_class_names_are_refused():
    other = type("Marker", (project.Resource,), {
        "__annotations__": {"i": project.Output[str]},
        "i": project.output(identifier=True),
        "create": lambda self, d, c: None,
        "__module__": "elsewhere",
    })
    with pytest.raises(project.ProjectError, match="one type per name"):
        project.compile_entries([Marker, other], "hooks")


def test_string_annotations_resolve():
    # This module has ``from __future__ import annotations``: every class
    # above already declares through string annotations.
    entry = project.compile_entry(Marker, "hooks")
    assert entry["schema"]["properties"]["note"] == {"type": "string"}


class Runner(project.Resource):
    """Fields named like operations, any-typed inputs and timeouts (PP4, bdz.Command's needs)."""

    timeouts = {"create": "PT10M", "delete": "PT1M"}
    create_before_destroy = False
    create_command: project.Input[Any] = project.input(name="create")
    delete_command: project.Input[Any] = project.input(name="delete", required=False)
    run_id: project.Output[str] = project.output(identifier=True, name="id")

    def create(self, desired, ctx): ...

    def update(self, identifier, desired, prior, ctx): ...


def test_property_names_any_type_and_timeouts():
    entry = project.compile_entry(Runner, "cmd")
    assert validator("registry-entry").is_valid(entry)
    assert entry["schema"]["properties"]["create"] == {}  # any JSON value
    assert entry["schema"]["required"] == ["create"]
    assert entry["names"] == {"/create": "create", "/delete": "delete", "/id": "id"}
    assert entry["identity"]["primary"] == [["id"]]
    assert entry["timeouts"] == {"create": "PT10M", "delete": "PT1M"}
    assert entry["cbd_default"] is False


@pytest.mark.parametrize(("timeouts", "message"), [
    ({"read": "PT1M"}, "timeouts maps create, update, delete"),
    ({"create": "10 minutes"}, "ISO 8601"),
])
def test_bad_timeouts_are_refused(timeouts, message):
    cls = type("Bad", (Runner,), {"timeouts": timeouts, "__module__": __name__})
    with pytest.raises(project.ProjectError, match=message):
        project.compile_entry(cls, "cmd")


def test_an_operation_named_attribute_points_at_name():
    class Clash(project.Resource):
        delete: project.Input[str]
        ident: project.Output[str] = project.output(identifier=True)

        def create(self, desired, ctx): ...

    with pytest.raises(project.ProjectError, match=r"project.input\(name='delete'\)"):
        project.compile_entry(Clash, "cmd")


def test_two_fields_with_one_name_are_refused():
    class Twice(project.Resource):
        a: project.Input[str] = project.input(name="b")
        b: project.Input[str]
        ident: project.Output[str] = project.output(identifier=True)

        def create(self, desired, ctx): ...

    with pytest.raises(project.ProjectError, match="two fields named 'b'"):
        project.compile_entry(Twice, "cmd")
