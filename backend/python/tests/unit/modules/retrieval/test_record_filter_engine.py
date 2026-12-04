"""The record-filter engine (``app.modules.retrieval.record_filter.engine``) on an in-memory store.

The store fake answers the engine's reads as a store would (copies in ``(vrid, id)`` pages, a batch access check) and
records the size of every list the engine sends, so the bounds are checked as well as the answers. Kinds are the
test-only membership kind (``tests.support.membership_kind``) and the registry's kinds, whose store reads are checked on
real stores in ``tests/integration/graph_db``.
"""
from __future__ import annotations

import asyncio
import random
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.record_filter import budget
from app.modules.retrieval.record_filter.engine import (
    Engine,
    EngineInput,
    RecordFilterTimedOut,
    RecordFilterTooBroad,
    _discard,
    _over_k,
    choose_driver,
    eligible_connectors,
)
from app.modules.retrieval.record_filter.kinds import RECORD_FILTER_KINDS, PeopleKind
from app.services.graph_db.common.record_filter_spec import PeopleSpec
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.membership_kind import Membership, MembershipKind

ORG, CONN, KB = "org-1", "c-1", "kb-1"


@dataclass
class Rec:
    vrid: str
    readable: bool = True
    connector: str = CONN
    origin: str = "CONNECTOR"
    created: int = 0
    placeholder: bool = False


@dataclass
class FakeStore:
    records: dict[str, Rec] = field(default_factory=dict)
    sent: list[tuple[str, int]] = field(default_factory=list)
    fail_check: bool = False
    check_delay: float = 0.0
    # The reader's bounded walk (``record_filter_readable``) also lists records the access check then denies, as the
    # Neo4j and ArangoDB enumerations list a RESTRICTED page to a member of its space.
    walk_lists_hidden: bool = False
    walks: list[int] = field(default_factory=list)
    # What the caller (graph key ``caller-key``) may read, by record id: their own access check, apart from the reader's.
    caller_reads: frozenset[str] = frozenset()
    caller_checks: list[tuple[str, ...]] = field(default_factory=list)

    async def record_filter_readable(self, user_id: str, org_id: str, *, connector_ids: Any, filters: Any,  # noqa: ANN401
                                     time_range: Any, exclude_app_ids: Any, ceiling: int) -> tuple[list[str], bool]:  # noqa: ANN401
        self.walks.append(ceiling)
        after_v = (time_range or {}).get("source_created_after_ms")
        vrids = sorted({
            r.vrid for r in self.records.values()
            if r.connector in set(connector_ids) and not r.placeholder and (r.readable or self.walk_lists_hidden)
            and (r.connector != KB or r.origin == "UPLOAD") and (after_v is None or r.created >= after_v)
        })
        return (vrids, True) if len(vrids) <= ceiling else ([], False)

    async def get_vrid_copies(self, org_id: str, vrids: list[str], *, metadata_filters: Any, time_range: Any,  # noqa: ANN401
                              after: tuple[str, str] | None, limit: int) -> list[tuple[str, str, str, str]]:
        self.sent.append(("vrids", len(vrids)))
        after_key = after or ("", "")
        after_v = (time_range or {}).get("source_created_after_ms")
        rows = sorted(
            (r.vrid, rid, r.connector, r.origin) for rid, r in self.records.items()
            if r.vrid in set(vrids) and not r.placeholder and (r.vrid, rid) > after_key
            and (after_v is None or r.created >= after_v)
        )[:limit]
        return [(rid, v, c, o) for v, rid, c, o in rows]

    async def record_filter_access(self, user_key: str, org_id: str, connector_id: str) -> dict[str, Any]:
        return {"probe": {"connector_id": connector_id, "grantees": [user_key]}}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: list[str], indexed_only: bool,
                           connector_ids: Any = None, scopes: Any = (), access: dict[str, Any] | None = None) -> AccessCheck:  # noqa: ANN401
        if user_key == "caller-key":
            self.caller_checks.append(tuple(node_ids))
            ok = frozenset(i for i in node_ids if i in self.caller_reads)
            return AccessCheck(node_ids=ok, node_ids_in_scope=frozenset())
        self.sent.append(("nodes", len(node_ids)))
        # Nothing the check binds may grow with the reader's grants.
        self.sent.append(("access", max((len(v) for v in _lists(access)), default=0)))
        if self.check_delay:
            await asyncio.sleep(self.check_delay)
        if self.fail_check:
            raise PermissionVerificationUnavailableError()
        ok = frozenset(i for i in node_ids if i in self.records and self.records[i].readable)
        return AccessCheck(node_ids=ok, node_ids_in_scope=ok)


def _lists(value: Any) -> list[list[Any]]:  # noqa: ANN401
    if isinstance(value, dict):
        return [x for v in value.values() for x in _lists(v)]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [list(value), *(x for v in value for x in _lists(v))]
    return []


def membership(store: FakeStore, members: set[str], *, org: str = ORG) -> Membership:
    data = Membership()
    for rid, rec in store.records.items():
        data.chain[rid] = (rid,)
        data.vrid[rid] = rec.vrid
        data.org[rid] = org
    for rid in members:
        data.values.setdefault(rid, set()).add("x")
    return data


def kind(store: FakeStore, members: set[str]) -> MembershipKind:
    return MembershipKind(membership(store, members), ["x"])


def inp(kinds: list[Any], **over: Any) -> EngineInput:  # noqa: ANN401
    base: dict[str, Any] = {"org_id": ORG, "user_key": "u-1", "user_id": "u-1-id", "kinds": kinds, "connectors": frozenset({CONN, KB}),
                            "metadata_filters": {}, "upload_only": frozenset({KB})}
    base.update(over)
    return EngineInput(**base)


async def run(store: FakeStore, kinds: list[Any], **over: Any) -> dict[str, str]:  # noqa: ANN401
    return await Engine(store, inp(kinds, **over)).run()  # type: ignore[arg-type]


async def test_the_smallest_readable_copy_that_passes_decides_and_hidden_copies_never_do() -> None:
    s = FakeStore({
        "a1": Rec("v", readable=False), "a2": Rec("v"), "a3": Rec("v"),          # a1 hidden; a2 the decider
        "b1": Rec("w"), "b2": Rec("w"),                                          # b1 fails the kind; b2 decides
        "c1": Rec("y", readable=False),                                          # only hidden: out
        "d1": Rec("z", placeholder=True), "d2": Rec("z", connector="other"),     # stub and other connector: out
    })
    got = await run(s, [kind(s, {"a1", "a2", "a3", "b2", "c1", "d1", "d2"})])
    assert got == {"v": "a2", "w": "b2"}


async def test_the_decider_is_the_smallest_id_even_when_the_copies_span_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_PAGE", "2")
    s = FakeStore({f"r{i}": Rec("v", readable=i in (3, 5)) for i in range(7)})
    assert await run(s, [kind(s, set(s.records))]) == {"v": "r3"}
    assert all(n <= 2 for what, n in s.sent if what in ("nodes", "vrids"))


async def test_a_collection_reads_only_its_uploads() -> None:
    s = FakeStore({"k1": Rec("v", connector=KB, origin="CONNECTOR"), "k2": Rec("v", connector=KB, origin="UPLOAD")})
    assert await run(s, [kind(s, {"k1", "k2"})]) == {"v": "k2"}


async def test_kinds_are_anded_and_a_kind_ors_its_values() -> None:
    s = FakeStore({"a": Rec("va"), "b": Rec("vb"), "c": Rec("vc")})
    data = membership(s, set())
    data.values = {"a": {"x"}, "b": {"y"}, "c": {"x", "y"}}
    any_of = MembershipKind(data, ["x", "y"])
    only_y = MembershipKind(data, ["y"])
    assert await run(s, [any_of]) == {"va": "a", "vb": "b", "vc": "c"}
    assert await run(s, [any_of, only_y]) == {"vb": "b", "vc": "c"}


async def test_too_broad_counts_readable_matches_only_and_starts_past_k(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_K", "3")
    monkeypatch.setenv("RECORD_FILTER_PAGE", "2")
    s = FakeStore({f"r{i}": Rec(f"v{i}", readable=i < 3) for i in range(50)})
    assert len(await run(s, [kind(s, set(s.records))])) == 3      # 3 readable, 47 hidden: answered
    s.records["r3"].readable = True
    with pytest.raises(RecordFilterTooBroad):
        await run(s, [kind(s, set(s.records))])


def test_over_k_is_the_one_switch_point() -> None:
    _over_k({str(i): "r" for i in range(5)}, 5)
    with pytest.raises(RecordFilterTooBroad):
        _over_k({str(i): "r" for i in range(6)}, 5)


async def test_the_deadline_answers_timed_out_never_a_part(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_PAGE", "1")
    monkeypatch.setattr(budget, "default_deadline_seconds", lambda: 0.05)
    s = FakeStore({f"r{i}": Rec(f"v{i}") for i in range(20)}, check_delay=0.02)
    with pytest.raises(RecordFilterTimedOut):
        await run(s, [kind(s, set(s.records))])


async def test_a_reader_without_a_graph_identity_is_unavailable_not_empty() -> None:
    s = FakeStore({"a": Rec("v")})
    with pytest.raises(PermissionVerificationUnavailableError):
        await run(s, [kind(s, {"a"})], user_key="")


async def test_a_failed_check_is_unavailable_not_no_match() -> None:
    s = FakeStore({"a": Rec("v")}, fail_check=True)
    with pytest.raises(PermissionVerificationUnavailableError):
        await run(s, [kind(s, {"a"})])


async def test_no_list_sent_to_the_store_grows_past_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_PAGE", "7")
    monkeypatch.setenv("RECORD_FILTER_K", "100000")
    s = FakeStore({f"r{i:04d}": Rec(f"v{i % 300}", readable=i % 3 == 0) for i in range(2000)})
    got = await run(s, [kind(s, set(s.records))])
    # a copy of v<k> is readable when its index is a multiple of 3, and its index is k modulo 300: v<k> for k = 0 mod 3
    assert len(got) == 100 and all(int(v[1:]) % 3 == 0 for v in got)
    assert s.sent and max(n for _, n in s.sent) <= 7


async def test_a_memo_shared_by_runs_never_reuses_a_decision_of_another_filter_set() -> None:
    """Review P4: under the dates the vrid has no copy; the same tool call's search without dates must find it."""
    s = FakeStore({"c": Rec("w", created=900)})
    memo: OrderedDict = OrderedDict()
    members = kind(s, {"c"})
    dated = Engine(s, inp([members], time_range={"source_created_after_ms": 1000}), memo=memo)  # type: ignore[arg-type]
    assert await dated.run() == {}
    plain = Engine(s, inp([members]), memo=memo)  # type: ignore[arg-type]
    assert await plain.run() == {"w": "c"}


async def test_the_driver_changes_the_work_never_the_answer() -> None:
    s = FakeStore({f"r{i}": Rec(f"v{i % 7}", readable=i % 2 == 0) for i in range(40)})
    wide, narrow = kind(s, set(s.records)), kind(s, {f"r{i}" for i in range(0, 40, 5)})
    assert await choose_driver(s, inp([wide, narrow])) is narrow  # type: ignore[arg-type]
    a = await run(s, [wide, narrow])
    b = await run(s, [narrow, wide])
    assert a == b and a


@pytest.mark.parametrize("kind_cls", [*RECORD_FILTER_KINDS, MembershipKind], ids=lambda k: k.name)
def test_every_registered_kind_holds_no_outcome_state(kind_cls: type) -> None:
    """I5: caps, refusals and messages are the engine's; a kind only reads."""
    names = {n.lower() for n in vars(kind_cls)} | {n.lower() for c in kind_cls.__mro__ for n in vars(c)}
    assert not {n for n in names if any(w in n for w in ("limit", "cap", "too_broad", "message", "refuse", "deadline"))}
    for method in ("estimate", "pages", "matching"):
        assert callable(getattr(kind_cls, method))


def test_the_people_kind_is_registered_and_built_from_a_person_ref() -> None:
    assert PeopleKind in RECORD_FILTER_KINDS
    spec = PeopleSpec.from_ref({"userIds": ["u2", "u1", "u1"], "personIds": [], "outTypes": ["A"], "inTypes": []})
    assert spec.user_ids == ("u1", "u2") and PeopleSpec.from_ref(spec.as_ref()) == spec


@pytest.mark.parametrize(("scope", "strict", "want"), [
    (None, False, {"c-1", "kb-open"}),
    (None, True, set()),
    (["c-1", "kb-hidden", "c-other"], False, {"c-1", "kb-hidden"}),
    (["c-demo"], False, set()),
])
def test_eligible_connectors_are_the_enumerations(scope: list[str] | None, strict: bool, want: set[str]) -> None:
    gated = [{"_key": "c-1", "type": "DRIVE"}, {"_key": "c-demo", "type": "DRIVE"}]
    org_apps = [{"_key": "kb-open", "type": "KB"}, {"_key": "kb-hidden", "type": "KB", "isHidden": True},
                *gated]
    got = eligible_connectors(gated_apps=gated, org_apps=org_apps, scope=scope, strict=strict, excluded={"c-demo"})
    assert got == frozenset(want)


# ---- drivers (LLD 3.8): the kind with the smallest estimate, or the reader's bounded readable walk ----------------

def _engine(store: FakeStore, kinds: list[Any], **over: Any) -> Engine:  # noqa: ANN401
    return Engine(store, inp(kinds, **over))  # type: ignore[arg-type]


async def test_the_reader_drives_when_every_kind_estimate_reaches_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_ESTIMATE_CEILING", "10")
    s = FakeStore({f"r{i:02d}": Rec(f"v{i:02d}", readable=i % 10 == 0) for i in range(60)})
    for kinds in ([kind(s, set(s.records))], [kind(s, set(s.records)), kind(s, {f"r{i:02d}" for i in range(0, 60, 2)})]):
        s.walks.clear()
        e = _engine(s, kinds)
        assert await e.run() == {f"v{i:02d}": f"r{i:02d}" for i in range(0, 60, 10)}
        assert e.stats["driver"] == "reader" and s.walks == [10]


async def test_a_kind_under_the_ceiling_drives_and_the_walk_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_ESTIMATE_CEILING", "50")
    s = FakeStore({f"r{i:02d}": Rec(f"v{i:02d}") for i in range(60)})
    narrow, wide = kind(s, {"r01", "r02"}), kind(s, set(s.records))
    for kinds in ([narrow], [wide, narrow]):
        e = _engine(s, kinds)
        assert await e.run() == {"v01": "r01", "v02": "r02"}
        assert e.stats["driver"] == "kind"
    assert s.walks == []


async def test_both_huge_keeps_the_kind_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every estimate and the reader's readable walk past the ceiling: the kind drives, as before the reader driver."""
    monkeypatch.setenv("RECORD_FILTER_ESTIMATE_CEILING", "5")
    monkeypatch.setenv("RECORD_FILTER_K", "100")
    s = FakeStore({f"r{i:02d}": Rec(f"v{i:02d}", readable=i % 2 == 0) for i in range(40)})
    e = _engine(s, [kind(s, set(s.records))])
    assert len(await e.run()) == 20
    assert e.stats["driver"] == "kind" and s.walks == [5]


async def test_a_reader_without_a_user_id_keeps_the_kind_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_ESTIMATE_CEILING", "2")
    s = FakeStore({f"r{i}": Rec(f"v{i}") for i in range(5)})
    e = _engine(s, [kind(s, set(s.records))], user_id="")
    assert len(await e.run()) == 5
    assert e.stats["driver"] == "kind" and s.walks == []


@pytest.mark.parametrize(("forced", "driver", "walks"), [("kind", "kind", 0), ("reader", "reader", 1)])
async def test_the_driver_override_changes_the_driver_only(
    monkeypatch: pytest.MonkeyPatch, forced: str, driver: str, walks: int,
) -> None:
    monkeypatch.setenv("RECORD_FILTER_DRIVER", forced)
    s = FakeStore({"a": Rec("v", readable=False), "b": Rec("v"), "c": Rec("w", readable=False)})
    e = _engine(s, [kind(s, {"a", "b", "c"})])
    assert await e.run() == {"v": "b"}
    assert e.stats["driver"] == driver and len(s.walks) == walks


async def test_a_forced_reader_driver_whose_walk_is_incomplete_keeps_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_DRIVER", "reader")
    monkeypatch.setenv("RECORD_FILTER_ESTIMATE_CEILING", "2")
    s = FakeStore({f"r{i}": Rec(f"v{i}") for i in range(5)})
    e = _engine(s, [kind(s, {"r1", "r3"})])
    assert await e.run() == {"v1": "r1", "v3": "r3"}
    assert e.stats["driver"] == "kind"


def test_the_driver_override_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw, want in (("", "auto"), ("kind", "kind"), (" READER ", "reader"), ("nonsense", "auto")):
        monkeypatch.setenv("RECORD_FILTER_DRIVER", raw)
        assert budget.driver_override() == want


async def test_the_reader_driver_times_out_as_timed_out_never_a_part(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_DRIVER", "reader")
    monkeypatch.setenv("RECORD_FILTER_PAGE", "1")
    monkeypatch.setattr(budget, "default_deadline_seconds", lambda: 0.05)
    s = FakeStore({f"r{i}": Rec(f"v{i}") for i in range(20)}, check_delay=0.02)
    e = _engine(s, [kind(s, set(s.records))])
    with pytest.raises(RecordFilterTimedOut):
        await e.run()
    assert e.stats["driver"] == "reader"


async def test_the_reader_driver_sends_no_list_past_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_DRIVER", "reader")
    monkeypatch.setenv("RECORD_FILTER_PAGE", "7")
    monkeypatch.setenv("RECORD_FILTER_K", "100000")
    s = FakeStore({f"r{i:04d}": Rec(f"v{i % 300}", readable=i % 3 == 0) for i in range(2000)}, walk_lists_hidden=True)
    e = _engine(s, [kind(s, set(s.records))])
    got = await e.run()
    assert len(got) == 100 and e.stats["driver"] == "reader"
    assert s.sent and max(n for _, n in s.sent) <= 7


def _world(seed: int) -> tuple[FakeStore, list[set[str]]]:
    """Copies of a vrid across connectors (a Collection's uploads only), hidden copies, placeholders, dates; members
    of two kinds drawn at random."""
    rng = random.Random(seed)
    records: dict[str, Rec] = {}
    for i in range(rng.randint(5, 60)):
        for c in range(rng.randint(1, 3)):
            records[f"r{rng.randint(0, 9999):04d}-{i}-{c}"] = Rec(
                f"v{i:03d}", readable=rng.random() < 0.4, connector=rng.choice([CONN, CONN, KB, "other"]),
                origin=rng.choice(["UPLOAD", "CONNECTOR"]), created=rng.randint(0, 2000), placeholder=rng.random() < 0.05,
            )
    members = [{r for r in records if rng.random() < share} for share in (0.7, 0.4)]
    return FakeStore(records, walk_lists_hidden=rng.random() < 0.5), members


async def _outcome(store: FakeStore, kinds: list[Any], **over: Any) -> object:  # noqa: ANN401
    try:
        return await _engine(store, kinds, **over).run()
    except RecordFilterTooBroad:
        return "too_broad"


@pytest.mark.parametrize("seed", range(40))
async def test_both_drivers_give_the_same_answer_on_generated_worlds(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    """Property: the driver changes the work, never the answer (matches, deciders, too broad), alone and ANDed, with
    and without dates."""
    monkeypatch.setenv("RECORD_FILTER_K", "12")
    monkeypatch.setenv("RECORD_FILTER_PAGE", "3")
    store, (first, second) = _world(seed)
    for kinds_of in (lambda: [kind(store, first)], lambda: [kind(store, first), kind(store, second)]):
        for over in ({}, {"time_range": {"source_created_after_ms": 1000}}):
            answers = []
            for forced in ("kind", "reader"):
                monkeypatch.setenv("RECORD_FILTER_DRIVER", forced)
                answers.append(await _outcome(store, kinds_of(), **over))
            assert answers[0] == answers[1], (seed, over, answers)


async def test_dropping_the_prefetched_page_never_swallows_the_callers_cancel() -> None:
    """The caller's deadline cancels the engine while it drops a prefetched page: the cancel reaches the caller (its
    timeout fires and answers timed out), not a late full answer."""
    release = asyncio.Event()

    async def slow_page() -> list[str]:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await release.wait()        # a page that takes a moment to stop
            raise
        return []

    async def pages():  # noqa: ANN202
        yield []

    head = asyncio.ensure_future(slow_page())
    await asyncio.sleep(0)
    dropping = asyncio.ensure_future(_discard(head, pages()))
    await asyncio.sleep(0.01)
    dropping.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await dropping


async def test_dropping_the_prefetched_page_swallows_its_own_cancel_and_failure() -> None:
    async def failing() -> list[str]:
        raise RuntimeError("page read failed")

    async def pages():  # noqa: ANN202
        yield []

    head = asyncio.ensure_future(failing())
    await asyncio.sleep(0)
    await _discard(head, pages())                     # its failure: nothing reads it
    head = asyncio.ensure_future(asyncio.sleep(30))
    await _discard(head, pages())                     # its own cancel ends there
    assert head.cancelled()


async def test_with_indexes_building_the_readers_walk_drives_with_no_ceiling_and_no_kind_pages() -> None:
    """The engine is the only path under people: where no kind can page (indexes not built), the reader's walk drives,
    whatever its size, and the answer is the one the kind driver gives."""
    s = FakeStore({f"r{i:03d}": Rec(f"v{i:03d}", readable=i % 3 != 0) for i in range(60)})
    members = {f"r{i:03d}" for i in range(0, 60, 2)}
    want = await run(s, [kind(s, members)], indexes_ready=True)

    class NoPages(MembershipKind):
        def pages(self, *_a: Any, **_k: Any) -> Any:  # noqa: ANN401
            raise AssertionError("a kind paged with its indexes building")

        async def estimate(self, *_a: Any, **_k: Any) -> int:  # noqa: ANN401
            raise AssertionError("a kind estimated with its indexes building")

    engine = Engine(s, inp([NoPages(membership(s, members), ["x"])], indexes_ready=False))  # type: ignore[arg-type]
    assert await engine.run() == want
    assert engine.stats["driver"] == "reader"
    assert s.walks[-1] >= 10**12


@pytest.mark.parametrize("user_id", ["", "u-1-id"], ids=["no_user_id", "walk_incomplete"])
async def test_with_indexes_building_a_reader_without_a_walk_is_unavailable(user_id: str) -> None:
    s = FakeStore({"r1": Rec("v1")})

    async def incomplete(*_a: Any, **_k: Any) -> tuple[list[str], bool]:  # noqa: ANN401
        return [], False
    s.record_filter_readable = incomplete  # type: ignore[method-assign]
    with pytest.raises(PermissionVerificationUnavailableError):
        await run(s, [kind(s, {"r1"})], indexes_ready=False, user_id=user_id)


@pytest.mark.parametrize("driver", ["kind", "reader"])
async def test_a_caller_bound_keeps_only_copies_both_may_read(monkeypatch: pytest.MonkeyPatch, driver: str) -> None:
    """On a caller's behalf a copy decides only when the caller's own enumeration passed it too: a vrid the caller
    reaches only through another copy is out, and the decider is the smallest shared copy."""
    monkeypatch.setenv("RECORD_FILTER_DRIVER", driver)
    s = FakeStore({"a1": Rec("v"), "a2": Rec("v"), "b1": Rec("w"), "c1": Rec("y")})
    every = {"a1", "a2", "b1", "c1"}
    assert await run(s, [kind(s, every)]) == {"v": "a1", "w": "b1", "y": "c1"}
    got = await run(s, [kind(s, every)], caller_copies=frozenset({"a2", "c1", "zz"}))
    assert got == {"v": "a2", "y": "c1"}
    assert await run(s, [kind(s, every)], caller_copies=frozenset()) == {}


async def test_the_memo_never_shares_a_decision_across_caller_bounds() -> None:
    s = FakeStore({"a1": Rec("v")})
    memo: OrderedDict = OrderedDict()
    k = [kind(s, {"a1"})]
    assert await Engine(s, inp(k, caller_copies=frozenset()), memo=memo).run() == {}  # type: ignore[arg-type]
    assert await Engine(s, inp(k, caller_copies=frozenset({"a1"})), memo=memo).run() == {"v": "a1"}  # type: ignore[arg-type]


@pytest.mark.parametrize("driver", ["kind", "reader"])
async def test_on_a_callers_behalf_a_copy_decides_only_when_the_callers_own_check_passes_it(
    monkeypatch: pytest.MonkeyPatch, driver: str,
) -> None:
    """Unreadable-records property: the caller's enumeration can list a page its access check denies (a RESTRICTED page listed to every member
    of its space), so a delegated search checks each copy for the caller too, by record, as the enumeration path did.
    A copy only the reader reads never decides; the caller is asked only about copies the reader passed."""
    monkeypatch.setenv("RECORD_FILTER_DRIVER", driver)
    s = FakeStore({"a1": Rec("v"), "a2": Rec("v"), "b1": Rec("w"), "c1": Rec("y", readable=False)},
                  caller_reads=frozenset({"a2", "c1"}))
    every = {"a1", "a2", "b1", "c1"}
    got = await run(s, [kind(s, every)], caller_copies=frozenset(every), caller_key="caller-key")
    assert got == {"v": "a2"}
    assert {r for batch in s.caller_checks for r in batch} <= {"a1", "a2", "b1"}
    # A caller with no graph user reads nothing: nothing decides, and no check is asked as anyone else.
    s.caller_checks.clear()
    assert await run(s, [kind(s, every)], caller_copies=frozenset(every), caller_key="") == {}
    assert s.caller_checks == []


async def test_the_memo_never_shares_a_decision_across_callers() -> None:
    s = FakeStore({"a1": Rec("v")}, caller_reads=frozenset())
    memo: OrderedDict = OrderedDict()
    k = [kind(s, {"a1"})]
    assert await Engine(s, inp(k), memo=memo).run() == {"v": "a1"}  # type: ignore[arg-type]
    assert await Engine(s, inp(k, caller_key="caller-key"), memo=memo).run() == {}  # type: ignore[arg-type]
