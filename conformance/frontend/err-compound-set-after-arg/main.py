from buldoz.providers import fake

b = fake.Composite("b", name="b-1", encryption={"algorithm": "AES256"})
b.set_encryption(algorithm="KMS")
