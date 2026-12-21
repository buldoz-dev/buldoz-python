import buldoz
from buldoz.providers import fake

fake.Named("pol", name="pol", target=buldoz.fn.cidrsubnet("10.0.0.0/16", 8, 3),
           policy={"digest": f"sha-{buldoz.fn.sha256('abc')}"})
fake.Named("enc", name="enc", target=buldoz.fn.base64encode(buldoz.fn.jsonencode({"a": 1})))
