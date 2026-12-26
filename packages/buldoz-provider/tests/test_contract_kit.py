"""The contract kit's own plumbing, with a stub in place of a provider: throttled
and transient answers asked again (a create only when that cannot make a second
object), what a check created deleted afterwards. The checks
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
    retrying = ck._Retrying(stub, Owner(), ck._retryable_error)
    assert retrying.Apply(pb.ApplyRequest()).WhichOneof("result") == "done"
    assert len(stub.calls) == 3 and slept == [0.5, 0.5]  # retry_after, then the pause (doubled from 0.25)


def test_as_is_and_once_methods_take_the_first_answer(monkeypatch):
    monkeypatch.setattr(ck.time, "sleep", lambda s: None)
    owner = Owner()
    stub = Stub(Apply=[_throttled(), _done({"Id": "a"})])
    with owner.as_is():  # the error-class checks: an injected Throttled must come back
        assert ck._Retrying(stub, owner, ck._retryable_error).Apply(pb.ApplyRequest()).HasField("error")
    assert owner.retrying
    diag = tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary="Throttled: RequestThrottled")
    plain = Stub(ApplyResourceChange=[tf.ApplyResourceChange.Response(diagnostics=[diag]),
                                      tf.ApplyResourceChange.Response()])
    once = ck._Retrying(plain, owner, ck._retryable_diagnostic, once=frozenset({"ApplyResourceChange"}))
    assert once.ApplyResourceChange(tf.ApplyResourceChange.Request()).diagnostics  # no client token: once


def test_the_budget_ends_the_retries(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ck.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ck.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    stub = Stub(Apply=[_throttled(10.0)])
    assert ck._Retrying(stub, Owner(), ck._retryable_error).Apply(pb.ApplyRequest()).HasField("error")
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


# --------------------------------------------------------------------------- Transient


def _transient(identifier: dict | None = None) -> pb.OperationResult:
    error = pb.Error(message="ConnectTimeout: iam.amazonaws.com")
    setattr(error, "class", pb.Error.TRANSIENT)
    if identifier is not None:
        error.identifier.CopyFrom(_jv(identifier))
    return pb.OperationResult(error=error)


def _no_sleep(monkeypatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(ck.time, "sleep", slept.append)
    return slept


def test_transient_reads_are_sent_again_a_bounded_number_of_times(monkeypatch):
    slept = _no_sleep(monkeypatch)
    who = pb.WhoAmIResponse(principal="me")
    failed = pb.WhoAmIResponse(error=_transient().error)
    stub = Stub(WhoAmI=[failed, failed, who])
    assert ck._Retrying(stub, Owner(), ck._retryable_error).WhoAmI(pb.WhoAmIRequest()).principal == "me"
    assert len(stub.calls) == 3 and slept == [0.25, 0.5]  # the throttling retry's pauses
    stub = Stub(Identify=[pb.IdentifyResponse(error=_transient().error)])
    assert ck._Retrying(stub, Owner(), ck._retryable_error).Identify(pb.IdentifyRequest()).HasField("error")
    assert len(stub.calls) == 1 + ck.TRANSIENT_RETRIES  # then returned: the check fails on it


def test_an_observe_page_left_transient_is_read_again(monkeypatch):
    _no_sleep(monkeypatch)
    partial = pb.ObserveBatchResponse(request_id=1, partial=pb.ObserveBatchResponse.Partial(
        error=_transient().error))
    done = pb.ObserveBatchResponse(request_id=1, done=pb.ObserveBatchResponse.Done())
    stub = Stub(ObserveBatch=[iter([partial, done]), iter([done])])
    assert ck._Retrying(stub, Owner(), ck._retryable_error).ObserveBatch(pb.ObserveBatchRequest()) == [done]


def test_as_is_returns_a_transient_answer(monkeypatch):
    _no_sleep(monkeypatch)
    owner = Owner()
    stub = Stub(Apply=[_transient(), _done({"Id": "a"})])
    with owner.as_is():  # check_error_classes: an injected Transient must come back
        assert ck._Retrying(stub, owner, ck._retryable_error).Apply(pb.ApplyRequest()).HasField("error")
    assert len(stub.calls) == 1


class Driver:
    backend_id, config, store_id = "b", {}, "kit"

    def __init__(self, entry: dict | None = None, lag_s: float = 0.0):
        self.entry, self.lag_s = entry, lag_s

    def registry_entry(self, type_name: str) -> dict | None:
        return self.entry


def _retrying_kit(stub: Stub, driver: object = None) -> ck.Kit:
    kit = _kit(stub)
    kit.driver = driver
    kit.stub = ck._Retrying(stub, kit, ck._retryable_error, resend=kit._resend)
    return kit


def _create(kit: ck.Kit) -> pb.OperationResult:
    return kit.apply(pb.ApplyRequest.CREATE, "t:T", desired={"Name": "n"}, tags={"m": "kit"}, token="tok")


def _applies(stub: Stub) -> list:
    return [r for name, r in stub.calls if name == "Apply"]


def test_updates_and_deletes_are_sent_again_unchanged(monkeypatch):
    _no_sleep(monkeypatch)
    stub = Stub(Apply=[_transient(), _done({"Id": "a"}), _transient(), _done({"Id": "a"})])
    kit = _retrying_kit(stub)  # no registry entry needed: put-style
    for op in (pb.ApplyRequest.UPDATE, pb.ApplyRequest.DELETE):
        assert kit.apply(op, "t:T", identifier=_jv({"Id": "a"}), token="tok").WhichOneof("result") == "done"
    first, again = _applies(stub)[:2]
    assert again == first and again.client_token == "tok"


def test_a_create_is_not_sent_again_without_the_registry_entry(monkeypatch):
    _no_sleep(monkeypatch)
    stub = Stub(Apply=[_transient(), _done({"Id": "a"})])
    assert _create(_retrying_kit(stub, object())).HasField("error")  # a driver without the hook
    assert len(stub.calls) == 1


def test_a_client_token_create_is_sent_again_with_its_token(monkeypatch):
    _no_sleep(monkeypatch)
    stub = Stub(Apply=[_transient(), _done({"Id": "a"})])
    kit = _retrying_kit(stub, Driver({"ownership": {"idempotency": "client_token"}}))
    assert _create(kit).WhichOneof("result") == "done"
    assert [name for name, _ in stub.calls] == ["Apply", "Apply"]  # the provider dedupes: no lookup
    assert {r.client_token for r in _applies(stub)} == {"tok"}
    assert list(kit._made) == [b'{"Id": "a"}']


def test_a_findable_create_is_sent_again_after_a_lookup_found_nothing(monkeypatch):
    _no_sleep(monkeypatch)
    not_found = pb.IdentifyResponse(not_found=pb.IdentifyResponse.NotFound())
    for entry in ({"ownership": {"idempotency": "natural_key"}},
                  {"ownership": {"tag_property": ["Tags"], "tag_on_create": True}},
                  {"identity": {"assigned": "derived"}}):
        stub = Stub(Apply=[_transient(), _done({"Id": "a"})], Identify=[not_found])
        assert _create(_retrying_kit(stub, Driver(entry))).WhichOneof("result") == "done", entry
        assert [name for name, _ in stub.calls] == ["Apply", "Identify", "Apply"]
        lookup = stub.calls[1][1]
        assert lookup.mode == pb.IdentifyRequest.RECOVER and lookup.client_token == "tok"
        assert dict(lookup.ownership_tags) == {"m": "kit"} and json.loads(lookup.desired.json) == {"Name": "n"}


def test_the_lookup_waits_for_lagging_lists(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ck.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ck.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    not_found = pb.IdentifyResponse(not_found=pb.IdentifyResponse.NotFound())
    found = pb.IdentifyResponse(found=pb.IdentifyResponse.Found(pid="p", identifier=_jv({"Id": "lost"})))
    stub = Stub(Apply=[_transient()], Identify=[not_found, not_found, found])
    kit = _retrying_kit(stub, Driver({"ownership": {"idempotency": "natural_key"}}, lag_s=5.0))
    assert _create(kit).HasField("error")  # the lost attempt made it: not created twice
    assert len(_applies(stub)) == 1 and kit._made == {b'{"Id": "lost"}': ("t:T", _jv({"Id": "lost"}))}


def test_a_create_whose_object_is_found_or_named_is_not_sent_again(monkeypatch):
    _no_sleep(monkeypatch)
    natural = Driver({"ownership": {"idempotency": "natural_key"}})
    found = pb.IdentifyResponse(found=pb.IdentifyResponse.Found(pid="p", identifier=_jv({"Id": "lost"})))
    stub = Stub(Apply=[_transient(), _done({"Id": "b"})], Identify=[found])
    kit = _retrying_kit(stub, natural)
    assert _create(kit).HasField("error") and len(_applies(stub)) == 1
    ambiguous = pb.IdentifyResponse(ambiguous=pb.IdentifyResponse.Ambiguous())
    stub = Stub(Apply=[_transient(), _done({"Id": "b"})], Identify=[ambiguous])
    assert _create(_retrying_kit(stub, natural)).HasField("error") and len(_applies(stub)) == 1
    # made, its tag call failed: the error names it (05 § apply)
    stub = Stub(Apply=[_transient({"Id": "made"}), _done({"Id": "b"})])
    kit = _retrying_kit(stub, Driver({"ownership": {"idempotency": "client_token"}}))
    assert _create(kit).HasField("error") and len(stub.calls) == 1
    assert list(kit._made) == [b'{"Id": "made"}']  # deleted by cleanup()


def test_an_unfindable_create_is_not_sent_again(monkeypatch):
    """Simulation finding F5: create-then-tag, no client token, natural key or
    derived identity: a second object could not be told from the first."""
    _no_sleep(monkeypatch)
    for entry in ({"ownership": {"tag_property": ["Tags"], "idempotency": "none"}},
                  {"ownership": {"idempotency": "client_token"}}):  # (a create sent without a token)
        stub = Stub(Apply=[_transient(), _done({"Id": "a"})])
        kit = _retrying_kit(stub, Driver(entry))
        result = kit.apply(pb.ApplyRequest.CREATE, "t:T", desired={}, tags={"m": "kit"})
        assert result.HasField("error") and len(stub.calls) == 1, entry


def test_plain_transient_diagnostics_are_sent_again_except_apply(monkeypatch):
    _no_sleep(monkeypatch)
    diag = tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary="Transient: ConnectTimeout", detail="iam")
    owner = Owner()
    plain = Stub(ReadResource=[tf.ReadResource.Response(diagnostics=[diag]), tf.ReadResource.Response()],
                 ApplyResourceChange=[tf.ApplyResourceChange.Response(diagnostics=[diag])])
    stub = ck._Retrying(plain, owner, ck._retryable_diagnostic, once=frozenset({"ApplyResourceChange"}))
    assert not stub.ReadResource(tf.ReadResource.Request()).diagnostics
    assert stub.ApplyResourceChange(tf.ApplyResourceChange.Request()).diagnostics  # no client token: once
    assert [name for name, _ in plain.calls] == ["ReadResource", "ReadResource", "ApplyResourceChange"]
    other = tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary="Invalid: Transient value")
    assert ck._retryable_diagnostic(tf.ReadResource.Response(diagnostics=[other])) is None
    warning = tf.Diagnostic(severity=tf.Diagnostic.WARNING, summary="Transient: retried")
    assert ck._retryable_diagnostic(tf.ReadResource.Response(diagnostics=[warning])) is None


def _progress(steps: int) -> pb.ObserveBatchResponse:
    return pb.ObserveBatchResponse(request_id=1, progress=pb.ObserveBatchResponse.Progress(steps=steps))


def test_observe_leaves_progress_out_once_checked():
    """05 § observe, silence timeout: Progress before the Done, its steps rising."""
    done = pb.ObserveBatchResponse(request_id=1, done=pb.ObserveBatchResponse.Done())
    kit = _kit(Stub(ObserveBatch=[iter([_progress(1), _progress(2), done])]))
    assert kit.observe(pb.ObserveRequest(request_id=1)) == {1: [done]}

    for bad, message in (([_progress(2), _progress(2), done], "steps must rise"),
                         ([done, _progress(1)], "results after Done")):
        kit = _kit(Stub(ObserveBatch=[iter(bad)]))
        with pytest.raises(ck.ContractViolation, match=message):
            kit.observe(pb.ObserveRequest(request_id=1))
