from buldoz import Stack, group, moved_out
from buldoz.providers import fake

with group("net", moved_from=Stack("legacy", "network")):
    fake.Tagged("vpc", name="vpc")
fake.Tagged("plain", name="plain")
moved_out("old/db", "data")
