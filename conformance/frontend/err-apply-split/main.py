from buldoz.providers import fake

src = fake.Tagged("src", name="alpha")
fake.Named("role", name="r1", target=src.id.apply(lambda i: i.split("-")[1]))
