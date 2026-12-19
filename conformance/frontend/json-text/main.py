import json

from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Named("literal", name="literal", policy=json.dumps({"Version": "1", "Statement": []}))
fake.Named("with-ref", name="with-ref", policy=f'{{"Resource": "{src.arn}"}}')
