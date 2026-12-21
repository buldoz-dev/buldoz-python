"""The project-provider authoring surface (19 § Authoring, PP1): declared
``project.Resource`` classes compile into valid registry entries — the
not-observable flag, create_only without ``update``, per-property metadata —
deterministically."""

from __future__ import annotations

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
