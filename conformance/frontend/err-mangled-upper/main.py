from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Parent("p", description=f"{src.arn}".upper())
