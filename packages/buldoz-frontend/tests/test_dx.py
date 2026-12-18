"""What a program written from Pulumi habits (by a person or a model) meets
first (docs/dx-audit.md): ``id``, hints for wrong names, JSON texts for
object properties, Pulumi's class spellings, names Buldoz does not have,
and what editors and type checkers see."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path
from typing import Any

import pytest
from frontend_support import CONFIG, node

from buldoz._program import BuldozError
from buldoz.testing import synth
from buldoz_core.registry import write_bundle

TAG = {"type": "object", "additionalProperties": False, "required": ["Key", "Value"],
       "properties": {"Key": {"type": "string"}, "Value": {"type": "string"}}}


def _entry(type_name: str, props: dict[str, tuple[str, dict]], **extra: Any) -> dict[str, Any]:
    """``props``: registry name → (snake name, schema)."""
    out: dict[str, Any] = {
        "entry_version": "0.1", "type": type_name, "description": extra.pop("description", type_name),
        "schema": {"type": "object", "additionalProperties": False,
                   "properties": {p: schema for p, (_, schema) in props.items()},
                   "definitions": {"Tag": TAG}},
        "identity": {"primary": [["Url"]], "location": "regional", "assigned": "provider"},
        "ownership": {"strategy": "natural_key", "idempotency": "none"},
        "observe": {"bulk": False, "selectors": ["by_ids"]},
        "names": {f"/{p}": snake for p, (snake, _) in props.items()},
    }
    for key, value in extra.items():
        out[key] = value
    return out


QUEUE = _entry(
    "aws:AWS::SQS::Queue",
    {"QueueName": ("queue_name", {"type": "string"}), "Url": ("queue_url", {"type": "string"}),
     "Arn": ("arn", {"type": "string"}), "VisibilityTimeout": ("visibility_timeout", {"type": "integer"}),
     "RedrivePolicy": ("redrive_policy", {"type": "object", "additionalProperties": False, "properties": {
         "deadLetterTargetArn": {"type": "string"}, "maxReceiveCount": {"type": "integer"}}}),
     "Tags": ("tags", {"type": "array", "items": {"$ref": "#/definitions/Tag"}})},
    read_only=[["Url"], ["Arn"]],
    properties={"/QueueName": {"autoname": {"charset": "[A-Za-z0-9_-]", "case": "any", "max_len": 80, "suffix_len": 7}}},
)
QUEUE["names"].update({"/RedrivePolicy/deadLetterTargetArn": "dead_letter_target_arn",
                       "/RedrivePolicy/maxReceiveCount": "max_receive_count",
                       "/Tags/*/Key": "key", "/Tags/*/Value": "value"})
QUEUE["ownership"].update(tag_property=["Tags"], tag_format="list_kv", tag_on_create=True, tag_api="inline")
VPC = _entry("aws:AWS::EC2::VPC", {"VpcId": ("vpc_id", {"type": "string"}),
                                   "CidrBlock": ("cidr_block", {"type": "string"}),
                                   "InstanceTenancy": ("instance_tenancy", {"type": "string",
                                                                            "enum": ["default", "dedicated"]})},
             read_only=[["VpcId"]], identity={"primary": [["VpcId"]], "location": "regional", "assigned": "provider"})
PERMISSION = _entry("aws:AWS::Lambda::Permission", {"FunctionName": ("function_name", {"type": "string"}),
                                                    "StatementId": ("statement_id", {"type": "string"})},
                    identity={"primary": [["FunctionName"], ["StatementId"]], "location": "regional",
                              "assigned": "provider"})
FUNCTION = _entry("aws:AWS::Lambda::Function", {"FunctionName": ("function_name", {"type": "string"}),
                                                "Role": ("role", {"type": "string"})},
                  identity={"primary": [["FunctionName"]], "location": "regional", "assigned": "derived"},
                  description="Native mapping: zip packages only. VPC and layers are not served.")
ROLE = _entry("aws:AWS::IAM::Role", {"RoleName": ("role_name", {"type": "string"}),
                                     "Arn": ("arn", {"type": "string"}),
                                     "AssumeRolePolicyDocument": ("assume_role_policy_document", {"type": "object"})},
              read_only=[["Arn"]], identity={"primary": [["RoleName"]], "location": "global", "assigned": "derived"},
              properties={"/RoleName": {"autoname": {"charset": "[A-Za-z0-9_+=,.@-]", "case": "any", "max_len": 64, "suffix_len": 7}}})
LOG_GROUP = _entry("aws:AWS::Logs::LogGroup", {"LogGroupName": ("log_group_name", {"type": "string"})},
                   identity={"primary": [["LogGroupName"]], "location": "regional", "assigned": "provider"})
ALARM = _entry("aws:AWS::CloudWatch::Alarm", {"AlarmName": ("alarm_name", {"type": "string"})},
               identity={"primary": [["AlarmName"]], "location": "regional", "assigned": "provider"})


@pytest.fixture(scope="module")
def bundle(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("dx") / "bundle"
    write_bundle(out, ns="aws", version="0", entries=[QUEUE, VPC, PERMISSION, FUNCTION, ROLE, LOG_GROUP, ALARM])
    return out


@pytest.fixture
def run(tmp_path: Path, bundle: Path):
    def go(src: str, **kwargs: Any) -> dict[str, Any]:
        path = tmp_path / "main.py"
        path.write_text("import json\nimport buldoz\nfrom buldoz.providers import aws\n" + textwrap.dedent(src))
        return synth(path, config=CONFIG, registries={"aws": bundle}, **kwargs)

    return go


# ---------------------------------------------------------------------------- id


def test_id_is_the_primary_identifier(run):
    """Pulumi's ``resource.id`` is the identifier the cloud knows (the queue URL,
    the VPC id): a ``ref`` to the primary identifier, not the attribute map."""
    ir = run("""
        q = aws.sqs.Queue("jobs")
        vpc = aws.ec2.Vpc("vpc", cidr_block="10.0.0.0/16")
        p = aws.lambda_.Permission("invoke", function_name="f", statement_id="s1")
        buldoz.export("queue", q.id)
        buldoz.export("vpc", vpc.id)
        buldoz.export("permission", p.id)
    """)
    assert ir["outputs"]["queue"] == {"$t": "ref", "address": "jobs", "path": ["Url"]}
    assert ir["outputs"]["vpc"] == {"$t": "ref", "address": "vpc", "path": ["VpcId"]}
    # composite: Cloud Control's format, the parts joined with "|"
    assert ir["outputs"]["permission"] == {"$t": "interp", "parts": [
        {"$t": "ref", "address": "invoke", "path": ["FunctionName"]}, "|",
        {"$t": "ref", "address": "invoke", "path": ["StatementId"]}]}


def test_id_apply_runs_on_the_known_identifier(run):
    ir = run("""
        vpc = aws.ec2.Vpc("vpc", cidr_block="10.0.0.0/16")
        aws.logs.LogGroup("logs", log_group_name=vpc.id.apply(lambda i: f"/vpc/{i}"))
    """, known={"vpc#VpcId": "vpc-123"})
    assert node(ir, "logs")["properties"]["LogGroupName"] == "/vpc/vpc-123"


# ---------------------------------------------------------------------------- hints


def test_unknown_properties_are_reported_together_with_hints(run):
    with pytest.raises(BuldozError) as caught:
        run("""
            aws.sqs.Queue("jobs", name="jobs", visibility_timeout_seconds=30, url="x", message_retention_seconds=60)
        """)
    message = caught.value.message
    assert message.startswith("aws:AWS::SQS::Queue has no properties:")
    assert "'name'; did you mean 'queue_name'?" in message  # the naming property
    assert "'visibility_timeout_seconds'; did you mean 'visibility_timeout'?" in message  # spelling
    assert "'url'; did you mean 'queue_url'?" in message  # words of a longer name
    assert "properties: queue_name, redrive_policy, tags, visibility_timeout" in message  # settable only
    assert "type notes" not in message  # every name explained
    assert caught.value.origin["line"] == 5


def test_unexplained_property_shows_the_type_notes(run):
    with pytest.raises(BuldozError, match="type notes: Native mapping: zip packages only. VPC and layers"):
        run('aws.lambda_.Function("f", function_name="f", vpc_config={})')


def test_attribute_hint(run):
    with pytest.raises(AttributeError, match=r"no attribute 'url'; did you mean 'queue_url'\?\n  attributes: id, arn"):
        run('aws.sqs.Queue("jobs").url')


def test_type_errors_use_the_program_spelling(run):
    with pytest.raises(BuldozError, match=r"redrive_policy\.max_receive_count must be integer, got str"):
        run('aws.sqs.Queue("jobs", redrive_policy={"dead_letter_target_arn": "a", "max_receive_count": "5"})')
    with pytest.raises(BuldozError, match=r"unknown key 'dead_letter_arn' in redrive_policy; did you mean "
                                          r"'dead_letter_target_arn'\?"):
        run('aws.sqs.Queue("jobs", redrive_policy={"dead_letter_arn": "a"})')


def test_derived_identity_without_its_property_is_refused_at_synth(run):
    with pytest.raises(BuldozError, match="set 'function_name': the identifier is derived from it"):
        run('aws.lambda_.Function("f", role="r")')
    run('aws.iam.Role("r", assume_role_policy_document={})')  # autonamed: fine


# ---------------------------------------------------------------------------- JSON texts


def test_json_text_for_an_object_property_is_decoded(run):
    """``assume_role_policy=json.dumps({...})`` (Pulumi classic) where
    CloudFormation takes the document: the same IR as passing the dict."""
    ir = run("""
        dlq = aws.sqs.Queue("dlq")
        doc = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole"}]}
        aws.iam.Role("plain", assume_role_policy_document=json.dumps(doc))
        aws.iam.Role("dict", assume_role_policy_document=doc)
        aws.sqs.Queue("fstring", redrive_policy=f'{{"deadLetterTargetArn": "{dlq.arn}", "maxReceiveCount": 5}}')
        aws.sqs.Queue("traced", redrive_policy=dlq.arn.apply(
            lambda arn: json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": 5})))
        aws.sqs.Queue("json_dumps", redrive_policy=buldoz.Output.json_dumps(
            {"deadLetterTargetArn": dlq.arn, "maxReceiveCount": 5}))
    """)
    assert node(ir, "plain")["properties"]["AssumeRolePolicyDocument"] == {
        "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole"}]}
    assert node(ir, "plain")["properties"]["AssumeRolePolicyDocument"] == node(ir, "dict")["properties"][
        "AssumeRolePolicyDocument"]
    dlq_arn = {"$t": "ref", "address": "dlq", "path": ["Arn"]}
    for address in ("fstring", "traced", "json_dumps"):
        assert node(ir, address)["properties"]["RedrivePolicy"] == {"deadLetterTargetArn": dlq_arn,
                                                                    "maxReceiveCount": 5}, address


def test_a_text_that_is_not_json_says_what_to_pass(run):
    with pytest.raises(BuldozError, match=r"assume_role_policy_document must be object, got str: pass the dict"):
        run('aws.iam.Role("r", assume_role_policy_document="not json")')


# ---------------------------------------------------------------------------- classes


def test_pulumi_class_spellings_and_hints(run):
    ir = run("""
        aws.ec2.Vpc("a", cidr_block="10.0.0.0/16")   # Pulumi's spelling of VPC
        aws.ec2.vpc("b", cidr_block="10.1.0.0/16")   # any case
    """)
    assert {n["type"] for n in ir["resources"]} == {"aws:AWS::EC2::VPC"}
    with pytest.raises(AttributeError, match=r"aws.cloudwatch' has no class 'LogGroup'; did you mean aws.logs.LogGroup\?"):
        run('aws.cloudwatch.LogGroup("lg")')
    with pytest.raises(AttributeError, match=r"has no class 'Queu'; did you mean 'Queue'\?"):
        run('aws.sqs.Queu("q")')
    with pytest.raises(AttributeError, match=r"has no attribute 'sq'; did you mean 'sqs'\?"):
        run('aws.sq')


# ---------------------------------------------------------------------------- API names


def test_pulumi_only_names_raise_the_buldoz_way(run):
    with pytest.raises(BuldozError, match=r"buldoz.FileArchive does not exist \(a Pulumi name\): .*zip_file") as caught:
        run("""
            from buldoz import FileArchive  # importing works: using it says what to do
            code = FileArchive("./app")
        """)
    assert caught.value.origin["line"] == 6
    with pytest.raises(AttributeError, match=r"has no attribute 'exprt'; did you mean 'export'\?"):
        run("buldoz.exprt")


def test_export_name_hint(run):
    with pytest.raises(BuldozError, match=r"export name 'bucketName' .*; did you mean 'bucket_name'\?"):
        run('buldoz.export("bucketName", 1)')


def test_resource_options_hint_has_the_origin(run):
    with pytest.raises(BuldozError, match=r"no option 'protec'; did you mean 'protect'\?") as caught:
        run("buldoz.ResourceOptions(protec=True)")
    assert caught.value.origin == {"file": "main.py", "line": 4}


def test_log_and_type_aliases(run):
    ir = run("""
        from buldoz import Input, Output, log
        def name(prefix: Input[str]) -> Output[str]:
            return Output.concat(prefix, "-jobs")
        log.info("declaring the queue")
        aws.sqs.Queue("jobs", queue_name=name("app"))
    """)
    assert node(ir, "jobs")["properties"]["QueueName"] == "app-jobs"


def test_type_checkers_see_every_export():
    """``buldoz`` loads its names lazily (PEP 562); the ``TYPE_CHECKING``
    imports are what editors and type checkers read: they must list them all."""
    import buldoz

    tree = ast.parse(Path(buldoz.__file__).read_text("utf-8"))
    block = next(n for n in tree.body if isinstance(n, ast.If) and getattr(n.test, "id", "") == "TYPE_CHECKING")
    seen = {alias.asname or alias.name for stmt in block.body for alias in stmt.names}
    assert seen == set(buldoz._EXPORTS)


def test_traced_json_dumps_into_a_string_property(run):
    """The tokens ``json.dumps`` escapes (``ensure_ascii``) become parts that
    JSON-escape the value at apply, as ``Output.json_dumps`` does."""
    ir = run("""
        vpc = aws.ec2.Vpc("vpc", cidr_block="10.0.0.0/16")
        aws.logs.LogGroup("logs", log_group_name=vpc.id.apply(lambda i: json.dumps({"vpc": i})))
    """)
    value = node(ir, "logs")["properties"]["LogGroupName"]
    assert value["$t"] == "interp" and value["parts"][0] == '{"vpc": "' and value["parts"][-1] == '"}'
    assert value["parts"][1]["$t"] == "cel"
    assert value["parts"][1]["env"] == {"v": {"$t": "ref", "address": "vpc", "path": ["VpcId"]}}


def test_same_name_for_two_types_says_addresses_have_no_type(run):
    with pytest.raises(BuldozError, match=r"address 'worker' is declared twice \(first at main.py:5, "
                                          r"aws:AWS::IAM::Role\); an address does not include the type .* "
                                          r"'worker-function'"):
        run("""
            role = aws.iam.Role("worker", assume_role_policy_document={})
            aws.lambda_.Function("worker", function_name="w", role=role.arn)
        """)


def test_config_errors_have_the_origin(run):
    with pytest.raises(BuldozError, match=r"missing required configuration 'stage' \(buldoz.toml \[config\]") as caught:
        run('buldoz.Config().require("stage")')
    assert caught.value.origin == {"file": "main.py", "line": 4}
