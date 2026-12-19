from buldoz.providers import fake

src = fake.Tagged("src", name="alpha")
fake.Tagged("dst", name=src.name.apply(lambda n: n + "-copy"))
