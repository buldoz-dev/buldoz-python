# Front-end developer-experience audit (December 2026)

Three programs (`examples/`) written the way a Pulumi user, or a model
trained on Pulumi code, writes them first, then run end to end with `bdz`
(engine at buldoz `main`, buldoz-aws `main` with a freshly built bundle,
this branch's `buldoz`) against Floci 2.6.0. Every place where the natural
code failed or was awkward is below, with where it belongs and what
happened to it.

Severity: **high** = wrong result, data exposure, or a wall a newcomer
cannot pass alone; **medium** = costs minutes per occurrence, or a model
gets it wrong every time; **low** = papercut.

Where: **F** fixed in this repository (this branch), **E** proposal for
the engine (`buldoz`), **A** proposal for the AWS provider (`buldoz-aws`).

## Friction table

### Writing the program

| # | Sev | Friction | Where | Status |
|---|---|---|---|---|
| F1 | high | `queue.id` (Pulumi: the primary identifier) was a ref with an empty path, which the engine resolves to the whole attribute map: `VpcId=vpc.id` failed at apply with the provider's `Invalid type for parameter VpcId: dict`, `bdz output` printed a map with the ownership tags. | buldoz | Fixed: `.id` is a ref to the type's primary identifier; composite identifiers are joined with `\|` (the CloudFormation form); `apply` on `.id` runs on the known value. Tests `test_id_is_the_primary_identifier`, `test_id_apply_runs_on_the_known_identifier`. Engine side: E6. |
| F2 | high | Property names are CloudFormation's in snake_case, not Terraform's: every first program is wrong in several places: `message_retention_seconds`, `visibility_timeout_seconds`, `name`, `description` (SG), `assume_role_policy`, `function=` (Permission). Errors came one at a time, with no hint. | buldoz | Fixed: all unknown properties in one error, each with a "did you mean" (the naming property for `name`, case-folded, difflib, then the words of a longer name: `url` → `queue_url`), the list of settable properties, and the type's notes when no hint explains a name ("Native mapping: zip packages only. VPC and layers …"). Same for nested keys (`unknown key 'dead_letter_arn' in redrive_policy; did you mean 'dead_letter_target_arn'?`), unknown attributes (`queue.url`), unknown services (`aws.sq`), unknown classes (`aws.sqs.Queu`), a class in the wrong service (`aws.cloudwatch.LogGroup` → `aws.logs.LogGroup`), `ResourceOptions(protec=)`. Tests in `tests/test_dx.py`. Proposal A1 (alias tables) makes the hints exact. |
| F3 | high | Errors from the program printed the CLI's traceback through `runpy` and buldoz internals (30-60 lines) before the message; the origin `file:line` was missing for options, Config and export errors. | buldoz | Fixed: a `BuldozError` prints as `main.py:12: <message>`, the source line, the hint lines, then "called from" for the program frames; other exceptions show the program frames only (`BULDOZ_SYNTH_TRACEBACK=1` for all). Options, Config and export errors carry the origin. Tests in `test_runtime.py`, `test_dx.py`. The `SynthError: ProgramFailed` header around it: E9. |
| F4 | high | No types: `buldoz` exports were invisible to pyright (lazy `__getattr__`), no `py.typed`, and `bdz sdk stubs` wrote `**props: Any` per class, so editors completed nothing and checkers caught nothing. | buldoz | Fixed: `py.typed`; a `TYPE_CHECKING` import block; `Output[T]` generic (`apply[U]`, `concat`, `format`, `Input[V]`, `Inputs`); typed `ResourceOptions`; stubs typed from the schema (one keyword per settable property, `Input[...]`, enums as `Literal`, objects as `TypedDict`s per path, read-only properties as attributes, a typed `id`, "Required:" in the docstring, Pulumi class spellings as aliases). On the naive program pyright and mypy each report all six mistakes (unknown keywords, str for int, a wrong `Literal`, `queue.url`, `protec`). Tests `test_stubs_are_typed_from_the_schema`, `test_type_checkers_see_every_export`. |
| F5 | medium | `assume_role_policy_document=json.dumps({...})` (Pulumi classic passes JSON text) failed: `must be object, got str`. The same for `redrive_policy=json.dumps(...)`, an f-string holding an Output, or `arn.apply(lambda a: json.dumps(...))`. | buldoz | Fixed: JSON text for an object/array property is decoded (literal, a known Output, an interpolation, a traced `json.dumps`) and gives the same IR as the dict; text that is not JSON says "pass the dict". Test `test_json_text_for_an_object_property_is_decoded`. |
| F6 | medium | `aws.ec2.Vpc`, `aws.ec2.SecurityGroupIngress` vs `VPC`, … : Pulumi spells acronyms as words. | buldoz | Fixed: classes resolve case-insensitively at run time (`aws.ec2.Vpc` is `VPC`), and the stubs carry the Pulumi spelling as an alias. Test `test_pulumi_class_spellings_and_hints`. |
| F7 | medium | `from buldoz import FileArchive, AssetArchive, CustomResource, InvokeOptions, export_secret, …`: `ImportError` with no hint. | buldoz | Fixed: these names import; using one raises with the Buldoz way (`code={"zip_file": ...}`, `ComponentResource`, `Output.secret`, …) and the origin. Test `test_pulumi_only_names_raise_the_buldoz_way`. |
| F8 | medium | Same name for a role and a function (`worker`): "duplicate address" with no explanation (Pulumi URNs include the type). | buldoz | Fixed: the error says that an address has no type and proposes `worker-role`-style names. Test `test_same_name_for_two_types_says_addresses_have_no_type`. |
| F9 | medium | Lambda `Function` without `function_name` was refused by the provider at apply ("Missing required parameter") with the stale bundle; with a derived identifier and no autoname the failure would come at apply. | buldoz / A | Fixed at synth: a type whose identifier is derived from a property that is not set is refused with "set 'function_name'" and the origin. Test `test_derived_identity_without_its_property_is_refused_at_synth`. Root cause: A3. |
| F10 | low | `export("bucketName", …)` refused with no suggestion. | buldoz | Fixed: "did you mean 'bucket_name'?". |
| F11 | low | No logging API next to `export` (`pulumi.log.info`). | buldoz | Fixed: `buldoz.log.debug/info/warn/error` (through the runtime's log RPC). Display: E10. |
| F12 | low | Type errors named registry paths (`RedrivePolicy.maxReceiveCount`). | buldoz | Fixed: the program's spelling (`redrive_policy.max_receive_count must be integer, got str`), with a hint for a str given for an object. |
| F13 | medium | Not served by the native mappings, each a dead end for a program written first: Lambda `vpc_config` (and layers, images, DLQ), IAM Role `managed_policy_arns` / `policies`, SG inline `ingress` / `egress`, Secrets Manager `secret_string`. The hint (F2) now names them, the examples work around them. | A | A4. Since buldoz-aws#5 (2026-12-18) Lambda `vpc_config` and Role `managed_policy_arns` / `policies` are served; SG inline rules and `secret_string` stay out by design; the rest is listed per type as data. |
| F14 | low | Floci returns queue URLs as `http://localhost:4566/...` whatever the endpoint. | Floci | Noted only. |

### Running it

| # | Sev | Friction | Where | Status |
|---|---|---|---|---|
| E1 | **high** | A secret inside a map (Lambda `environment={"variables": {"API_TOKEN": config.require_secret(...)}}`) is reported as drift on every plan (`Environment.Variables.API_TOKEN: (sensitive) → (sensitive) [drift]`, `Plan: 1 revert`), and its observed value is stored **in clear** in `state.db` (shown by `bdz state show` without `--reveal`) and written into the plan files under `.buldoz/plans`. | E | Proposal E1. Done in the engine (2026-12-18: sensitive at any depth, row schema 2). |
| E2 | high | Lambda inline code is write-only, hence sealed: the first `bdz plan` failed with `planfile.sensitive_literal` until the store had keys. The first plan had already created a plain store, so `bdz state init --kek passphrase` refused: the user must delete `.buldoz/` and run three commands (passphrase, `state init`, `state keys init`) before anything works. | E | Proposal E2. Done in the engine (2026-12-18, buldoz#3). |
| E3 | medium | No `bdz destroy` (Pulumi, Terraform and CDK all have one); `bdz apply --destroy` still needs a program that synthesizes (a broken program cannot be torn down), and its reasons read "removed from the program". | E | Proposal E3. Done in the engine (2026-12-18, buldoz#3): `bdz destroy`, `--from-state`. |
| E4 | medium | `bdz plan` shows nothing for a create (Pulumi shows the inputs), says "N value(s) known only after apply" without which, and names properties in registry spelling (`VisibilityTimeout`, `Tags.owner`) not the program's. Export lines say `added` without the value even when known at plan. | E | Proposal E4. Done in the engine (2026-12-18, buldoz#3). |
| E5 | medium | `bdz apply` prints no export values (only "Exports written: bucket_name (added)"); result lines come sorted by address at the end, with no durations and nothing streamed while a 5 s Lambda waits. | E | Proposal E5. Done in the engine (2026-12-18, buldoz#3). |
| E6 | medium | A ref with an empty path evaluates to the whole attribute map (F1's root); passed to a string property it reaches the provider as a dict. | E | Proposal E6. Done in the engine (2026-12-18): `ir.ref_path_empty`. |
| E7 | medium | Every `bdz` run of a synth leaves its `buldoz-synth-*` temp directory in `/tmp`: 265 869 of them on this machine (188 796 today, mostly test suites). | E | Proposal E7. Done in the engine (2026-12-18). |
| E8 | low | `-c key=value` overrides are per command: the plan after `apply -c visibility_timeout=120` without `-c` reverts. Expected by the design (config is in `buldoz.toml`), surprising after `pulumi config set`. | E | Docs: `pulumi-differences.md`. Optional: E8. |
| E9 | low | A program error is wrapped in `SynthError: ProgramFailed: the program exited with code 1` plus the program's own report. | E | Proposal E9. Done in the engine (2026-12-18, buldoz#3). |
| E10 | low | `buldoz.log.*` and `print` output are not shown when synth succeeds. | E | Proposal E10. Done in the engine (2026-12-18, buldoz#3). |
| E11 | low | `bdz init` takes 0.9 s and writes a program that does not use the stubs; the plans directory lives in the project while the store can be shared (`stacks/`), so two projects keep plans in two places. | E | Noted. |
| A1 | high | The bundle has no `classic_aliases`: no Pulumi/Terraform property name gets the exact hint 12 § B2 describes (only F2's guesses). | A | Proposal A1. Done in buldoz-aws (2026-12-18, buldoz-aws#5). |
| A2 | medium | Schema descriptions are stripped from the bundle: no docstrings in the stubs, nothing in hover. | A | Proposal A2. Done in buldoz-aws (2026-12-18, buldoz-aws#5). |
| A3 | high | The bundle shipped in the buldoz-aws tree is stale: Lambda `Function` has no autoname and `Permission` is provider-assigned without its `Id` autoname, so `Function("worker", ...)` fails at apply. The bundle rebuilt from the curated sources is right. | A | Proposal A3. Done in buldoz-aws (2026-12-18, buldoz-aws#5). |
| A4 | medium | See F13; the unserved properties are listed only in prose inside the type's description. | A | Proposal A4. Done in buldoz-aws (2026-12-18, buldoz-aws#5). |
| A5 | medium | Observe of a `by_owner` type lists every SQS queue of the account (~300 leftovers in Floci), which dominates plan time (2.7-2.9 s of 4.3 s for `app`). | A | Proposal A5. Done in buldoz-aws (2026-12-18, buldoz-aws#5). |
| A6 | low | Provider start costs 0.9 s per command (botocore, grpc imports). | A | Proposal A6. Provider side done in buldoz-aws (2026-12-18, buldoz-aws#5: handshake before botocore); the synth half is an engine change. |
| A7 | low | `python -m buldoz_aws.registry.build --help` builds into `./--help` and rewrites the tracked report and tag table. | A | Proposal A7. Done in buldoz-aws (2026-12-18, buldoz-aws#5). |
| A8 | low | Floci's Lambda does not return `VpcConfig`: a perpetual diff once `vpc_config` is served. | A | Checked when A4 landed (buldoz-aws#5): Floci 2.6.0 returns `VpcConfig`, no perpetual diff. |

## Proposals for the engine (`buldoz`)

**E1. Secrets nested in a property (high, security).**
`diff.py` decides sensitivity per top-level property: a property is
sensitive when the registry says so, or when its value *is* an `hmac` /
`enc` marker (`for prop, value in side.items(): if value.get("$t") in
("hmac", "enc")`). `Environment` holds the marker one map deeper, so it is
not sensitive: `view(observed, "O")` keeps the observed plaintext
`Environment.Variables.API_TOKEN`, it is compared with the applied HMAC,
and differs on every plan. `observe._scrub` replaces only registry
`sensitive_paths`, and only at `path[0]`, so the plaintext goes into the
cached observation (state) and into the plan file. Fix:
1. collect the marker paths at any depth on D and A (a walk like
   `contains_unknown`), and treat each such path as sensitive in `view`
   (skip it in O, or compare `HMAC(O)` with A, like the top level);
2. pass these paths (from the applied row, plus the desired node's) to
   `_scrub` as extra `sensitive_paths`, and make `_scrub` replace the leaf
   at the full path, not `path[0]`;
3. a store migration that re-scrubs cached observations holding plaintext
   at a marker path;
4. a test: a fake-provider type echoing a nested map with a secret leaf:
   no drift on the second plan, no plaintext in the row, the plan file or
   `state show`.

**E2. Keys on first use.** When a plan needs to seal (write-only literal,
secret) and the store has no keys: if the store is empty, run `state init
--kek passphrase` + `state keys init` with `BULDOZ_PASSPHRASE` (or prompt
on a TTY) instead of failing; otherwise fail with the exact two commands to
run. Let `state init --kek` upgrade a plain store that holds no sealed
values, instead of requiring `rm -rf .buldoz`.

**E3. `bdz destroy`.** An alias of `apply --destroy` (with `--yes`,
`--target`); when the program fails to synth, fall back to the stack's
state (the addresses, types and identifiers are there) after a confirmation
naming the synth error. Reason text: "destroy" rather than "removed from
the program".

**E4. Plan readability.** For a create, list the set properties (as
`bdz show` does), folded past N lines, `-v` for all; name the values known
only after apply (`Arn`, `QueueUrl`); show property paths in the
front-end's spelling when the plan's IR came from a front-end that declared
it (the IR already has the registry name; a `display_case: "snake"` field
in the synth hello, or the stubs' mapping, is enough); show export values
when known at plan (`export bucket_name = uploads-h6le5um`).

**E5. Apply output.** Stream one line per operation as it ends, in
completion order, with its duration (`done create worker (5.1 s)`); end
with the export values, as `bdz output` prints them (secrets masked).

**E6. Empty-path refs.** Reject a `ref` with `path: []` at IR validation
(01 § refs), or define it as the primary identifier. With F1 the front-end
no longer emits it; another front-end would hit the same wall.

**E7. Synth temp directory.** `synth.run_synth` creates
`tempfile.mkdtemp(prefix="buldoz-synth-")` and never removes it: wrap the
session in `try/finally: shutil.rmtree(tmp, ignore_errors=True)` (keep it
when `BULDOZ_SYNTH_KEEP_TMP=1`, for debugging).

**E8. Optional: `bdz config set`.** Write a value into `buldoz.toml` (or
the `[env.<name>]` table) so the Pulumi habit has a command, instead of
`-c` that holds for one command.

**E9. Program errors.** When the runtime reported a `ProgramFailed` with
its own text (06 § errors), print that text alone, without the
`SynthError: ProgramFailed: the program exited with code 1` line, and exit
with the same code.

**E10. Program logs.** Print `info`+ log records and the program's stdout
on success (prefixed `synth:`), `debug` under `-v`; Pulumi shows them in
its "Diagnostics" section.

## Proposals for the AWS provider (`buldoz-aws`)

**A1. Classic aliases.** Fill `classic_aliases` from Pulumi classic / the
Terraform AWS provider (`visibility_timeout_seconds` →
`VisibilityTimeout`, `message_retention_seconds` →
`MessageRetentionPeriod`, `name` → the naming property, `description` →
`GroupDescription`, `assume_role_policy` →
`AssumeRolePolicyDocument`, `function` → `FunctionName`, `url` attribute →
`QueueUrl`, …). The front-end already reads them (12 § B2: a
"did you mean 'visibility_timeout'? (Pulumi-classic name)" error, exact
instead of guessed); the difflib hints stay for what is not aliased.
Generate them from the Terraform schema where the names map one to one,
curate the rest in the mapping YAMLs. Accepting the aliased spellings
(with a warning) instead of refusing them would be a spec change to 12
§ B2; I would not: one spelling per property keeps programs, plans and
stubs consistent, and the error is cheap once exact.

**A2. Keep the descriptions.** Ship the CloudFormation property and type
descriptions in the bundle (first sentence is enough; ~1 MB for the full
bundle); `bdz sdk stubs` turns them into docstrings, editors show them on
hover, models read them.

**A3. A stale bundle cannot ship.** A CI check that rebuilds the bundle
from the curated sources and compares its root hash with the shipped one
(today `Function` autoname and the `Permission` `Id` autoname exist in the
sources, not in the shipped bundle).

**A4. Unserved properties as data.** Put `unserved: [VpcConfig, Layers, …]`
per type in the bundle instead of prose in the description, so the
front-end refuses them with "not served by the native mapping yet" and the
stubs leave them out; then serve, in that order of how often a first
program needs them: Lambda `VpcConfig`, Role `ManagedPolicyArns` and
`Policies`, SG inline `SecurityGroupIngress` / `SecurityGroupEgress`,
Secrets Manager `SecretString`.

**A5. Owned listing.** For SQS (and other `by_owner` types without a
server-side tag filter) list with `QueueNamePrefix` from the autoname
prefix, or use the Resource Groups Tagging API (`tag:GetResources` with the
ownership tag) where the type supports it; cache the account listing once
per plan rather than per batch (8 `ObserveBatch` calls took 6.3-7.5 s
cumulated).

**A6. Provider start.** Import botocore's service models lazily (per
service on first use), and start the provider in parallel with synth (the
engine side of it is cheap: launch before synth, handshake after).

**A7. Build CLI.** Use `argparse` in `buldoz_aws.registry.build`; `--help`
prints usage; writing the tracked report files only with `--write-report`.

## Timings

Laptop (Ryzen AI Max+ 395, 32 threads) under heavy load (load average 50-57
during the runs, other sessions' test suites), so absolute numbers are
inflated; ratios hold. Floci in a local container. Wall time of each `bdz`
command, from `/tmp/dx-runs/drive.py`:

| Command | minimal | app | stacks/network | stacks/app |
|---|---|---|---|---|
| plan (empty stack) | 5.9 s | 5.7 s | 2.4 s | 4.5 s |
| apply | 6.4 s | 5.8 s | 2.35 s | 4.7 s |
| plan, no change | 6.2 s | 5.5 s | 2.05 s | (E1: 1 revert) |
| plan, a config change | 6.7 s | 5.55 s | 1.97 s | 4.4 s |
| apply the change | 6.5 s | 5.8 s | 2.1 s | 4.6 s |
| plan again (no changes) | 6.6 s | 6.0 s | 2.07 s | 4.2 s |
| destroy | 6.7 s | 5.7 s | 2.1 s | 4.7 s |

Change diffs were minimal: `minimal`: 1 update, `VisibilityTimeout: 60 →
120`; `app`: 2 updates (`MemorySize: 128 → 256`, `BatchSize: 10 → 5`).

Breakdown (`BULDOZ_PERF`) of an `app` plan, 4.2-4.4 s: observe 2.7-2.9 s
(the SQS listing, A5), provider start 0.94 s (A6), synth 0.15 s, whoami
0.09 s, plan 0.05 s. The `stacks/network` plan (no SQS): 1.8 s total,
observe 0.25 s. So the front-end is not where time goes.

Other: `bdz --version` 0.11 s; `bdz output` 0.5-0.9 s; `state init` /
`state keys init` ~1 s each; in-process synth of an example 0.04-0.12 s
warm; `import buldoz` stays under the 60 ms test budget (difflib is
imported only when a hint is computed); `bdz sdk stubs` 1.75-3 s for 5.0 MB
of typed stubs; pyright on an example 0.9-1.9 s, mypy 8.5 s; the examples'
Floci lifecycle test (`BULDOZ_EXAMPLES_FLOCI`, `-n 3`) 30 s.

## Recommendations

1. **Fix E1 first**: it leaks secrets into the state and plan files, and
   makes every plan of a stack with a Lambda environment secret non-empty.
2. **A1 (aliases) and A3 (stale bundle)** are what a first program meets:
   with A1, F2's guessed hints become exact ones for every renamed
   property.
3. **E2, E3, E5**: the three CLI steps between "wrote the program" and "it
   is deployed and I see its outputs".
4. **Point models at `docs/pulumi-differences.md`** (or ship it as the
   `AGENTS.md` `bdz init` writes): it is short and covers every mistake
   the examples made.
5. **Ship stubs by default**: `bdz init` could run `bdz sdk stubs` and
   write the `pyrightconfig.json` the examples use; with them, an editor
   or a model running pyright catches the F2 mistakes before synth.
6. **Speed** is in the provider (A5, A6), not in synth.
7. Keep `examples/` as the regression suite for all of this: the offline
   test runs in the unit suite, the Floci lifecycle with
   `BULDOZ_EXAMPLES_FLOCI` set.
