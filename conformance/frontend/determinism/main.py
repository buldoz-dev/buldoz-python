from buldoz.providers import fake

regions = {"eu-west-3": 2, "us-east-1": 1, "ap-south-1": 3}
for region, size in regions.items():
    fake.Tagged("bucket", key=region, name=f"b-{region}", size=size, tags={"z": "1", "a": "2", "m": "3"})
fake.Named("doc", name="doc", policy={"z": [3, 1, 2], "a": {"y": 1, "b": 2}})
