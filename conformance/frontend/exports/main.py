from buldoz import export
from buldoz.providers import fake

src = fake.Tagged("src", name="src")
export("arn", src.arn)
export("literal", 42)
export("url", f"https://{src.endpoint}/x")
export("nested", {"a": [1, src.id]})
