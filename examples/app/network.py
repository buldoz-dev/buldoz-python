"""The network of the app: a VPC, private subnets and the worker's security
group, as one component."""

from __future__ import annotations

from buldoz import ComponentResource, ResourceOptions
from buldoz.providers import aws


class Network(ComponentResource):
    """A component adds one address segment: children are `<name>/vpc`,
    `<name>/private-0`… so their own names need not repeat the component's."""

    def __init__(self, name: str, cidr_block: str, azs: list[str], opts: ResourceOptions | None = None):
        super().__init__("app:network:Network", name, None, opts)
        child = ResourceOptions(parent=self)
        self.vpc = aws.ec2.Vpc("vpc", cidr_block=cidr_block, enable_dns_hostnames=True, enable_dns_support=True,
                               tags={"Name": name}, opts=child)
        self.private_subnets = [
            aws.ec2.Subnet(f"private-{i}", vpc_id=self.vpc.id, cidr_block=f"10.0.{i}.0/24", availability_zone=az,
                           tags={"Name": f"{name}-private-{i}"}, opts=child)
            for i, az in enumerate(azs)
        ]
        # Inline ingress/egress lists are not served: rules are resources of their own.
        self.worker_sg = aws.ec2.SecurityGroup("worker-sg", vpc_id=self.vpc.id,
                                               group_description="worker: HTTPS from the VPC", opts=child)
        aws.ec2.SecurityGroupIngress("worker-https", group_id=self.worker_sg.id, ip_protocol="tcp", from_port=443,
                                     to_port=443, cidr_ip=cidr_block, opts=child)
        self.register_outputs({"vpc_id": self.vpc.id})
