from buldoz.providers import fake

src = fake.Tagged("src", name="src")
same = src.arn == "x"
