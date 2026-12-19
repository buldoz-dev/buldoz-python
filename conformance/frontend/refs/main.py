from buldoz import ResourceOptions
from buldoz.providers import fake

src = fake.Tagged("src", name="src", labels=["a"], tags={"k": "v"})
comp = fake.Composite("comp", name="comp-1")
fake.Parent("id", description=src.id)
fake.Parent("comp-id", description=comp.id)
fake.Parent("lifted", description=src.tags[0].value)
fake.Named("list", name="list", policy={"labels": src.labels})
fake.Parent("deps", name="deps", opts=ResourceOptions(depends_on=[src, comp]))
