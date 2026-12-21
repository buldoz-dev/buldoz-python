import buldoz
from buldoz.providers import fake

fake.Named("n", name="n", target=buldoz.fn.cidrsubnet("10.0.0.0/16", 8))
