from buldoz.providers import fake

store = fake.Composite("store", name="store-1")
enc = store.set_encryption(algorithm="KMS", key_id="k1")
rule = store.add_lifecycle_rule(id="r0", status="Enabled")
rule2 = store.add_lifecycle_rule(id="r1", status="Disabled")

fake.Parent("key", description=enc.key_id)
fake.Parent("rule-id", description=rule2.id)
fake.Parent("lowered", description=enc.algorithm.apply(lambda a: a.lower()))
fake.Named("whole", name="whole", policy={"encryption": enc, "first_rule": rule})
