from buldoz import ResourceOptions
from buldoz.providers import fake

b = fake.Composite("b", name="b-1")
enc = b.set_encryption(algorithm="KMS")
fake.Parent("p", name="p", opts=ResourceOptions(depends_on=[enc]))
