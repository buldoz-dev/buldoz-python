from buldoz import Output
from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Parent("template", description=f"arn={src.arn}!")
fake.Parent("whole", description=str(src.arn))
fake.Parent("two-refs", description=f"{src.arn}-{src.id}")
fake.Parent("concat", description=Output.concat("a", src.arn, "b"))
fake.Parent("format", description=Output.format("{0}:{1}", src.arn, 7))
fake.Parent("plus", description="pre-" + src.arn + "-post")
fake.Named("named", name="named", policy={"k": {"x": 1}, "arn": src.arn})
