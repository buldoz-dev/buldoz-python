from buldoz.command import Command

first = Command("first", create="echo one")
Command("second", create=["echo", first.id], update=["echo", "again"], delete=["echo", "bye"],
        interpreter=["/bin/bash", "-c"], triggers=[first.id, "v2"])
