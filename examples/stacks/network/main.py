"""The network stack: a VPC with two private subnets. Its exports are what
other stacks may read (StackReference in ../app)."""

import ipaddress

from buldoz import Config, export, get_stack
from buldoz.providers import aws

config = Config()
cidr = config.require("cidr_block")
region = Config("aws").require("region")

tags = {"owner": config.get("owner") or "platform"}
vpc = aws.ec2.Vpc("vpc", cidr_block=cidr, enable_dns_support=True, enable_dns_hostnames=True,
                  tags={"Name": get_stack(), **tags})
blocks = ipaddress.ip_network(cidr).subnets(new_prefix=24)
subnets = [aws.ec2.Subnet(f"private-{az}", vpc_id=vpc.id, cidr_block=str(next(blocks)),
                          availability_zone=f"{region}{az}", tags={"Name": f"{get_stack()}-private-{az}", **tags})
           for az in ("a", "b")]

export("vpc_id", vpc.id)
export("vpc_cidr", cidr)
export("private_subnet_ids", [s.id for s in subnets])
