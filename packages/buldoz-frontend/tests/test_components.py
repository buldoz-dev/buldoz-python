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
