from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Parent(f"p-{src.arn}")
