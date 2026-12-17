"""The contract kit's own plumbing, with a stub in place of a provider: throttled
answers asked again, what a check created deleted afterwards. The checks
themselves run against the engine's fake provider (buldoz conformance/backend,
CF-02) and against real providers (buldoz-aws)."""

from __future__ import annotations

import json
import warnings

import pytest

from buldoz_provider import contract_kit as ck
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf


def _jv(value) -> pb.JsonValue:
    return pb.JsonValue(json=json.dumps(value).encode())


def _throttled(seconds: float = 0.0) -> pb.OperationResult:
    error = pb.Error(message="RequestThrottled: slow down")
    setattr(error, "class", pb.Error.THROTTLED)
    if seconds:
        error.retry_after.FromMilliseconds(int(seconds * 1000))
    return pb.OperationResult(error=error)


def _done(identifier: dict) -> pb.OperationResult:
    return pb.OperationResult(done=pb.OperationResult.Done(identifier=_jv(identifier)))


class Stub:
    """Answers each method from a queue (the last answer repeats); records the requests."""

    def __init__(self, **answers):
        self.answers = {name: list(queue) for name, queue in answers.items()}
        self.calls: list[tuple[str, object]] = []

    def __getattr__(self, name):
        def call(request, *args, **kwargs):
            self.calls.append((name, request))
            queue = self.answers[name]
            return queue.pop(0) if len(queue) > 1 else queue[0]

        return call


class Owner(ck._Throttling):
    pass


def test_throttled_answers_are_asked_again_after_their_retry_after(monkeypatch):
    slept = []
    monkeypatch.setattr(ck.time, "sleep", slept.append)
    stub = Stub(Apply=[_throttled(0.5), _throttled(), _done({"Id": "a"})])
    retrying = ck._Retrying(stub, Owner(), ck._throttled_error)
    assert retrying.Apply(pb.ApplyRequest()).WhichOneof("result") == "done"
    assert len(stub.calls) == 3 and slept == [0.5, 0.5]  # retry_after, then the pause (doubled from 0.25)


def test_as_is_and_once_methods_take_the_first_answer(monkeypatch):
    monkeypatch.setattr(ck.time, "sleep", lambda s: None)
    owner = Owner()
    stub = Stub(Apply=[_throttled(), _done({"Id": "a"})])
    with owner.as_is():  # the error-class checks: an injected Throttled must come back
        assert ck._Retrying(stub, owner, ck._throttled_error).Apply(pb.ApplyRequest()).HasField("error")
    assert owner.retrying
    diag = tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary="Throttled: RequestThrottled")
    plain = Stub(ApplyResourceChange=[tf.ApplyResourceChange.Response(diagnostics=[diag]),
                                      tf.ApplyResourceChange.Response()])
    once = ck._Retrying(plain, owner, ck._throttled_diagnostic, once=frozenset({"ApplyResourceChange"}))
    assert once.ApplyResourceChange(tf.ApplyResourceChange.Request()).diagnostics  # no client token: once


def test_the_budget_ends_the_retries(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ck.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ck.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    stub = Stub(Apply=[_throttled(10.0)])
    assert ck._Retrying(stub, Owner(), ck._throttled_error).Apply(pb.ApplyRequest()).HasField("error")
    assert now[0] == ck.THROTTLE_BUDGET_S and len(stub.calls) == 7  # 0, 10, … 60 s


def _kit(stub: Stub) -> ck.Kit:
    kit = ck.Kit.__new__(ck.Kit)
    kit.stub, kit.driver, kit._codec, kit._made = stub, None, None, {}
    kit.backend = pb.BackendConfig(backend_id="b")
    return kit


def test_cleanup_deletes_what_creates_made_and_deletes_did_not_remove():
    a, b, c = {"Id": "a"}, {"Id": "b"}, {"Id": "c"}
    stub = Stub(Apply=[_done(a), _done(b), _done(c), _done(b), _done(c), _done(a)])
    kit = _kit(stub)
    for _ in range(3):
        kit.apply(pb.ApplyRequest.CREATE, "t:T", desired={})
    kit.apply(pb.ApplyRequest.DELETE, "t:T", identifier=_jv(b))  # the check's own delete
    kit.cleanup()
    deletes = [json.loads(r.identifier.json) for name, r in stub.calls[4:] if r.op == pb.ApplyRequest.DELETE]
    assert deletes == [c, a]  # newest first, b not again
    assert kit._made == {}


def test_a_failed_cleanup_delete_is_a_warning_and_not_found_is_done():
    gone = pb.Error(message="NoSuchThing")
    setattr(gone, "class", pb.Error.NOT_FOUND)
    denied = pb.Error(message="AccessDenied")
    setattr(denied, "class", pb.Error.FORBIDDEN)
    stub = Stub(Apply=[_done({"Id": "a"}), _done({"Id": "b"}), pb.OperationResult(error=denied),
                       pb.OperationResult(error=gone)])
    kit = _kit(stub)
    kit.apply(pb.ApplyRequest.CREATE, "t:T", desired={})
    kit.apply(pb.ApplyRequest.CREATE, "t:T", desired={})
    with pytest.warns(ck.KitCleanupWarning, match=r'(?s)"b".*AccessDenied') as caught:
        kit.cleanup()
    assert len(caught) == 1 and kit._made == {}  # "a" was already gone: no warning


def test_a_check_cleans_up_when_it_fails():
    cleaned = []

    class K:
        def cleanup(self):
            cleaned.append(1)

    @ck._cleaning
    def check_something(kit):
        raise ck.ContractViolation("boom")

    with pytest.raises(ck.ContractViolation):
        check_something(K())
    assert cleaned == [1] and check_something.__name__ == "check_something"
    assert all(hasattr(c, "__wrapped__") for c in ck.CHECKS + ck.PLAIN_CHECKS)  # every check cleans


def test_each_check_gets_stacks_of_its_own():
    assert ck._stack("kit-import") != ck._stack("kit-import")
    assert ck._stack("kit-import").startswith("kit-import-")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert issubclass(ck.KitCleanupWarning, UserWarning)
