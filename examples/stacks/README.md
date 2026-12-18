# stacks

Two projects, two stacks, one store (`stacks/.buldoz/state.db`, named
relatively in both `buldoz.toml`s):

- `network/` (stack `network-dev`): a VPC and two private subnets; exports
  `vpc_id`, `vpc_cidr`, `private_subnet_ids`.
- `app/` (stack `orders-dev`): reads them with
  `StackReference(config.require("network_stack"))`, creates a security group
  in that VPC, a queue and a Lambda function whose environment holds an API
  token from SSM Parameter Store (`api_token = { secret = "ssm:/…" }`,
  `Config().require_secret("api_token")`). `[env.prod]` overlays the config
  (`bdz -e prod plan`).

A stack read is live (the value the producer's resources have now, known at
plan), not a copy stored with the producer's outputs.

```sh
export BULDOZ_PASSPHRASE=...
aws ssm put-parameter --name /buldoz-examples/api-token --type SecureString --value s3cr3t   # Floci: --endpoint-url
(cd network && bdz state init --kek passphrase && bdz apply --yes)   # store keys + network's data key
(cd app && bdz state keys init && bdz apply --yes && bdz output)       # app's data key
(cd app && bdz destroy --yes) && (cd network && bdz destroy --yes)
```

Fixed in the engine on 2026-12-18 (docs/dx-audit.md E1): the secret inside
the Lambda environment was reported as drift on every plan (`Plan: 1
revert`), and its observed value stored in clear in the state and the plan
files.
