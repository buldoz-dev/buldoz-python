from buldoz import Output
from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Parent("p", description=f"{Output.all(src.arn, src.name)}")
