import buldoz
from buldoz.providers import fake

for p in fake.fn.split(",", "a,b"):
    fake.Tagged(f"item-{p}", name=f"item-{p}")
host = buldoz.fn.cidrhost("10.0.0.0/24", 5)
last = host.apply(lambda h: h.split(".")[3])
fake.Tagged("host", name="host-" + last)
fake.Named("lazy", name="lazy", target=buldoz.fn.cidrhost("10.0.0.0/24", 6))
