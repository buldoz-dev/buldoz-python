from buldoz import Alias, ComponentResource, ResourceOptions, group
from buldoz.providers import fake


class Net(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Net", name, None, opts)
        fake.Tagged("b", name="b", opts=ResourceOptions(parent=self))
        Inner("in", opts=ResourceOptions(parent=self))


class Inner(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Inner", name, None, opts)
        fake.Tagged("c", name="c", opts=ResourceOptions(parent=self, protect=False))


dep = fake.Tagged("dep", name="dep")
Net("prod2", opts=ResourceOptions(protect=True, retain_on_delete=True, depends_on=[dep],
                                  aliases=[Alias(name="prod"), Alias(stack="legacy")]))
with group("svc", opts=ResourceOptions(protect=True, aliases=["old/svc"])):
    fake.Parent("p", name="p")
with group("svc", key="a"):
    fake.Parent("p", name="q")
