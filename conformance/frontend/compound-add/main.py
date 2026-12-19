from buldoz import ComponentResource, ResourceOptions
from buldoz.providers import fake

site = fake.Composite("site", name="site-1",
                      lifecycle_configuration={"rules": [{"id": "r0", "status": "Enabled"}]},
                      cors_rules=[{"allowed_methods": ["GET"], "allowed_origins": ["*"]}])
site.add_lifecycle_rule(id="r1", status="Enabled", expiration_in_days=30)


def expire(bucket, rule_id, days):
    return bucket.add_lifecycle_rule(id=rule_id, status="Disabled", expiration_in_days=days)


class Cors(ComponentResource):
    def __init__(self, name, bucket, opts=None):
        super().__init__("acme:index:Cors", name, None, opts)
        bucket.add_cors_rule(allowed_methods=["PUT", "POST"], allowed_origins=["https://example.com"], max_age=600)
        log = fake.Tagged(f"{name}-log", name=f"{name}-log", opts=ResourceOptions(parent=self))
        log.add_label("b")
        log.add_label("a")


expire(site, "r2", 90)
Cors("cors", site)
site.add_lifecycle_rule({"id": "r3", "status": "Enabled"})
