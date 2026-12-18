# minimal

An S3 bucket and an SQS queue with its dead-letter queue; the bucket name,
the queue URL and the dead-letter queue's ARN as exports.

- No `bucket_name` / `queue_name`: they are autonamed (`uploads-h6le5um`),
  deterministically, and known at plan.
- `bucket.id` / `queue.id` are the primary identifiers (bucket name, queue
  URL), as in Pulumi.
- Property names are CloudFormation's in snake_case:
  `message_retention_period`, `visibility_timeout` (Pulumi classic:
  `message_retention_seconds`, `visibility_timeout_seconds`).
- `redrive_policy` takes the structure; `json.dumps(...)` of it is accepted
  too.

```sh
bdz plan && bdz apply --yes && bdz output
bdz plan -c visibility_timeout=120     # one update: VisibilityTimeout 60 → 120
bdz apply --destroy --yes
```
