"""A small app: a network component, an SQS queue with its dead-letter queue,
and a Lambda function consuming the queue (role, policy, event source
mapping), which EventBridge may also invoke.

Lambda here runs outside the VPC: the native Lambda mapping does not serve
VpcConfig yet (README.md).
"""

from network import Network

from buldoz import Config, export
from buldoz.providers import aws

HANDLER = """\
def handler(event, context):
    for record in event.get("Records", []):
        print("job", record["body"])
    return {"ok": True}
"""

config = Config()
region = Config("aws").require("region")
net = Network("net", "10.0.0.0/16", [f"{region}a", f"{region}b"])

dlq = aws.sqs.Queue("jobs-dlq")
queue = aws.sqs.Queue("jobs", visibility_timeout=60,
                      redrive_policy={"dead_letter_target_arn": dlq.arn, "max_receive_count": 5})

role = aws.iam.Role("worker-role", assume_role_policy_document={
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}],
})
# Role has no managed_policy_arns yet (not served): a managed policy names the role instead.
aws.iam.ManagedPolicy("worker-policy", roles=[role.role_name], policy_document={
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow", "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"],
         "Resource": queue.arn},
        {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
         "Resource": "*"},
    ],
})

fn = aws.lambda_.Function(
    "worker",
    runtime="python3.12",
    handler="index.handler",
    role=role.arn,
    code={"zip_file": HANDLER},  # inline source, zipped as index.py
    memory_size=config.get_int("memory_size", 128),
    timeout=30,
    environment={"variables": {"QUEUE_URL": queue.id, "STAGE": config.require("stage")}},
)
aws.lambda_.EventSourceMapping("worker-jobs", event_source_arn=queue.arn, function_name=fn.function_name,
                               batch_size=config.get_int("batch_size", 10))
aws.lambda_.Permission("worker-events", action="lambda:InvokeFunction", function_name=fn.function_name,
                       principal="events.amazonaws.com")

export("vpc_id", net.vpc.id)
export("queue_url", queue.id)
export("function_name", fn.function_name)
