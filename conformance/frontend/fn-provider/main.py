from buldoz.providers import fake

web = fake.Tagged("web", name="web")
fake.Named("hook", name="hook", target=fake.fn.concat("-", "a", "b", web.endpoint))
fake.Named("echo", name="echo", policy={"copy": fake.fn.echo({"k": [1, 2]})})
