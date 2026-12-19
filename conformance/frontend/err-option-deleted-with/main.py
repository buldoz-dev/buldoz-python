from buldoz import ResourceOptions
from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Parent("p", opts=ResourceOptions(deleted_with=src))
