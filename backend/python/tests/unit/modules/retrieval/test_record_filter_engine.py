"""The record-filter engine (``app.modules.retrieval.record_filter.engine``) on an in-memory store.

The store fake answers the engine's reads as a store would (copies in ``(vrid, id)`` pages, a batch access check) and
records the size of every list the engine sends, so the bounds are checked as well as the answers. Kinds are the
test-only membership kind (``tests.support.membership_kind``) and the registry's kinds, whose store reads are checked on
real stores in ``tests/integration/graph_db``.
"""
from __future__ import annotations

import asyncio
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

    async def get_vrid_copies(self, org_id: str, vrids: list[str], *, metadata_filters: Any, time_range: Any,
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
                           connector_ids: Any, scopes: Any, access: dict[str, Any] | None) -> AccessCheck:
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
    base: dict[str, Any] = {"org_id": ORG, "user_key": "u-1", "kinds": kinds, "connectors": frozenset({CONN, KB}),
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
