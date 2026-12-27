"""The record filter engine against a brute-force model and the deleted world, on a fake store with its own generator,
under both drivers; and the review's hazards: a memo shared by two readers, the first-match stop, and a slow page
past the deadline.

Each page read runs inside the deadline (0.5 s deadline, a page that takes 2.0 s), and each reader's decisions stay
that reader's.
"""
from __future__ import annotations

import asyncio
import dataclasses
import random
from collections import OrderedDict
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from app.modules.retrieval.record_filter import engine as eng
from tests.support.loop_clock import virtual_loop_time

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Sequence

Record = dict[str, Any]


@dataclass
class _Check:
    node_ids: frozenset[str]
    node_ids_in_scope: frozenset[str]
    placeholder_ids: frozenset[str]


class _FakeKind:
    name: ClassVar[str] = "fake"

    def __init__(self, store: _FakeStore, tag: str, rank: int = 0, window: int | None = None) -> None:
        self.store, self.tag, self.rank, self.window = store, tag, rank, window

    def __repr__(self) -> str:
        return f"FakeKind({self.tag})"

    async def estimate(self, graph: object, org_id: str, connectors: Collection[str], *, ceiling: int) -> int:
        return min(ceiling, sum(1 for r in self.store.recs.values() if self.tag in r["tags"]))

    async def pages(self, graph: object, org_id: str, connectors: Collection[str], *,
                    size: int) -> AsyncIterator[list[tuple[str, str]]]:
        w = self.window or size
        after = ""
        while True:
            await asyncio.sleep(self.store.page_delay)
            ids = sorted(i for i, r in self.store.recs.items() if self.tag in r["tags"] and r["org"] == org_id
                         and r["conn"] in connectors and i > after)[:w]
            if ids:
                yield [(i, self.store.recs[i]["vrid"]) for i in ids]
            if len(ids) < w:
                return
            after = ids[-1]

    async def matching(self, graph: object, org_id: str, record_ids: Sequence[str]) -> set[str]:
        return {i for i in record_ids if self.tag in self.store.recs[i]["tags"] and self.store.recs[i]["org"] == org_id}


class _FakeStore:
    def __init__(self, recs: dict[str, Record], readable_by: dict[str, set[str]]) -> None:
        self.recs, self.readable_by, self.page_delay = recs, readable_by, 0.0

    async def get_vrid_copies(self, org_id: str, vrids: Sequence[str], *, metadata_filters: object, time_range: object,
                              after: tuple[str, str] | None, limit: int) -> list[tuple[str, str, str, str]]:
        wanted = set(vrids)
        rows = sorted((r["vrid"], i) for i, r in self.recs.items() if r["org"] == org_id and r["vrid"] in wanted and r["ok"])
        if after:
            rows = [x for x in rows if x > tuple(after)]
        return [(i, v, self.recs[i]["conn"], self.recs[i]["origin"]) for v, i in rows[:limit]]

    async def record_filter_access(self, user_key: str, org_id: str, connector: str) -> None:
        return None

    async def record_filter_readable(self, user_id: str, org_id: str, *, connector_ids: Sequence[str], filters: object,
                                     time_range: object, exclude_app_ids: object, ceiling: int) -> tuple[list[str], bool]:
        # Every vrid of a record the reader may read in these connectors (a superset: decide checks each one).
        own = self.readable_by.get(user_id, set())
        vrids = sorted({r["vrid"] for i, r in self.recs.items() if i in own and r["org"] == org_id and r["conn"] in connector_ids})
        return (vrids, True) if len(vrids) <= ceiling else ([], False)

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Sequence[str], indexed_only: bool,
                           connector_ids: object, scopes: object, access: object) -> _Check:
        ok = frozenset(i for i in node_ids if i in self.readable_by.get(user_key, set()))
        placeholder = frozenset(i for i in node_ids if self.recs[i].get("ph"))
        return _Check(ok, ok | placeholder, placeholder)


def _generate(seed: int) -> tuple[dict[str, Record], dict[str, set[str]]]:
    rng = random.Random(seed)
    recs: dict[str, Record] = {}
    vrids = [f"v{j}" for j in range(rng.randint(1, 8))]
    for i in range(rng.randint(1, 30)):
        org = "A" if rng.random() < 0.85 else "B"
        rid = f"{rng.randint(0, 9)}{chr(97 + rng.randint(0, 25))}{i:03d}"
        recs[rid] = {"org": org, "vrid": rng.choice(vrids), "conn": rng.choice(["c1", "c2", "kb"]),
                     "origin": rng.choice(["UPLOAD", "CONNECTOR"]), "tags": {t for t in ("p", "q") if rng.random() < 0.5},
                     "ok": rng.random() < 0.9, "ph": rng.random() < 0.1}
    readable = {"reader": {i for i, r in recs.items() if r["org"] == "A" and rng.random() < 0.5}}
    return recs, readable


def _model(recs: dict[str, Record], readable: dict[str, set[str]], tags: list[str], connectors: set[str],
           upload_only: set[str], k: int) -> dict[str, str] | str:
    out: dict[str, str] = {}
    for i in sorted(recs):
        r = recs[i]
        if r["org"] != "A" or not r["ok"] or r.get("ph") or i not in readable["reader"] or r["conn"] not in connectors:
            continue
        if r["conn"] in upload_only and r["origin"] != "UPLOAD":
            continue
        if all(t in r["tags"] for t in tags):
            out.setdefault(r["vrid"], i)
    return "too_broad" if len(out) > k else dict(sorted(out.items()))


def _input(store: _FakeStore, tags: list[str], connectors: set[str], upload_only: set[str] = frozenset(),
           window: int | None = None, user: str = "reader") -> eng.EngineInput:
    return eng.EngineInput(org_id="A", user_key=user, user_id=user, metadata_filters={},
                           kinds=[_FakeKind(store, t, rank=n, window=window) for n, t in enumerate(tags)],
                           connectors=frozenset(connectors), upload_only=frozenset(upload_only))


async def _run(store: _FakeStore, inp: eng.EngineInput) -> dict[str, str] | str:
    try:
        return dict(sorted((await eng.Engine(store, inp).run()).items()))
    except eng.RecordFilterTooBroad:
        return "too_broad"


@pytest.mark.timeout(120)
@pytest.mark.parametrize("driver", ["kind", "reader"])
@pytest.mark.parametrize(("page", "k"), [("1", "2"), ("2", "3"), ("3", "100")])
async def test_the_engine_equals_the_model_and_the_deleted_world(
    driver: str, page: str, k: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RECORD_FILTER_PAGE", page)
    monkeypatch.setenv("RECORD_FILTER_K", k)
    monkeypatch.setenv("RECORD_FILTER_DRIVER", driver)
    bad = []
    for seed in range(91_000, 91_600):
        recs, readable = _generate(seed)
        rng = random.Random(seed + 1)
        tags = rng.choice([["p"], ["q"], ["p", "q"]])
        connectors = rng.choice([{"c1", "c2", "kb"}, {"c1"}, {"kb", "c2"}])
        window = rng.choice([None, 1, 5])
        store = _FakeStore(recs, readable)
        got = await _run(store, _input(store, tags, connectors, {"kb"}, window))
        want = _model(recs, readable, tags, connectors, {"kb"}, int(k))
        kept = _FakeStore({i: r for i, r in recs.items() if i in readable["reader"]}, readable)
        deleted = await _run(kept, _input(kept, tags, connectors, {"kb"}, window))
        if got != want or got != deleted:
            bad.append((seed, got, want, deleted))
    assert not bad, f"{len(bad)} mismatches, first {bad[:3]}"


async def test_a_memo_shared_by_two_readers_never_hands_one_the_others_decision() -> None:
    recs = {"r1": {"org": "A", "vrid": "v1", "conn": "c1", "origin": "CONNECTOR", "tags": {"p"}, "ok": True}}
    store = _FakeStore(recs, {"alice": {"r1"}, "bob": set()})
    memo: eng.Memo = OrderedDict()
    alice = await eng.Engine(store, _input(store, ["p"], {"c1"}, user="alice"), memo=memo).run()
    bob = await eng.Engine(store, _input(store, ["p"], {"c1"}, user="bob"), memo=memo).run()
    assert alice == {"v1": "r1"}
    assert bob == await eng.Engine(store, _input(store, ["p"], {"c1"}, user="bob")).run() == {}


async def test_a_memo_shared_across_orgs_never_reuses_a_decision() -> None:
    # The same content in two orgs: the reader may read org A's copy only.
    recs = {"r1": {"org": "A", "vrid": "v1", "conn": "c1", "origin": "CONNECTOR", "tags": {"p"}, "ok": True},
            "r2": {"org": "B", "vrid": "v1", "conn": "c1", "origin": "CONNECTOR", "tags": {"p"}, "ok": True}}
    store = _FakeStore(recs, {"reader": {"r1"}})
    memo: eng.Memo = OrderedDict()
    assert await eng.Engine(store, _input(store, ["p"], {"c1"}), memo=memo).run() == {"v1": "r1"}
    other = dataclasses.replace(_input(store, ["p"], {"c1"}), org_id="B")
    assert await eng.Engine(store, other, memo=memo).run() == {}


async def test_the_first_match_stop_does_not_depend_on_hidden_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_PAGE", "4")
    monkeypatch.setenv("RECORD_FILTER_K", "1")
    recs = {f"r{i}": {"org": "A", "vrid": f"v{i}", "conn": "c1", "origin": "CONNECTOR", "tags": {"p"}, "ok": True}
            for i in range(1, 6)}
    readable = {"reader": {"r2", "r3", "r4", "r5"}}

    async def first(store: _FakeStore) -> dict[str, str] | str:
        try:
            return await eng.Engine(store, _input(store, ["p"], {"c1"})).run(stop_at_first=True)
        except eng.RecordFilterTooBroad:
            return "too_broad"

    full = await first(_FakeStore(recs, readable))
    deleted = await first(_FakeStore({i: r for i, r in recs.items() if i in readable["reader"]}, readable))
    assert full == deleted


async def test_a_slow_page_ends_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_DEADLINE_SECONDS", "0.5")
    recs = {f"r{i}": {"org": "A", "vrid": f"v{i}", "conn": "c1", "origin": "CONNECTOR", "tags": {"p"}, "ok": True}
            for i in range(3)}
    store = _FakeStore(recs, {"reader": set(recs)})
    store.page_delay = 0.0
    kind = _FakeKind(store, "p", window=1)
    inp = eng.EngineInput(org_id="A", user_key="reader", kinds=[kind], connectors=frozenset({"c1"}), metadata_filters={})
    real_pages = kind.pages

    async def slow_after_first(*a: object, **kw: object) -> AsyncIterator[list[tuple[str, str]]]:
        n = 0
        async for page in real_pages(*a, **kw):
            if n:
                await asyncio.sleep(2.0)
            n += 1
            yield page

    kind.pages = slow_after_first  # type: ignore[method-assign]
    virtual_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(eng, "time", SimpleNamespace(monotonic=loop.time))  # the deadline reads the loop's clock
    started = loop.time()
    with pytest.raises(eng.RecordFilterTimedOut):
        await eng.Engine(store, inp).run()
    assert loop.time() - started < 1.0


async def test_the_input_reads_share_the_runs_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_DEADLINE_SECONDS", "0.3")
    virtual_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(eng, "time", SimpleNamespace(monotonic=loop.time))  # the deadline reads the loop's clock
    deadline = eng.Deadline()
    started = loop.time()
    with pytest.raises(eng.RecordFilterTimedOut):
        await deadline.within(asyncio.sleep(2.0))
    assert loop.time() - started < 1.0
    with pytest.raises(eng.RecordFilterTimedOut):
        await deadline.within(asyncio.sleep(0))
