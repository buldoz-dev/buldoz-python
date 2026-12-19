from buldoz.providers import fake

b = fake.Composite("b", name="b-1")
b.set_encryption(algorithm="AES256")
b.set_encryption(algorithm="KMS")
