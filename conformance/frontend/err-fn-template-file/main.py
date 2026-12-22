import buldoz
from buldoz.providers import fake

fake.Named("n", name="n", target=buldoz.fn.templatefile("missing.tftpl", x=1))
