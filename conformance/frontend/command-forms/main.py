from buldoz.command import Command

Command("seed", create=["./seed.sh", "--db", "x", 3], delete="./unseed.sh || true", dir="ops",
        environment={"STAGE": "dev", "N": 2})
