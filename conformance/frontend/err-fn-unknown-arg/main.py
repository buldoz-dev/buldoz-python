from buldoz.providers import fake

web = fake.Tagged("web", name="web")
parts = list(fake.fn.split(",", web.endpoint))
