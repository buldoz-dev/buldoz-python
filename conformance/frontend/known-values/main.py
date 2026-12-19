from buldoz import Output
from buldoz.providers import fake

fake.Tagged("sum", name="sum", size=Output.from_input(1) + Output.from_input(2))
fake.Parent("text", description=Output.from_input("a") + "b")
fake.Parent("parts", description=Output.concat("n=", 7, "/", True, "/", None))
known = Output.from_input("abc")
assert known == "abc" and len(known) == 3
fake.Parent("checked", description=known)
