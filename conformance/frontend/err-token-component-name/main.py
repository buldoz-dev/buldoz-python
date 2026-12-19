from buldoz import ComponentResource
from buldoz.providers import fake

src = fake.Tagged("src", name="src")
ComponentResource("acme:index:X", f"c-{src.id}")
