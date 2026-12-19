from buldoz import Output, ResourceOptions
from buldoz.providers import fake

fake.Parent("p", opts=ResourceOptions(replacement_trigger=Output.secret("hunter2")))
