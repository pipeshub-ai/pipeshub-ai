"""The cases of ``GET /search/people`` on a real store, one body for every store.

Each ``check_*`` takes a ``Store``: ``load(world)`` writes an oracle world through the provider (``seed_into``, then
the people's names with ``write_names``), ``provider`` is its graph and ``org(o)`` the id a world org was written as.
``lookup`` calls the route itself (``entity_tools.search_people``) as that org's token user: the real store, the real
entity access context (``load_entity_access_context``), the real bounded people lookup (directory read by name, then
the readable-record probe) and, with an agent, the real ``_resolve_turn_filters``. It returns the body, or the HTTP
status of a refusal. Stand-ins: the request's state (no connected-app limit), and for an agent the agent node and its
share (as the agent routes read them).
"""
from __future__ import annotations

import contextlib
import copy
import logging
import os
import random
import statistics
import time
import uuid
from typing import TYPE_CHECKING, Any, Protocol
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException, Response

from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    LAST_MODIFIED_FACET_ROLES,
)
from tests.unit.modules.retrieval.people_oracle import (
    allowed,
    app_of,
    generated_world,
    readable_people,
    token,
)
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    G1,
    K2,
    LENA,
    MEI,
    ORG_A,
    ORG_B,
    P2,
    PRIYA,
    PRIYA_B_PERSON,
    SAM,
    SAM_B_PERSON,
    Edge,
    World,
    _rec,
    _user,
    build_spec_world,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

PRIYANKA, PRITAM, HIDRA, ADA, LEFT = "u-priyanka", "u-pritam", "p-hidra", "u-ada", "u-left"
P3, L1, T1, A1, R1 = "P3", "L1", "T1", "A1", "R1"
NAMES = {
    PRIYA: "Priya Shah", ARJUN: "Arjun Mehta", MEI: "Mei Lin", SAM: "Sam Ray", LENA: "Lena Berg",
    PRIYA_B_PERSON: "Priya Shah", SAM_B_PERSON: "Sam Ray", PRIYANKA: "Priyanka Das", PRITAM: "Pritam Roy",
    HIDRA: "Hidra Unseen", "p-priya-acme": "Priya Shah", ADA: "Ada O'Brien-%_\\", LEFT: "Leif Former",
}
WORLD_COUNT = int(os.environ.get("PEOPLE_WORLD_SEEDS") or 3)
FIRST_SEED = int(os.environ.get("PEOPLE_WORLD_SEED_BASE") or 0)
# The nightly sweep asks for 200 worlds; one world costs 0.5 s on Neo4j and 6 s on ArangoDB (a load and a pruned load per user), so on ArangoDB 200 would
# run 20 minutes in one test of a 45-minute shard job. The sweep stops after this many seconds, once MIN_WORLDS have run.
WORLD_BUDGET_SECONDS = float(os.environ.get("PEOPLE_LOOKUP_WORLD_BUDGET_SECONDS") or 300)
MIN_WORLDS = 3


def world_seeds(first: int, count: int, *, budget: float = WORLD_BUDGET_SECONDS, minimum: int = MIN_WORLDS,
                clock: Callable[[], float] = time.monotonic) -> Iterator[int]:
    """The seeds ``first`` .. ``first + count - 1``, in order, ending early once ``budget`` seconds have passed and ``minimum`` have been yielded."""
    started = clock()
    for n in range(count):
        if n >= minimum and clock() - started >= budget:
            return
        yield first + n
AUTHOR, EDITOR = AUTHOR_FACET_ROLES, LAST_MODIFIED_FACET_ROLES


class Store(Protocol):
    provider: Any

    async def load(self, world: World) -> None: ...

    async def clear(self, world: World) -> None: ...

    def org(self, org: str) -> str: ...

    async def deactivate(self, world: World, user: str) -> None: ...

    async def load_more(self, world: World) -> None: ...

    async def remove_node_only(self, org: str, key: str, collection: str) -> None: ...

    async def add_user_node(self, org: str, key: str, email: str, name: str) -> None: ...

    async def add_stray_membership(self, org: str, user: str) -> None: ...


_LOG = logging.getLogger("people-lookup-it")


async def lookup(
    store: Store, world: World, org: str, user: str, q: str, roles: tuple[str, ...], *,
    agent_knowledge: list[dict] | None = None, filters: dict | None = None, connector_ids: list[str] | None = None,
    members: bool = False,
) -> list[dict] | int:
    """The body ``GET /search/people`` answers ``user`` of ``org``, or the status of its refusal. ``agent_knowledge``:
    the same call with ``agentKey`` for an agent the caller may use, whose knowledge is that. ``filters``: the turn's
    filters (for example ``apps``, in that order). ``connector_ids``: the ``connectorIds`` the Knowledge listing's
    Author filter sends. ``members``: the route's flag, passed explicitly because a direct call would otherwise get the
    ``Query`` default object (truthy) and list the org's members."""
    from app.api.routes import agent as agent_routes
    from app.api.routes import entity_tools as et
    from app.core.org_context import OrgContext, bind

    org_id, user_id = store.org(org), token(user)
    request = MagicMock()
    request.state.user = {"orgId": org_id, "userId": user_id}
    request.app.container.logger.return_value = _LOG
    request.app.container.config_service.return_value = MagicMock()
    role = "editor" if roles == EDITOR else "author"
    with contextlib.ExitStack() as stack:
        stack.enter_context(bind(OrgContext(org_id, user_id, "user", "jwt", "req-it")))
        state = {"org_id": org_id, "user_id": user_id, "graph_provider": store.provider, "filters": dict(filters or {})}
        stack.enter_context(patch.object(et, "_entity_state", AsyncMock(side_effect=lambda *_: dict(state))))
        if agent_knowledge is not None:
            agent = {"_key": "ag-it", "orgId": org_id, "knowledge": agent_knowledge}
            stack.enter_context(patch.object(store.provider, "get_agent", AsyncMock(return_value=agent)))
            stack.enter_context(patch.object(store.provider, "check_agent_permission", AsyncMock(return_value={"role": "viewer"})))
            stack.enter_context(patch.object(agent_routes, "agent_for_chat", AsyncMock(side_effect=lambda a, *_, **__: a)))
        try:
            got = await et.search_people(
                request, Response(), q=q, agentKey="ag-it" if agent_knowledge is not None else None, role=role, limit=20,
                connectorIds=None if connector_ids is None else ",".join(connector_ids), members=members,
                graph_provider=store.provider,
            )
        except HTTPException as exc:
            # The route logs the error class only; log the cause too, so a 503 in CI says why.
            _LOG.warning("people lookup refused: status=%s q=%r", exc.status_code, q, exc_info=exc.__cause__)
            return exc.status_code
    return [p.model_dump() for p in got]


async def write_names(
    provider: object, world: World, *, org_scope: Callable[[str], AbstractContextManager[object]] | None = None,
) -> None:
    """Rewrite each user and person node of ``world`` as ``seed_into`` wrote it, with its ``fullName``."""
    scope = org_scope or (lambda _org: contextlib.nullcontext())
    for org in world.orgs:
        with scope(org):
            users = [u for u in world.users.values() if u["org"] == org]
            if users:
                await provider.batch_upsert_nodes(  # type: ignore[attr-defined]
                    [{"_key": u["id"], "userId": token(u["id"]), "orgId": org, "email": u["email"],
                      "fullName": u.get("name") or NAMES.get(u["id"], "")} for u in users], "users",
                )
            people = [p for p in world.person_nodes.values() if p["org"] == org]
            if people:
                await provider.batch_upsert_nodes(  # type: ignore[attr-defined]
                    [{"_key": p["id"], "orgId": org, "email": p["email"], "fullName": p.get("name") or NAMES.get(p["id"], ""),
                      "createdAtTimestamp": 1_700_000_000_000, "updatedAtTimestamp": 1_700_000_000_000} for p in people], "person",
                )


async def deactivate(
    provider: object, world: World, user: str, *, org_scope: Callable[[str], AbstractContextManager[object]] | None = None,
) -> None:
    """Remove a member as the user-deleted event does: the user node stays, with ``isActive`` false."""
    u = world.users[user]
    with (org_scope or (lambda _org: contextlib.nullcontext()))(u["org"]):
        await provider.batch_upsert_nodes(  # type: ignore[attr-defined]
            [{"_key": user, "userId": token(user), "orgId": u["org"], "email": u["email"],
              "fullName": u.get("name") or NAMES.get(user, ""), "isActive": False}], "users",
        )


def lookup_world() -> World:
    """The spec world (P2 now read by Arjun alone) plus:

    - P3: org A person of Priya's email authors it (read org-wide); L1: org A record authored by org B's Sam and org B's
      person of Priya's email (read org-wide);
    - Priyanka: a member with no linked record; Pritam: the author of T1, which nobody reads;
    - Hidra: an outsider, author of K2 (Mei reads it) and of 30 records nobody reads;
    - Ada O'Brien-%_\\: a member whose name holds quote, percent, underscore and backslash, author of A1 (org-wide);
    - Leif: a removed member (no longer active), author of R1 (org-wide).
    """
    world = build_spec_world()
    world.grants = [g for g in world.grants if g.get("record") != P2]
    world.grants.append({"kind": "user", "user": ARJUN, "record": P2})
    world.person_nodes["p-priya-acme"] = _user("p-priya-acme", ORG_A, "priya@acme.test")
    world.person_nodes[HIDRA] = _user(HIDRA, ORG_A, "hidra@outside.test")
    for uid, email in ((PRIYANKA, "priyanka@acme.test"), (PRITAM, "pritam@acme.test"), (ADA, "ada@acme.test"), (LEFT, "leif@acme.test")):
        world.users[uid] = _user(uid, ORG_A, email)
    for rid, ts in ((P3, 5000), (L1, 1800), (T1, 7000), (A1, 3300), (R1, 3400)):
        world.records[rid] = _rec(rid, ORG_A, "FILE", ts, ts)
    world.edges += [
        Edge("records", P3, "person", "p-priya-acme", "AUTHORED_BY"),
        Edge("records", L1, "users", SAM, "AUTHORED_BY"),
        Edge("records", L1, "person", PRIYA_B_PERSON, "AUTHORED_BY"),
        Edge("records", T1, "users", PRITAM, "AUTHORED_BY"),
        Edge("records", K2, "person", HIDRA, "AUTHORED_BY"),
        Edge("records", A1, "users", ADA, "AUTHORED_BY"),
        Edge("records", R1, "users", LEFT, "AUTHORED_BY"),
    ]
    for n in range(30):
        rid = f"H{n:03d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 8000 + n, 8000 + n)
        world.edges.append(Edge("records", rid, "person", HIDRA, "AUTHORED_BY"))
    world.grants += [{"kind": "org", "org": ORG_A, "record": r} for r in (P3, L1, A1, R1)]
    return world


async def _load(store: Store, world: World) -> None:
    await store.load(world)


def _ids(people: list[dict]) -> list[str]:
    return [p["id"] for p in people]


async def check_prefix_returns_only_readable_people(store: Store) -> None:
    """TS-PPL-01: Priya is listed (she authored P1, which Arjun reads), as her member node; Priyanka (directory only)
    and Pritam (only an unreadable record) are not."""
    world = lookup_world()
    await _load(store, world)
    got = await lookup(store, world, ORG_A, ARJUN, "pri", AUTHOR)
    assert got == [{"id": PRIYA, "name": "Priya Shah", "isCurrentUser": False, "linked": True}], got
    got = await lookup(store, world, ORG_A, ARJUN, "priyanka", AUTHOR)
    assert got == [], got
    got = await lookup(store, world, ORG_A, ARJUN, "pritam", AUTHOR)
    assert got == [], got
    # the role is the facet's edge only: Arjun last modified P1 and created J1, and authored nothing
    got = await lookup(store, world, ORG_A, ARJUN, "arjun", AUTHOR)
    assert got == [], got
    got = await lookup(store, world, ORG_A, ARJUN, "arjun", EDITOR)
    assert got == [{"id": ARJUN, "name": "Arjun Mehta", "isCurrentUser": True, "linked": True}], got


async def check_members_listed_after_linked_people(store: Store) -> None:
    """``members=true`` (the people picker): the org's other members are listed after the people linked to a readable
    record, marked ``linked`` false; the same call without it lists none. Priyanka is a member with no linked record."""
    world = lookup_world()
    await _load(store, world)
    got = await lookup(store, world, ORG_A, ARJUN, "priyanka", AUTHOR)
    assert got == [], got
    got = await lookup(store, world, ORG_A, ARJUN, "priyanka", AUTHOR, members=True)
    assert got == [{"id": PRIYANKA, "name": "Priyanka Das", "isCurrentUser": False, "linked": False}], got
    got = await lookup(store, world, ORG_A, ARJUN, "pri", AUTHOR, members=True)
    assert [(p["id"], p["linked"]) for p in got] == [(PRIYA, True), (PRITAM, False), (PRIYANKA, False)], got


async def check_member_whose_node_is_gone(store: Store) -> None:
    """A membership edge that outlives its user node (ArangoDB keeps the edge when only the document is removed) is no
    member: the picker still lists the others instead of failing with a 503."""
    world = lookup_world()
    await _load(store, world)
    await store.remove_node_only(store.org(ORG_A), PRIYANKA, "users")
    got = await lookup(store, world, ORG_A, ARJUN, "pri", AUTHOR, members=True)
    assert [(p["id"], p["linked"]) for p in got] == [(PRIYA, True), (PRITAM, False)], got


async def check_other_orgs_dangling_member(store: Store) -> None:
    """Another org's member whose node is gone: that org's lookup answers (no 503) and this org's list is unchanged."""
    bob = "u-bob-globex"
    world = lookup_world()
    world.users[bob] = {**_user(bob, ORG_B, "bob@globex.test"), "name": "Bob Brown"}
    await _load(store, world)
    await store.remove_node_only(store.org(ORG_B), bob, "users")
    assert await lookup(store, world, ORG_B, SAM, "bo", AUTHOR, members=True) == []
    got = await lookup(store, world, ORG_A, ARJUN, "pri", AUTHOR, members=True)
    assert [(p["id"], p["linked"]) for p in got] == [(PRIYA, True), (PRITAM, False), (PRIYANKA, False)], got


async def check_reused_key_of_a_dangling_member(store: Store) -> None:
    """A removed member's edge into this org stays, and another org writes a user under the same key: this org lists
    nobody for it, the other org's user is not its member."""
    world = lookup_world()
    await _load(store, world)
    await store.remove_node_only(store.org(ORG_A), PRIYANKA, "users")
    await store.add_user_node(store.org(ORG_B), PRIYANKA, "priyanka@globex.test", "Priyanka Das")
    got = await lookup(store, world, ORG_A, ARJUN, "pri", AUTHOR, members=True)
    assert [(p["id"], p["linked"]) for p in got] == [(PRIYA, True), (PRITAM, False)], got


async def check_stray_membership_edge_from_another_org(store: Store) -> None:
    """Another org's user with a membership edge into this org is not listed by this org."""
    world = lookup_world()
    await _load(store, world)
    await store.add_stray_membership(store.org(ORG_A), SAM)
    got = await lookup(store, world, ORG_A, ARJUN, "sam", AUTHOR, members=True)
    assert got == [], got


async def check_outsider_only_for_readers_of_p2(store: Store) -> None:
    """TS-PPL-05 (D4): Lena, not a member, is listed by name to Arjun, who reads P2, and to nobody else."""
    world = lookup_world()
    await _load(store, world)
    got = await lookup(store, world, ORG_A, ARJUN, "lena", AUTHOR)
    assert got == [{"id": LENA, "name": "Lena Berg", "isCurrentUser": False, "linked": True}], got
    got = await lookup(store, world, ORG_A, MEI, "lena", AUTHOR)
    assert got == [], got
    got = await lookup(store, world, ORG_A, PRIYA, "lena berg", AUTHOR)
    assert got == [], got


async def check_other_org_and_same_email_never_listed(store: Store) -> None:
    """TS-ISO-01/08: org B's Sam and org B's person of Priya's email are never listed in org A, even through L1, an
    org A record Arjun reads whose author edges point at them; Sam sees only org B's nodes."""
    world = lookup_world()
    await _load(store, world)
    got = await lookup(store, world, ORG_A, ARJUN, "sam", AUTHOR)
    assert got == [], got
    got = await lookup(store, world, ORG_A, ARJUN, "sam@globex.test", AUTHOR)
    assert got == [], got
    by_email = await lookup(store, world, ORG_A, ARJUN, "priya@acme.test", AUTHOR)
    assert _ids(by_email) == [PRIYA]
    for q in ("pri", "priya shah", "priya@acme.test"):
        assert _ids(await lookup(store, world, ORG_B, SAM, q, AUTHOR)) == [PRIYA_B_PERSON]
    assert _ids(await lookup(store, world, ORG_B, SAM, "arjun", EDITOR)) == []


async def check_unreadable_only_person_listed_nowhere(store: Store) -> None:
    """TS-ISO-04: Hidra is listed to Mei (she reads K2), never to Arjun, though her 30 unreadable records come first."""
    world = lookup_world()
    await _load(store, world)
    got = await lookup(store, world, ORG_A, ARJUN, "hidra", AUTHOR)
    assert got == [], got
    got = await lookup(store, world, ORG_A, MEI, "hid", AUTHOR)
    assert got == [{"id": HIDRA, "name": "Hidra Unseen", "isCurrentUser": False, "linked": True}], got


async def check_removed_member(store: Store) -> None:
    """TS-ISO-03 (store half): a removed member stays listed to readers of her records. Her own token is refused by the
    route (``require_live_person``; unit test ``test_removed_caller_gets_nothing``)."""
    world = lookup_world()
    await _load(store, world)
    await store.deactivate(world, LEFT)
    got = await lookup(store, world, ORG_A, ARJUN, "leif", AUTHOR)
    assert got == [{"id": LEFT, "name": "Leif Former", "isCurrentUser": False, "linked": True}], got
    got = await lookup(store, world, ORG_A, MEI, "leif", AUTHOR)
    assert got == [{"id": LEFT, "name": "Leif Former", "isCurrentUser": False, "linked": True}], got


async def check_injection_chars_in_q_are_literal(store: Store) -> None:
    """Quote, percent, underscore, backslash and query syntax in ``q`` match only themselves, and never fail."""
    world = lookup_world()
    await _load(store, world)
    ada = [{"id": ADA, "name": "Ada O'Brien-%_\\", "isCurrentUser": False, "linked": True}]
    got = await lookup(store, world, ORG_A, ARJUN, "o'brien-%_\\", AUTHOR)
    assert got == ada, got
    got = await lookup(store, world, ORG_A, ARJUN, "o'br", AUTHOR)
    assert got == ada, got
    for q in ("pr%", "pri_", "%%%", "___", "p.*", ".*", "pr' OR '1'='1", 'pr") RETURN n //', "pr}} UNION",
              "${org}", "pr\\", "\\\\", "pr; DROP TABLE x", "pr` x", "@q", "pr*"):
        assert await lookup(store, world, ORG_A, ARJUN, q, AUTHOR) == [], q


MANY = "p-many"


def _with_many_unreadable(world: World, count: int) -> World:
    """``world`` plus Mallory Many, an outsider who authored ``count`` records nobody reads."""
    world.person_nodes[MANY] = _user(MANY, ORG_A, "many@outside.test")
    world.person_nodes[MANY]["name"] = "Mallory Many"
    for n in range(count):
        rid = f"MM{n:04d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 9000 + n, 9000 + n)
        world.edges.append(Edge("records", rid, "person", MANY, "AUTHORED_BY"))
    return world


async def check_no_match_unreadable_and_other_org_alike(store: Store, rounds: int = 15) -> dict[str, float]:
    """TS-ISO-02 / TS-ISO-04: no match, a random name, a person with only unreadable records (30, and 1,000)
    and another org's person all answer the same (empty). The time may differ: the lookup probes the named people's
    records under one deadline, and a deadline counts as timing. Returns the
    medians, for the report."""
    world = _with_many_unreadable(lookup_world(), 1000)
    await _load(store, world)
    kinds = {"no_match": "zebedee", "random": "qx7v9k", "unreadable": "hidra", "unreadable_1000": "mallory",
             "other_org": "sam ray"}
    times: dict[str, list[float]] = {k: [] for k in kinds}
    for _ in range(rounds):
        for kind, q in kinds.items():
            started = time.monotonic()
            got = await lookup(store, world, ORG_A, ARJUN, q, AUTHOR)
            assert got == [], (kind, got)
            times[kind].append(time.monotonic() - started)
    medians = {k: statistics.median(v) for k, v in times.items()}
    worst = {k: sorted(v)[int(len(v) * 0.9)] for k, v in times.items()}
    print(f"people lookup timing medians={medians} p90={worst}")
    return medians


UNA, PIA, IVO = "p-una", "p-pia", "p-ivo"


def unindexed_world() -> World:
    """``lookup_world`` plus three outsiders, each the author of one record that is not indexed:

    - Una Indexless: U1, a file whose indexing is off (``AUTO_INDEX_OFF``, as an unindexed connector attachment), that
      only Arjun reads (a grant of his own);
    - Pia Stub: U2, a placeholder (not indexed), read org-wide;
    - Ivo Hidden: U3, an internal record (indexing off), read org-wide.
    """
    world = lookup_world()
    for pid, name, email in ((UNA, "Una Indexless", "una@outside.test"), (PIA, "Pia Stub", "pia@outside.test"),
                             (IVO, "Ivo Hidden", "ivo@outside.test")):
        world.person_nodes[pid] = {**_user(pid, ORG_A, email), "name": name}
    world.records["U1"] = {**_rec("U1", ORG_A, "FILE", 6200, 6200), "status": "AUTO_INDEX_OFF"}
    world.records["U2"] = {**_rec("U2", ORG_A, "FILE", 6300, 6300), "status": "NOT_STARTED", "placeholder": True}
    world.records["U3"] = {**_rec("U3", ORG_A, "FILE", 6400, 6400), "status": "AUTO_INDEX_OFF", "internal": True}
    world.edges += [Edge("records", "U1", "person", UNA, "AUTHORED_BY"), Edge("records", "U2", "person", PIA, "AUTHORED_BY"),
                    Edge("records", "U3", "person", IVO, "AUTHORED_BY")]
    world.grants += [{"kind": "user", "user": ARJUN, "record": "U1"},
                     {"kind": "org", "org": ORG_A, "record": "U2"}, {"kind": "org", "org": ORG_A, "record": "U3"}]
    return world


async def check_unindexed_record_author_offered(store: Store) -> None:
    """The picker offers a person exactly when the Knowledge listing's Author filter finds a record of
    theirs the caller reads, and that listing shows records whether or not they are indexed. Una (only U1, indexing
    off) is offered to Arjun, who reads U1, and to no one else. Records the listing never shows decide nothing: Pia (a
    placeholder) and Ivo (an internal record) are offered to no one, though everyone reads their record."""
    world = unindexed_world()
    await _load(store, world)
    una = [{"id": UNA, "name": "Una Indexless", "isCurrentUser": False, "linked": True}]
    assert await lookup(store, world, ORG_A, ARJUN, "una", AUTHOR) == una
    assert await lookup(store, world, ORG_A, ARJUN, "una@outside.test", AUTHOR) == una
    assert await lookup(store, world, ORG_A, MEI, "una", AUTHOR) == []
    assert await lookup(store, world, ORG_A, PRIYA, "una indexless", AUTHOR) == []
    for user in (ARJUN, MEI):
        for q in ("pia", "pia stub", "ivo", "ivo hidden"):
            assert await lookup(store, world, ORG_A, user, q, AUTHOR) == [], (user, q)


async def check_connector_ids_narrow(store: Store) -> None:
    """The Knowledge listing's Author filter sends the open source as ``connectorIds``: Xavier (X2, second connector)
    is listed inside the second connector only, Priya (P1, first connector) inside the first only; an unknown id lists
    no one and never widens."""
    world = two_app_world()
    await _load(store, world)
    first, second = f"app-{store.org(ORG_A)}", f"app2-{store.org(ORG_A)}"
    assert _ids(await lookup(store, world, ORG_A, ARJUN, "xavier", AUTHOR, connector_ids=[second])) == [XAVIER]
    assert await lookup(store, world, ORG_A, ARJUN, "xavier", AUTHOR, connector_ids=[first]) == []
    assert _ids(await lookup(store, world, ORG_A, ARJUN, "priya", AUTHOR, connector_ids=[first])) == [PRIYA]
    assert await lookup(store, world, ORG_A, ARJUN, "priya", AUTHOR, connector_ids=[second]) == []
    assert await lookup(store, world, ORG_A, ARJUN, "priya", AUTHOR, connector_ids=["app-unknown"]) == []
    assert _ids(await lookup(store, world, ORG_A, ARJUN, "priya", AUTHOR, connector_ids=[first, second])) == [PRIYA]


async def check_matching_parity(store: Store) -> None:
    """On a real store, the bounded lookup answers as the lookup it replaces
    (``people_filter.readable_people_named`` over the reader-checked map), for exact and prefix names, emails, the
    caller and namesakes known only through unreadable records."""
    from app.core.org_context import OrgContext, bind
    from app.modules.retrieval import people_lookup
    from app.modules.retrieval.people_filter import readable_people_named
    from app.modules.retrieval.person_roles import edge_types_for

    world = crowded_world()
    await _load(store, world)
    for user, roles, q in (
        (ARJUN, AUTHOR, "pri"), (ARJUN, AUTHOR, "priya"), (ARJUN, AUTHOR, "priya shah"), (ARJUN, AUTHOR, "priya a001"),
        (ARJUN, AUTHOR, "priya@acme.test"), (ARJUN, EDITOR, "arjun"), (MEI, AUTHOR, "hid"), (ARJUN, AUTHOR, "lena"),
        (ARJUN, AUTHOR, "ada"), (ARJUN, AUTHOR, "o'br"), (ARJUN, AUTHOR, "leif"),
    ):
        got = await lookup(store, world, ORG_A, user, q, roles)
        readable = {r: r for r in allowed(world, ORG_A, user, people=None, time_range=None)}
        with bind(OrgContext(store.org(ORG_A), token(user), "user", "jwt", "req-it")):
            nodes = await readable_people_named(
                store.provider, org_id=store.org(ORG_A), query=q, edge_types=edge_types_for(roles), accessible=readable,
            )
        mine = {("users", user)}
        before = [e for g in people_lookup._people(nodes) if (e := people_lookup._entry(g, mine)) is not None]
        before.sort(key=lambda p: (not p["isCurrentUser"], p["name"].casefold(), p["id"]))
        # The route marks each listed person ``linked`` (true: members are not added here); the old lookup had no such mark.
        assert got == [{**p, "linked": True} for p in before[:20]], (user, q, got, before)


SENDERS, EXACT, CODENAME = 220, "p-priya-exact", "p-priya-codename"


def crowded_world() -> World:
    """``lookup_world`` plus, all linked only to T1 (which nobody reads): 220 outsiders named "Priya A###" (each with
    an email of its own), one named exactly "Priya", and a node of Priya's own email (another case) named "Priya
    Codename"."""
    world = lookup_world()
    for i in range(SENDERS):
        pid = f"p-sender-{i:03d}"
        world.person_nodes[pid] = {**_user(pid, ORG_A, f"sender{i:03d}@outside.test"), "name": f"Priya A{i:03d}"}
        world.edges.append(Edge("records", "T1", "person", pid, "AUTHORED_BY"))
    world.person_nodes[EXACT] = {**_user(EXACT, ORG_A, "exact@outside.test"), "name": "Priya"}
    # The email differs only in case: one person to the lookup, and allowed beside p-priya-acme by ArangoDB's unique
    # (orgId, email) index on person.
    world.person_nodes[CODENAME] = {**_user(CODENAME, ORG_A, "Priya@Acme.test"), "name": "Priya Codename"}
    world.edges += [Edge("records", "T1", "person", EXACT, "AUTHORED_BY"),
                    Edge("records", "T1", "person", CODENAME, "AUTHORED_BY")]
    return world


async def check_no_cap_exact_hit_or_namesake_decides(store: Store) -> None:
    """By name: 220 unreadable namesakes, an unreadable exact "Priya" and an unreadable node of
    Priya's email under another name change nothing. Every answer equals the one with unreadable records (and the nodes
    they leave linked to nothing) deleted, and Priya is listed under her own name."""
    world = crowded_world()
    pruned = _prune(world, ORG_A, ARJUN)
    queries = ("pri", "priya", "priya shah", "priya codename", "priya a001", "priya@acme.test", "exact@outside.test")
    answers = []
    for w in (world, pruned):
        await _load(store, w)
        answers.append([await lookup(store, w, ORG_A, ARJUN, q, AUTHOR) for q in queries])
        await store.clear(w)
    assert answers[0] == answers[1], list(zip(queries, *answers, strict=True))
    shown = dict(zip(queries, answers[0], strict=True))
    assert shown["priya"] == shown["pri"] == [{"id": PRIYA, "name": "Priya Shah", "isCurrentUser": False, "linked": True}], shown
    assert all(CODENAME not in repr(a) and "Codename" not in repr(a) and EXACT not in repr(a) for a in answers[0])


XAVIER, X2 = "p-xavier", "X2"
V3, THREE_R0, THREE_B, THREE_C = "v-3copies", "RP-3c-a-r0", "RP-3c-b-rec", "RP-3c-c-rec"


def two_app_world() -> World:
    """``lookup_world`` plus X2, a record of a second connector of org A (read org-wide), authored by Xavier Two."""
    world = lookup_world()
    world.person_nodes[XAVIER] = {**_user(XAVIER, ORG_A, "xavier@outside.test"), "name": "Xavier Two"}
    world.records[X2] = {**_rec(X2, ORG_A, "FILE", 6100, 6100), "app": "app2-{org}"}
    world.edges.append(Edge("records", X2, "person", XAVIER, "AUTHORED_BY"))
    world.grants.append({"kind": "org", "org": ORG_A, "record": X2})
    return world


async def check_agent_scope(store: Store) -> None:
    """TS-PPL-03: with an agent whose knowledge is the first connector, Xavier (readable only through X2, in the
    second) is not listed and Priya (P1, first connector) is; without the agent both are. An agent with no source lists
    no one. The agent's filters come from the real ``_resolve_turn_filters``, read as the caller."""
    world = two_app_world()
    await _load(store, world)
    assert app_of(world.records[X2]) != app_of(world.records["P1"])
    first = f"app-{store.org(ORG_A)}"
    assert _ids(await lookup(store, world, ORG_A, ARJUN, "xavier", AUTHOR)) == [XAVIER]
    assert await lookup(store, world, ORG_A, ARJUN, "xavier", AUTHOR, agent_knowledge=[{"connectorId": first}]) == []
    assert _ids(await lookup(store, world, ORG_A, ARJUN, "priya", AUTHOR, agent_knowledge=[{"connectorId": first}])) == [PRIYA]
    second = f"app2-{store.org(ORG_A)}"
    assert _ids(await lookup(store, world, ORG_A, ARJUN, "xavier", AUTHOR, agent_knowledge=[{"connectorId": second}])) == [XAVIER]
    assert await lookup(store, world, ORG_A, ARJUN, "priya", AUTHOR, agent_knowledge=[]) == []


def three_copies_world(*, with_r0: bool = True) -> World:
    """R3-1: one content (vrid ``V3``) in three copies, in three connectors of the org. ``r0`` (connector A, the main
    one) is a RESTRICTED page of a space Mei belongs to: her enumeration meets it, only the access check denies it.
    ``c-rec`` (connector C, Priya's) and ``b-rec`` (connector B, Mei's own) are copies Mei reads by her own grant.
    ``with_r0=False`` is the same world with r0 deleted."""
    from tests.integration.graph_db import restricted_page_support as rp

    w = rp.world(restricted=False, readable=False)
    w.users[rp.MEI]["name"], w.users[rp.PRIYA]["name"] = "Mei Lin", "Priya Shah"
    copies = [(THREE_C, "appc-{org}", rp.PRIYA), (THREE_B, "appb-{org}", rp.MEI)]
    for rid, app, author in copies:
        w.records[rid] = {"id": rid, "org": rp.ORG, "recordType": "FILE", "created": 2000, "updated": 2000,
                          "vrid": V3, "app": app}
        w.edges.append(Edge("records", rid, "users", author, "AUTHORED_BY"))
        w.grants.append({"kind": "user", "user": rp.MEI, "record": rid})
    if with_r0:
        w.records[THREE_R0] = {**rp._pdf(THREE_R0, rp.ORG, rp.SPACE, rule="RESTRICTED", created=2000), "vrid": V3}
        w.grants.append({"kind": "user", "user": rp.ARJUN, "record": THREE_R0})
    return w


async def check_three_copies_order(store: Store) -> list[tuple[str, object, object]]:
    """R3-1: with the scope in the order [A, C, B], Mei's answers for "mei" and "pri" equal the answers with r0
    deleted: a copy she cannot read never decides which copy, and so which person, stands for V3. (With no scope the
    order of the connectors is the store's own, so that case would pass or fail by chance and is left out.)
    Returns the differing (query, real, deleted) triples before asserting, for the report."""
    from tests.integration.graph_db import restricted_page_support as rp

    answers = []
    for w in (three_copies_world(), three_copies_world(with_r0=False)):
        await store.load(w)
        try:
            # Read after the load: a store may give the world's org a fresh id on each load.
            org = store.org(rp.ORG)
            flt = {"apps": [f"app-{org}", f"appc-{org}", f"appb-{org}"]}
            answers.append({q: await lookup(store, w, rp.ORG, rp.MEI, q, AUTHOR, filters=flt) for q in ("mei", "pri")})
        finally:
            await store.clear(w)
    real, deleted = answers
    # Someone is listed for V3: a scope that matched nothing would make the two worlds agree trivially.
    assert all(isinstance(v, list) for got in (real, deleted) for v in got.values()), (real, deleted)
    assert any(real.values()) or any(deleted.values()), (real, deleted)
    diff = [(q, real[q], deleted[q]) for q in real if real[q] != deleted[q]]
    print(f"three copies: differing={diff}")
    assert not diff, diff
    return diff


def _prune(world: World, org: str, user: str) -> World:
    """``world`` with every record ``user`` cannot read deleted (with its edges and grants), in every org, and every
    outsider (person node) no record links to any more. Members stay: they are the org's directory, not a record."""
    keep = allowed(world, org, user, people=None, time_range=None)
    gone = set(world.records) - keep
    edges = [e for e in world.edges if e.src not in gone and e.dst not in gone]
    linked = {e.src for e in edges if e.src_coll == "person"} | {e.dst for e in edges if e.dst_coll == "person"}
    return World(
        orgs=list(world.orgs), users=copy.deepcopy(world.users),
        person_nodes={k: copy.deepcopy(v) for k, v in world.person_nodes.items() if k in linked},
        records={k: v for k, v in world.records.items() if k in keep},
        edges=edges,
        grants=[g for g in world.grants if g.get("record") not in gone],
    )


def _named(world: World, seed: int) -> World:
    """Every node named "Ann ..." (namesakes all), plus in each org an orphan outsider, an outsider named exactly "Ann"
    with one record nobody reads, and "Ann Heavy" with 150 records nobody reads."""
    for uid, u in world.users.items():
        u["name"] = f"Ann {uid}"
    for pid, p in world.person_nodes.items():
        p["name"] = f"Ann {pid}"
    for org in world.orgs:
        world.person_nodes[f"p-orphan-{org}"] = {**_user(f"p-orphan-{org}", org, f"orphan@{org}.test"), "name": "Ann Orphan"}
        world.person_nodes[f"p-ann-{org}"] = {**_user(f"p-ann-{org}", org, ""), "name": "Ann"}
        world.person_nodes[f"p-heavy-{org}"] = {**_user(f"p-heavy-{org}", org, f"heavy@{org}.test"), "name": "Ann Heavy"}
        world.records[f"AX-{org}"] = _rec(f"AX-{org}", org, "FILE", 100 + seed, 100 + seed)
        world.edges.append(Edge("records", f"AX-{org}", "person", f"p-ann-{org}", "AUTHORED_BY"))
        for n in range(150):
            rid = f"HV-{org}-{n:03d}"
            world.records[rid] = _rec(rid, org, "FILE", 200 + n, 200 + n)
            world.edges.append(Edge("records", rid, "person", f"p-heavy-{org}", "AUTHORED_BY"))
    return world


async def check_generated_worlds(store: Store) -> None:
    """The unreadable-records property through the route: for every user of a generated world (namesakes, many unreadable records, orphan
    outsiders, an unreadable exact hit), each answer equals the answer on the same world with every record that user
    cannot read deleted (same org and other orgs), and lists only nodes the reference model says hold the role on a
    readable record, the caller included."""
    listed = worlds = 0
    queries = ("ann", "ann heavy", "ann orphan")
    for seed in world_seeds(FIRST_SEED, WORLD_COUNT):
        worlds += 1
        print(f"people lookup generated world seed={seed}")
        world = _named(generated_world(seed), seed)
        await store.load(world)
        answers: dict[tuple[str, str, tuple[str, ...], str], list[dict] | int] = {}
        try:
            for user in sorted(world.users):
                org = world.users[user]["org"]
                for roles in (AUTHOR, EDITOR):
                    readable = readable_people(world, org, user, roles)
                    for q in queries:
                        got = await lookup(store, world, org, user, q, roles)
                        assert isinstance(got, list), (seed, user, q, got)
                        assert set(_ids(got)) <= readable, (seed, user, roles, q, got)
                        answers[(org, user, roles, q)] = got
                        listed += len(got)
        finally:
            await store.clear(world)
        for user in sorted(world.users):
            org = world.users[user]["org"]
            pruned = _prune(world, org, user)
            await store.load(pruned)
            try:
                for roles in (AUTHOR, EDITOR):
                    for q in queries:
                        again = await lookup(store, pruned, org, user, q, roles)
                        assert again == answers[(org, user, roles, q)], (seed, user, roles, q, again)
            finally:
                await store.clear(pruned)
    print(f"people lookup generated worlds run: {worlds} of {WORLD_COUNT}")
    assert worlds >= min(WORLD_COUNT, MIN_WORLDS), worlds      # a budget ends the sweep early, never before its minimum
    # the worlds list people at all: an answer that is always empty would pass the comparison
    assert listed > 0


__all__ = [
    "ARJUN", "G1", "LEFT", "MEI", "ORG_A", "ORG_B", "Store", "check_agent_scope", "check_generated_worlds",
    "check_injection_chars_in_q_are_literal", "check_no_cap_exact_hit_or_namesake_decides", "check_three_copies_order",
    "lookup",
    "check_connector_ids_narrow", "check_matching_parity", "check_time_range_holds_every_window",
    "check_no_match_unreadable_and_other_org_alike", "check_other_org_and_same_email_never_listed",
    "check_outsider_only_for_readers_of_p2", "check_prefix_returns_only_readable_people", "check_removed_member",
    "check_unreadable_only_person_listed_nowhere", "deactivate", "lookup_world", "write_names",
]


MIXED = "u-mixed"


async def check_any_order_probe_decides_as_the_ordered_one(store: Store) -> None:
    """On a real store. The people lookup's probe reads each person's first candidates in whatever order the
    store finds them (``any_order``), then walks newest first only for those it could not decide. Its answer for every
    node of the world equals the newest-first probe's: Mallory Many, whose one readable record is her oldest behind 60
    nobody reads, is found, Hidra (only unreadable for Arjun) is not. An any-order window never reads past its size,
    and one shorter than its size is every candidate. ``find_nodes_by_emails`` reads every node of the org holding one
    of the addresses (case and spaces ignored), and no other."""
    from app.agents.actions.knowledge_graph.ops.entity_filters import (
        load_entity_access_context,
    )
    from app.core.org_context import OrgContext, bind
    from app.modules.retrieval import entity_permissions as ep
    from app.modules.retrieval.person_roles import edge_types_for

    world = _with_many_unreadable(lookup_world(), 60)
    world.records["MM-read"] = _rec("MM-read", ORG_A, "FILE", 1, 1)
    world.edges.append(Edge("records", "MM-read", "person", MANY, "AUTHORED_BY"))
    world.grants.append({"kind": "org", "org": ORG_A, "record": "MM-read"})
    world.users[MIXED] = _user(MIXED, ORG_A, " MiXed@Acme.Test ")
    await _load(store, world)
    org_id = store.org(ORG_A)
    nodes = [("users", u) for u, v in world.users.items() if v["org"] == ORG_A]
    nodes += [("person", p) for p, v in world.person_nodes.items() if v["org"] == ORG_A]
    edges = edge_types_for(AUTHOR)
    with bind(OrgContext(org_id, token(ARJUN), "user", "jwt", "req-it")):
        state = {"org_id": org_id, "user_id": token(ARJUN), "graph_provider": store.provider, "filters": {}}
        context = await load_entity_access_context(state)
        refs = [ep._person_ref([node], edges) for node in nodes]
        quick = await ep.probe_any_readable(store.provider, context, refs, deadline_seconds=60)
        walked = await ep.probe_first_readable(store.provider, context, refs, deadline_seconds=60, max_rounds=None)
        assert quick.complete and walked.complete
        assert set(quick.found) == set(walked.found), (sorted(quick.found), sorted(walked.found))
        found = {key[1] for key in quick.found}
        assert ep._person_ref([("person", MANY)], edges)["id"] in found
        assert ep._person_ref([("person", HIDRA)], edges)["id"] not in found

        many = {**ep._person_ref([("person", MANY)], edges)}
        many["connectorIds"] = context.connector_scope(many["type"], many["id"])
        key = (many["type"], many["id"])
        common = {"app_level_connector_ids": many["connectorIds"], "limit_per_entity": 500}
        five = await store.provider.get_permitted_entity_records([many], org_id, context.user_key, window=5, any_order=True, **common)
        assert five[key].window_size == 5 and not five[key].capped
        whole = await store.provider.get_permitted_entity_records([many], org_id, context.user_key, window=500, **common)
        loose = await store.provider.get_permitted_entity_records([many], org_id, context.user_key, window=500, any_order=True, **common)
        assert loose[key].window_size == whole[key].window_size == 61
        assert {r["_key"] for r in loose[key]} == {r["_key"] for r in whole[key]}

        got = await store.provider.find_nodes_by_emails(org_id, ["priya@acme.test", "mixed@acme.test"])
        want = {(c, n) for c, n in nodes if (world.users.get(n) or world.person_nodes.get(n))["email"].strip().lower()
                in {"priya@acme.test", "mixed@acme.test"}}
        assert {(r["collection"], r["id"]) for r in got} == want, got
        assert (("users", MIXED) in want) and await store.provider.find_nodes_by_emails(org_id, []) == []


async def check_by_key_walk_and_email_pages(store: Store) -> None:
    """On a real store. A by-key window reads a person's candidates in record id order after the ref's ``after``, never
    capped: windows of 20 over Mallory Many's 61 records resume after the last id of the one before and together are
    exactly the whole candidate set (each id once, ascending), the last one short. The people lookup's probe, forced
    onto that walk (an any-order window of 2, by-key windows of 5), still finds her, whose one readable record is the
    last of 61 by id, and not Hidra. ``find_nodes_by_emails`` paged one node at a time after ``(collection, id)`` gives
    the same nodes as the whole read, in byte order."""
    from app.agents.actions.knowledge_graph.ops.entity_filters import (
        load_entity_access_context,
    )
    from app.core.org_context import OrgContext, bind
    from app.modules.retrieval import entity_permissions as ep
    from app.modules.retrieval.person_roles import edge_types_for

    world = _with_many_unreadable(lookup_world(), 60)
    world.records["MMzread"] = _rec("MMzread", ORG_A, "FILE", 1, 1)
    world.edges.append(Edge("records", "MMzread", "person", MANY, "AUTHORED_BY"))
    world.grants.append({"kind": "org", "org": ORG_A, "record": "MMzread"})
    await _load(store, world)
    org_id = store.org(ORG_A)
    edges = edge_types_for(AUTHOR)
    with bind(OrgContext(org_id, token(ARJUN), "user", "jwt", "req-it")):
        state = {"org_id": org_id, "user_id": token(ARJUN), "graph_provider": store.provider, "filters": {}}
        context = await load_entity_access_context(state)
        many = {**ep._person_ref([("person", MANY)], edges)}
        many["connectorIds"] = context.connector_scope(many["type"], many["id"])
        key = (many["type"], many["id"])
        common = {"app_level_connector_ids": many["connectorIds"], "limit_per_entity": 500}
        provider = store.provider
        whole = await provider.get_permitted_entity_records([many], org_id, context.user_key, window=500, **common)
        everything = sorted(r["_key"] for r in whole[key])
        assert len(everything) == 61 and everything[-1] == "MMzread", everything[-3:]
        seen, after = [], None
        for _ in range(10):
            ref = {**many, **({"after": after} if after else {})}
            win = (await provider.get_permitted_entity_records(
                [ref], org_id, context.user_key, window=20, by_key=True, listed=True, **common))[key]
            keys = [r["_key"] for r in win]
            assert keys == sorted(keys) and len(keys) == win.window_size <= 20 and not win.capped, keys
            seen += keys
            if win.window_size < 20:
                break
            after = keys[-1]
        assert seen == sorted(set(seen)) and set(seen) == set(everything), (len(seen), len(everything))
        assert len(seen) == 61

        nodes = [("users", u) for u, v in world.users.items() if v["org"] == ORG_A]
        nodes += [("person", p) for p, v in world.person_nodes.items() if v["org"] == ORG_A]
        refs = [ep._person_ref([node], edges) for node in nodes]
        with patch.object(ep, "ANY_ORDER_WINDOW", 2), patch.object(ep, "BY_KEY_WINDOWS", (5,)):
            walked = await ep.probe_any_readable(provider, context, refs, deadline_seconds=60)
        assert walked.complete
        found = {k[1] for k in walked.found}
        assert ep._person_ref([("person", MANY)], edges)["id"] in found
        assert ep._person_ref([("person", HIDRA)], edges)["id"] not in found

        addresses = ["priya@acme.test", "sam@acme.test", "mei@acme.test", "lena@acme.test"]
        every = await provider.find_nodes_by_emails(org_id, addresses)
        assert len(every) >= 2, every
        order = [(r["collection"], r["id"]) for r in every]
        assert order == sorted(order)
        paged, cursor = [], None
        for _ in range(len(every) + 2):
            page = await provider.find_nodes_by_emails(org_id, addresses, limit=1, after=cursor)
            if not page:
                break
            assert len(page) == 1
            paged.append((page[0]["collection"], page[0]["id"]))
            cursor = paged[-1]
        assert paged == order, (paged, order)



async def check_time_range_holds_every_window(store: Store) -> None:
    """On a real store. ``get_permitted_entity_records`` with a ``time_range`` keeps only the candidates inside it,
    before the scan cap, the window and the offset, in every window mode (newest first, any order, by key, listed)
    and for record refs: ``window_size`` counts the dated candidates, so offsets page through the dated set alone and
    its windows together are exactly that set. Without a time range the answer is unchanged. Another org's record inside the dates, linked to the same person, never comes back,
    and a ref of another org's person reads nothing."""
    from app.agents.actions.knowledge_graph.ops.entity_filters import (
        load_entity_access_context,
    )
    from app.core.org_context import OrgContext, bind
    from app.modules.retrieval import entity_permissions as ep
    from app.modules.retrieval.person_roles import edge_types_for

    world = _with_many_unreadable(lookup_world(), 60)      # MM0000..MM0059, created 9000..9059, nobody reads them
    for rid, ts in (("MMa-in", 5000), ("MMb-old", 100), ("MMc-new", 20_000)):
        world.records[rid] = _rec(rid, ORG_A, "FILE", ts, ts)
        world.edges.append(Edge("records", rid, "person", MANY, "AUTHORED_BY"))
        world.grants.append({"kind": "org", "org": ORG_A, "record": rid})
    world.records["MMd-theirs"] = _rec("MMd-theirs", ORG_B, "FILE", 5000, 5000)
    world.edges.append(Edge("records", "MMd-theirs", "person", MANY, "AUTHORED_BY"))
    world.grants.append({"kind": "org", "org": ORG_B, "record": "MMd-theirs"})
    await _load(store, world)
    org_id = store.org(ORG_A)
    edges = edge_types_for(AUTHOR)
    only_in = {"source_created_after_ms": 4000, "source_created_before_ms": 6000}
    with_noise = {"source_created_after_ms": 4000, "source_created_before_ms": 9100}
    with bind(OrgContext(org_id, token(ARJUN), "user", "jwt", "req-it")):
        state = {"org_id": org_id, "user_id": token(ARJUN), "graph_provider": store.provider, "filters": {}}
        context = await load_entity_access_context(state)
        many = {**ep._person_ref([("person", MANY)], edges)}
        many["connectorIds"] = context.connector_scope(many["type"], many["id"])
        common = {"app_level_connector_ids": many["connectorIds"], "limit_per_entity": 500}
        provider = store.provider

        async def read(ref: dict = many, **options: object):  # noqa: ANN202
            return (await provider.get_permitted_entity_records([ref], org_id, context.user_key, **common, **options))[ref["type"], ref["id"]]

        undated = await read(window=500)
        # The person's app is read at app level here, so a window's rows are its candidates.
        assert len(undated) == undated.window_size == 63 and "MMd-theirs" not in {r["_key"] for r in undated}
        for mode in ({}, {"any_order": True}, {"by_key": True, "listed": True}):
            dated = await read(window=500, time_range=only_in, **mode)
            assert [r["_key"] for r in dated] == ["MMa-in"], (mode, dated)
            assert dated.window_size == 1 and not dated.capped, (mode, dated.window_size)
            assert await read(window=500, time_range={"source_created_after_ms": 30_000}, **mode) == [], mode
        # Newest first, 20 at a time: the windows are the dated candidates only, the last one short.
        pages, offset = [], 0
        for _ in range(10):
            page = await read(window=20, offset=offset, time_range=with_noise)
            pages.append(page)
            offset += page.window_size
            if page.window_size < 20:
                break
        assert [p.window_size for p in pages] == [20, 20, 20, 1], [p.window_size for p in pages]
        assert [r["_key"] for p in pages for r in p] == [f"MM{n:04d}" for n in range(59, -1, -1)] + ["MMa-in"]
        # Record refs: the record itself, inside the dates or not.
        record = {"id": "MMa-in", "type": "record", "connectorIds": many["connectorIds"]}
        assert [r["_key"] for r in await read(record, time_range=only_in)] == ["MMa-in"]
        assert await read(record, time_range={"source_created_after_ms": 6000}) == []
        theirs = {"id": "MMd-theirs", "type": "record", "connectorIds": many["connectorIds"]}
        assert await read(theirs, time_range=only_in) == []
        # Another org's person: nothing, dated or not.
        foreign = {**ep._person_ref([("person", SAM_B_PERSON)], edges), "connectorIds": many["connectorIds"]}
        assert await read(foreign, window=500, time_range=with_noise) == []


SCALE_PEOPLE = 200


def scale_world(records: int) -> World:
    """The spec world plus ``SCALE_PEOPLE`` members "Person i" who author ``records`` records between them, all read
    org-wide, and Hidden Heavy, an outsider who authors ``records // 10`` records nobody reads (newer than all)."""
    world = build_spec_world()
    people = [f"u-scale-{i:03d}" for i in range(SCALE_PEOPLE)]
    for i, uid in enumerate(people):
        world.users[uid] = {**_user(uid, ORG_A, f"p{i}@scale.test"), "name": f"Person {i}"}
    world.person_nodes["p-hidden-heavy"] = {**_user("p-hidden-heavy", ORG_A, "hidden@outside.test"), "name": "Hidden Heavy"}
    for j in range(records):
        rid = f"SC-{j:07d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 10_000 + j, 10_000 + j)
        world.edges.append(Edge("records", rid, "users", people[j % SCALE_PEOPLE], "AUTHORED_BY"))
        world.grants.append({"kind": "org", "org": ORG_A, "record": rid})
    for j in range(records // 10):
        rid = f"HH-{j:07d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 10_000 + records + j, 10_000 + records + j)
        world.edges.append(Edge("records", rid, "person", "p-hidden-heavy", "AUTHORED_BY"))
    return world


SCALE_CHUNK = 10_000


async def _load_in_chunks(store: Store, world: World) -> None:
    """``world`` without its scale records first, then those records ``SCALE_CHUNK`` at a time (one write of 100,000
    runs past a store's statement timeout)."""
    scaled = {r for r in world.records if r.startswith(("SC-", "HH-"))}
    base = World(orgs=list(world.orgs), users=world.users, person_nodes=world.person_nodes,
                 records={k: v for k, v in world.records.items() if k not in scaled},
                 edges=[e for e in world.edges if e.src not in scaled],
                 grants=[g for g in world.grants if g.get("record") not in scaled])
    await store.load(base)
    ordered = sorted(scaled)
    for start in range(0, len(ordered), SCALE_CHUNK):
        part = set(ordered[start:start + SCALE_CHUNK])
        await store.load_more(World(
            orgs=list(world.orgs), users=world.users, person_nodes=world.person_nodes,
            records={k: world.records[k] for k in part}, edges=[e for e in world.edges if e.src in part],
            grants=[g for g in world.grants if g.get("record") in part],
        ))
    # The planner's statistics, once the whole world is in (a store with a planner to inform names ``analyze``).
    if (analyze := getattr(store, "analyze", None)) is not None:
        await analyze()


async def check_broad_prefix_at_scale(store: Store, sizes: list[int], *, rounds: int = 10, hidden_decides: bool = False) -> list[dict]:
    """Bench on a real store: at each size, the broad prefix "person" (every one of the 200 people), a rare
    name, the hidden-only person and no match, through the route; each answer checked, then the median and worst of
    ``rounds`` calls. The broad prefix must answer (never the 503) and lists the first 20 people by name.
    ``hidden_decides``: Hidden Heavy's unreadable records sit in an app the reader reaches, and the lookup must decide that person as nobody,
    every round, inside the deadline, at the sizes of the bench. ``probe_any_readable`` walks a ref with no candidate count or scan cap
    (PostgreSQL's person any-order and by-key scans return ``capped=False``), so a 503 there is only the deadline, which is the slow statement this
    bench exists to catch. The cost of deciding is the person's edges (the by-key read sorts their ids, one each) plus one record read per edge whose record fails the
    filters (each a primary-key read, so not bounded by the window): about 0.4 s at 20,000 records,
    0.9 s at 50,000, and 1.7 s at 100,000, where it nears the deadline. Without the flag (the other stores, whose cost for that is not yet bounded)
    the person may fail closed (503) or answer nobody.
    """
    from app.modules.retrieval.people_lookup import DEADLINE_SECONDS

    out = []
    for size in sizes:
        world = scale_world(size)
        started = time.monotonic()
        await _load_in_chunks(store, world)
        seeded = time.monotonic() - started
        row: dict = {"records": size, "seed_s": round(seeded, 1)}
        try:
            for label, q, want in (("broad prefix", "person", 20), ("rare name", "person 7", 1),
                                   ("hidden-only", "hidden heavy", 0), ("no match", "zebedee", 0)):
                got = await lookup(store, world, ORG_A, ARJUN, q, AUTHOR)
                decided = label != "hidden-only" or hidden_decides
                if not decided and got == 503:
                    # A store that does not decide hidden-only (``hidden_decides`` off) may fail closed on a person's unreadable records: the
                    # lookup fails closed (the generic 503), never "no one" from a part. Recorded, not a pass.
                    row["hidden-only answer"] = 503
                else:
                    assert isinstance(got, list) and len(got) == want, (size, q, got)
                times = []
                for _ in range(rounds):
                    t = time.monotonic()
                    again = await lookup(store, world, ORG_A, ARJUN, q, AUTHOR)
                    times.append((time.monotonic() - t) * 1000)
                    # Every round answers as the first did. Where the answer is not required to be decided, hidden-only may answer 503
                    # (past the scan cap, or a deadline) or nobody, whichever round.
                    ok = again == got if decided else again in ([], 503)
                    assert ok, (size, q, "a later round answered differently", again)
                row[label] = {"p50_ms": round(statistics.median(times), 1), "max_ms": round(max(times), 1)}
                if decided:
                    assert statistics.median(times) < 0.5 * DEADLINE_SECONDS * 1000 and max(times) < DEADLINE_SECONDS * 1000, (
                        size, q, f"rounds took {row[label]} against a {DEADLINE_SECONDS} s deadline")
        finally:
            await store.clear(world)
        print(f"people lookup scale {row}")
        out.append(row)
    return out


# ---- the people merge, as an asker sees it -----------------------------------------------------------------------------

TWYLA_JIRA, TWYLA_CONF = "p-twyla-jira", "p-twyla-conf"
TWIN_SEEN, TWIN_HIDDEN = "TW1", "TW2"
TWYLA, OUTSIDE = "Twyla Wren", "twyla@outside.test"
MEMBER = "pritam@acme.test"


def _twin_world(email: str | None, *, hidden_author: str | None = "conf") -> World:
    """``lookup_world`` plus one Atlassian Cloud account on two records: TW1, which Arjun alone reads, and TW2, which nobody
    reads. With ``email`` the account's two nodes from before the merge: Jira hid the address (TW1's author), Confluence
    showed it (TW2's). ``hidden_author`` "member": TW2 names the member himself; None: TW2 does not exist."""
    world = lookup_world()
    for rid in (TWIN_SEEN, *((TWIN_HIDDEN,) if hidden_author else ())):
        world.records[rid] = _rec(rid, ORG_A, "FILE", 9100, 9100)
    world.grants.append({"kind": "user", "user": ARJUN, "record": TWIN_SEEN})
    if email is not None:
        world.person_nodes[TWYLA_JIRA] = {**_user(TWYLA_JIRA, ORG_A, None), "name": TWYLA}
        world.edges.append(Edge("records", TWIN_SEEN, "person", TWYLA_JIRA, "AUTHORED_BY"))
        if hidden_author != "member":
            world.person_nodes[TWYLA_CONF] = {**_user(TWYLA_CONF, ORG_A, email), "name": TWYLA}
        if hidden_author:
            world.edges.append(Edge("records", TWIN_HIDDEN, *(
                ("users", PRITAM) if hidden_author == "member" else ("person", TWYLA_CONF)), "AUTHORED_BY"))
    return world


async def _load_twin(store: Store, world: World) -> tuple[str, str]:
    """The world, its Jira and Confluence Cloud apps, and the source keys its two nodes had before the merge."""
    await _load(store, world)
    org, provider = store.org(ORG_A), store.provider
    jira, conf = f"{org}-jira-cloud", f"{org}-confluence-cloud"
    await provider.batch_upsert_nodes([
        {"_key": a, "orgId": org, "name": t, "type": t, "appGroup": "Atlassian", "scope": "team", "isActive": True,
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for a, t in ((jira, "Jira"), (conf, "Confluence"))], "apps")
    await provider.batch_create_edges([
        {"from_id": org, "from_collection": "organizations", "to_id": a, "to_collection": "apps", "createdAtTimestamp": 1}
        for a in (jira, conf)], "orgAppRelation")
    nodes = [{"_key": k, "orgId": org, "fullName": TWYLA, "sourceKey": f"{cid}:acc-tw", "createdAtTimestamp": at, "updatedAtTimestamp": at,
              **({"email": world.person_nodes[k]["email"]} if world.person_nodes[k]["email"] else {})}
             for k, cid, at in ((TWYLA_JIRA, jira, 1), (TWYLA_CONF, conf, 5)) if k in world.person_nodes]
    if nodes:
        await provider.batch_upsert_nodes(nodes, "person")
    return jira, conf


async def _drop_twin(store: Store) -> None:
    """What the world's own cleanup does not know: the apps, and a person the resolver made."""
    org, provider = store.org(ORG_A), store.provider
    made = [p["id"] for p in await provider.get_people_by_source_keys(org, ["atlassian-cloud:acc-tw"]) if p["id"] not in (TWYLA_JIRA, TWYLA_CONF)]
    if made:
        await provider.delete_nodes_and_edges(made, "person")
    await provider.delete_nodes_and_edges([f"{org}-jira-cloud", f"{org}-confluence-cloud"], "apps")


async def _fold(store: Store) -> object:
    from app.connectors.core.base.data_processor import people_merge_job as job
    from app.connectors.core.interfaces.connector.identity import ATLASSIAN_CLOUD

    with patch.object(job, "MERGE_DELETE_GRACE_S", 0):
        return await job.merge_namespace_people(store.provider, store.org(ORG_A), ATLASSIAN_CLOUD)


async def _listed(store: Store, world: World) -> dict[str, dict[str, dict]]:
    """asker -> {person id: entry}: whom ``GET /search/people`` lists for each member of the org."""
    out: dict[str, dict[str, dict]] = {}
    for asker in sorted(u for u, d in world.users.items() if d["org"] == ORG_A and u != LEFT):
        for q in ("twy", "pri", "pritam"):
            got = await lookup(store, world, ORG_A, asker, q, AUTHOR)
            assert isinstance(got, list), (asker, q, got)
            out.setdefault(asker, {}).update({p["id"]: p for p in got})
    return out


async def check_a_people_merge_with_an_outsiders_email(store: Store, logged: Callable[[], str]) -> None:
    """The address belongs to no member: each asker's people after the merge are among those before, the survivor standing
    for the folded node, and the address is in no answer and no log line."""
    world = _twin_world(OUTSIDE)
    try:
        await _load_twin(store, world)
        before = await _listed(store, world)
        assert [a for a, people in before.items() if TWYLA_JIRA in people] == [ARJUN]
        run = await _fold(store)
        assert (run.folded, run.deleted) == (1, 1), run
        after = await _listed(store, world)
        assert TWYLA_CONF in after[ARJUN]
        for asker, people in after.items():
            assert set(people) <= {TWYLA_CONF if p == TWYLA_JIRA else p for p in before[asker]}, asker
        assert OUTSIDE not in f"{before}{after}{logged()}"
    finally:
        await _drop_twin(store)


async def check_a_people_merge_with_a_members_email(store: Store) -> None:
    """The address is a member's, Pritam's: a reader of a record that named the folded node sees the survivor in its place,
    by the name the source gave. Pritam is not listed for it: a member is listed when a readable record links to the
    member's own node. Nobody else's list changes."""
    world = _twin_world(MEMBER)
    try:
        await _load_twin(store, world)
        before = await _listed(store, world)
        assert [a for a, people in before.items() if TWYLA_JIRA in people] == [ARJUN]
        assert PRITAM not in before[ARJUN]
        run = await _fold(store)
        assert (run.folded, run.deleted) == (1, 1), run
        after = await _listed(store, world)
        for asker, people in after.items():
            assert set(people) - set(before[asker]) == ({TWYLA_CONF} if asker == ARJUN else set()), asker
            assert set(before[asker]) - set(people) == ({TWYLA_JIRA} if asker == ARJUN else set()), asker
        assert after[ARJUN][TWYLA_CONF] == {"id": TWYLA_CONF, "name": TWYLA, "isCurrentUser": False, "linked": True}
    finally:
        await _drop_twin(store)


async def check_an_unreadable_record_changes_no_answer_after_a_people_merge(store: Store) -> None:
    """The merged graph with TW2, which nobody reads, and without it: every asker's answers are the same."""
    answers = []
    for hidden in ("conf", None):
        world = _twin_world(MEMBER, hidden_author=hidden)
        try:
            await _load_twin(store, world)
            assert (await _fold(store)).folded == 1
            answers.append(await _listed(store, world))
        finally:
            await _drop_twin(store)
            await store.clear(world)
    assert TWYLA_CONF in answers[0][ARJUN]
    assert PRITAM not in answers[0][ARJUN]
    assert answers[0] == answers[1]


async def check_a_people_merge_equals_a_fresh_install(store: Store, *, joined_first: bool) -> None:
    """The same sightings, Confluence's first, written by the resolver of this build with no merge, against the nodes of
    an older build plus the merge: every asker sees the same people, so the merge shows nothing the resolver does not.
    ``joined_first``: Pritam was a member when Confluence showed his address, so its record names him, not a person node."""
    from app.config.constants.arangodb import Connectors, OriginTypes
    from app.connectors.core.base.data_processor.record_people import link_record_people
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.models.entities import RecordType, SourcePerson, WebpageRecord

    class _NotYetAMember:
        """The store as it was before Pritam joined."""

        def __init__(self, tx: object) -> None:
            self._tx = tx

        def __getattr__(self, name: str) -> object:
            return getattr(self._tx, name)

        async def get_users_by_emails(self, *_: object, **__: object) -> dict:
            return {}

    def seen(answer: dict[str, dict[str, dict]]) -> dict[str, list[tuple]]:
        return {a: sorted((p["name"], p["isCurrentUser"], p["linked"]) for p in people.values()) for a, people in answer.items()}

    world = _twin_world(MEMBER, hidden_author="member" if joined_first else "conf")
    try:
        await _load_twin(store, world)
        run = await _fold(store)
        assert (run.folded, run.rekeyed) == ((0, 1) if joined_first else (1, 1)), run
        merged = seen(await _listed(store, world))
    finally:
        await _drop_twin(store)
        await store.clear(world)
    world = _twin_world(None)
    try:
        jira, conf = await _load_twin(store, world)
        org = store.org(ORG_A)
        for rid, kind, cid, email in ((TWIN_HIDDEN, Connectors.CONFLUENCE, conf, MEMBER), (TWIN_SEEN, Connectors.JIRA, jira, None)):
            record = WebpageRecord(
                id=rid, org_id=org, external_record_id=rid, record_name=rid, origin=OriginTypes.CONNECTOR.value,
                connector_name=kind, connector_id=cid, version=1, record_type=RecordType.CONFLUENCE_PAGE,
                source_created_at=1000, source_updated_at=1000,
                authored_by=SourcePerson(source_id="acc-tw", email=email, display_name=TWYLA))
            async with GraphDataStore(_LOG, store.provider).transaction() as tx:
                assert await link_record_people(record, tx if joined_first else _NotYetAMember(tx), _LOG) == 1
        nodes = await store.provider.get_people_by_source_keys(org, ["atlassian-cloud:acc-tw"])
        assert [p["email"] for p in nodes] == [None if joined_first else MEMBER]
        fresh = seen(await _listed(store, world))
    finally:
        await _drop_twin(store)
    assert fresh == merged
    names = {name for name, _, _ in fresh[ARJUN]}
    assert TWYLA in names and NAMES[PRITAM] not in names, fresh[ARJUN]



async def check_an_empty_name_tells_nothing_of_records_it_may_not(store: Store, *, worlds: int = 2) -> None:
    """An empty name lists the caller, then the authors (or editors) of their newest records. For every user of a generated world each of those people is
    linked to a record that user can read, and the whole answer, names and order, stays when every record they cannot read is taken out of the world."""
    listed = 0
    for seed in range(FIRST_SEED, FIRST_SEED + worlds):
        world = _named(generated_world(seed), seed)
        answers: dict[tuple[str, tuple[str, ...]], list[dict]] = {}
        await store.load(world)
        try:
            for user in sorted(world.users):
                org = world.users[user]["org"]
                for roles in (AUTHOR, EDITOR):
                    got = await lookup(store, world, org, user, "", roles)
                    assert isinstance(got, list) and got[0]["isCurrentUser"], (seed, user, got)
                    others = got[1:]
                    assert set(_ids(others)) <= readable_people(world, org, user, roles), (seed, user, roles, others)
                    listed += len(others)
                    answers[(user, roles)] = got
        finally:
            await store.clear(world)
        for user in sorted(world.users):
            org = world.users[user]["org"]
            pruned = _prune(world, org, user)
            await store.load(pruned)
            try:
                for roles in (AUTHOR, EDITOR):
                    assert await lookup(store, pruned, org, user, "", roles) == answers[(user, roles)], (seed, user, roles)
            finally:
                await store.clear(pruned)
    assert listed > 0, "the worlds list no one: the comparison says nothing"

async def check_recent_keys_equal_a_plain_reading(provider: Any, org: str, *, seed: int = 8, records: int = 160, asks: int = 60) -> None:  # noqa: ANN401
    """``get_recent_record_keys`` over random records, connectors, selections and page sizes answers what the interface says in words, read here
    off the seeded records: the live ones of the asked connectors that are indexed or keep an indexed copy and lie in every scope, newest first (the
    source's time, else the update's), then by id, each on exactly one page. Dates tie often, so page edges fall inside a millisecond."""
    from app.config.constants.arangodb import (
        CollectionNames,
        Connectors,
        OriginTypes,
        ProgressStatus,
    )
    from app.models.entities import FileRecord, RecordType

    rng = random.Random(seed)
    run = uuid.uuid4().hex[:6]
    apps, groups = [f"{org}-{run}-app{i}" for i in range(3)], [f"{org}-{run}-g{i}" for i in range(4)]
    statuses = [s.value for s in ProgressStatus]
    docs, member_of = [], {}
    for i in range(records):
        key = f"{org}-{run}-{rng.randrange(16**6):06x}-{i}"
        doc = FileRecord(id=key, org_id=org, record_name=f"file {i}", record_type=RecordType.FILE, external_record_id=key, version=1, origin=OriginTypes.CONNECTOR,
                         connector_name=Connectors.GOOGLE_DRIVE, connector_id=rng.choice(apps), is_file=True).to_arango_base_record()
        doc.update(id=key, isDeleted=rng.random() < 0.1, updatedAtTimestamp=50_000 + rng.randrange(6),
                   indexingStatus=rng.choice(statuses) if rng.random() < 0.6 else ProgressStatus.COMPLETED.value)
        for name, value in (("sourceLastModifiedTimestamp", rng.choice([None, *range(50_000, 50_006)])), ("hasIndexedCopy", rng.choice([None, True, False]))):
            doc.pop(name, None)
            if value is not None:
                doc[name] = value
        docs.append(doc)
        member_of[key] = set(rng.sample(groups, rng.randrange(3)))
    await provider.batch_upsert_nodes([
        {"id": g, "orgId": org, "groupName": g, "groupType": "DRIVE", "connectorName": Connectors.GOOGLE_DRIVE.value, "connectorId": apps[0], "externalGroupId": g, "createdAtTimestamp": 1}
        for g in groups], CollectionNames.RECORD_GROUPS.value)
    await provider.batch_upsert_nodes(docs, CollectionNames.RECORDS.value)
    await provider.batch_create_edges([
        {"from_id": k, "from_collection": CollectionNames.RECORDS.value, "to_id": g, "to_collection": CollectionNames.RECORD_GROUPS.value, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        for k, of in member_of.items() for g in of], CollectionNames.BELONGS_TO.value)

    def plain(asked: list[str], within: list[dict[str, list[str]]] | None) -> list[tuple[int, str]]:
        def held(d: dict[str, Any]) -> bool:
            return all(d["connectorId"] in s["apps"] or d["id"] in s["records"] or member_of[d["id"]] & set(s["groups"]) for s in within or [])
        found = [d for d in docs if d["connectorId"] in asked and not d["isDeleted"] and (d["indexingStatus"] == "COMPLETED" or d.get("hasIndexedCopy") is True)
                 and within != [] and held(d)]
        return sorted((-d.get("sourceLastModifiedTimestamp", d["updatedAtTimestamp"]), d["id"]) for d in found)

    def scope() -> dict[str, list[str]]:
        return {"apps": rng.sample(apps, rng.choice([0, 0, 1])), "groups": rng.sample(groups, rng.randrange(3)),
                "records": [d["id"] for d in rng.sample(docs, rng.choice([0, 5, 40]))]}

    try:
        seen = 0
        for _ in range(asks):
            asked, size = rng.sample(apps, rng.randrange(1, 4)), rng.choice([1, 3, 10, 50, 500])
            within = rng.choice([None, None, [scope()], [scope(), scope()], []])
            got, after = [], None
            while True:
                page = await provider.get_recent_record_keys(org, connector_ids=asked, limit=size, after=after, within=within)
                got += page
                if len(page) < size:
                    break
                after = (page[-1].sort_ts, page[-1].id)
            assert [(-k.sort_ts, k.id) for k in got] == plain(asked, within), (asked, within, size)
            seen += len(got)
        assert seen > records, "the asks found too little to say anything"
    finally:
        await provider.delete_nodes_and_edges([d["id"] for d in docs], CollectionNames.RECORDS.value)
        await provider.delete_nodes_and_edges(groups, CollectionNames.RECORD_GROUPS.value)
