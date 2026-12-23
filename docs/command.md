# Running commands: `bdz.Command`, and when to write a project provider

Normative text: the engine's spec
[19 § bdz.Command](https://github.com/buldoz-dev/buldoz/blob/main/docs/specs/m0/19-project-providers.md#bdzcommand-the-first-built-in).
This page is the program author's view, with the migration notes from
Terraform and Pulumi.

## Declare it, use it

```toml
# buldoz.toml
[providers]
cmd = { project = "buldoz:command", code = ["ops"] }   # allow.run is implied
```

```python
# main.py
import buldoz
from buldoz.command import Command
from ops.seed import warm_cache                     # a function in a `code` dir

db_seed = Command("seed-db",
    create=["./ops/seed.sh", db.endpoint],           # argv: executed directly, no shell
    delete="./ops/unseed.sh || true",                # string: run with /bin/sh -c (interpreter=[...])
    environment={"PGPASSWORD": buldoz.secret_ref("ssm:/db/password")},
    triggers=[schema_hash])                          # a change replaces: delete, then create
Command("warm", create=warm_cache, opts=buldoz.ResourceOptions(depends_on=[db_seed]))
```

`buldoz:command` is a project provider that ships with the SDK: the
`[providers]` key (`cmd`) is its namespace (`cmd:Command` in the plan), its
worker is the only place a command runs (synth never spawns anything), and
`buldoz.lock` pins the SDK's code and your `code` dirs by fingerprint — a
plan applies exactly what was reviewed.

| Argument | Meaning |
|---|---|
| `create` | Required. An argv list, a string (shell), or a function. |
| `update` | Optional. Present: an input change runs it (an `update` in the plan). Absent: **any change replaces** — the delete command, then the create command. |
| `delete` | Optional. Runs on delete and on the delete half of a replace, **also after the node left the program** (the row keeps it). It MUST be idempotent: an interrupted delete runs again. Absent: delete only forgets the row. |
| `environment` | Variables added to the command's (it inherits the worker's: the engine's allowlist plus the entry's `pass_env`/`env`). A `secret_ref` is resolved at apply, in the worker's memory; the row keeps its HMAC. |
| `dir` | Working directory, relative to the project root (default the root). |
| `interpreter` | Runs the string form (default `["/bin/sh", "-c"]`). |
| `triggers` | Any values: a change plans a replace (`lifecycle.replace_on`), the plan naming the trigger (`replace: trigger 2 (db.endpoint) changed`). |
| `opts` | The usual `ResourceOptions`; `additional_secret_outputs=["stdout"]` also hides that stream from the log. |

A **function** is recorded as `{"call": "module:function"}`: it must be a
module-level function of a module under a `code` dir (its code is then
fingerprinted, and the worker refuses anything else). It is called with one
argument (`call.op`, `call.environment`, `call.dir`, `call.prior`,
`call.log`, `call.tmp`, `call.deadline`) and returns `None` or the text to
record as its stdout. It runs inside the worker, under its allowances:
writes outside the worker's temp dir need `allow = { write = [...] }`,
network access `allow.net`.

## What it does, and does not

- **Not observable.** The engine never reads a command back: no drift, no
  refresh, no rebuild from the cloud. It runs once, and again only when its
  inputs or triggers change. The plan marks such actions `not observable`.
- **`stdout` and `stderr` are recorded, not referencable.** The row keeps
  their `sha256:` digests, never the text. `bdz apply` shows the last 5
  lines of each command's output under its action, `bdz apply -v` all of
  them (redacted; `log` events with `--json`). `cmd.stdout` in the program is an error (`fe.not_referencable`):
  a value the program needs is a **data source**
  (`buldoz.data_source`); a script that manages something with state
  deserves **its own project provider** with a real `read`.
- **Failures are final.** A non-zero exit is `Fatal` with the exit code and
  the last lines of stderr; the action's deadline (`custom_timeouts`,
  default 10 minutes per operation) kills the process group. The engine
  never runs a command again on its own.
- **Interrupted runs.** A crash mid-command leaves the row `tainted`
  (`bdz recover` re-runs nothing); the next plan shows a
  `replace (action interrupted)`: the delete command runs first, then the
  create command.
- **Secrets in a delete.** The row holds only HMACs of secret values, each
  keeping its `secret_ref`: the engine resolves those refs again when it
  runs the delete command (fetched at delete time, never stored), so a
  `secret_ref` in `environment` reaches the delete too — at its current
  value. A value the engine cannot give back (one built from a secret, such
  as an `Output.format` over it, or a sensitive literal the program no
  longer declares) fails the delete, naming the variable: give a delete
  command its secrets as plain `secret_ref`s.

## When to write a project provider instead

`bdz.Command` is for effects without state worth reading back (seed a
database, warm a cache, notify). A script that creates something it could
read back — a webhook, a grant, a record in an internal API — is a
**project provider**: a `project.Resource` class next to the program, with
`create`/`read`/`update`/`delete`, declared as
`hooks = { project = "providers/hooks" }`. Then drift, import and rebuild
exist, and the plan diffs real fields instead of command text. A resource a
real provider serves belongs there.

## Migration notes

| From | To | Notes |
|---|---|---|
| Terraform `null_resource` / `terraform_data` with `triggers` only | no node | consumers take `ResourceOptions(replacement_trigger=…)`. |
| Terraform `null_resource` + `local-exec` | `Command` | `command` → `create` (a string keeps shell semantics, `interpreter` maps); `when = destroy` → `delete` (now it runs after the node left the program: the row keeps it); `environment` → `environment` (secrets become `secret_ref`s); `working_dir` → `dir`; `triggers` → `triggers`. |
| Pulumi `command.local.Command` | `Command` | same names (`create`, `update`, `delete`, `environment`, `dir`, `interpreter`, `triggers`); `stdout`/`stderr` are not outputs a program can use (see above); `asset_paths`/`archive_paths`, `stdin`, `logging` are not supported. |
| Pulumi `command.remote.Command` | a project provider (or a `Command` running `ssh`) | the connection becomes the provider's config. |
| Pulumi dynamic providers (`pulumi.dynamic.ResourceProvider`) | a project provider | `create`/`read`/`update`/`delete` map one to one; `check` stays; `diff` disappears (the engine diffs with the declared fields: `create_only`, defaults). The code is pinned by its fingerprint in `buldoz.lock`, not serialized into state. `buldoz.dynamic` raises with this way out. |
| `scottwinkler/shell` (`shell_script`) | a project provider, or `Command` when there is no state | its JSON-on-stdout state becomes declared outputs; a `read` makes the type observable. |
| Terraform `external` used for its effects | `Command` | reads stay data sources. |
