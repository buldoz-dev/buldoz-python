from buldoz import Alias, ComponentResource, ResourceOptions
from buldoz.providers import fake


class Site(ComponentResource):
    def __init__(self, name, key=None, opts=None):
        super().__init__("acme:index:Site", name, None, opts, key=key)
        fake.Tagged("bucket", name=f"{name}-{key}" if key else name, opts=ResourceOptions(parent=self))


Site("site", key="eu")
Site("site", key="us")
Site("site")
Site("web", key="b", opts=ResourceOptions(aliases=[Alias(name="old")]))
