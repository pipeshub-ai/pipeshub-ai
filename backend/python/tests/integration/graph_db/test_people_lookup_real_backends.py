"""Against real servers: ``GET /search/people`` lists only people linked to a record the caller can read, on Neo4j 5.26
and ArangoDB 3.12, through the route with the product's own entity access context and bounded people lookup.

The cases are in ``people_lookup_support``; the PostgreSQL provider runs them in ``postgres/test_people_lookup.py``.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_people_lookup_real_backends.py -m integration
"""
from __future__ import annotations

import json
import logging
import os
from typing import TYPE_CHECKING

import pytest

from app.modules.retrieval import people_lookup
from app.modules.retrieval.people_lookup import (
    lookup_readable_people,
    lookup_recent_people,
)
from tests.integration.graph_db import people_lookup_support as cases
from tests.integration.graph_db import (
    test_record_query_real_backends as record_query_world,
)
from tests.integration.graph_db.test_people_filter_real_backends import (
    _clear_arango,
    _clear_neo4j,
    _open_arango,
    _open_neo4j,
)
from tests.integration.graph_db.test_record_query_real_backends import (
    FOREIGN_PEOPLE,
    Graph,
    _context,
)
from tests.unit.modules.retrieval.people_oracle import seed_into

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from tests.unit.modules.retrieval.people_world import World

# The graph_fixed_keys files seed fixed node keys into one shared Neo4j and ArangoDB, so two xdist workers would
# overwrite each other's world. One group keeps them on one worker under `--dist loadgroup` (CI runs them serially).
pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), pytest.mark.xdist_group("graph_fixed_keys")]


@pytest.fixture(params=["neo4j", "arango"])
async def seeded(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Graph]:
    """The record-query world on the two stores of this file (PostgreSQL: ``postgres/test_people_lookup.py``)."""
    async with record_query_world.seeded_graph(request.param, monkeypatch) as g:
        yield g


class Store:
    def __init__(self, provider: Neo4jProvider | ArangoHTTPProvider, clear: Callable[[World], Awaitable[None]]) -> None:
        self.provider, self._clear = provider, clear
        self.loaded: list[World] = []

    async def load(self, world: World) -> None:
        await self._clear(world)
        await seed_into(self.provider, world)
        await cases.write_names(self.provider, world)
        self.loaded.append(world)

    async def clear(self, world: World) -> None:
        await self._clear(world)

    async def load_more(self, world: World) -> None:
        """More of a world already loaded, without clearing it."""
        await seed_into(self.provider, world)

    async def deactivate(self, world: World, user: str) -> None:
        await cases.deactivate(self.provider, world, user)

    async def _run(self, cypher: str, aql: str, params: dict) -> None:
        if hasattr(self.provider, "http_client"):
            await self.provider.http_client.execute_aql(aql, params)
        else:
            await self.provider.client.execute_query(cypher, params)

    async def remove_node_only(self, org: str, key: str, collection: str) -> None:
        """Remove one document and leave its edges, as a store that does not cascade does (Neo4j detaches them)."""
        await self._run("MATCH (n:User {id: $k}) DETACH DELETE n", f"REMOVE @k IN {collection}", {"k": key})

    async def add_user_node(self, org: str, key: str, email: str, name: str) -> None:
        first, _, last = name.partition(" ")
        await self._run(
            "CREATE (n:User {id: $k, orgId: $org, email: $e, fullName: $n, firstName: $f, lastName: $l})",
            "INSERT {_key: @k, orgId: @org, email: @e, fullName: @n, firstName: @f, lastName: @l} INTO users",
            {"k": key, "org": org, "e": email, "n": name, "f": first, "l": last},
        )

    async def add_stray_membership(self, org: str, user: str) -> None:
        await self._run(
            "MATCH (u:User {id: $u}), (o:Organization {id: $o}) CREATE (u)-[:BELONGS_TO {entityType: 'ORGANIZATION'}]->(o)",
            "INSERT {_from: CONCAT('users/', @u), _to: CONCAT('organizations/', @o), entityType: 'ORGANIZATION'} INTO belongsTo",
            {"u": user, "o": org},
        )

    def org(self, org: str) -> str:
        return org


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Store]:
    if request.param == "neo4j":
        provider = await _open_neo4j(monkeypatch)
        clear = lambda w: _clear_neo4j(provider, w)  # noqa: E731
    else:
        provider = await _open_arango()
        clear = lambda w: _clear_arango(provider, w)  # noqa: E731
    opened = Store(provider, clear)
    try:
        yield opened
    finally:
        for world in opened.loaded:
            await clear(world)
        await provider.disconnect()


async def test_prefix_returns_only_readable_people(store: Store) -> None:
    await cases.check_prefix_returns_only_readable_people(store)


async def test_members_listed_after_linked_people(store: Store) -> None:
    await cases.check_members_listed_after_linked_people(store)


async def test_member_whose_node_is_gone(store: Store) -> None:
    await cases.check_member_whose_node_is_gone(store)


async def test_other_orgs_dangling_member(store: Store) -> None:
    await cases.check_other_orgs_dangling_member(store)


async def test_reused_key_of_a_dangling_member(store: Store) -> None:
    await cases.check_reused_key_of_a_dangling_member(store)


async def test_stray_membership_edge_from_another_org(store: Store) -> None:
    await cases.check_stray_membership_edge_from_another_org(store)


async def test_outsider_only_for_readers_of_p2(store: Store) -> None:
    await cases.check_outsider_only_for_readers_of_p2(store)


async def test_other_org_and_same_email_never_listed(store: Store) -> None:
    await cases.check_other_org_and_same_email_never_listed(store)


async def test_unreadable_only_person_listed_nowhere(store: Store) -> None:
    await cases.check_unreadable_only_person_listed_nowhere(store)


async def test_removed_member_stays_listed_to_readers(store: Store) -> None:
    await cases.check_removed_member(store)


async def test_injection_chars_in_q_are_literal(store: Store) -> None:
    await cases.check_injection_chars_in_q_are_literal(store)


async def test_no_match_unreadable_and_other_org_alike(store: Store) -> None:
    await cases.check_no_match_unreadable_and_other_org_alike(store)



async def test_no_cap_exact_hit_or_namesake_decides(store: Store) -> None:
    await cases.check_no_cap_exact_hit_or_namesake_decides(store)


async def test_agent_scope(store: Store) -> None:
    await cases.check_agent_scope(store)

async def test_unindexed_record_author_offered(store: Store) -> None:
    """A person whose only readable record is not indexed is offered, as the Author filter finds it."""
    await cases.check_unindexed_record_author_offered(store)


async def test_connector_ids_narrow(store: Store) -> None:
    await cases.check_connector_ids_narrow(store)


async def test_matching_parity_with_the_lookup_it_replaces(store: Store) -> None:
    """Exact before prefix, word and email-prefix matching, email widening and caller-first order unchanged."""
    await cases.check_matching_parity(store)


async def test_any_order_probe_decides_as_the_ordered_one(store: Store) -> None:
    """The existence probe's answer equals the newest-first walk's; its window reads no more than its size."""
    await cases.check_any_order_probe_decides_as_the_ordered_one(store)


async def test_by_key_walk_and_email_pages(store: Store) -> None:
    """A by-key window resumes after the last id of the one before, never capped; the email read pages by keyset."""
    await cases.check_by_key_walk_and_email_pages(store)


async def test_a_time_range_holds_every_window(store: Store) -> None:
    """The turn's dates bound the candidates before the cap, window and offset in every mode; other orgs stay out."""
    await cases.check_time_range_holds_every_window(store)


async def test_three_copies_order(store: Store) -> None:
    """R3-1: an unreadable copy that the scope order meets first never decides which person stands for the content."""
    await cases.check_three_copies_order(store)


@pytest.mark.slow
@pytest.mark.timeout(3600)  # 200 worlds nightly
async def test_generated_worlds(store: Store) -> None:
    await cases.check_generated_worlds(store)


@pytest.mark.stress
@pytest.mark.timeout(7200)
async def test_broad_prefix_at_scale(store: Store) -> None:
    """Bench (stress-nightly; PEOPLE_SCALE_SIZES sets the sizes, default 2,000 and 20,000 records)."""
    sizes = [int(n) for n in (os.environ.get("PEOPLE_SCALE_SIZES") or "2000 20000").split()]
    await cases.check_broad_prefix_at_scale(store, sizes)


# ---- the empty-name list (PPL-RECENT) over the record-query world: its records hold readable and unreadable ones --------
_RECENT_ROLES = ("assignee",)


def _caller_nodes(g: Graph) -> list[tuple[str, str]]:
    return [("users", g.nid("ann")), ("users", g.nid("ann2"))]


async def _recent(g: Graph, limit: int = 20) -> list[dict]:
    return await lookup_recent_people(
        g.graph, _context(g), roles=_RECENT_ROLES, limit=limit, caller_nodes=_caller_nodes(g),
        caller={"id": g.nid("ann"), "name": "Ann", "isCurrentUser": True},
    )


async def test_the_candidate_scan_holds_records_the_caller_cannot_read(seeded: Graph) -> None:
    """The scan is an org and app window, not an access decision (R1): the bound must count admitted records only."""
    g = seeded
    found = await g.graph.get_record_query_candidates(g.org, connector_ids=g.connector_ids, pushdown={}, scan_cap=500)
    keys = [k.id for k in found.keys]
    admitted = set((await g.graph.check_access(g.nid("ann"), g.org, node_ids=keys)).node_ids)
    hidden = [k for k in keys if k not in admitted]
    assert g.rid("t2") in hidden and g.rid("d2") in hidden, hidden
    assert all(k.startswith(g.org) for k in keys)


async def test_recent_authors_list_this_orgs_readable_people_each_found_by_email(seeded: Graph) -> None:
    """R2: only this org's people; each one is found by typing the exact email in the same context."""
    g = seeded
    got = await _recent(g)
    assert got[0]["isCurrentUser"]
    others = [p["id"] for p in got[1:]]
    assert not any(p.endswith(tuple(f"-n-{f}" for f in FOREIGN_PEOPLE)) for p in others), others
    assert others == [g.nid("bob")], others
    typed = await lookup_readable_people(g.graph, _context(g), q=g.email("bob"), roles=_RECENT_ROLES, limit=20,
                                         caller_nodes=_caller_nodes(g))
    assert [t["id"] for t in typed] == [g.nid("bob")]


@pytest.mark.parametrize("window", [1, 2, 3, 4, 500])
async def test_an_unreadable_record_never_takes_a_place_in_the_window(
    seeded: Graph, monkeypatch: pytest.MonkeyPatch, window: int,
) -> None:
    """R3: newest live records are t4 (readable), t2 (unreadable), t1, t3 (Bob's). Whatever the bound, the answer is
    that of the same bound over the readable records alone: Bob is listed once three readable records are read, never
    dropped by the unreadable t2 in between."""
    g = seeded
    monkeypatch.setattr(people_lookup, "RECENT_RECORD_SCAN", window)
    got = [p["id"] for p in await _recent(g)]
    assert (g.nid("bob") in got) == (window >= 3), (window, got)


async def _drop_source_time(g: Graph, names: list[str]) -> None:
    """Records stored with no ``sourceLastModifiedTimestamp``: they sort by ``updatedAtTimestamp``."""
    await _set_props(g, [g.rid(n) for n in names], {"sourceLastModifiedTimestamp": None})


async def _recent_or_503(g: Graph) -> list[str] | str:
    from app.core.org_context import OrgContext, bind

    with bind(OrgContext(g.org, "u-ann", "user", "jwt", "req-recent")):
        try:
            return [p["id"] for p in await _recent(g)]
        except people_lookup.PeopleLookupUndecided:
            return "503"


@pytest.mark.parametrize("page", [1, 2, 3])
async def test_hidden_records_without_a_source_time_never_change_the_answer(
    seeded: Graph, monkeypatch: pytest.MonkeyPatch, page: int,
) -> None:
    """t2 and d2 are records Ann cannot read. Whether they carry a source time, and however small the page, the answer
    is the same and never an error: undated records sort by their updated time and no read can come back capped."""
    g = seeded
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", page)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", page)
    before = await _recent_or_503(g)
    assert before != "503", before
    await _drop_source_time(g, ["t2", "d2"])
    assert await _recent_or_503(g) == before


async def test_readable_records_that_share_a_millisecond_or_have_no_source_time_are_paged(
    seeded: Graph, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """d1 and f1 are readable and share 20000 ms; dropping t3's time leaves it dated by its update time. Pages of one
    record give the answer pages of the default size give."""
    g = seeded
    await _drop_source_time(g, ["t3", "u1"])
    whole = await _recent_or_503(g)
    assert whole != "503"
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", 1)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", 1)
    assert await _recent_or_503(g) == whole


async def test_the_recent_keys_pages_never_skip_or_repeat_a_record(seeded: Graph) -> None:
    """The keyset ``(sort_ts, id)`` on the real store: pages of two concatenate to the one big page, every id once, in
    the newest-first order, with d1 and f1 (one millisecond) and an undated record in it."""
    g = seeded
    await _drop_source_time(g, ["t5"])
    apps = g.connector_ids
    big = await g.graph.get_recent_record_keys(g.org, connector_ids=apps, limit=500)
    assert [k.id for k in big] == [k.id for k in sorted(big, key=lambda k: (-k.sort_ts, k.id))]
    paged, after = [], None
    while True:
        page = await g.graph.get_recent_record_keys(g.org, connector_ids=apps, limit=2, after=after)
        paged += page
        if len(page) < 2:
            break
        after = (page[-1].sort_ts, page[-1].id)
    assert [(k.id, k.sort_ts) for k in paged] == [(k.id, k.sort_ts) for k in big]
    assert len({k.id for k in big}) == len(big) and g.rid("t2") in {k.id for k in big}
    assert all(k.id.startswith(g.org) for k in big)


async def _set_props(g: Graph, ids: list[str], props: dict[str, int | None]) -> None:
    """Set (value) or remove (None) numeric record properties on any store."""
    from app.config.constants.arangodb import CollectionNames
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from tests.integration.graph_db.postgres.pg_support import OrgBound

    if isinstance(g.graph, OrgBound):
        kept, gone = {k: v for k, v in props.items() if v is not None}, [k for k, v in props.items() if v is None]
        await g.graph._q(lambda tx: tx.execute(
            "UPDATE graph.nodes SET doc = (doc || $3::jsonb) - $4::text[] WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])",
            g.org, ids, json.dumps(kept), gone), None, write=True)
    elif isinstance(g.graph, Neo4jProvider):
        sets = ", ".join(f"r.{k} = ${k}" for k, v in props.items() if v is not None)
        removes = ", ".join(f"r.{k}" for k, v in props.items() if v is None)
        query = "UNWIND $ids AS i MATCH (r:Record {id: i})" + (f" SET {sets}" if sets else "") + (
            f" REMOVE {removes}" if removes else "")
        await g.graph.client.execute_query(
            query, parameters={"ids": ids, **{k: v for k, v in props.items() if v is not None}})
    else:
        await g.graph.http_client.execute_aql(
            f"FOR i IN @ids UPDATE {{_key: i}} WITH @p IN {CollectionNames.RECORDS.value} OPTIONS {{keepNull: false}}",
            {"ids": ids, "p": props})


async def _read_pages(g: Graph, size: int, between=None) -> list:
    """Every keyset page of the org's records until a short page; ``between(page_no)`` runs between pages."""
    out: list = []
    after: tuple[int, str] | None = None
    page_no = 0
    while True:
        keys = await g.graph.get_recent_record_keys(g.org, connector_ids=g.connector_ids, limit=size, after=after)
        page_no += 1
        out.extend(keys)
        if len(keys) < size:
            return out
        if between is not None:
            await between(page_no)
        after = (keys[-1].sort_ts, keys[-1].id)


@pytest.mark.parametrize("size", [1, 2, 3, 7])
async def test_pages_neither_skip_nor_repeat_with_ties_and_undated(seeded: Graph, size: int) -> None:
    """Ties (a three-way one beside d1/f1) and undated records that sort by their updated time: no record is skipped or
    repeated at any page edge, and the order is newest first then id."""
    g = seeded
    await _set_props(g, [g.rid("u1"), g.rid("u2"), g.rid("u3")], {"sourceLastModifiedTimestamp": 36_000})
    await _set_props(g, [g.rid("t5"), g.rid("t3")], {"sourceLastModifiedTimestamp": None, "updatedAtTimestamp": 45_000})
    whole = await _read_pages(g, 10_000)
    paged = await _read_pages(g, size)
    ids = [k.id for k in paged]
    assert len(ids) == len(set(ids))
    assert set(ids) == {k.id for k in whole}
    assert [(-k.sort_ts, k.id) for k in paged] == sorted((-k.sort_ts, k.id) for k in paged)
    stamp = {k.id: k.sort_ts for k in paged}
    assert stamp[g.rid("t5")] == 45_000 and stamp[g.rid("t3")] == 45_000


async def test_records_that_move_between_pages_leave_the_others_read_once(seeded: Graph) -> None:
    """One record read already moves older and one unread record moves newer between two pages: every record that did
    not change is read exactly once; the lookup dedupes the moved one by id."""
    g = seeded
    order = [k.id for k in await _read_pages(g, 10_000)]
    assert len(order) >= 6
    first, last = order[0], order[-1]

    async def between(page_no: int) -> None:
        if page_no == 1:
            await _set_props(g, [first], {"sourceLastModifiedTimestamp": 1})
            await _set_props(g, [last], {"sourceLastModifiedTimestamp": 10**13})

    ids = [k.id for k in await _read_pages(g, 2, between)]
    for rid in set(order) - {first, last}:
        assert ids.count(rid) == 1
    assert ids.count(first) <= 2 and ids.count(last) <= 1


async def test_other_org_and_deleted_records_are_never_paged(seeded: Graph) -> None:
    g = seeded
    ids = {k.id for k in await _read_pages(g, 2)}
    assert not ids & {g.rid("foreign"), g.rid("deleted"), g.rid("placeholder")}
    assert all(i.startswith(g.org) for i in ids)


async def test_an_empty_name_tells_nothing_of_records_it_may_not(store: Store) -> None:
    await cases.check_an_empty_name_tells_nothing_of_records_it_may_not(store)


async def test_recent_keys_equal_a_plain_reading(store: Store) -> None:
    await cases.check_recent_keys_equal_a_plain_reading(store.provider, "org-recent-keys")


async def test_a_people_merge_with_an_outsiders_email_adds_no_one(store: Store, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        # The Neo4j driver's own debug lines hold every parameter it sends, the seed's too.
        await cases.check_a_people_merge_with_an_outsiders_email(
            store, lambda: "".join(f"{r.getMessage()}{r.__dict__}" for r in caplog.records if not r.name.startswith("neo4j")))


async def test_a_people_merge_with_a_members_email_shows_the_account_and_not_that_member(store: Store) -> None:
    await cases.check_a_people_merge_with_a_members_email(store)


async def test_an_unreadable_record_changes_no_answer_after_a_people_merge(store: Store) -> None:
    await cases.check_an_unreadable_record_changes_no_answer_after_a_people_merge(store)


@pytest.mark.parametrize("joined_first", [False, True], ids=["seen-before-joining", "already-a-member"])
async def test_a_people_merge_shows_what_a_fresh_install_shows(store: Store, joined_first: bool) -> None:
    await cases.check_a_people_merge_equals_a_fresh_install(store, joined_first=joined_first)
