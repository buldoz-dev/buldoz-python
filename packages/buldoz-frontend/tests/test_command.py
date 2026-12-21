"""``buldoz.command.Command`` (19 § bdz.Command, PP4): the typed wrapper of
the ``buldoz:command`` built-in — the node it emits (argv, string, callable
forms; ``replace_on_paths`` over every input without ``update=``; triggers as
``replace_on``; ``secret_outputs``), the namespace it finds from hello's
``builtin`` mark, refs to ``stdout``/``stderr`` refused with the way out."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from buldoz_core.registry import write_bundle


@pytest.fixture
def command_bundle(tmp_path: Path) -> Path:
    from buldoz_provider.builtins import builtin
    from buldoz_provider.host import collect_types
    from buldoz_provider.project import compile_entries

    entries = compile_entries(collect_types(builtin("buldoz:command").load()), "cmd")
    write_bundle(tmp_path / "cmd-bundle", ns="cmd", version="sha256:" + "0" * 64, entries=list(entries.values()))
    return tmp_path / "cmd-bundle"


@pytest.fixture
def run(tmp_path: Path, command_bundle: Path):
    from buldoz.testing import synth

    (tmp_path / "ops").mkdir()
    (tmp_path / "ops" / "__init__.py").write_text("")
    (tmp_path / "ops" / "seed.py").write_text("def seed(call):\n    return 'seeded'\n")
    (tmp_path / "other.py").write_text("def nope(call):\n    return None\n")

    def go(src: str, *, builtins: dict[str, str] | None = None, **kwargs: Any) -> dict[str, Any]:
        path = tmp_path / "main.py"
        path.write_text("import buldoz\nfrom buldoz.command import Command\n" + textwrap.dedent(src), "utf-8")
        return synth(path, registries={"cmd": command_bundle},
                     builtins={"cmd": "command"} if builtins is None else builtins,
                     code={"cmd": ["ops"]}, **kwargs)

    return go


def node(ir: dict[str, Any], address: str) -> dict[str, Any]:
    return next(n for n in ir["resources"] if n["address"] == address)


def test_argv_and_string_forms_and_any_change_replaces(run):
    ir = run('''
        Command("seed", create=["./seed.sh", "--db", "x"], delete="./unseed.sh || true", dir="ops",
                environment={"STAGE": "dev"})
    ''')
    seed = node(ir, "seed")
    assert seed["type"] == "cmd:Command"
    assert seed["backend"] == "cmd.default"
    assert ir["backends"]["cmd.default"] == {"kind": "cmd", "config": {}}
    assert seed["properties"] == {"create": ["./seed.sh", "--db", "x"], "delete": "./unseed.sh || true",
                                  "dir": "ops", "environment": {"STAGE": "dev"}}
    # no update=: every input replaces (19 § bdz.Command)
    assert seed["lifecycle"] == {"replace_on_paths": [["create"], ["delete"], ["dir"], ["environment"],
                                                      ["interpreter"], ["update"]]}


def test_update_command_plans_updates_and_triggers_replace(run):
    ir = run('''
        first = Command("first", create="echo one")
        Command("second", create=["echo", first.id], update=["echo", "again"], interpreter=["/bin/bash", "-c"],
                triggers=[first.id, "v2"])
    ''')
    second = node(ir, "second")
    assert second["properties"]["update"] == ["echo", "again"]
    assert second["properties"]["interpreter"] == ["/bin/bash", "-c"]
    life = second["lifecycle"]
    assert "replace_on_paths" not in life  # an update command: input changes update
    assert life["replace_on"] == [{"$t": "ref", "address": "first", "path": ["id"]}, "v2"]


def test_a_callable_is_recorded_by_module_and_name(run):
    ir = run('''
        from ops.seed import seed
        Command("warm", create=seed, delete={"call": "ops.seed:seed"})
    ''')
    assert node(ir, "warm")["properties"]["create"] == {"call": "ops.seed:seed"}
    assert node(ir, "warm")["properties"]["delete"] == {"call": "ops.seed:seed"}


@pytest.mark.parametrize(("src", "text"), [
    ("def local(call):\n    pass\nCommand('c', create=local)\n", "defined in the program itself"),
    ("Command('c', create=lambda call: None)\n", "module-level function"),
    ("from other import nope\nCommand('c', create=nope)\n", "is not under a `code` dir"),
    ("Command('c', create=[])\n", "empty argv"),
    ("Command('c', create=[{'a': 1}])\n", "argv items are strings"),
    ("Command('c', create=42)\n", "argv list, a string"),
])
def test_bad_commands_are_refused_at_synth(run, src, text):
    from buldoz._program import BuldozError

    with pytest.raises(BuldozError) as exc:
        run(src)
    assert text in str(exc.value)
    assert exc.value.code == "fe.invalid_value"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_stdout_and_stderr_are_not_referencable(run, stream):
    from buldoz._program import BuldozError

    with pytest.raises(BuldozError) as exc:
        run(f'''
            c = Command("c", create="date")
            buldoz.export("out", c.{stream})
        ''')
    assert exc.value.code == "fe.not_referencable"
    message = str(exc.value)
    assert "recorded, not referencable" in message and "data source" in message and "project provider" in message
    assert exc.value.origin["file"] == "main.py"


def test_additional_secret_outputs_hide_the_stream_outside_the_diff(run):
    ir = run('''
        Command("c", create="cat key", opts=buldoz.ResourceOptions(additional_secret_outputs=["stdout"]))
    ''')
    c = node(ir, "c")
    assert c["properties"]["secret_outputs"] == ["stdout"]
    assert c["sensitive_paths"] == [["stdout"]]
    assert c["lifecycle"]["ignore_changes"] == [["secret_outputs"]]
    assert ["secret_outputs"] not in c["lifecycle"]["replace_on_paths"]


def test_secret_environment_values_are_marked(run):
    ir = run('''
        Command("c", create="psql", environment={"PGPASSWORD": buldoz.secret_ref("env:PGPASSWORD"), "A": "b"})
    ''')
    env = node(ir, "c")["properties"]["environment"]
    assert env["A"] == "b" and env["PGPASSWORD"]["$t"] == "secret"


def test_the_providers_namespace_serves_the_same_wrapper(run):
    ir = run('''
        from buldoz.providers import cmd
        cmd.Command("c", create="true")
    ''')
    assert node(ir, "c")["lifecycle"]["replace_on_paths"][0] == ["create"]


def test_without_a_buldoz_command_provider(run):
    from buldoz._program import BuldozError

    with pytest.raises(BuldozError) as exc:
        run('Command("c", create="true")\n', builtins={})
    assert exc.value.code == "fe.no_provider"
    assert 'project = "buldoz:command"' in str(exc.value)


def test_triggers_refuse_a_sensitive_literal(run):
    from buldoz._program import BuldozError

    with pytest.raises(BuldozError) as exc:
        run('Command("c", create="true", triggers=[buldoz.Output.secret("x")])\n')
    assert exc.value.code == "fe.sensitive_literal"


def test_dynamic_names_project_providers():
    import buldoz
    from buldoz._program import BuldozError

    with pytest.raises(BuldozError) as exc:
        buldoz.dynamic.ResourceProvider  # noqa: B018 - the use raises
    assert "project provider" in str(exc.value) and "buldoz.command.Command" in str(exc.value)
