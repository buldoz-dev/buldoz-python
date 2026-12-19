from buldoz import Output
from buldoz.providers import fake

src = fake.Tagged("src", name="alpha")
fake.Named("string", name="r1", target=src.id.apply(lambda i: f"https://{i}.example/hook"))
fake.Named("json", name="r2", policy=src.arn.apply(lambda arn: {
    "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "q:Send", "Resource": arn}]}))
fake.Named("all", name="r3", target=Output.all(src.id, src.name).apply(lambda a: f"{a[0]}/{a[1]}"))
fake.Named("all-named", name="r4", target=Output.all(i=src.id, n=src.name).apply(lambda d: d["n"] + ":" + d["i"]))
