import buldoz
from buldoz.providers import fake

fake.Named("n", name="n", target=buldoz.fn.sha256(buldoz.secret_ref("ssm:/prod/db/password")))
