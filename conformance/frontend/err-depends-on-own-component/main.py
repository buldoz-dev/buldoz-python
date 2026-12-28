from buldoz import ComponentResource, ResourceOptions
from buldoz.providers import fake

x = ComponentResource("acme:index:X", "x")
fake.Tagged("z", name="z", opts=ResourceOptions(parent=x, depends_on=[x]))
