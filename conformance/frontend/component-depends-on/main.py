from buldoz import ComponentResource, ResourceOptions, group
from buldoz.providers import fake


class Net(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Net", name, None, opts)
        fake.Tagged("a", name=f"{name}-a", opts=ResourceOptions(parent=self))
        self.inner = ComponentResource("acme:index:Inner", "inner", None, ResourceOptions(parent=self))
        fake.Tagged("b", name=f"{name}-b", opts=ResourceOptions(parent=self.inner))


net = Net("net")
dep = fake.Tagged("dep", name="dep")
fake.Tagged("app", name="app", opts=ResourceOptions(depends_on=[net, dep]))
fake.Tagged("late", name="late", opts=ResourceOptions(parent=net.inner))
empty = ComponentResource("acme:index:Empty", "empty")
fake.Tagged("lone", name="lone", opts=ResourceOptions(depends_on=[empty]))
with group("svc", opts=ResourceOptions(depends_on=[net])):
    fake.Tagged("s", name="s", opts=ResourceOptions(protect=True))
