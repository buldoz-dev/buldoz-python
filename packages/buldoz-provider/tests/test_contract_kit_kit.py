"""The contract kit's own driving of a provider: polls wait between them, and
an UPDATE's ``Prior.applied`` is what was sent, not the provider's read-back."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from buldoz_provider import contract_kit
from buldoz_provider.contract_kit import Kit, Sample, check_update_and_delete
from buldoz_provider.extension import from_jv, jv
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb


class Stub:
    """An extension server in memory: CREATE answers Pending ``pending`` times."""

    def __init__(self, pending: int = 0):
        self.pending, self.requests = pending, []
        self.objects: dict[str, dict[str, Any]] = {}

    def Describe(self, request):  # noqa: N802
        return pb.DescribeResponse(ownership_codec=pb.OwnershipCodec(
            keys=pb.OwnershipCodec.Keys(managed_by="m", stack="s", address="a")))

    def _done(self, ident: str) -> pb.OperationResult:
        return pb.OperationResult(done=pb.OperationResult.Done(
            identifier=jv({"Id": ident}), properties=pb.MarkedValue(value=jv(self.objects.get(ident)))))

    def Apply(self, request):  # noqa: N802
        self.requests.append(request)
        if request.op == pb.ApplyRequest.CREATE:
            self.objects["x"] = {**from_jv(request.desired), "Id": "x", "Arn": "arn:x"}  # provider-set parts
            if self.pending:
                return pb.OperationResult(pending=pb.OperationResult.Pending(lro_token="t"))
            return self._done("x")
        ident = from_jv(request.identifier)["Id"]
        if request.op == pb.ApplyRequest.UPDATE:
            self.objects[ident].update(from_jv(request.desired))
            return self._done(ident)
        del self.objects[ident]
        return pb.OperationResult(done=pb.OperationResult.Done(identifier=request.identifier))

    def Poll(self, request):  # noqa: N802
        self.pending -= 1
        if self.pending:
            return pb.OperationResult(pending=pb.OperationResult.Pending(lro_token=request.lro_token))
        return self._done("x")

    def ObserveBatch(self, request):  # noqa: N802
        for r in request.requests:
            [ident] = r.by_ids.identifiers
            if from_jv(ident)["Id"] in self.objects:
                yield pb.ObserveBatchResponse(request_id=r.request_id, observation=pb.Observation(
                    identifier=ident, properties=pb.MarkedValue(value=jv(self.objects[from_jv(ident)["Id"]]))))
            else:
                yield pb.ObserveBatchResponse(request_id=r.request_id,
                                              absent=pb.ObserveBatchResponse.Absent(identifier=ident))
            yield pb.ObserveBatchResponse(request_id=r.request_id, done=pb.ObserveBatchResponse.Done())


def _kit(stub: Stub) -> Kit:
    driver = SimpleNamespace(backend_id="fake.main", config={}, store_id="kit", samples=lambda: {
        "tagged": Sample(type="fake:T", desired=lambda suffix: {"Name": f"n-{suffix}"}, update={"Size": 2})})
    channel = SimpleNamespace(unary_unary=lambda *a, **k: None, unary_stream=lambda *a, **k: None,
                              stream_unary=lambda *a, **k: None, stream_stream=lambda *a, **k: None)
    kit = Kit(channel, driver)
    kit.stub = stub  # the server, in memory
    return kit


def test_settle_waits_between_polls(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(contract_kit.time, "sleep", slept.append)
    stub = Stub(pending=10)
    _, done = _kit(stub).create("tagged", "s", "a")
    assert from_jv(done.identifier) == {"Id": "x"}
    # doubling, capped: a real LRO has time to finish
    assert slept == [0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 6.4, 10.0, 10.0]


def test_update_prior_applied_is_what_was_sent(monkeypatch):
    monkeypatch.setattr(contract_kit.time, "sleep", lambda _: None)
    stub = Stub()
    kit = _kit(stub)
    check_update_and_delete(kit)
    [create, update] = [r for r in stub.requests if r.op != pb.ApplyRequest.DELETE]
    assert from_jv(update.prior.applied) == from_jv(create.desired)  # no provider-set Id / Arn
    assert from_jv(update.prior.observed)["Arn"] == "arn:x"  # the read-back is the observed state


class RespellingStub(Stub):
    """An update answered in the cloud's spelling: a one-element Action list
    collapsed to a string (AWS DescribeVpcEndpoints, real-AWS run of 12-23)."""

    def Apply(self, request):  # noqa: N802
        result = super().Apply(request)
        if request.op == pb.ApplyRequest.UPDATE:
            obj = self.objects["x"]
            obj["Policy"] = {"Statement": [{**s, "Action": s["Action"][0]} for s in obj["Policy"]["Statement"]]}
            result = self._done("x")
        return result


def test_update_compares_by_the_driver_hook(monkeypatch):
    import pytest

    monkeypatch.setattr(contract_kit.time, "sleep", lambda _: None)
    policy = {"Statement": [{"Effect": "Allow", "Action": ["s3:GetObject"]}]}

    def kit_for(equivalent=None) -> Kit:
        kit = _kit(RespellingStub())
        kit.driver.samples = lambda: {"tagged": Sample(type="fake:T", desired=lambda suffix: {"Name": f"n-{suffix}"},
                                                       update={"Policy": policy})}
        if equivalent is not None:
            kit.driver.equivalent = equivalent
        return kit

    kit = kit_for()
    with pytest.raises(contract_kit.ContractViolation, match="update: Policy"):
        check_update_and_delete(kit)  # exact equality without the hook

    def equivalent(type_name, name, a, b):
        def norm(d):
            return [{**s, "Action": s["Action"] if isinstance(s["Action"], list) else [s["Action"]]}
                    for s in d["Statement"]]
        return name == "Policy" and norm(a) == norm(b)

    check_update_and_delete(kit_for(equivalent))
    with pytest.raises(contract_kit.ContractViolation, match="update: Policy"):
        check_update_and_delete(kit_for(lambda *args: False))  # a hook saying no: still a violation


def test_plan_differences_name_the_attributes():
    from buldoz_provider.contract_kit import _differences

    prior = {"Id": "x", "Region": "eu-north-1", "Dns": {"T": "s"}, "Size": 1}
    planned = {"Id": "x", "Region": None, "Dns": None, "Size": 1}
    text = _differences(planned, prior, {"Dns"}, {"Region": None, "Size": 1})
    assert text == "Dns: unknown (prior {'T': 's'}); Region: planned None, prior 'eu-north-1', config None"
    assert _differences(None, prior, set(), {}) == "planned None"


class _Seen(Exception):
    pass


class PidStub(Stub):
    """Its Done carries a pid, as check_create_and_observe requires."""

    def _done(self, ident: str) -> pb.OperationResult:
        result = super()._done(ident)
        result.done.pid = "pid-" + ident
        return result


def _missing_id_sent(monkeypatch, kit: Kit) -> dict:
    """The identifier check_create_and_observe asks by_ids for, besides the real one."""
    seen: list = []

    def observe(request):
        seen.append([from_jv(i) for i in request.by_ids.identifiers])
        raise _Seen
    monkeypatch.setattr(kit, "observe", observe)
    try:
        contract_kit.check_create_and_observe(kit)
    except _Seen:
        pass
    [[real, missing]] = seen
    assert real == {"Id": "x"}
    return missing


def test_the_missing_identifier_defaults_to_a_kit_name(monkeypatch):
    monkeypatch.setattr(contract_kit.time, "sleep", lambda _: None)
    missing = _missing_id_sent(monkeypatch, _kit(PidStub()))
    assert list(missing) == ["Id"] and missing["Id"].startswith("kit-missing-")


def test_the_driver_shapes_the_missing_identifier(monkeypatch):
    # an API refusing malformed ids (SNS wants an ARN) or credentials limited to some names
    monkeypatch.setattr(contract_kit.time, "sleep", lambda _: None)
    kit = _kit(PidStub())
    calls: list = []
    kit.driver.missing_identifier = lambda type_name, ident: calls.append((type_name, ident)) or {"Id": "arn:gone"}
    assert _missing_id_sent(monkeypatch, kit) == {"Id": "arn:gone"}
    assert calls == [("fake:T", {"Id": "x"})]


def test_import_accepts_an_equivalent_spelling_only_through_the_driver_hook():
    """An import may spell a value the cloud's way (IAM's principal order): equal
    for the kit only when the driver says the two values mean the same."""
    from buldoz_provider.contract_kit import _same_value

    iam = {"Statement": [{"Principal": {"Service": ["codebuild", "lambda"]}}]}
    ours = {"Statement": [{"Principal": {"Service": ["lambda", "codebuild"]}}]}

    class Exact:
        pass

    class Sorting:
        @staticmethod
        def equivalent(type_name, name, a, b):
            assert (type_name, name) == ("AWS::IAM::Role", "assume_role_policy_document")
            norm = lambda d: sorted(d["Statement"][0]["Principal"]["Service"])  # noqa: E731
            return norm(a) == norm(b)

    assert _same_value(Exact(), "AWS::IAM::Role", "assume_role_policy_document", ours, ours)
    assert not _same_value(Exact(), "AWS::IAM::Role", "assume_role_policy_document", iam, ours)
    assert _same_value(Sorting(), "AWS::IAM::Role", "assume_role_policy_document", iam, ours)
    other = {"Statement": [{"Principal": {"Service": ["ec2"]}}]}
    assert not _same_value(Sorting(), "AWS::IAM::Role", "assume_role_policy_document", other, ours)


def test_a_role_the_driver_cannot_serve_skips_the_check():
    """A project provider (19 § Conformance) has no late tag, derived identity
    or LRO: a driver declaring its ``roles`` gets ``CheckSkipped`` for the
    checks needing another one; without ``roles`` a missing sample still
    fails the check. ``global_pids`` lets ``identity_config`` be empty."""
    import pytest

    driver = SimpleNamespace(backend_id="b", config={}, store_id="s", roles={"tagged"},
                             samples=lambda: {"tagged": Sample(type="ns:T", desired=lambda s: {})})
    kit = Kit.__new__(Kit)
    kit.driver = driver
    with pytest.raises(contract_kit.CheckSkipped, match="'lro'"):
        kit.sample("lro")
    assert kit.sample("tagged").type == "ns:T"
    del driver.roles
    with pytest.raises(contract_kit.ContractViolation, match="no 'lro' sample"):
        kit.sample("lro")


def test_global_pids_allow_an_empty_identity_config():
    import pytest

    class Describing:
        def Describe(self, request):  # noqa: N802
            return pb.DescribeResponse(
                kind="ns", contract=1, types={"ns:T": pb.TypeInfo(registry_entry_hash="sha256:" + "0" * 64)},
                config_schema=jv({"type": "object"}), concurrency=pb.Concurrency(max_inflight=1),
                ownership_codec=pb.OwnershipCodec(keys=pb.OwnershipCodec.Keys(managed_by="m", stack="s",
                                                                               address="a"), value_max=1))

    kit = Kit.__new__(Kit)
    kit.stub, kit._made = Describing(), {}
    kit.driver = SimpleNamespace(global_pids=True)
    contract_kit.check_describe(kit)
    kit.driver = SimpleNamespace()
    with pytest.raises(contract_kit.ContractViolation, match="identity_config is empty"):
        contract_kit.check_describe(kit)
