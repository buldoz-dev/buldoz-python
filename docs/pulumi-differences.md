# Writing Buldoz programs: differences from Pulumi

For people and models who know Pulumi's Python SDK. The API is Pulumi's
(`ResourceOptions`, `ComponentResource`, `Config`, `export`,
`StackReference`, `Output.apply/all/concat/format/json_dumps`); what differs
is below, most common mistake first. The examples in `../examples/` follow
all of it. Normative source: the engine's spec 12 § B9.

## Imports and names

```python
import buldoz
from buldoz import ComponentResource, Config, Output, ResourceOptions, StackReference, export
from buldoz.providers import aws          # not `import pulumi_aws as aws`

bucket = aws.s3.Bucket("uploads")
fn = aws.lambda_.Function(...)            # `lambda` is a keyword: `lambda_`
```

- **Property names are CloudFormation's, in snake_case** (as
  `pulumi_aws_native` and CDK L1), not `pulumi_aws`'s (Terraform-shaped).
  The ones a first program gets wrong:

  | `pulumi_aws` | Buldoz |
  |---|---|
  | `sqs.Queue(name=, message_retention_seconds=, visibility_timeout_seconds=)` | `queue_name=`, `message_retention_period=`, `visibility_timeout=` |
  | `queue.url` | `queue.queue_url` (or `queue.id`) |
  | `s3.BucketV2(bucket=)` | `s3.Bucket(bucket_name=)` |
  | `ec2.SecurityGroup(description=, ingress=[...], egress=[...])` | `group_description=`; rules are `ec2.SecurityGroupIngress` / `SecurityGroupEgress` resources (`group_id=sg.id`, `ip_protocol=`, `cidr_ip=`) |
  | `iam.Role(assume_role_policy=json.dumps(doc), managed_policy_arns=[...])` | `assume_role_policy_document=doc` (a dict; JSON text is accepted too); attach policies with `iam.ManagedPolicy(roles=[role.role_name], policy_document=...)` |
  | `lambda_.Function(name=, code=pulumi.FileArchive(...), vpc_config=...)` | `function_name=` (required: the identifier derives from it), `code={"zip_file": source}`; no VPC config yet |
  | `lambda_.Permission(function=fn.name, statement_id=)` | `function_name=fn.function_name`, `action=`, `principal=` |
  | `fn.name`, `role.name` | `fn.function_name`, `role.role_name` |
  | `ec2.Vpc` | `ec2.VPC` (`Vpc` works too) |

  Wrong names fail at synth with every unknown name at once, each with a
  "did you mean", and the list of settable properties. Run
  `bdz sdk stubs` and a type checker (pyright, mypy with
  `MYPYPATH=typings`) to see them before synth.
- **`resource.id`** is the primary identifier (bucket name, queue URL,
  `vpc-…`), as in Pulumi; every other attribute is an `Output` named in
  snake_case (`queue.arn`, `vpc.cidr_block`).
- **Export names** are `snake_case` (`bucket_name`, not `bucketName`).
- **Not in Buldoz** (each raises with the Buldoz way): `FileArchive`,
  `AssetArchive`, `FileAsset`, `StringAsset`, `CustomResource`,
  `ProviderResource`, `InvokeOptions`, `export_secret` (exports are
  pointers, not stored values: export a sensitive resource attribute or a
  `buldoz.secret_ref("ssm:/…")`), dynamic providers, the Automation API,
  `transformations` / `transforms`.

## Names and addresses

- The first argument is the resource's **address** within the stack; it
  does **not** include the type (Pulumi's URN does): a role and a function
  cannot both be `"worker"`. Use `"worker-role"`, `"worker"`.
- Inside a `ComponentResource`, a child's address is prefixed by the
  component's name (`net/vpc`): `aws.ec2.VPC("vpc", opts=ResourceOptions(parent=self))`
  is enough, no need for `f"{name}-vpc"`.
- Physical names are **autonamed deterministically** (`uploads-h6le5um`)
  when the naming property is not set, and known at plan. Changing an
  address recreates the resource unless an alias says otherwise.

## Values

- The program runs once, at **synth**, before anything is deployed.
  `apply` runs on values already known at plan (autonamed names, config,
  stack reads); otherwise it is traced and replayed by the engine. Keep
  `apply` functions pure (no I/O, no randomness).
- **f-strings work with `Output`s** (`f"arn:{queue.arn}"` becomes an
  interpolation), unlike Pulumi. `bool(out)`, `==`, `int(out)`, `len(out)`
  on an unknown value raise.
- Object properties take the structure (`redrive_policy={"deadLetterTargetArn": dlq.arn, "maxReceiveCount": 5}`);
  `json.dumps(...)` or `Output.json_dumps(...)` of it is accepted too.

## Config, secrets, stacks

- Config lives in `buldoz.toml` (`[config]`, overlays in `[env.<name>]`,
  selected with `bdz -e <name>`), not `Pulumi.<stack>.yaml`. There is no
  `config set`: edit the file. `-c key=value` holds for that one command.
- `aws:region` and **`aws:account`** (required) configure the default
  provider. Credentials are never provider arguments: they live in
  `buldoz.toml` per phase.
- Secrets are references, not encrypted values in the file:
  `api_token = { secret = "ssm:/path" }` in `buldoz.toml`, then
  `Config().require_secret("api_token")`.
- `StackReference("network-dev")` (Pulumi's `org/project/stack` is accepted:
  the last segment is the stack) reads the other stack's exports **live**
  (their current value, known at plan), from the same store.
- `buldoz.log.info(...)` instead of `pulumi.log.info`.

## CLI

| Pulumi | Buldoz |
|---|---|
| `pulumi preview` | `bdz plan` (writes a plan file; `bdz apply <file>` applies exactly that) |
| `pulumi up` | `bdz apply` (plan, confirm, apply; `--yes` to skip the question) |
| `pulumi destroy` | `bdz apply --destroy` (or remove the resources from the program) |
| `pulumi stack output` | `bdz output` (evaluated now) |
| `pulumi refresh` | `bdz refresh` (plans also observe) |
| `pulumi stack init` | the stack is named in `buldoz.toml` (`stack = "app-{stage}"`) |

A program with a Lambda function (inline code is write-only) or a secret
needs store keys once: `BULDOZ_PASSPHRASE=… bdz state init --kek passphrase`
then `bdz state keys init`, **before** the first plan.
