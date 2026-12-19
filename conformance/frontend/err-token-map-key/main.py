from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Named("p", name="p", policy={f"{src.arn}": 1})
