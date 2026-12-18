# app

A queue-driven worker:

- `network.py`: a `ComponentResource` with a VPC, two private subnets, a
  security group and its HTTPS ingress rule. Children are addressed under
  the component (`net/vpc`, `net/private-0`), so their names need not
  repeat the component's.
- `main.py`: an SQS queue and its dead-letter queue, the worker's IAM role
  and managed policy, a Lambda function from inline source, the event
  source mapping from the queue, and a permission for EventBridge.

Where it departs from the Pulumi program one would write first:

- The Lambda function is not in the VPC: the native Lambda mapping did not
  serve `vpc_config` when this was written (buldoz-aws serves it since
  2026-12-18; layers, images and dead-letter config still not).
- Security-group rules are resources of their own (`SecurityGroupIngress`):
  inline `ingress` / `egress` lists are not served.
- The role has no `managed_policy_arns`: an `aws.iam.ManagedPolicy` names the
  role (`roles=[role.role_name]`) instead (buldoz-aws serves the role's
  `managed_policy_arns` and inline `policies` since 2026-12-18).
- Code is `code={"zip_file": source}` (no `FileArchive` / `AssetArchive`).
- A role and a function cannot share a name: an address has no type.

Inline code is write-only in the registry, hence sealed in plan files: the
first `bdz plan` creates the store keys (`BULDOZ_PASSPHRASE`, see
../README.md).

```sh
bdz plan && bdz apply --yes
bdz plan -c memory_size=256 -c batch_size=5   # two updates
bdz destroy --yes
```
