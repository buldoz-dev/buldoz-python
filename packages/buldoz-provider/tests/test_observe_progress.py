"""05 § observe, silence timeout (decided, Antoine 12-26): the SDK's
``ObserveBatch`` sends a ``Progress`` per step of a request (each call of the
operation API, each ``progress.step()`` of the cloud code), listings follow
``next_token`` pages, a stream the engine ended stops the work at its next
step, and the plain ``ListResource`` follows pages too."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from buldoz_core.registry import write_bundle
from buldoz_provider import progress
from buldoz_provider.extension import Extension, jv
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf
from buldoz_provider.plain import Provider, dv
from buldoz_provider.registry import Registry

INSTANCE = {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}
BACKEND = pb.BackendConfig(backend_id="fake.main", config=jv(INSTANCE))
TAG = {"type": "object", "additionalProperties": False, "required": ["Key", "Value"],
       "properties": {"Key": {"type": "string"}, "Value": {"type": "string"}}}


@pytest.fixture
def registry(tmp_path) -> Registry:
    entry = {
        "entry_version": "0.1", "type": "fake:Item", "description": "t",
        "schema": {"type": "object", "additionalProperties": False, "properties": {
            "Id": {"type": "string"}, "Tags": {"type": "array", "items": TAG}}},
        "identity": {"primary": [["Id"]], "location": "regional", "assigned": "provider"},
        "ownership": {"strategy": "tags", "idempotency": "none", "tag_property": ["Tags"], "tag_format": "list_kv",
                      "tag_on_create": True, "tag_api": "inline"},
        "observe": {"bulk": True, "selectors": ["by_ids", "by_owner"]},
        "read_only": [["Id"]],
        "names": {"/Id": "id", "/Tags": "tags"},
    }
    write_bundle(tmp_path, ns="fake", version="1", entries=[entry])
    return Registry(tmp_path)


def _view(ident: str) -> dict[str, Any]:
    return {"pid": f"fake/{ident}", "identifier": {"Id": ident}, "properties": {"Id": ident, "Tags": []},
            "etag": ""}


class PagedCloud:
    """A listing answered in ``pages`` pages (one object on the last), each
    page reading ``reads`` objects one by one inside the call (``progress.step()``
    after each: a Cloud Control listing reading every listed object)."""

    def __init__(self, pages: int = 3, reads: int = 0):
        self.pages, self.reads = pages, reads
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.gate: threading.Event | None = None  # set: the next page waits for it

    def cloud(self, op: str, /, **params: Any) -> Any:
        params.pop("auth", None)
        self.calls.append((op, params))
        if op == "config":
            return {"extension": True, "profile": "aws"}
        if op == "list":
            if self.gate is not None:
                self.gate.wait(5)
            if "by_ids" in params["selector"]:
                return {"items": [_view(i["Id"]) for i in params["selector"]["by_ids"]], "absent": []}
            page = int(params.get("next_token") or 0) + 1
            for _ in range(self.reads):
                progress.step()
            last = page >= self.pages
            return {"items": [_view("i-1")] if last else [], **({} if last else {"next_token": str(page)})}
        raise AssertionError(op)


class _Ext(Extension):
    def __init__(self, registry: Registry, cloud: PagedCloud):
        super().__init__(registry, dict(registry.bundle.index))
        self.fake = cloud

    def _client(self) -> PagedCloud:
        return self.fake


def _by_owner(rid: int = 1) -> pb.ObserveRequest:
    return pb.ObserveRequest(request_id=rid, type="fake:Item",
                             by_owner=pb.ByOwner(encoded_store_id="s", encoded_stack="k"))


def _kinds(responses: list[pb.ObserveBatchResponse]) -> list[str]:
    return [r.WhichOneof("result") for r in responses]


def test_a_listing_in_pages_sends_a_progress_per_page(registry):
    cloud = PagedCloud(pages=3)
    responses = list(_Ext(registry, cloud).ObserveBatch(
        pb.ObserveBatchRequest(backend=BACKEND, requests=[_by_owner()]), None))
    # config, then 3 pages: a Progress after each call, the object after the last page
    assert _kinds(responses) == ["progress"] * 4 + ["observation", "done"]
    assert [r.progress.steps for r in responses if r.WhichOneof("result") == "progress"] == [1, 2, 3, 4]
    assert [p.get("next_token") for op, p in cloud.calls if op == "list"] == [None, "1", "2"]


def test_the_cloud_code_reports_its_own_steps(registry):
    cloud = PagedCloud(pages=1, reads=3)
    responses = list(_Ext(registry, cloud).ObserveBatch(
        pb.ObserveBatchRequest(backend=BACKEND, requests=[_by_owner(), pb.ObserveRequest(
            request_id=2, type="fake:Item", by_ids=pb.ByIds(identifiers=[jv({"Id": "i-9"})]))]), None))
    first = [r for r in responses if r.request_id == 1]
    second = [r for r in responses if r.request_id == 2]
    # config, 3 reads inside the list call, the list call itself
    assert _kinds(first) == ["progress"] * 5 + ["observation", "done"]
    assert _kinds(second) == ["progress", "observation", "done"]
    assert second[0].progress.steps == 1  # counted per request


def test_a_stream_the_engine_ended_stops_at_the_next_step(registry):
    cloud = PagedCloud(pages=50)
    cloud.gate = threading.Event()
    stream = _Ext(registry, cloud).ObserveBatch(pb.ObserveBatchRequest(backend=BACKEND, requests=[_by_owner()]), None)
    assert next(stream).WhichOneof("result") == "progress"  # config
    stream.close()  # the engine cancelled the call (its silence timeout)
    cloud.gate.set()
    for _ in range(100):
        if len(cloud.calls) >= 2:
            break
        threading.Event().wait(0.01)
    threading.Event().wait(0.1)
    assert [op for op, _ in cloud.calls] == ["config", "config", "list"]  # gate, codec; no page after the one running


def test_a_failure_of_the_work_ends_the_call(registry):
    class Broken(PagedCloud):
        def cloud(self, op: str, /, **params: Any) -> Any:
            if op == "list":
                raise RuntimeError("cloud code bug")
            return super().cloud(op, **params)

    stream = _Ext(registry, Broken()).ObserveBatch(pb.ObserveBatchRequest(backend=BACKEND, requests=[_by_owner()]),
                                                   None)
    with pytest.raises(RuntimeError, match="cloud code bug"):
        list(stream)


def test_step_outside_a_request_does_nothing():
    progress.step()


def test_plain_list_resource_follows_pages(registry):
    class _Plain(Provider):
        def __init__(self, registry: Registry, cloud: PagedCloud):
            super().__init__(registry)
            self.fake = cloud
            self._instance = dict(INSTANCE)

        def _cloud(self) -> PagedCloud:
            return self.fake

    cloud = PagedCloud(pages=3)
    plain = _Plain(registry, cloud)
    events = list(plain.ListResource(tf.ListResource.Request(type_name="fake_item", config=dv({})), None))
    assert [e.display_name for e in events] == ["fake/i-1"]
    assert [p.get("next_token") for op, p in cloud.calls if op == "list"] == [None, "1", "2"]


def test_steps_reported_from_other_threads_still_rise(registry):
    """Cloud code reading listed objects on a pool, each task in a copy of the
    caller's context: every step counted once, in rising order."""
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    class PoolCloud(PagedCloud):
        def cloud(self, op: str, /, **params: Any) -> Any:
            if op == "list" and "by_owner" in params["selector"]:
                contexts = [contextvars.copy_context() for _ in range(64)]
                with ThreadPoolExecutor(max_workers=8) as pool:
                    list(pool.map(lambda c: c.run(progress.step), contexts))
            return super().cloud(op, **params)

    responses = list(_Ext(registry, PoolCloud(pages=1)).ObserveBatch(
        pb.ObserveBatchRequest(backend=BACKEND, requests=[_by_owner()]), None))
    steps = [r.progress.steps for r in responses if r.WhichOneof("result") == "progress"]
    assert steps == list(range(1, 64 + 3))  # config, 64 reads, the list call
