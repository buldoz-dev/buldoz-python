import buldoz
from buldoz.providers import fake

b = fake.Single("b", name="b", value="v")
fake.Named("web", name="web", target=buldoz.fn.templatefile("templates/web.tftpl", port=8080, names=["a", "b"],
                                                            bucket=b.value))
