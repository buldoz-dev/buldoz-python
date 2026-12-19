from buldoz.providers import fake

s = fake.Composite("s", name="s-1", lifecycle_configuration={"rules": [{"id": "r0", "status": "Enabled"}]})
fake.Parent("count", description=s.lifecycle_configuration.rules.apply(lambda rules: str(len(rules))))
s.add_lifecycle_rule(id="r1", status="Enabled")
