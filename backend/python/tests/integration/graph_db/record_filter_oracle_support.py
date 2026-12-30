"""Record-level filtered search against the deleted-world oracle, on a real graph store.

The rule (isolation rule): a search's whole answer (hits, order, counts, message, status, notices) equals the answer for
the same world with every record the reader cannot read deleted, same org and other orgs. Response time may differ.

Each generated world is built so that hidden records crowd the readable ones: a person authors a few records the
reader may open and up to a hundred times more that only another user may open; hidden copies share virtual record ids
with readable ones (smaller and larger record ids, other types and dates); another org holds twins of the same virtual
record ids, authored by a person of the same email. Readable matches sit just below, at and just above the limit
``RECORD_FILTER_K`` (set small for the test).

``check_world`` runs each query on the world and on its deleted twin and compares the summaries, then compares both to
the reference model (``expected``): the smallest readable copy of a virtual record that passes every filter decides it.

``check_kinds`` runs the record-filter engine itself with kinds taken from ``KIND_COMBOS`` (every product kind of
``RECORD_FILTER_KINDS`` and the test-only membership kind, alone and ANDed), on the same worlds and their deleted twins.
A kind added to the registry gets a combo here (one entry: how to build it for a world, and its model predicate).
"""
from __future__ import annotations

import random
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.modules.retrieval.entity_filters import TOO_BROAD_MESSAGE
from app.modules.retrieval.entity_permissions import _person_ref
from app.modules.retrieval.person_roles import edge_types_for
from app.modules.retrieval.record_filter.engine import (
    Engine,
    RecordFilterTooBroad,
    engine_input,
)
from app.modules.retrieval.record_filter.kinds import RECORD_FILTER_KINDS, PeopleKind
from app.modules.retrieval.retrieval_service import (
    PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
    SEARCH_TIMED_OUT_MESSAGE,
)
from app.services.graph_db.common.record_filter_spec import PeopleSpec
from tests.integration.graph_db.search_under_filters_support import Case, run_case
from tests.support.membership_kind import Membership, MembershipKind
from tests.unit.modules.retrieval.people_oracle import app_of, token
from tests.unit.modules.retrieval.people_world import Edge, World, _rec, _user

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.integration.graph_db.title_store_support import Store

ORG, OTHER = "org-rf-a", "org-rf-b"
READER, HOLDER, AUTHOR = "u-rf-reader", "u-rf-holder", "u-rf-author"
AUTHOR_B = "p-rf-author-b"  # the author's email in the other org
_PDF, _TXT, _HTML = "application/pdf", "text/plain", "text/html"
# A small K: the readable matches of each world sit around it.
TEST_K = 12
# The message and status the engine answers for more than K readable matches (the interim refusal).
TOO_BROAD = "too_broad"


@dataclass
class Spec:
    """One generated world: ``readable`` author records the reader opens, ``hidden_ratio`` times as many only the
    holder opens, ``twin_share`` of the readable ones with a hidden copy under the same virtual record id."""

    seed: int
    readable: int
    hidden_ratio: int
    twin_share: float = 0.3
    other_org: bool = True
    name: str = ""


@dataclass
class Query:
    name: str
    people: list[dict] | None = None
    time_range: dict[str, int] | None = None
    groups: dict[str, Any] = field(default_factory=dict)

    def filter_groups(self) -> dict[str, Any]:
        out = dict(self.groups)
        if self.people is not None:
            out["people"] = self.people
        return out


AUTHOR_CLAUSE = [{"roles": ["author"], "ids": [AUTHOR]}]
EMAIL_CLAUSE = [{"roles": ["author"], "emails": ["author@rf.test"]}]
QUERIES = [
    Query("people", people=AUTHOR_CLAUSE),
    Query("people_dates", people=AUTHOR_CLAUSE, time_range={"source_created_after_ms": 5000}),
    Query("people_before", people=AUTHOR_CLAUSE, time_range={"source_created_before_ms": 6000}),
    Query("people_by_email", people=EMAIL_CLAUSE),
    # Two clauses: AND across them.
    Query("people_two_clauses", people=AUTHOR_CLAUSE + EMAIL_CLAUSE),
]


def _file(rid: str, org: str, rng: random.Random, vrid: str) -> dict:
    pdf = rng.random() < 0.6
    created = rng.randint(1000, 9000)
    rec = _rec(rid, org, "FILE", created, created + rng.randint(0, 500),
               extension="pdf" if pdf else "txt", mime_type=_PDF if pdf else _TXT)
    if rng.random() < 0.2:
        rec.update(recordType="WEBPAGE", extension=None, mimeType=_HTML)
    rec["vrid"] = vrid
    return rec


def generated(spec: Spec) -> World:
    rng = random.Random(spec.seed)
    world = World(orgs=[ORG, OTHER])
    world.users = {
        READER: _user(READER, ORG, "reader@rf.test"),
        HOLDER: _user(HOLDER, ORG, "holder@rf.test"),
        AUTHOR: _user(AUTHOR, ORG, "author@rf.test"),
        "u-rf-b": _user("u-rf-b", OTHER, "b@rf-other.test"),
    }
    world.person_nodes = {AUTHOR_B: _user(AUTHOR_B, OTHER, "author@rf.test")}
    n = 0

    def rid() -> str:
        nonlocal n
        n += 1
        # Ids are not in creation order: a hidden copy is sometimes the smaller id of its vrid, sometimes the larger.
        return f"r{rng.randint(0, 999):03d}-{n:05d}"

    def add(rec: dict, *, readable: bool, authored: bool = True, org: str = ORG) -> None:
        world.records[rec["id"]] = rec
        if authored:
            world.edges.append(Edge("records", rec["id"], "users" if org == ORG else "person",
                                    AUTHOR if org == ORG else AUTHOR_B, "AUTHORED_BY"))
        if org != ORG:
            world.grants.append({"kind": "org", "org": OTHER, "record": rec["id"]})
        elif readable:
            world.grants.append({"kind": "org", "org": ORG, "record": rec["id"]})
        else:
            world.grants.append({"kind": "user", "user": HOLDER, "record": rec["id"]})

    for i in range(spec.readable):
        vrid = f"vr-{spec.seed}-{i:04d}"
        add(_file(rid(), ORG, rng, vrid), readable=True, authored=rng.random() < 0.9)
        if rng.random() < spec.twin_share:
            # A hidden copy of the same content: another type and date, authored or not.
            add(_file(rid(), ORG, rng, vrid), readable=False, authored=rng.random() < 0.5)
        if spec.other_org and rng.random() < 0.5:
            add(_file(rid(), OTHER, rng, vrid), readable=False, org=OTHER)
    for i in range(spec.readable * spec.hidden_ratio):
        add(_file(rid(), ORG, rng, f"vh-{spec.seed}-{i:05d}"), readable=False)
    # Readable records nobody authored, so a types or dates filter has more to match than the people filter.
    for i in range(max(2, spec.readable // 3)):
        add(_file(rid(), ORG, rng, f"vo-{spec.seed}-{i:04d}"), readable=True, authored=False)
    return world


def _readable(world: World, user: str) -> set[str]:
    out = set()
    for g in world.grants:
        if (g["kind"] == "user" and g["user"] == user or g["kind"] == "org" and g["org"] == world.users[user]["org"]) \
                and world.records[g["record"]]["org"] == world.users[user]["org"]:
            out.add(g["record"])
    return out


def deleted(world: World, reader: str) -> World:
    """``world`` with every record ``reader`` cannot read removed, with its edges and grants (both orgs)."""
    keep = _readable(world, reader)
    return World(
        orgs=list(world.orgs), users=dict(world.users), person_nodes=dict(world.person_nodes),
        records={i: r for i, r in world.records.items() if i in keep},
        edges=[e for e in world.edges if (e.src if e.src_coll == "records" else e.dst) in keep],
        grants=[g for g in world.grants if g.get("record") is None or g["record"] in keep],
    )


def _passes(world: World, rec: dict, q: Query) -> bool:
    for key, value in (q.time_range or {}).items():
        created = rec.get("created")
        if created is None or (created < value if key.endswith("after_ms") else created > value):
            return False
    for clause in q.people or ():
        wanted = {AUTHOR} if clause.get("ids") == [AUTHOR] or clause.get("emails") == ["author@rf.test"] else set()
        if not any(e.src == rec["id"] and e.edge_type == "AUTHORED_BY" and e.dst in wanted for e in world.edges):
            return False
    return True


def expected(world: World, q: Query, reader: str = READER) -> dict[str, Any]:
    """The model: vrid -> the smallest readable copy that passes every filter; more than K is the refusal."""
    readable = _readable(world, reader)
    deciders: dict[str, str] = {}
    for rid_ in sorted(readable):
        rec = world.records[rid_]
        if _passes(world, rec, q):
            deciders.setdefault(rec["vrid"], rid_)
    if len(deciders) > TEST_K:
        return {"outcome": TOO_BROAD}
    return {"outcome": "ok", "vrids": sorted(deciders), "records": sorted(deciders.values())}


def outcome(summary: dict[str, Any]) -> dict[str, Any]:
    if summary.get("message") == TOO_BROAD_MESSAGE:
        return {"outcome": TOO_BROAD}
    # An outage or a timeout is never an empty "ok": the model never expects one, so it shows as itself.
    if summary.get("message") == PERMISSION_CHECK_UNAVAILABLE_MESSAGE:
        return {"outcome": "unavailable"}
    if summary.get("message") == SEARCH_TIMED_OUT_MESSAGE:
        return {"outcome": "timed_out"}
    return {"outcome": "ok", "vrids": summary["vrids"], "records": summary["records"]}


SPECS = [
    Spec(seed=101, readable=6, hidden_ratio=100, name="hidden_100_to_1"),
    Spec(seed=102, readable=TEST_K - 1, hidden_ratio=20, name="below_k"),
    Spec(seed=103, readable=TEST_K + 3, hidden_ratio=20, name="above_k"),
    Spec(seed=104, readable=TEST_K, hidden_ratio=5, twin_share=0.8, name="twins"),
    Spec(seed=105, readable=4, hidden_ratio=3 * TEST_K, other_org=True, name="hidden_above_k"),
]


async def check_world(
    store: Store, spec: Spec, queries: list[Query] = QUERIES, *, require_engine: bool = False,
) -> dict[str, dict[str, Any]]:
    """Run every query on the world and on its deleted twin; returns ``{query: {"full", "deleted", "model"}}``. With
    ``require_engine``, the store must report the record-filter indexes ready once the world is loaded: otherwise the
    engine would walk the reader's readable set and the kind driver would go unproved."""
    world = generated(spec)
    twin = deleted(world, READER)
    out: dict[str, dict[str, Any]] = {}
    await store.load(world)
    if require_engine:
        with store.scope(ORG):
            assert await store.provider.record_filter_indexes_ready(), f"{store.kind}: record filter indexes not ready"
    for q in queries:
        case = Case(q.name, reader=READER, filter_groups=q.filter_groups(), time_range=q.time_range, scan_cap=TEST_K + 1,
                    org=ORG)
        out[q.name] = {"full": await run_case(store, world, case), "model": expected(world, q)}
    await store.clear(world)
    await store.load(twin)
    for q in queries:
        case = Case(q.name, reader=READER, filter_groups=q.filter_groups(), time_range=q.time_range, scan_cap=TEST_K + 1,
                    org=ORG)
        out[q.name]["deleted"] = await run_case(store, twin, case)
    await store.clear(twin)
    return out


async def assert_oracle(store: Store, spec: Spec, indexes: str, monkeypatch: Any) -> None:  # noqa: ANN401
    """The deleted-world equality and the model, on the engine (the only path under people). ``indexes == "building"``:
    the store reports its record-filter indexes not ready, so the engine walks the reader's readable set itself."""
    monkeypatch.setenv("RECORD_FILTER_K", str(TEST_K))
    if indexes == "building":
        async def not_ready() -> bool:
            return False
        monkeypatch.setattr(store.provider, "record_filter_indexes_ready", not_ready)
    got = await check_world(store, spec, require_engine=indexes == "ready")
    diffs = []
    for name, r in got.items():
        if r["full"] != r["deleted"]:
            diffs.append(f"{name}: deleted-world differs: {r['full']} != {r['deleted']}")
        if outcome(r["full"]) != r["model"]:
            diffs.append(f"{name}: model differs: {outcome(r['full'])} != {r['model']}")
    assert not diffs, f"{store.kind} {spec.name} indexes={indexes}:\n" + "\n".join(diffs)


# ---- the engine with kinds from the registry and the test-only membership kind ---------------------------------

RED, BLUE = "red", "blue"


def membership_of(world: World) -> Membership:
    """Values on nodes of each record's chain (record, folder, connector). A tenth of the records carry ``red``; two
    of five folders carry ``blue``; the other org's connector carries both (it must never admit anything here)."""
    data = Membership()
    for rid_, rec in world.records.items():
        folder = f"mf-{rec['org']}-{zlib.crc32(rid_.encode()) % 5}"
        connector = app_of(rec)
        data.chain[rid_] = (rid_, folder, connector)
        data.vrid[rid_] = rec["vrid"]
        data.org[rid_] = rec["org"]
        if zlib.crc32(b"red" + rid_.encode()) % 10 == 0:
            data.values.setdefault(rid_, set()).add(RED)
    for org in world.orgs:
        for i in (1, 3):
            data.values.setdefault(f"mf-{org}-{i}", set()).add(BLUE)
    data.values.setdefault(f"app-{OTHER}", set()).update({RED, BLUE})
    return data


@dataclass
class KindCombo:
    """``build(world, store)`` gives the kinds of one engine run; ``model(world, record)`` says whether a record passes
    them (AND across kinds). ``time_range`` is the search's dates, applied by the engine to every copy."""

    name: str
    build: Callable[[World, Any], list]
    model: Callable[[World, dict], bool]
    time_range: dict[str, int] | None = None


def _people_kind(world: World, store: Any) -> PeopleKind:  # noqa: ANN401
    return PeopleKind(PeopleSpec.from_ref(_person_ref([("users", AUTHOR)], edge_types_for(["author"]))))


def _authored(world: World, rec: dict) -> bool:
    return any(e.src == rec["id"] and e.edge_type == "AUTHORED_BY" and e.dst == AUTHOR for e in world.edges)


def _members(wanted: tuple[str, ...]) -> Callable[[World, Any], MembershipKind]:
    def build(world: World, store: Any) -> MembershipKind:  # noqa: ANN401
        return MembershipKind(membership_of(world), wanted, org_of={o: store.org(o) for o in world.orgs})
    return build


def _member(wanted: tuple[str, ...]) -> Callable[[World, dict], bool]:
    def model(world: World, rec: dict) -> bool:
        return membership_of(world).member(rec["id"], wanted)
    return model


KIND_COMBOS = [
    KindCombo("people", lambda w, s: [_people_kind(w, s)], _authored),
    KindCombo("membership_any", lambda w, s: [_members((RED, BLUE))(w, s)], _member((RED, BLUE))),
    KindCombo("people_and_membership", lambda w, s: [_people_kind(w, s), _members((BLUE,))(w, s)],
              lambda w, r: _authored(w, r) and _member((BLUE,))(w, r)),
    KindCombo("people_and_membership_dated", lambda w, s: [_people_kind(w, s), _members((RED, BLUE))(w, s)],
              lambda w, r: _authored(w, r) and _member((RED, BLUE))(w, r) and (r.get("created") or 0) >= 5000,
              time_range={"source_created_after_ms": 5000}),
]
# Every product kind has a combo: adding a kind to the registry without one fails here.
assert {k.name for k in RECORD_FILTER_KINDS} <= {c.name for c in KIND_COMBOS}, "a registered kind has no oracle combo"


def expected_kinds(world: World, combo: KindCombo, reader: str = READER) -> dict[str, Any]:
    readable = _readable(world, reader)
    deciders: dict[str, str] = {}
    for rid_ in sorted(readable):
        rec = world.records[rid_]
        if combo.model(world, rec):
            deciders.setdefault(rec["vrid"], rid_)
    if len(deciders) > TEST_K:
        return {"outcome": TOO_BROAD}
    return {"outcome": "ok", "vrids": sorted(deciders), "records": sorted(deciders.values())}


async def run_kinds(store: Store, world: World, combo: KindCombo) -> dict[str, Any]:
    """One engine run as the reader, on what ``store`` holds; ``{"outcome", "vrids", "records"}``."""
    org = store.org(ORG)
    with store.scope(ORG):
        user = await store.provider.get_user_by_user_id(token(READER), raise_on_error=True, org_id=org)
        user_key = str((user or {}).get("_key") or (user or {}).get("id") or "")
        inp = await engine_input(store.provider, org_id=org, user_key=user_key, kinds=combo.build(world, store),
                                 filters={}, time_range=combo.time_range, scopes=(), excluded=frozenset(),
                                 user_id=token(READER))
        try:
            matched = await Engine(store.provider, inp).run()
        except RecordFilterTooBroad:
            return {"outcome": TOO_BROAD}
    return {"outcome": "ok", "vrids": sorted(matched), "records": sorted(matched.values())}


async def assert_kinds(store: Store, spec: Spec, monkeypatch: Any, combos: list[KindCombo] = KIND_COMBOS) -> None:  # noqa: ANN401
    """Each combo on the world and its deleted twin: both equal the model."""
    monkeypatch.setenv("RECORD_FILTER_K", str(TEST_K))
    # Small pages, so every run reads several candidate and copy pages.
    monkeypatch.setenv("RECORD_FILTER_PAGE", "4")
    world = generated(spec)
    twin = deleted(world, READER)
    got: dict[str, dict[str, Any]] = {}
    await store.load(world)
    for c in combos:
        got[c.name] = {"full": await run_kinds(store, world, c), "model": expected_kinds(world, c)}
    await store.clear(world)
    await store.load(twin)
    for c in combos:
        got[c.name]["deleted"] = await run_kinds(store, twin, c)
    await store.clear(twin)
    diffs = [f"{n}: {r}" for n, r in got.items() if not (r["full"] == r["deleted"] == r["model"])]
    assert not diffs, f"{store.kind} {spec.name}:\n" + "\n".join(diffs)


# ---- the kind contract (I1-I4), for every single-kind combo ------------------------------------------------------

class _NoStore:
    def org(self, org: str) -> str:
        return org


SINGLE_KIND_COMBOS = [c for c in KIND_COMBOS if c.time_range is None and len(c.build(World(), _NoStore())) == 1]


async def _kind_reads(store: Store, world: World, combo: KindCombo) -> tuple[set[str], set[str], int]:
    """(every record the kind's pages list, the org records ``matching`` admits, the estimate)."""
    org = store.org(ORG)
    (k,) = combo.build(world, store)
    org_records = sorted(r for r, rec in world.records.items() if rec["org"] == ORG)
    with store.scope(ORG):
        user = await store.provider.get_user_by_user_id(token(READER), raise_on_error=True, org_id=org)
        inp = await engine_input(store.provider, org_id=org, user_key=str((user or {}).get("_key") or (user or {}).get("id")),
                                 kinds=[k], filters={}, time_range=None, scopes=(), excluded=frozenset())
        listed: set[str] = set()
        async for page in k.pages(store.provider, org, inp.connectors, size=5):
            assert len(page) <= 5 * 8, f"a page of {len(page)} rows"
            listed |= {r for r, _ in page}
        admitted: set[str] = set()
        for i in range(0, len(org_records), 50):
            admitted |= await k.matching(store.provider, org, org_records[i:i + 50])
        estimate = await k.estimate(store.provider, org, inp.connectors, ceiling=7)
    return listed, admitted, estimate


async def assert_kind_contract(store: Store, spec: Spec, combo: KindCombo) -> None:
    """I1: ``matching`` is the model on each record, and the same with every other copy deleted. I2: the pages list
    every org record the model admits. I3: nothing listed or admitted is another org's. I4: the estimate is bounded."""
    world = generated(spec)
    twin = deleted(world, READER)
    want = {r for r, rec in world.records.items() if rec["org"] == ORG and combo.model(world, rec)}
    await store.load(world)
    listed, admitted, estimate = await _kind_reads(store, world, combo)
    await store.clear(world)
    await store.load(twin)
    _, admitted_twin, _ = await _kind_reads(store, twin, combo)
    await store.clear(twin)
    other = {r for r, rec in world.records.items() if rec["org"] != ORG}
    assert admitted == want, f"I1 {combo.name}: {sorted(admitted ^ want)[:10]}"
    assert admitted_twin == want & set(twin.records), f"I1 (deleted copies) {combo.name}"
    assert want <= listed, f"I2 {combo.name}: missing {sorted(want - listed)[:10]}"
    assert not (listed | admitted) & other, f"I3 {combo.name}"
    assert 0 <= estimate <= 7, f"I4 {combo.name}: {estimate}"


__all__ = ["KIND_COMBOS", "SINGLE_KIND_COMBOS", "assert_kind_contract", "assert_kinds", "assert_oracle", "expected_kinds", "membership_of", "run_kinds", "QUERIES", "SPECS", "TEST_K", "Query", "Spec", "check_world", "deleted", "expected", "generated", "outcome"]
