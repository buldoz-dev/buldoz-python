from buldoz.providers import fake

a = fake.Composite("a", name="a-1", cors_rules=[{"allowed_methods": ["GET"], "allowed_origins": ["*"]}])
b = fake.Composite("b", name="b-1", cors_rules=a.cors_rules)
b.add_cors_rule(allowed_methods=["PUT"], allowed_origins=["*"])
