from buldoz import group
from buldoz.providers import fake

with group("svc"):
    fake.Parent("a")
with group("svc"):
    fake.Parent("b")
