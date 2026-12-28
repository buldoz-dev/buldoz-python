from buldoz import ComponentResource, ResourceOptions, default_provider
from buldoz.providers import fake


class Net(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Net", name, None, opts)
        fake.Tagged("a", name=f"{name}-a", opts=ResourceOptions(parent=self))
        self.inner = ComponentResource("acme:index:Inner", "inner", None, ResourceOptions(parent=self))


second = fake.Provider("second", region="us-east-1", account="000000000002")
net = Net("net", opts=ResourceOptions(providers=[second]))
plain = Net("plain")
fake.Tagged("p", name="p", opts=ResourceOptions(provider=net.inner.provider_for("fake")))
fake.Tagged("q", name="q", opts=ResourceOptions(provider=plain.provider_for("fake")))
fake.Tagged("r", name="r", opts=ResourceOptions(provider=default_provider("fake")))
