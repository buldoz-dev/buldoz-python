from buldoz import lookup
from buldoz.providers import fake

cfg = lookup("fake.get_config", {"env": "dev"})
fake.Tagged("sized", name="sized", size=cfg["size"])
