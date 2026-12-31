"""pipeshub_db_query_seconds{store,op} at the storage port boundary."""

import asyncio
import contextlib
import logging
import sys
from typing import Never

import pytest

from app import platform_events
from app.plugins.telemetry import listeners
from app.plugins.telemetry.backend import PrometheusBackend
from app.utils import store_timing
from tests.support.cpu_budget import thread_cpu


@pytest.fixture
def hist(monkeypatch) -> PrometheusBackend:
    """The plug-in's own handler for ``db.query.completed``, observing a histogram of this test's."""
    backend = PrometheusBackend()
    h = backend.histogram("t_db_seconds", "t", ["store", "op"], buckets=(0.001, 1.0))
    handler = listeners._histogram(h, "store", "operation", value="duration_seconds")
    monkeypatch.setattr(platform_events, "_listeners", {"db.query.completed": (handler,)})
    return backend


def test_the_plugin_observes_the_real_histogram_with_the_same_labels() -> None:
    from app.plugins.telemetry.backend import METRICS_BACKEND

    assert platform_events.is_listening("db.query.completed", listeners.handlers()["db.query.completed"])
    platform_events.emit("db.query.completed", store="graph", operation="t_probe_op", duration_seconds=0.002)
    assert 'pipeshub_db_query_seconds_count{op="t_probe_op",store="graph"} 1.0' in METRICS_BACKEND.serialize()


class Store:
    async def get_document(self, key) -> str:
        return key

    async def outer(self, key) -> str:
        return await self.get_document(key)  # nested port call

    async def boom(self) -> Never:
        raise RuntimeError("x")

    def sync_helper(self) -> int:
        return 1

    async def _private(self) -> int:
        return 1


def _count(backend, op) -> float:
    for line in backend.serialize().splitlines():
        if line.startswith("t_db_seconds_count") and f'op="{op}"' in line:
            return float(line.split()[-1])
    return 0.0


def test_histogram_increments_per_call_and_keeps_type(hist) -> None:
    s = store_timing.announce_store_calls(Store(), "graph")
    assert type(s) is Store
    assert asyncio.run(s.get_document("k")) == "k"
    asyncio.run(s.get_document("k"))
    assert _count(hist, "get_document") == 2
    assert 'store="graph"' in hist.serialize()


def test_error_is_observed_and_propagates(hist) -> None:
    s = store_timing.announce_store_calls(Store(), "kv")
    with pytest.raises(RuntimeError):
        asyncio.run(s.boom())
    assert _count(hist, "boom") == 1


def _announced(monkeypatch: pytest.MonkeyPatch, store: object, op: str) -> list[dict[str, object]]:
    """What ``db.query.completed`` carried for one call of ``store.op``, whether it raised or not."""
    seen: list[dict[str, object]] = []
    monkeypatch.setattr(platform_events, "_listeners", {"db.query.completed": (lambda _name, payload: seen.append(dict(payload)),)})
    with contextlib.suppress(Exception, asyncio.CancelledError):
        asyncio.run(getattr(store_timing.announce_store_calls(store, "graph"), op)())
    return seen


def test_a_call_says_why_it_failed_and_a_good_one_says_nothing(monkeypatch) -> None:
    class S:
        async def good(self) -> int:
            return 1

        async def refused(self) -> None:
            raise ConnectionRefusedError("no route")

        async def late(self) -> None:
            raise TimeoutError

        async def stopped(self) -> None:
            raise asyncio.CancelledError

    got = {op: [e["error_class"] for e in _announced(monkeypatch, S(), op)] for op in ("good", "refused", "late", "stopped")}
    assert got == {"good": [None], "refused": ["unavailable"], "late": ["timeout"], "stopped": ["cancelled"]}


@pytest.mark.parametrize("in_task", [False, True])
def test_a_failure_the_provider_answers_with_a_default_is_still_a_failed_call(monkeypatch, in_task) -> None:
    """The graph client records its failure and the provider returns an empty list: the event says the store failed."""
    from app.utils.db_query_log import query_logged

    class Client:
        logger = logging.getLogger("t")

        @query_logged("neo4j", "execute_query", describe=lambda _e: ("X", "unavailable", {}, True), skip=())
        async def run(self) -> None:
            raise OSError("down")

    class S:
        async def listed(self) -> list:
            try:
                await (asyncio.create_task(Client().run()) if in_task else Client().run())
            except OSError:
                return []
            return [1]

    assert [e["error_class"] for e in _announced(monkeypatch, S(), "listed")] == ["unavailable"]


@pytest.mark.parametrize(("outcomes", "error_class"), [("fail ok", None), ("ok fail", "unavailable"), ("fail fail", "unavailable")])
def test_a_first_try_that_failed_and_was_repeated_well_is_no_failed_call(monkeypatch, outcomes, error_class) -> None:
    from app.utils.db_query_log import query_logged

    class Client:
        logger = logging.getLogger("t")

        @query_logged("neo4j", "execute_query", describe=lambda _e: ("X", "unavailable", {}, True), skip=())
        async def run(self, outcome: str) -> None:
            if outcome == "fail":
                raise OSError("down")

    class S:
        async def written(self) -> None:
            for outcome in outcomes.split():
                with contextlib.suppress(OSError):
                    await Client().run(outcome)

    assert [e["error_class"] for e in _announced(monkeypatch, S(), "written")] == [error_class]


def test_a_failure_the_caller_expects_is_no_failed_call(monkeypatch) -> None:
    from app.utils.db_query_log import expecting, query_logged

    class Client:
        logger = logging.getLogger("t")

        @query_logged("neo4j", "execute_query", describe=lambda _e: ("exists", "conflict", {}, True), skip=())
        async def run(self) -> None:
            raise OSError("there already")

    class S:
        async def created(self) -> bool:
            with expecting("exists"), contextlib.suppress(OSError):
                await Client().run()
            return False

    assert [e["error_class"] for e in _announced(monkeypatch, S(), "created")] == [None]


def test_labels_bounded_by_method_names(hist) -> None:
    s = store_timing.announce_store_calls(Store(), "graph")
    for i in range(500):  # arguments never become labels
        asyncio.run(s.get_document(f"key-{i}"))
    samples = {ln.split("{")[1].split("}")[0] for ln in hist.serialize().splitlines()
               if ln.startswith("t_db_seconds_count")}
    assert samples == {'op="get_document",store="graph"'}
    assert s.sync_helper() == 1  # sync and private methods untouched
    assert s._private.__name__ == "_private"
    assert "sync_helper" not in hist.serialize() and "_private" not in hist.serialize()


def test_nested_port_call_counted_once_as_outer(hist) -> None:
    s = store_timing.announce_store_calls(Store(), "graph")
    asyncio.run(s.outer("k"))
    assert _count(hist, "outer") == 1
    assert _count(hist, "get_document") == 0


def test_with_nothing_listening_the_store_is_returned_untouched(monkeypatch) -> None:
    monkeypatch.setattr(platform_events, "_listeners", {})
    s = Store()
    assert store_timing.announce_store_calls(s, "kv") is s
    assert "get_document" not in vars(s)


def test_overhead_relative_to_realistic_await(hist) -> None:
    """The wrapper adds a few function calls to a store call, not real work.

    Checked by counting the Python and C calls it makes (24 more per call today, a bound of 60) and by a time bound that
    only a wrapper doing real work reaches (0.5 ms of CPU per call, against 20 microseconds before), not by a microsecond bound
    that a shared runner's noise exceeds."""

    class Fast:
        async def op(self) -> None:
            return None

    def calls_per_op(obj: Fast, n: int = 500) -> float:
        seen = 0

        def profile(_frame: object, event: str, _arg: object) -> None:
            nonlocal seen
            if event in ("call", "c_call"):
                seen += 1

        async def run() -> None:
            for _ in range(n):
                await obj.op()

        sys.setprofile(profile)
        try:
            asyncio.run(run())
        finally:
            sys.setprofile(None)
        return seen / n

    async def seconds_per_op(obj: Fast, n: int = 2000) -> float:
        with thread_cpu() as cpu:
            for _ in range(n):
                await obj.op()
        return cpu.seconds / n

    instrumented = store_timing.announce_store_calls(Fast(), "kv")
    assert calls_per_op(instrumented) - calls_per_op(Fast()) < 60
    # Interleaved and the fastest of each kept: load on a shared runner then slows both sides of a trial alike.
    base = inst = float("inf")
    for _ in range(5):
        base = min(base, asyncio.run(seconds_per_op(Fast())))
        inst = min(inst, asyncio.run(seconds_per_op(instrumented)))
    assert inst - base < 5e-4


def test_lifecycle_ops_not_timed(hist) -> None:
    class S:
        async def connect(self) -> None: ...
        async def subscribe_changes(self) -> None: ...
        async def get_key(self) -> None: ...

    s = store_timing.announce_store_calls(S(), "kv")
    for f in (s.connect, s.subscribe_changes, s.get_key):
        asyncio.run(f())
    assert _count(hist, "get_key") == 1
    assert _count(hist, "connect") == 0 and _count(hist, "subscribe_changes") == 0


class _Fake:
    async def search(self) -> None: ...


@pytest.mark.parametrize("on", [True, False])
def test_factories_instrument_when_telemetry_on(monkeypatch, hist, on) -> None:
    from app.config.constants.store_type import StoreType
    from app.config.key_value_store_factory import KeyValueStoreFactory, StoreConfig
    from app.services.graph_db.graph_db_provider_factory import GraphDBProviderFactory
    from app.services.vector_db.vector_db_provider_factory import (
        VectorDBProviderFactory,
    )

    if not on:
        monkeypatch.setattr(platform_events, "_listeners", {})
    log = logging.getLogger("t")

    async def make(*_a, **_k) -> _Fake:
        # Each factory its own provider: one shared instance would be wrapped twice (graph, then vector) and time a call
        # twice under two different reentrancy keys.
        return _Fake()

    monkeypatch.setenv("DATA_STORE", "neo4j")
    monkeypatch.setenv("VECTOR_DB_TYPE", "qdrant")
    monkeypatch.setattr(GraphDBProviderFactory, "_create_neo4j_provider", staticmethod(make))
    monkeypatch.setattr(VectorDBProviderFactory, "_create_qdrant", staticmethod(make))

    class KV:
        async def get_key(self, key: str) -> None: ...

    monkeypatch.setattr(KeyValueStoreFactory, "_create_in_memory_store", staticmethod(KV))
    kv = KeyValueStoreFactory.create_store(StoreType.IN_MEMORY, config=StoreConfig(host="h", port=1))
    assert ("get_key" in vars(kv)) is on
    graph = asyncio.run(GraphDBProviderFactory.create_provider(log, None))
    assert ("search" in vars(graph)) is on
    vec = asyncio.run(VectorDBProviderFactory.create_provider(log, None))
    # Vector providers are also wrapped by the traffic governor (health reporting, telemetry or not), so a wrapper on
    # the instance proves nothing: what is asserted is that a call is timed only with telemetry on.
    asyncio.run(vec.search())
    assert (_count(hist, "search") == 1) is on
