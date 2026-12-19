from buldoz.providers import fake

# constructor form
fake.Composite("by-args", name="by-args", encryption={"algorithm": "KMS", "key_id": "k1"},
               public_access_block_configuration={"block_public_acls": True, "restrict_public_buckets": False})

# method form: the same IR (names from the registry's naming overlay)
b = fake.Composite("by-methods", name="by-methods")
b.set_encryption(algorithm="KMS", key_id="k1")
b.set_public_access_block({"block_public_acls": True}, restrict_public_buckets=False)
