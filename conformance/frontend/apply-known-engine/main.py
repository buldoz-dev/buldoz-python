from buldoz.providers import fake

src = fake.Tagged("src", name="alpha")
auto = fake.Tagged("auto")
fake.Tagged("dst", name=src.id.apply(lambda i: i.split("-")[0]))
fake.Named("role", name=auto.name.apply(lambda n: n.upper()))
