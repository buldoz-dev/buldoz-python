"""Minimal Buldoz program: an S3 bucket and an SQS queue with a dead-letter
queue, and their names as stack exports.

Written as a Pulumi user would; the differences are CloudFormation property
names (`message_retention_period`, not `message_retention_seconds`) and
snake_case export names (examples/README.md).
"""

import buldoz
from buldoz.providers import aws

config = buldoz.Config()

# No bucket_name / queue_name: Buldoz autonames them from the logical name with
# a deterministic suffix (uploads-5fwqrx5), known at plan.
bucket = aws.s3.Bucket("uploads", tags={"project": buldoz.get_project(), "stage": config.require("stage")})

dlq = aws.sqs.Queue("jobs-dlq", message_retention_period=14 * 24 * 3600)
queue = aws.sqs.Queue(
    "jobs",
    visibility_timeout=config.get_int("visibility_timeout", 60),
    redrive_policy={"dead_letter_target_arn": dlq.arn, "max_receive_count": 5},
)

buldoz.export("bucket_name", bucket.id)  # id: the primary identifier (the bucket name, the queue URL)
buldoz.export("queue_url", queue.id)
buldoz.export("dlq_arn", dlq.arn)
