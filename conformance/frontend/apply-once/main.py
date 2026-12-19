from buldoz import export
from buldoz.providers import fake

calls = []


def counted(value):
    calls.append(value)
    return value


src = fake.Tagged("src", name="alpha")
src.name.apply(counted)
src.name.apply(counted)
export("calls", len(calls))
