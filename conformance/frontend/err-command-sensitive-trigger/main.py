from buldoz import Output
from buldoz.command import Command

Command("c", create="true", triggers=[Output.secret("hunter2")])
