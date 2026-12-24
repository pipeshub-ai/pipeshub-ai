"""The turn's people gate (``turn_people.ids_by_turn_people``) on a real store, for records not indexed yet.

The record-filter engine lists only indexed records, so a record a read would parse on demand (QUEUED, AUTO_INDEX_OFF,
NOT_STARTED, FAILED) was never in a turn's people scope, and ``fetch_record`` refused it before parse-now could run. A
record the scope misses is asked about directly (``get_record_ids_matching``), for the turn's org only, and only when
the store names it as one of that org's live records (``org_node_kinds``); the reader's access check
(``RecordReadGate``) still decides whether it may be opened. A record indexed after the turn's scope was read is
admitted on the next call.

Real: the store, ``RetrievalService.allowed_scope`` (the engine), the people resolver and the read gate. ``Store`` is the
protocol of ``title_store_support`` (``load``, ``clear``, ``org``, ``scope``).
"""
from __future__ import annotations

import random
import string
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.knowledge_graph.ops.turn_people import ids_by_turn_people
from app.core import org_context
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.read_gate import RecordReadGate
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.search_under_filters_support import retrieval_for
from tests.unit.modules.retrieval.people_oracle import token
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    G1,
    MEI,
    ORG_A,
    ORG_B,
    P1,
    PRIYA,
    PRIYA_B_PERSON,
    SAM,
    Edge,
    World,
    _rec,
    build_spec_world,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.integration.graph_db.title_store_support import Store

# Org A, not indexed yet: Priya wrote QP; Arjun wrote QA and Priya only edited it; Priya wrote QGONE (in the trash) and
# QHIDDEN (only Mei may open it). Org B: QB, by org B's person of Priya's email. QLATE: Priya's, its parse ended (EMPTY),
# indexed later in the turn.
QP, QA, QGONE, QHIDDEN, QB, QLATE = "QP", "QA", "QGONE", "QHIDDEN", "QB", "QLATE"


def unindexed_world() -> World:
    world = build_spec_world()
    for rid, org, status, extra in (
        (QP, ORG_A, "QUEUED", {}), (QA, ORG_A, "AUTO_INDEX_OFF", {}), (QGONE, ORG_A, "NOT_STARTED", {"deleted": True}),
        (QHIDDEN, ORG_A, "FAILED", {}), (QB, ORG_B, "QUEUED", {}), (QLATE, ORG_A, "EMPTY", {}),
    ):
        world.records[rid] = {**_rec(rid, org, "WEBPAGE", 3000, 3000), "status": status, **extra}
    world.edges += [
        Edge("records", QP, "users", PRIYA, "AUTHORED_BY"),
        Edge("records", QA, "users", ARJUN, "AUTHORED_BY"),
        Edge("records", QA, "users", PRIYA, "LAST_MODIFIED_BY"),
        Edge("records", QGONE, "users", PRIYA, "AUTHORED_BY"),
        Edge("records", QHIDDEN, "users", PRIYA, "AUTHORED_BY"),
        Edge("records", QB, "person", PRIYA_B_PERSON, "AUTHORED_BY"),
        Edge("records", QLATE, "users", PRIYA, "AUTHORED_BY"),
    ]
    world.grants += [
        *({"kind": "org", "org": ORG_A, "record": r} for r in (QP, QA, QGONE, QLATE)),
        {"kind": "user", "user": MEI, "record": QHIDDEN},
        {"kind": "org", "org": ORG_B, "record": QB},
    ]
    return world


def _state(store: Store, world: World, roles: list[str]) -> dict[str, Any]:
    org = store.org(ORG_A)
    return {
        "org_id": org, "user_id": token(ARJUN), "user_info": {"userId": token(ARJUN), "orgId": org},
        "filters": {"people": [{"roles": roles, "ids": [PRIYA]}]}, "graph_provider": store.provider,
        "retrieval_service": retrieval_for(store, world),
    }


async def check_unindexed_records_by_the_people_pass_the_gate(store: Store) -> None:
    world = unindexed_world()
    await store.load(world)
    org = store.org(ORG_A)
    asked = [P1, QP, QA, QGONE, QHIDDEN, QB, G1]
    with store.scope(ORG_A):
        authored = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, org, asked)
        edited = await ids_by_turn_people(_state(store, world, ["editor"]), store.provider, org, asked)
        # The gate narrows by people only; whether Arjun may open a record is the read gate's.
        grants = await RecordReadGate(store.provider, org, token(ARJUN)).decide_grants([QP, QHIDDEN])
    # A tool may run with no org bound: the gate binds the turn's org for every read it makes.
    unbound = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, org, asked)
    assert unbound == authored, unbound
    # P1 indexed (the engine's), QP not indexed (the store's predicate); never another org's, a trashed one or the
    # record whose author is someone else.
    assert authored == {P1, QP, QHIDDEN}, authored
    assert edited == {QA}, edited
    assert grants[QP].decision != "denied" and grants[QHIDDEN].decision == "denied", grants
    await store.clear(world)


async def check_a_record_indexed_mid_turn_is_admitted(store: Store) -> None:
    world = unindexed_world()
    await store.load(world)
    org = store.org(ORG_A)
    state = _state(store, world, ["author"])
    with store.scope(ORG_A):
        # The scope (read once, at the first call) misses QLATE; it is asked about directly whatever its status.
        assert await ids_by_turn_people(state, store.provider, org, [P1, QLATE]) == {P1, QLATE}
        await store.provider.update_node(
            QLATE, "records", {"indexingStatus": "COMPLETED", "lastIndexTimestamp": get_epoch_timestamp_in_ms() + 1},
        )
        # Indexed after the scope was read: still admitted on the next call, by the same direct lookup.
        assert await ids_by_turn_people(state, store.provider, org, [QLATE]) == {QLATE}
    await store.clear(world)


async def check_ids_the_org_has_no_node_for_are_refused(store: Store) -> None:
    """The gate keeps a non-record id only when the store finds it as this org's record group or app
    (``org_node_kinds``): another org's records and containers, a guessed id and a trashed record are refused."""
    world = unindexed_world()
    await store.load(world)
    a, b = store.org(ORG_A), store.org(ORG_B)
    mine = [f"app-{a}", f"rg-{a}"]
    foreign = [QB, G1, f"app-{b}", f"rg-{b}", "guessed-id", QGONE]
    with store.scope(ORG_A):
        kinds = await store.provider.org_node_kinds(a, [*mine, *foreign, P1, QP])
        held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, [*mine, *foreign])
    with store.scope(ORG_B):
        theirs = await store.provider.org_node_kinds(b, [*mine, QB, G1, f"app-{b}", f"rg-{b}"])
    assert kinds == {f"app-{a}": "apps", f"rg-{a}": "recordGroups", P1: "records", QP: "records"}, kinds
    assert held == set(mine), held
    assert theirs == {QB: "records", G1: "records", f"app-{b}": "apps", f"rg-{b}": "recordGroups"}, theirs
    await store.clear(world)


# Ids shaped like a query, a path, a parameter or a homoglyph of a real id: each names nothing, on every store.
INJECTION_IDS = [
    "' OR 1=1 --", '" OR "1"=="1', "x}) RETURN n //", "P1' OR r.orgId <> '", "records/P1", "../records/P1",
    "P1 ", " P1", "p1", "QB/../P1", "*", "%", "P1;DROP TABLE graph.nodes", "${org_id}", "@org_id", "$1",
    "\u202eP1", "\uff30\uff11", "a" * 4096,
]


def _people_state(store: Store, world: World, person: str) -> dict[str, Any]:
    state = _state(store, world, ["author"])
    state["filters"]["people"] = [{"roles": ["author"], "ids": [person]}]
    return state


async def check_the_gate_and_org_node_kinds_hold_under_attack(store: Store) -> None:
    """Hostile and bulk input to ``org_node_kinds`` and the gate: only the turn's org's own nodes ever count.

    Injection-shaped ids, a 20 000-id batch, a mixed batch of own, foreign and junk ids through the gate, a clause naming
    another org's user, a record trashed mid-turn, the other org reading this org's ids, and an empty or other bound org.
    """
    world = unindexed_world()
    await store.load(world)
    a, b = store.org(ORG_A), store.org(ORG_B)
    foreign = [QB, G1, f"app-{b}", f"rg-{b}"]
    rnd = random.Random(20261219)
    junk = ["".join(rnd.choices(string.ascii_letters + string.digits, k=24)) for _ in range(20_000)]
    try:
        with store.scope(ORG_A):
            kinds = await store.provider.org_node_kinds(a, [*INJECTION_IDS, P1])
            assert kinds == {P1: "records"}, kinds
            kinds = await store.provider.org_node_kinds(a, [*junk, P1, *foreign])
            assert kinds == {P1: "records"}, kinds
            held = await ids_by_turn_people(
                _people_state(store, world, PRIYA), store.provider, a, [QP, *foreign, *INJECTION_IDS, *junk[:1000]],
            )
            assert held == {QP}, held
            # Org B's user named in org A's turn: nothing of either org.
            held = await ids_by_turn_people(_people_state(store, world, SAM), store.provider, a, [QP, QB, G1, P1])
            assert held == set(), held
            # No org, or another org bound than the turn's (its scope already read): the gate fails closed.
            read = _people_state(store, world, PRIYA)
            assert await ids_by_turn_people(read, store.provider, a, [P1]) == {P1}
            with pytest.raises(PermissionVerificationUnavailableError):
                await ids_by_turn_people(read, store.provider, "", [QP])
        with org_context.for_org(b, job="test"), pytest.raises(PermissionVerificationUnavailableError):
            await ids_by_turn_people(read, store.provider, a, [QP])
        with store.scope(ORG_A):
            # Trashed mid-turn: the store no longer names it, so the gate refuses it.
            await store.provider.update_node(QP, "records", {"isDeleted": True})
            kinds = await store.provider.org_node_kinds(a, [QP, P1])
            held = await ids_by_turn_people(_people_state(store, world, PRIYA), store.provider, a, [QP])
            assert kinds == {P1: "records"}, kinds
            assert held == set(), held
        with store.scope(ORG_B):
            kinds = await store.provider.org_node_kinds(b, [P1, QP, QA, f"rg-{a}", f"app-{a}", QB])
            assert kinds == {QB: "records"}, kinds
    finally:
        await store.clear(world)


async def check_a_record_flagged_deleted_with_a_non_boolean_is_live(
    store: Store, flag: Callable[[str], Awaitable[None]],
) -> None:
    """A record whose ``isDeleted`` holds something other than a boolean (``flag`` writes such a value past the writers'
    schema, as an older document may hold it) is live, as the shared live-record predicate reads it on every store:
    ``org_node_kinds`` names it and the gate keeps it."""
    world = unindexed_world()
    await store.load(world)
    a = store.org(ORG_A)
    try:
        with store.scope(ORG_A):
            await flag(QP)
            kinds = await store.provider.org_node_kinds(a, [QP, P1])
            held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, [QP])
        assert kinds == {QP: "records", P1: "records"}, kinds
        assert held == {QP}, held
    finally:
        await store.clear(world)

async def check_a_node_whose_document_names_another_org_is_not_this_orgs(store: Store) -> None:
    """PostgreSQL: a record or group stored in org A's partition whose document names org B, or an app stamped org B
    there, is not org A's; an app with no ``orgId`` still goes by its partition."""
    world = unindexed_world()
    await store.load(world)
    a, b = store.org(ORG_A), store.org(ORG_B)
    try:
        with store.scope(ORG_A):
            for coll, key in (("records", QP), ("recordGroups", f"rg-{a}"), ("apps", f"app-{a}")):
                await store.provider.update_node(key, coll, {"orgId": b})
            kinds = await store.provider.org_node_kinds(a, [QP, f"rg-{a}", f"app-{a}", P1])
            held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, [QP, f"rg-{a}", f"app-{a}"])
        assert kinds == {P1: "records"}, kinds
        assert held == set(), held
    finally:
        await store.clear(world)


async def check_org_binding(store: Store) -> None:
    """The gate binds the turn's org only when none is bound. No org bound and the turn's org: it reads (no missing
    org context on PostgreSQL). No org bound and an empty org: it fails closed. Another org bound: it fails closed,
    whether the scope was read already or not, and never answers with the bound org's nodes."""
    world = unindexed_world()
    await store.load(world)
    a, b = store.org(ORG_A), store.org(ORG_B)
    try:
        assert org_context.bound_org_id() is None
        read = _people_state(store, world, PRIYA)
        held = await ids_by_turn_people(read, store.provider, a, [QP, P1, QB, G1, f"app-{a}", f"app-{b}"])
        assert held == {QP, P1, f"app-{a}"}, held
        for org in ("", None):
            with pytest.raises(PermissionVerificationUnavailableError):
                await ids_by_turn_people(_people_state(store, world, PRIYA), store.provider, org, [QP, P1])  # type: ignore[arg-type]
        with org_context.for_org(b, job="test"):
            for state in (_people_state(store, world, PRIYA), read):
                with pytest.raises(PermissionVerificationUnavailableError):
                    await ids_by_turn_people(state, store.provider, a, [QP, P1, QB, G1, f"app-{b}"])
    finally:
        await store.clear(world)


def _legacy_app(key: str) -> dict[str, Any]:
    """An app as written before apps carried ``orgId``: none in its document."""
    return {"_key": key, "name": "Old Drive", "type": "DRIVE", "appGroup": "Google Workspace", "scope": "team",
            "isActive": True, "createdAtTimestamp": 1}


async def check_a_legacy_app_is_its_orgs_alone(store: Store, *, graph: bool) -> None:
    """An app with no ``orgId`` (written before apps carried one, or left unstamped by the backfill) is still the org's
    by its organisation link (``orgAppRelation``), on every store alike. Org B's such app is refused to org A. An
    unstamped app with no link is nobody's; one linked from both orgs (graph stores only: a PostgreSQL row has one
    partition) names neither, so neither keeps it."""
    world = unindexed_world()
    await store.load(world)
    a, b = store.org(ORG_A), store.org(ORG_B)
    tag = uuid.uuid4().hex[:8]
    mine, theirs, shared, bare = f"legacy-a-{tag}", f"legacy-b-{tag}", f"legacy-ab-{tag}", f"legacy-bare-{tag}"
    written: list[tuple[str, str]] = [(ORG_A, mine), (ORG_B, theirs), (ORG_A, bare)]
    try:
        for org, key in written:
            with store.scope(org):
                await store.provider.batch_upsert_nodes([_legacy_app(key)], "apps")
                if key != bare:
                    await store.provider.batch_create_edges([_org_app_edge(store.org(org), key)], "orgAppRelation")
        if graph:
            with store.scope(ORG_A):
                await store.provider.batch_upsert_nodes([_legacy_app(shared)], "apps")
                await store.provider.batch_create_edges([_org_app_edge(a, shared), _org_app_edge(b, shared)], "orgAppRelation")
            written.append((ORG_A, shared))
        asked = [mine, theirs, bare, *([shared] if graph else []), f"app-{a}"]
        with store.scope(ORG_A):
            kinds = await store.provider.org_node_kinds(a, asked)
            held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, asked)
        with store.scope(ORG_B):
            b_kinds = await store.provider.org_node_kinds(b, asked)
        ours = {mine, f"app-{a}"}
        assert kinds == dict.fromkeys(ours, "apps"), kinds
        assert held == ours, held
        assert b_kinds == {theirs: "apps"}, b_kinds
    finally:
        for org, key in written:
            with store.scope(org):
                await store.provider.delete_nodes([key], "apps")
        await store.clear(world)


async def check_a_node_with_no_org_id_is_its_connectors_orgs(store: Store, *, graph: bool) -> None:
    """A record or record group with no ``orgId`` (an older document) is the org's when its connector is, as the
    listings read a child with none under an org's parent; another org's such node stays refused, and so does one in
    this org's store whose connector is another org's app (graph stores: a PostgreSQL row is in its org's partition)."""
    world = unindexed_world()
    await store.load(world)
    a, b = store.org(ORG_A), store.org(ORG_B)
    try:
        for org, key, coll in ((ORG_A, QP, "records"), (ORG_A, f"rg-{a}", "recordGroups"), (ORG_B, QB, "records")):
            with store.scope(org):
                await store.provider.update_node(key, coll, {"orgId": ""})
        asked = [QP, f"rg-{a}", QB, P1]
        with store.scope(ORG_A):
            kinds = await store.provider.org_node_kinds(a, asked)
            held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, [f"rg-{a}", QB])
        with store.scope(ORG_B):
            b_kinds = await store.provider.org_node_kinds(b, asked)
        assert kinds == {QP: "records", f"rg-{a}": "recordGroups", P1: "records"}, kinds
        # The gate keeps the org's group; org B's record never passes for org A.
        assert held == {f"rg-{a}"}, held
        assert b_kinds == {QB: "records"}, b_kinds
        # A connectorId that is not an app's key (an id path naming org A's app) names no connector, on every store.
        with store.scope(ORG_A):
            await store.provider.update_node(QP, "records", {"connectorId": f"apps/app-{a}"})
            assert await store.provider.org_node_kinds(a, [QP]) == {}
            await store.provider.update_node(QP, "records", {"connectorId": f"apps/x/app-{a}"})
            assert await store.provider.org_node_kinds(a, [QP]) == {}
        if graph:
            # Forged into org A's view: no orgId and org B's connector. Still org B's, never org A's.
            with store.scope(ORG_A):
                await store.provider.update_node(QP, "records", {"connectorId": f"app-{b}"})
                assert await store.provider.org_node_kinds(a, [QP]) == {}
                # An empty org names nothing, even a node whose orgId is empty too.
                await store.provider.update_node(P1, "records", {"orgId": ""})
                assert await store.provider.org_node_kinds("", [P1, QP, f"rg-{a}"]) == {}
    finally:
        await store.clear(world)


async def check_journeys(store: Store) -> None:
    """An unindexed record by the person is admitted and Arjun (org access) may open it; another author's, another
    org's and a trashed one are refused; one Arjun cannot open is admitted by the gate and refused by his access check;
    after one is indexed the next call still admits it. (From QA's Recheck 6 journeys.)"""
    from app.agents.actions.knowledge_graph.ops.scope import ids_the_user_can_read
    from app.modules.retrieval.selection_scope import resolve_user_key

    world = unindexed_world()
    await store.load(world)
    a = store.org(ORG_A)
    try:
        with store.scope(ORG_A):
            state = _state(store, world, ["author"])
            held = await ids_by_turn_people(state, store.provider, a, [QP, QA, QB, QGONE, QHIDDEN, QLATE])
            arjun = await resolve_user_key(store.provider, token(ARJUN), a)
            readable = await ids_the_user_can_read(store.provider, arjun, a, sorted(held))
            await store.provider.update_node(QP, "records", {"indexingStatus": "COMPLETED"})
            again = await ids_by_turn_people(state, store.provider, a, [QP, QLATE])
        assert held == {QP, QHIDDEN, QLATE}, held
        assert readable == {QP, QLATE}, readable
        assert again == {QP, QLATE}, again
    finally:
        await store.clear(world)


async def check_filters_text_never_names_another_orgs_record(store: Store) -> None:
    """The "left out by the filters" words (``ids_refused_by_turn_filters``) name only records the reader can open in
    the turn's org: never another org's record, even with a forged grant to the reader or the reader's org, nor a
    guessed, trashed or unreadable id. (From QA's Recheck 6.)"""
    from app.agents.actions.knowledge_graph.ops.scope import (
        ids_refused_by_turn_filters,
        ids_the_user_can_read,
    )
    from app.modules.retrieval.selection_scope import resolve_user_key

    world = unindexed_world()
    world.grants += [
        {"kind": "user", "user": ARJUN, "record": QB},  # forged: org A's user granted org B's record
        {"kind": "org", "org": ORG_A, "record": G1},  # forged: org A granted org B's indexed record
    ]
    await store.load(world)
    a = store.org(ORG_A)
    try:
        with store.scope(ORG_A):
            state = _state(store, world, ["editor"])  # Priya edited QA only: QP, QHIDDEN, QB, G1 are outside the people
            arjun = await resolve_user_key(store.provider, token(ARJUN), a)
            asked = [QP, QA, QB, G1, QGONE, QHIDDEN, "guessed-id", f"rg-{store.org(ORG_B)}"]
            held = await ids_by_turn_people(state, store.provider, a, asked)
            words = await ids_refused_by_turn_filters(state, store.provider, arjun, a, [i for i in asked if i not in held])
            can_read = await ids_the_user_can_read(store.provider, arjun, a, [QB, G1])
        assert QB not in held and G1 not in held, held
        assert QP in words and words <= {QP, QLATE}, words
        assert can_read == set(), can_read
    finally:
        await store.clear(world)


async def check_batching_at_large_id_counts(store: Store, n_mine: int = 250, n_junk: int = 5000) -> None:
    """``n_mine`` unindexed records by Priya in org A among 120 of org B by her org B person and ``n_junk`` guessed
    ids: exactly hers are admitted, and the people lookup is asked at most ceil(n_mine / 100) times, for org A and
    only with org A records. (From QA's Recheck 6, fixed seed.)"""
    import math

    world = unindexed_world()
    mine = [f"QQ{i:04d}" for i in range(n_mine)]
    theirs = [f"QZ{i:04d}" for i in range(120)]
    for rid in mine:
        world.records[rid] = {**_rec(rid, ORG_A, "WEBPAGE", 3000, 3000), "status": "QUEUED"}
        world.edges.append(Edge("records", rid, "users", PRIYA, "AUTHORED_BY"))
        world.grants.append({"kind": "org", "org": ORG_A, "record": rid})
    for rid in theirs:
        world.records[rid] = {**_rec(rid, ORG_B, "WEBPAGE", 3000, 3000), "status": "QUEUED"}
        world.edges.append(Edge("records", rid, "person", PRIYA_B_PERSON, "AUTHORED_BY"))
        world.grants.append({"kind": "org", "org": ORG_B, "record": rid})
    await store.load(world)
    a = store.org(ORG_A)
    rnd = random.Random(20261222)
    junk = ["".join(rnd.choices(string.ascii_letters + string.digits, k=20)) for _ in range(n_junk)]
    calls: list[list[str]] = []
    real = store.provider.get_record_ids_matching

    async def counted(ids: list[str], org_id: str, **kw: Any) -> set[str]:  # noqa: ANN401
        assert org_id == a, org_id
        calls.append(list(ids))
        return await real(ids, org_id, **kw)

    store.provider.get_record_ids_matching = counted
    try:
        asked = [*junk, *theirs, *mine, QB, G1]
        rnd.shuffle(asked)
        with store.scope(ORG_A):
            held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, asked)
        assert held == set(mine), (len(held), sorted(held ^ set(mine))[:5])
        assert len(calls) <= math.ceil(n_mine / 100), len(calls)
        sent = {i for page in calls for i in page}
        assert sent <= set(mine) | {QP, QA, QHIDDEN, QLATE, P1}, sorted(sent - set(mine))[:5]
        assert all(len(page) <= 100 for page in calls), [len(page) for page in calls]
    finally:
        store.provider.get_record_ids_matching = real
        await store.clear(world)


async def check_forged_app_links_give_no_app_away(store: Store) -> None:
    """Graph stores (a PostgreSQL row has one partition). An app's ``orgId`` wins over any link; only an unstamped one
    (null or "") goes by its links, and only when they name one org:

    - stamped org B, with a forged ``orgAppRelation`` from A: B's only;
    - ``orgId`` "" with one link from A: A's;
    - unstamped, linked from A twice: A's (orgs are counted by id);
    - unstamped, linked from A and from B: nobody's;
    - unstamped, no link: nobody's.
    """
    world = unindexed_world()
    await store.load(world)
    a, b = store.org(ORG_A), store.org(ORG_B)
    tag = uuid.uuid4().hex[:8]
    ids = {k: f"forged-{k}-{tag}" for k in ("stamped_b", "empty_a", "twice_a", "a_and_b", "bare")}
    try:
        await store.provider.batch_upsert_nodes([
            {**_legacy_app(ids["stamped_b"]), "orgId": b}, {**_legacy_app(ids["empty_a"]), "orgId": ""},
            _legacy_app(ids["twice_a"]), _legacy_app(ids["a_and_b"]), _legacy_app(ids["bare"]),
        ], "apps")
        await store.provider.batch_create_edges([
            _org_app_edge(a, ids["stamped_b"]), _org_app_edge(a, ids["empty_a"]), _org_app_edge(a, ids["twice_a"]),
            {**_org_app_edge(a, ids["twice_a"]), "createdAtTimestamp": 2},
            _org_app_edge(a, ids["a_and_b"]), _org_app_edge(b, ids["a_and_b"]),
        ], "orgAppRelation")
        asked = list(ids.values())
        with store.scope(ORG_A):
            kinds_a = await store.provider.org_node_kinds(a, asked)
            held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, asked)
        with store.scope(ORG_B):
            kinds_b = await store.provider.org_node_kinds(b, asked)
        assert kinds_a == dict.fromkeys([ids["empty_a"], ids["twice_a"]], "apps"), kinds_a
        assert held == {ids["empty_a"], ids["twice_a"]}, held
        assert kinds_b == {ids["stamped_b"]: "apps"}, kinds_b
    finally:
        await store.provider.delete_nodes(list(ids.values()), "apps")
        await store.clear(world)


def _org_app_edge(org: str, app: str) -> dict[str, Any]:
    return {"from_collection": "organizations", "from_id": org, "to_collection": "apps", "to_id": app, "createdAtTimestamp": 1}


async def check_an_id_with_a_nul_byte_names_nothing(store: Store) -> None:
    """No stored id can hold a NUL byte: the store answers such an id as unknown (PostgreSQL used to raise), and the gate
    refuses it without failing the rest of the batch."""
    world = unindexed_world()
    await store.load(world)
    a = store.org(ORG_A)
    with store.scope(ORG_A):
        kinds = await store.provider.org_node_kinds(a, [f"{P1}\x00", "\x00", P1, f"app-{a}\x00"])
        held = await ids_by_turn_people(_state(store, world, ["author"]), store.provider, a, [f"{QP}\x00", QP, f"app-{a}\x00"])
    assert kinds == {P1: "records"}, kinds
    assert held == {QP}, held
    await store.clear(world)


__all__ = [
    "check_a_legacy_app_is_its_orgs_alone",
    "check_batching_at_large_id_counts",
    "check_filters_text_never_names_another_orgs_record",
    "check_journeys",
    "check_a_node_with_no_org_id_is_its_connectors_orgs",
    "check_org_binding",
    "check_a_node_whose_document_names_another_org_is_not_this_orgs",
    "check_a_record_flagged_deleted_with_a_non_boolean_is_live",
    "check_a_record_indexed_mid_turn_is_admitted",
    "check_an_id_with_a_nul_byte_names_nothing",
    "check_forged_app_links_give_no_app_away",
    "check_the_gate_and_org_node_kinds_hold_under_attack",
    "check_ids_the_org_has_no_node_for_are_refused",
    "check_unindexed_records_by_the_people_pass_the_gate",
]
