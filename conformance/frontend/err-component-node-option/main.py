from buldoz import ComponentResource, ResourceOptions

ComponentResource("acme:index:X", "x", None, ResourceOptions(ignore_changes=["name"]))
