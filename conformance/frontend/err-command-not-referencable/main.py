import buldoz
from buldoz.command import Command

c = Command("c", create="date")
buldoz.export("out", c.stdout)
