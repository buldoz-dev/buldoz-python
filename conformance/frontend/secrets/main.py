from buldoz import Output, export, nonsensitive, secret_ref
from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Secretive("db", owner="team", password=secret_ref("ssm:fake.default@/prod/db"))
fake.Parent("marked", description=Output.secret("hunter2"))
fake.Parent("marked-ref", description=Output.secret(src.arn))
fake.Parent("unmarked", description=nonsensitive(Output.secret("plain")))
fake.Tagged("tag-secret", name="tag-secret", tags={"owner": Output.secret("alice")})
export("db_password", secret_ref("ssm:fake.default@/prod/db"))
