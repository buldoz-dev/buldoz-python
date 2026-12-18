"""The orders stack: an SQS queue, a Lambda function consuming it, and a
security group in the network stack's VPC. Reads the network stack through a
StackReference, its settings from Config, and an API token as a secret."""

import buldoz
from buldoz import Config, StackReference, export
from buldoz.providers import aws

config = Config()
stage = config.require("stage")
network = StackReference(config.require("network_stack"))  # Pulumi's "org/project/stack" works too
vpc_id = network.get_output("vpc_id")  # a value known at plan: read live from the other stack
vpc_cidr = network.require_output("vpc_cidr")

sg = aws.ec2.SecurityGroup("orders-sg", vpc_id=vpc_id, group_description=f"orders ({stage}): HTTPS from the VPC")
aws.ec2.SecurityGroupIngress("orders-https", group_id=sg.id, ip_protocol="tcp", from_port=443, to_port=443,
                             cidr_ip=vpc_cidr)

queue = aws.sqs.Queue("orders", visibility_timeout=60)
role = aws.iam.Role("orders-role", assume_role_policy_document={
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}],
})
aws.iam.ManagedPolicy("orders-policy", roles=[role.role_name], policy_document={
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"],
                   "Resource": queue.arn}],
})
fn = aws.lambda_.Function(
    "orders-worker",
    runtime="python3.12",
    handler="index.handler",
    role=role.arn,
    code={"zip_file": "def handler(event, context):\n    return len(event.get('Records', []))\n"},
    environment={"variables": {
        "STAGE": stage,
        "VPC_ID": vpc_id,
        "API_TOKEN": config.require_secret("api_token"),  # sensitive: sealed in the plan, redacted in output
    }},
)
aws.lambda_.EventSourceMapping("orders-worker-queue", event_source_arn=queue.arn, function_name=fn.function_name,
                               batch_size=config.get_int("batch_size", 10))

buldoz.log.info(f"orders in {vpc_id}")
export("queue_url", queue.id)
export("security_group_id", sg.id)
