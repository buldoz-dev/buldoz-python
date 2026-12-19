from buldoz import cel
from buldoz.providers import fake

src = fake.Tagged("src", name="src", size=2)
fake.Parent("p", description=cel("a + '-x'", a=src.arn))
fake.Named("n", name="n", target=cel("string(size * 2)", size=src.size))
