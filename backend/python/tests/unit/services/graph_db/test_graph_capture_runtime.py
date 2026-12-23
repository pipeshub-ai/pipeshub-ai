"""The graph write capture runtime: the switch read before the first call, intent-first recording, the settle rules that hold the floor, the
client write observer, and the wrapper that every capturing provider method runs through (disarmed, it costs one attribute read)."""
import asyncio
import inspect
import sys
from unittest.mock import MagicMock

import pytest

from app.core.org_context import OrgMismatch, for_org
from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.capture import runtime as rt
from app.services.graph_db.capture.ports import (
    Control,
    GraphCaptureUnavailable,
    Intent,
    UncapturedGraphWrite,
)
from app.services.graph_db.capture.runtime import RUNTIME, State, install_capture
from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider, unimplemented

ORG = "a" * 24
T_WRITE = 30.0


class Source:
    def __init__(self, *answers: object) -> None:
        self.answers, self.reads = list(answers), 0

    async def read(self) -> Control:
        self.reads += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


class Sink:
    def __init__(self, events: list, fail: BaseException | None = None) -> None:
        self.events, self.fail, self.next = events, fail, 1
        self.markers_fail: BaseException | None = None
        self.entered, self.release = asyncio.Event(), None

    async def _take(self, n: int) -> list[int]:
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.fail is not None:
            raise self.fail
        seqs = list(range(self.next, self.next + n))
        self.next += n
        return seqs

    async def intents(self, org_id: str, intents: list[Intent]) -> list[int]:
        self.events.append(("intents", org_id, tuple(intents)))
        return await self._take(len(intents))

    async def markers(self, collections: list[str], reason: str) -> list[int]:
        self.events.append(("markers", tuple(collections), reason))
        if self.markers_fail is not None:
            raise self.markers_fail
        return await self._take(len(collections))


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class Store:
    __capture_specs__ = {"write": lambda a: [Intent("N", "records", a["key"])]}

    def __init__(self, events: list) -> None:
        self.events = events

    async def write(self, key: str, org_id: str | None = None, transaction: str | None = None, fail: BaseException | None = None) -> str:
        self.events.append(("write", key))
        if fail is not None:
            raise fail
        return key

    async def read(self, key: str) -> str:
        self.events.append(("read", key))
        return key

    async def commit_transaction(self, transaction: str, fail: BaseException | None = None) -> None:
        if fail is not None:
            raise fail

    async def rollback_transaction(self, transaction: str) -> None:
        pass


install_capture(Store)


@pytest.fixture(autouse=True)
def _off_after() -> None:
    yield
    RUNTIME.reset()


@pytest.fixture
def events() -> list:
    return []


def armed(monkeypatch: pytest.MonkeyPatch, events: list, **kw: object) -> tuple[Sink, Clock]:
    monkeypatch.setattr(rt, "REGISTRY_COMPLETE", True)
    sink, clock = Sink(events), Clock()
    RUNTIME.reset(Source(Control(1, "armed")), sink, t_write=T_WRITE, clock=clock, **kw)
    return sink, clock


# ---- the switch -----------------------------------------------------------------------------------------------------


async def test_with_no_switch_configured_capture_is_off_and_nothing_is_read(events: list) -> None:
    RUNTIME.reset()
    assert RUNTIME.state is State.OFF
    assert await Store(events).write("r1", ORG) == "r1"
    assert events == [("write", "r1")]


async def test_the_first_call_reads_the_switch_once_before_it_runs(events: list) -> None:
    source = Source(Control(0, "off"))
    RUNTIME.reset(source, Sink(events))
    store = Store(events)
    await store.read("r1")
    await store.write("r2", ORG)
    assert (source.reads, RUNTIME.state) == (1, State.OFF)
    assert events == [("read", "r1"), ("write", "r2")]


async def test_a_switch_that_cannot_be_read_refuses_the_call_and_is_read_again_next_time(events: list) -> None:
    source = Source(ConnectionError("down"), Control(0, "off"))
    RUNTIME.reset(source, Sink(events))
    with pytest.raises(GraphCaptureUnavailable):
        await Store(events).write("r1", ORG)
    assert events == []
    assert await Store(events).write("r1", ORG) == "r1"
    assert source.reads == 2


@pytest.mark.parametrize("state", ["refused", "unknown", "ARMED", ""])
async def test_a_switch_value_this_build_does_not_know_refuses_the_call(events: list, state: str) -> None:
    RUNTIME.reset(Source(Control(1, state)), Sink(events))
    with pytest.raises(GraphCaptureUnavailable):
        await Store(events).write("r1", ORG)
    assert (events, RUNTIME.state) == ([], State.UNKNOWN)


async def test_nothing_arms_while_the_registry_is_incomplete(events: list) -> None:
    assert rt.REGISTRY_COMPLETE is False
    RUNTIME.reset(Source(Control(3, "armed")), Sink(events))
    for call in (Store(events).write("r1", ORG), Store(events).read("r1")):
        with pytest.raises(GraphCaptureUnavailable):
            await call
    assert events == []
    assert RUNTIME.state is State.REFUSED
    assert Neo4jClient.write_observer is None and ArangoHTTPClient.write_observer is None


# ---- intent first ---------------------------------------------------------------------------------------------------


async def test_an_armed_write_records_its_keys_under_its_org_before_it_runs(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    assert await Store(events).write("r1", ORG) == "r1"
    assert events == [("intents", ORG, (Intent("N", "records", "r1"),)), ("write", "r1")]


async def test_a_call_with_no_spec_runs_without_recording(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    await Store(events).read("r1")
    assert events == [("read", "r1")]


async def test_a_write_whose_keys_cannot_be_recorded_is_refused_and_not_run(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    sink, _ = armed(monkeypatch, events)
    sink.fail = ConnectionError("down")
    with pytest.raises(GraphCaptureUnavailable):
        await Store(events).write("r1", ORG)
    assert [e[0] for e in events] == ["intents"]


async def test_a_write_with_no_org_records_a_marker_for_its_collection(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    await Store(events).write("r1")
    assert events == [("markers", ("records",), "org_unresolved"), ("write", "r1")]


async def test_a_write_with_no_org_fails_in_strict_mode(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events, strict=True)
    with pytest.raises(UncapturedGraphWrite):
        await Store(events).write("r1")
    assert events == []


async def test_the_bound_org_is_used_when_the_call_names_none(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    with for_org(ORG, job="test"):
        await Store(events).write("r1")
    assert events[0][:2] == ("intents", ORG)


# ---- settled only: what holds the floor -----------------------------------------------------------------------------


async def test_a_write_holds_the_floor_while_its_keys_are_being_recorded(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    sink, _ = armed(monkeypatch, events)
    RUNTIME.ledger.saw(7)
    sink.next, sink.release = 7, asyncio.Event()
    task = asyncio.create_task(Store(events).write("r1", ORG))
    await sink.entered.wait()
    assert RUNTIME.ledger.floor() == 7  # its position is not known yet: nothing it can be given is below 7
    sink.release.set()
    await task
    assert RUNTIME.ledger.floor() == 8  # settled: the next position it can be given


async def test_a_write_in_a_transaction_settles_when_the_transaction_ends(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    store = Store(events)
    await store.write("r1", ORG, transaction="t1")
    await store.write("r2", ORG, transaction="t2")
    assert RUNTIME.ledger.floor() == 1
    await store.commit_transaction("t1")
    assert RUNTIME.ledger.floor() == 2
    await store.rollback_transaction("t2")
    assert RUNTIME.ledger.floor() == 3


@pytest.mark.parametrize("abnormal", [asyncio.CancelledError(), TimeoutError(), ConnectionError("lost")])
async def test_a_write_that_ended_abnormally_holds_the_floor_for_the_write_timeout(
    monkeypatch: pytest.MonkeyPatch, events: list, abnormal: BaseException,
) -> None:
    _, clock = armed(monkeypatch, events)
    with pytest.raises(type(abnormal)):
        await Store(events).write("r1", ORG, fail=abnormal)
    clock.now += T_WRITE - 1
    assert RUNTIME.ledger.floor() == 1  # it may still be running on the server
    clock.now += 2
    assert RUNTIME.ledger.floor() == 2


async def test_a_failed_commit_holds_the_floor_for_the_write_timeout(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    _, clock = armed(monkeypatch, events)
    store = Store(events)
    await store.write("r1", ORG, transaction="t1")
    with pytest.raises(ConnectionError):
        await store.commit_transaction("t1", fail=ConnectionError("lost"))
    clock.now += T_WRITE - 1
    assert RUNTIME.ledger.floor() == 1
    clock.now += 2
    assert RUNTIME.ledger.floor() == 2


async def test_a_record_cancelled_mid_insert_holds_the_floor_for_the_write_timeout(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    sink, clock = armed(monkeypatch, events)
    RUNTIME.ledger.saw(5)
    sink.release = asyncio.Event()
    task = asyncio.create_task(Store(events).write("r1", ORG))
    await sink.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ("write", "r1") not in events
    RUNTIME.ledger.saw(9)  # later writes were given positions meanwhile
    assert RUNTIME.ledger.floor() == 5  # the insert may have landed
    clock.now += T_WRITE + 1
    assert RUNTIME.ledger.floor() == 9


# ---- the client write observer --------------------------------------------------------------------------------------


async def test_arming_registers_the_observer_on_both_clients_and_reset_removes_it(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    await Store(events).read("r1")
    assert Neo4jClient.write_observer == RUNTIME.observe and ArangoHTTPClient.write_observer == RUNTIME.observe
    RUNTIME.reset()
    assert Neo4jClient.write_observer is None and ArangoHTTPClient.write_observer is None


async def test_a_write_outside_a_captured_call_records_a_bypass_marker(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    await Store(events).read("r1")
    await RUNTIME.observe("neo4j", ["*"], ddl=False)
    await RUNTIME.observe("arangodb", ["records"], ddl=False)
    assert events[1:] == [("markers", ("*",), "bypass"), ("markers", ("records",), "bypass")]


async def test_a_write_inside_a_captured_call_records_nothing_more_but_ddl_always_does(
    monkeypatch: pytest.MonkeyPatch, events: list,
) -> None:
    armed(monkeypatch, events)

    class Inner(Store):
        async def write(self, key: str, org_id: str | None = None, transaction: str | None = None, fail: BaseException | None = None) -> str:
            await RUNTIME.observe("arangodb", ["records"], ddl=False)
            await RUNTIME.observe("arangodb", ["records"], ddl=True)
            return key

    install_capture(Inner)
    await Inner(events).write("r1", ORG)
    assert [e[0] for e in events] == ["intents", "markers"]
    assert events[1] == ("markers", ("records",), "ddl")


async def test_a_write_outside_a_captured_call_fails_in_strict_mode(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events, strict=True)
    await Store(events).read("r1")
    with pytest.raises(UncapturedGraphWrite):
        await RUNTIME.observe("neo4j", ["*"], ddl=False)


async def test_a_marker_that_cannot_be_recorded_never_fails_the_write_and_refuses_later_writes_until_it_is(
    monkeypatch: pytest.MonkeyPatch, events: list,
) -> None:
    sink, _ = armed(monkeypatch, events)
    await Store(events).read("r0")
    sink.markers_fail = ConnectionError("down")
    await RUNTIME.observe("arangodb", ["records"], ddl=False)  # the write landed: no error for it
    with pytest.raises(GraphCaptureUnavailable, match="earlier write"):
        await Store(events).write("r1", ORG)
    assert ("write", "r1") not in events
    await Store(events).read("r2")  # a call with nothing to record still runs
    sink.markers_fail = None
    assert await Store(events).write("r3", ORG) == "r3"
    assert [e for e in events if e[0] != "read"][-3:] == [
        ("markers", ("records",), "bypass"), ("intents", ORG, (Intent("N", "records", "r3"),)), ("write", "r3")]


async def test_a_write_beside_a_marker_retry_still_in_flight_waits_for_that_marker(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    sink, _ = armed(monkeypatch, events)
    await Store(events).read("r0")
    sink.markers_fail = ConnectionError("down")
    await RUNTIME.observe("arangodb", ["records"], ddl=False)  # kept, not recorded
    sink.markers_fail, sink.release = None, asyncio.Event()
    retry = asyncio.create_task(RUNTIME._flush())               # takes the kept marker and waits on the capture store
    await sink.entered.wait()
    write = asyncio.create_task(Store(events).write("r1", ORG))
    for _ in range(5):
        await asyncio.sleep(0)
    sink.fail = ConnectionError("down")
    sink.release.set()
    assert await retry is False
    with pytest.raises(GraphCaptureUnavailable, match="earlier write"):  # not let through while the marker is still unrecorded
        await write
    assert ("write", "r1") not in events
    sink.fail, sink.release = None, None
    assert await Store(events).write("r2", ORG) == "r2"


async def test_a_statement_whose_outcome_is_unknown_holds_its_call_for_the_write_timeout(
    monkeypatch: pytest.MonkeyPatch, events: list,
) -> None:
    _, clock = armed(monkeypatch, events)

    class Unsure(Store):
        async def write(self, key: str, org_id: str | None = None, transaction: str | None = None, fail: BaseException | None = None) -> str:
            await RUNTIME.observe("neo4j", ["*"], ddl=False, unsure=True)  # the client swallowed a failed result read
            return key

    install_capture(Unsure)
    assert await Unsure(events).write("r1", ORG) == "r1"
    assert [e[0] for e in events] == ["intents"]  # inside the call: held, not marked
    clock.now += T_WRITE - 1
    assert RUNTIME.ledger.floor() == 1
    clock.now += 2
    assert RUNTIME.ledger.floor() == 2


async def test_a_task_that_outlives_its_captured_call_reports_its_writes(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    armed(monkeypatch, events)
    late = asyncio.Event()
    spawned: list[asyncio.Task] = []

    class Spawner(Store):
        async def write(self, key: str, org_id: str | None = None, transaction: str | None = None, fail: BaseException | None = None) -> str:
            async def later() -> None:
                await late.wait()
                await RUNTIME.observe("arangodb", ["records"], ddl=False)

            spawned.append(asyncio.create_task(later()))
            return key

    install_capture(Spawner)
    await Spawner(events).write("r1", ORG)
    late.set()
    await spawned[0]
    assert events[-1] == ("markers", ("records",), "bypass")


async def test_a_failed_document_write_raises_its_own_error_and_reports_a_possible_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db.arango.arango_http_client import _observed

    seen: list[tuple] = []

    async def observer(store: str, collections: list[str], *, ddl: bool, unsure: bool = False) -> None:
        seen.append((tuple(collections), unsure))
        raise ConnectionError("capture store down")

    @_observed()
    async def create_document(self: object, collection: str) -> None:
        raise ValueError("the store refused the write")

    monkeypatch.setattr(ArangoHTTPClient, "write_observer", observer)
    with pytest.raises(ValueError, match="refused the write"):
        await create_document(object(), "records")
    assert seen == [(("records",), True)]


class _Result:
    def __init__(self, data: BaseException | None = None, consume: BaseException | None = None) -> None:
        self._data, self._consume = data, consume

    async def data(self) -> list[dict]:
        if self._data:
            raise self._data
        return [{"n": 1}]

    async def consume(self) -> object:
        if self._consume:
            raise self._consume
        return MagicMock(counters=MagicMock(contains_updates=False))


@pytest.mark.parametrize("statement", ["CREATE (n)", "INSERT (n)"])  # INSERT: CREATE's synonym since Neo4j 5.18
@pytest.mark.parametrize("failure", ["run", "data", "consume"])
async def test_a_neo4j_result_that_cannot_be_read_counts_as_a_possible_write(
    monkeypatch: pytest.MonkeyPatch, failure: str, statement: str,
) -> None:
    seen: list[bool] = []

    async def observer(store: str, collections: list[str], *, ddl: bool, unsure: bool = False) -> None:
        seen.append(unsure)
        if failure != "consume":
            raise ConnectionError("capture store down")

    class Runner:
        async def run(self, statement: str, parameters: dict) -> _Result:
            if failure == "run":
                raise TimeoutError
            return _Result(data=TimeoutError() if failure == "data" else None, consume=TimeoutError() if failure == "consume" else None)

    monkeypatch.setattr(Neo4jClient, "write_observer", observer)
    client = object.__new__(Neo4jClient)
    client.logger = MagicMock()
    if failure in ("run", "data"):
        with pytest.raises(TimeoutError):  # the statement's own error, not the observer's
            await client._run_and_read(Runner(), statement, {}, plain=False)
    else:  # a summary nobody asked for does not fail the call, but its outcome is still unknown
        assert await client._run_and_read(Runner(), statement, {}, plain=False) == [{"n": 1}]
    assert seen == [True]


class Target(Store):
    captures_writes = False  # like the PostgreSQL provider: shares wrapped methods, never captures


@pytest.mark.parametrize("switch", ["unreadable", "refused"])
async def test_a_class_that_never_captures_is_not_refused_by_a_switch(monkeypatch: pytest.MonkeyPatch, events: list, switch: str) -> None:
    source = Source(ConnectionError("down")) if switch == "unreadable" else Source(Control(1, "armed"))
    RUNTIME.reset(source, Sink(events), t_write=T_WRITE)  # armed with an incomplete registry: refused
    assert await Target(events).write("r1", ORG) == "r1"
    with pytest.raises(GraphCaptureUnavailable):
        await Store(events).write("r2", ORG)
    assert events == [("write", "r1")]


# ---- the wrapper ----------------------------------------------------------------------------------------------------


async def test_a_disarmed_call_runs_only_the_wrapper_and_the_method(events: list) -> None:
    RUNTIME.reset()
    store = Store(events)
    await store.write("r0", ORG)
    called: list[str] = []

    def profile(frame: object, event: str, _arg: object) -> None:
        if event == "call":
            called.append(frame.f_code.co_qualname)

    sys.setprofile(profile)
    try:
        await store.write("r1", ORG)
    finally:
        sys.setprofile(None)
    assert [c for c in called if not c.startswith("_off_after")] == ["install_capture.<locals>.make.<locals>.captured", "Store.write"]


def test_every_public_coroutine_of_the_source_providers_is_wrapped_and_postgres_is_not() -> None:
    for cls in (Neo4jProvider, ArangoHTTPProvider):
        methods = {n: inspect.getattr_static(cls, n) for n in dir(cls) if not n.startswith("_")}
        coroutines = {n: f for n, f in methods.items() if inspect.iscoroutinefunction(f)}
        assert len(coroutines) > 400
        assert [n for n, f in coroutines.items() if not getattr(f, "_graph_captured", False)] == []
        assert {"explorer_find_nodes", "create_named_entities_if_absent"} <= set(coroutines)  # mixins' methods, reached through the MRO
        for name, fn in coroutines.items():
            assert inspect.signature(fn) == inspect.signature(inspect.unwrap(fn)), name
    shared = {*Neo4jProvider.__mro__, *ArangoHTTPProvider.__mro__}
    own = [k for k in PostgresGraphProvider.__mro__ if k not in shared]
    stubs = set(unimplemented())  # each copies the interface method's attributes and only raises
    assert [(k.__name__, n) for k in own for n, f in vars(k).items() if getattr(f, "_graph_captured", False) and n not in stubs] == []


def test_an_inherited_method_is_wrapped_once_where_it_is_defined_so_overrides_stay_visible() -> None:
    class Mixin:
        async def from_mixin(self) -> None:
            pass

    original = Mixin.from_mixin

    class Base(Mixin):
        pass

    install_capture(Base)
    wrapped = vars(Mixin)["from_mixin"]
    assert wrapped._graph_captured and inspect.unwrap(wrapped) is original
    assert "from_mixin" not in vars(Base)

    class Sub(Base):
        pass

    install_capture(Sub)
    assert vars(Mixin)["from_mixin"] is wrapped and "from_mixin" not in vars(Sub)


async def test_a_subclass_spec_is_found_along_the_class_order(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    class Extended(Store):
        __capture_specs__ = {"read": lambda a: [Intent("C", "records")]}

    install_capture(Extended)
    armed(monkeypatch, events)
    await Extended(events).read("r1")
    await Extended(events).write("r2", ORG)
    assert [e[0] for e in events] == ["markers", "read", "intents", "write"]


async def test_the_org_check_runs_before_capture_records_anything(monkeypatch: pytest.MonkeyPatch, events: list) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    armed(monkeypatch, events)
    monkeypatch.setattr(Neo4jProvider, "__capture_specs__", {"get_app_user_links": lambda a: [Intent("N", "apps", a["connector_id"])]},
                        raising=False)
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    with for_org(ORG, job="test"), pytest.raises(OrgMismatch):
        await provider.get_app_user_links("b" * 24, "c1")
    assert events == []
