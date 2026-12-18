# Example programs

Three Buldoz programs, written the way a Pulumi user (or a model trained on
Pulumi code) would write them, then corrected where Buldoz differs. What
went wrong on the way, and what was fixed, is in
[docs/dx-audit.md](../docs/dx-audit.md); the short list of differences for
program authors is [docs/pulumi-differences.md](../docs/pulumi-differences.md).

| Example | What |
|---|---|
| [minimal](minimal/) | an S3 bucket, an SQS queue with a dead-letter queue, exports |
| [app](app/) | a `ComponentResource` network (VPC, subnets, security group and rule), a queue, a Lambda function with its role, policy, event source mapping and permission |
| [stacks](stacks/) | two stacks in one store: `network` exports, `app` reads them through a `StackReference`, with `Config` values and a secret |

## Running one

You need the engine (`bdz`) and the AWS provider (`buldoz_aws`, which ships
the `aws` registry bundle) installed in one environment. Against Floci,
the local AWS emulator the provider is tested with (see buldoz-aws's
README):

```sh
podman run -d --name buldoz-floci -p 127.0.0.1:19566:4566 docker.io/floci/floci:2.6.0
export AWS_ENDPOINT_URL=http://127.0.0.1:19566 AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test \
       AWS_DEFAULT_REGION=eu-west-3
cd minimal
bdz plan                       # synth + observe + plan; writes nothing
bdz apply --yes                # plan, then apply it
bdz output                     # the stack's exports, now
bdz plan -c visibility_timeout=120   # a change: one update, one property
bdz destroy --yes              # delete everything the stack owns
```

On AWS: unset `AWS_ENDPOINT_URL`, use your credentials, and set
`"aws:account"` (and `"aws:region"`) in `buldoz.toml` to your account.

`app` and `stacks` deploy Lambda functions: a plan file carries their
inline code (write-only in the registry) only sealed, with the store keys.
The first `bdz plan` of a new local store creates them (passphrase KEK:
`BULDOZ_PASSPHRASE`, or typed twice on a terminal); every later command
needs the same passphrase. Otherwise:

```sh
export BULDOZ_PASSPHRASE=...      # the store's key-encryption passphrase
bdz state init --kek passphrase   # a store already used without keys: adds them
bdz state keys init               # another stack of a store that has keys: its data key
```

## Editor support

`bdz sdk stubs` writes typed stubs for the pinned registries into
`typings/`: property names, their types (enums as `Literal`, objects as
`TypedDict`s) and the attributes of every class. With them pyright and mypy
flag a misspelled property (`message_retention_seconds`), a wrong type, an
unknown attribute (`queue.url`). Each example has a `pyrightconfig.json`
that keeps `typings/` out of the checked sources; for mypy, set
`MYPYPATH=typings`.

## Tests

`examples/test_examples.py` synthesizes every example offline against
`_registry/aws` (the AWS registry entries the examples use, written by
`scripts/examples_registry.py --from <bundle>`), or a full bundle named by
`BULDOZ_AWS_BUNDLE`. With `BULDOZ_EXAMPLES_FLOCI=http://127.0.0.1:19566`
(and `bdz` on PATH, or `BULDOZ_BDZ`) it also runs each lifecycle on Floci:
plan, apply, plan (no changes), a change, apply, plan (no changes), destroy.
