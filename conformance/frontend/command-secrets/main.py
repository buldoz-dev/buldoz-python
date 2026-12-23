import buldoz
from buldoz import ResourceOptions
from buldoz.command import Command

Command("psql", create="psql -f schema.sql",
        environment={"PGPASSWORD": buldoz.secret_ref("env:PGPASSWORD"), "PGHOST": "db"},
        opts=ResourceOptions(additional_secret_outputs=["stdout"]))
