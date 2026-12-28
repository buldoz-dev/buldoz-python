"""Components (12 § B5): options reach the children as in Pulumi; keyed
groups are told apart by their keyed segment."""

from __future__ import annotations

import textwrap

import pytest
from frontend_support import node

from buldoz import BuldozError

NET = '''
class Net(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Net", name, None, opts)
        self.bucket = aws.s3.Bucket("b", name="x", opts=ResourceOptions(parent=self))
        Inner("in", opts=ResourceOptions(parent=self))

class Inner(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Inner", name, None, opts)
        aws.s3.Bucket("c", name="y", opts=ResourceOptions(parent=self, protect=False))
'''


def test_component_options_reach_children(run):
    ir = run(NET + textwrap.dedent('''
    dep = aws.s3.Bucket("dep", name="d")
    Net("prod2", opts=ResourceOptions(protect=True, retain_on_delete=True, depends_on=[dep],
                                      aliases=[Alias(name="prod"), Alias(stack="legacy")]))
    '''))
    b, c = node(ir, "prod2/b"), node(ir, "prod2/in/c")
    assert b["lifecycle"] == {"protect": True, "retain_on_delete": True, "depends_on": ["dep"]}
    assert c["lifecycle"] == {"retain_on_delete": True, "depends_on": ["dep"]}  # its own protect=False wins
    assert b["aliases"] == [{"address": "prod/b"}, {"address": "prod2/b", "stack": "legacy"}]
    assert c["aliases"] == [{"address": "prod/in/c"}, {"address": "prod2/in/c", "stack": "legacy"}]


def test_component_without_options_changes_nothing(run):
    ir = run(NET + 'Net("prod")\n')
    assert "lifecycle" not in node(ir, "prod/b") and "aliases" not in node(ir, "prod/b")


def test_group_options_and_alias(run):
    ir = run('''
    with group("svc", opts=ResourceOptions(protect=True, aliases=["old/svc"])):
        aws.s3.Bucket("b", name="x")
    ''')
    assert node(ir, "svc/b")["lifecycle"] == {"protect": True}
    assert node(ir, "svc/b")["aliases"] == [{"address": "old/svc/b"}]


@pytest.mark.parametrize("option", ["ignore_changes=['name']", "import_='x'",
                                    "custom_timeouts=CustomTimeouts(create='5m')"])
def test_node_only_options_are_refused_on_components(run, option):
    with pytest.raises(BuldozError, match="no effect on a component"):
        run(f'''
        ComponentResource("acme:index:X", "x", None, ResourceOptions({option}))
        ''')


def test_keyed_group_after_plain_group(run):
    ir = run('''
    with group("svc"):
        aws.s3.Bucket("b", name="x")
    with group("svc", key="a"):
        aws.s3.Bucket("b", name="y")
    ''')
    assert sorted(n["address"] for n in ir["resources"]) == ["svc/b", "svc:a/b"]


@pytest.mark.parametrize(("first", "second"), [('"svc", key="a"', '"svc", key="a"'), ('"svc"', '"svc"')])
def test_same_group_twice_is_an_error(run, first, second):
    with pytest.raises(BuldozError, match="declared twice"):
        run(f'''
        with group({first}):
            aws.s3.Bucket("b", name="x")
        with group({second}):
            aws.s3.Bucket("c", name="y")
        ''')


KEYED = '''
class Site(ComponentResource):
    def __init__(self, name, key=None, opts=None):
        super().__init__("acme:index:Site", name, None, opts, key=key)
        aws.s3.Bucket("b", name=f"{name}-{key}", opts=ResourceOptions(parent=self))
'''


def test_keyed_component_segment(run):
    ir = run(KEYED + '''
for k in ("eu", "us"):
    Site("site", key=k)
Site("site")
''')
    assert sorted(n["address"] for n in ir["resources"]) == ["site/b", "site:eu/b", "site:us/b"]
    assert node(ir, "site:eu/b")["origin"]["components"] == [{"type": "acme:index:Site", "name": "site"}]


@pytest.mark.parametrize(("key", "code"), [('"a b"', "fe.invalid_name"), ('aws.s3.Bucket("x", name="x").arn',
                                                                            "fe.unknown_in_name")])
def test_keyed_component_bad_key(run, key, code):
    with pytest.raises(BuldozError) as err:
        run(f'ComponentResource("acme:index:X", "x", key={key})\n')
    assert err.value.code == code


def test_same_keyed_component_twice_is_an_error(run):
    with pytest.raises(BuldozError, match="declared twice") as err:
        run(KEYED + 'Site("site", key="a")\nSite("site", key="a")\n')
    assert err.value.code == "fe.duplicate_component"


def test_keyed_component_alias_keeps_the_key(run):
    ir = run(KEYED + 'Site("site", key="eu", opts=ResourceOptions(aliases=[Alias(name="old")]))\n')
    assert node(ir, "site:eu/b")["aliases"] == [{"address": "old:eu/b"}]


DEPS = '''
class Net(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Net", name, None, opts)
        aws.s3.Bucket("b", name="x", opts=ResourceOptions(parent=self))
        self.inner = ComponentResource("acme:index:Inner", "in", None, ResourceOptions(parent=self))
        aws.s3.Bucket("c", name="y", opts=ResourceOptions(parent=self.inner))
'''


def test_component_in_depends_on_stands_for_its_resources(run):
    ir = run(DEPS + '''
net = Net("net")
dep = aws.s3.Bucket("dep", name="d")
app = aws.s3.Bucket("app", name="a", opts=ResourceOptions(depends_on=[net, dep]))
aws.s3.Bucket("late", name="l", opts=ResourceOptions(parent=net.inner))   # declared after app
empty = ComponentResource("acme:index:Empty", "empty")
aws.s3.Bucket("lone", name="o", opts=ResourceOptions(depends_on=[empty]))
''')
    assert node(ir, "app")["lifecycle"] == {"depends_on": ["dep", "net/b", "net/in/c", "net/in/late"]}
    assert "lifecycle" not in node(ir, "lone")  # an empty component adds no edge


def test_component_depending_on_a_component(run):
    ir = run(DEPS + '''
net = Net("net")
with group("svc", opts=ResourceOptions(depends_on=[net])):
    aws.s3.Bucket("s", name="s", opts=ResourceOptions(protect=True))
''')
    assert node(ir, "svc/s")["lifecycle"] == {"protect": True, "depends_on": ["net/b", "net/in/c"]}


@pytest.mark.parametrize("src", [
    'net = Net("net")\naws.s3.Bucket("z", name="z", opts=ResourceOptions(parent=net, depends_on=[net]))\n',
    'net = Net("net")\nComponentResource("acme:index:X", "x", None, ResourceOptions(parent=net.inner, depends_on=[net]))\n',
    'aws.s3.Bucket("z", name="z", opts=ResourceOptions(depends_on=["net"]))\n',
])
def test_depends_on_errors(run, src):
    with pytest.raises(BuldozError) as err:
        run(DEPS + src)
    assert err.value.code == "fe.invalid_option"


def test_provider_for_and_default_provider(run):
    ir = run(DEPS + '''
second = aws.Provider("second", region="us-east-1", allowed_account_ids=["000000000002"])
net = Net("net", opts=ResourceOptions(providers=[second]))
plain = Net("plain")
assert net.inner.provider_for("aws") is second
aws.s3.Bucket("p", name="p", opts=ResourceOptions(provider=net.provider_for("aws")))
aws.s3.Bucket("q", name="q", opts=ResourceOptions(provider=plain.provider_for("aws")))
aws.s3.Bucket("r", name="r", opts=ResourceOptions(provider=buldoz.default_provider("aws")))
''')
    assert node(ir, "p")["backend"] == "aws.second"
    assert node(ir, "q")["backend"] == node(ir, "r")["backend"] == node(ir, "plain/b")["backend"]


@pytest.mark.parametrize("call", ['Net("n").provider_for("")', "buldoz.default_provider(None)"])
def test_provider_lookups_take_a_namespace(run, call):
    with pytest.raises(BuldozError) as err:
        run(DEPS + call + "\n")
    assert err.value.code == "fe.invalid_option"
