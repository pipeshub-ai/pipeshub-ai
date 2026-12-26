"""The Knowledge listing's Author filter and Author options on a real Neo4j and a real ArangoDB (cases in
``kh_author_support``; PostgreSQL in ``postgres/test_kh_author_filter.py``).

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db import kh_author_support as cases
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

# The graph_fixed_keys files seed fixed node keys into one shared Neo4j and ArangoDB, so two xdist workers would
# overwrite each other's world. One group keeps them on one worker under `--dist loadgroup` (CI runs them serially).
pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.xdist_group("graph_fixed_keys")]

ARANGO_DB = "kh_author_filter_it"


async def _clear(kit: cases.Kit) -> None:
    g = kit.provider
    if isinstance(g, Neo4jProvider):
        await g.client.execute_query("MATCH (n) WHERE n.orgId IN $orgs OR n.id IN $orgs DETACH DELETE n",
                                     parameters={"orgs": [kit.org_a, kit.org_b]})
        return
    ids = [*kit.all_ids(), kit.org_a, kit.org_b]
    for edges in (CollectionNames.PERMISSION.value, CollectionNames.BELONGS_TO.value, CollectionNames.USER_APP_RELATION.value,
                  CollectionNames.NODE_RELATIONS.value, CollectionNames.ENTITY_RELATIONS.value):
        await g.http_client.execute_aql(
            f"FOR e IN {edges} FILTER PARSE_IDENTIFIER(e._from).key IN @ids OR PARSE_IDENTIFIER(e._to).key IN @ids REMOVE e IN {edges}",
            {"ids": ids})
    for coll in (CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.USERS.value,
                 CollectionNames.PEOPLE.value, CollectionNames.APPS.value, "organizations"):
        await g.http_client.execute_aql(f"FOR d IN {coll} FILTER d._key IN @ids REMOVE d IN {coll}", {"ids": ids})


@pytest.fixture(params=["neo4j", "arango"])
async def kit(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[cases.Kit]:
    try:
        g = await (connect_neo4j(cases.logger, monkeypatch) if request.param == "neo4j" else connect_arango(cases.logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    cases.MADE.clear()

    @contextlib.contextmanager
    def split_low() -> Iterator[None]:
        with patch.object(Neo4jProvider, "_KH_SPLIT_START_MAX", 1):
            yield
    try:
        yield cases.Kit(g, low_caps=(split_low,) if isinstance(g, Neo4jProvider) else ())
    finally:
        for k in list(cases.MADE):
            await _clear(k)
        cases.MADE.clear()
        if getattr(g, "disconnect", None):
            await g.disconnect()


async def test_author_ids_lists_p1_k1(kit: cases.Kit) -> None:
    await cases.check_author_ids_lists_p1_k1(kit)


async def test_dates_hold_records_not_containers(kit: cases.Kit) -> None:
    """A chat turn's dates bound records only: an old folder with a new file in it still opens onto that file."""
    await cases.check_dates_hold_records_not_containers(kit)


async def test_a_dated_listing_keeps_one_clock(kit: cases.Kit) -> None:
    """A dated listing of a Collection filters, prints and sorts each row by the same date, under a chat turn's dates and a call's own."""
    # One page: paging a flat Collection listing sorted by a date by cursor is refused on Neo4j ("issued for a different location"), a separate finding.
    await cases.check_dated_listing_keeps_one_clock(kit, page_size=100)


async def test_a_collection_item_is_dated_by_its_own_date_first(kit: cases.Kit) -> None:
    """An old file uploaded late is outside a recent window and inside an old one, on Neo4j and ArangoDB as on PostgreSQL."""
    await cases.check_collection_items_are_dated_by_their_own_date(kit)


async def test_linked_records_keep_to_the_dates(kit: cases.Kit) -> None:
    """A chat turn's dates hold the opened record's linked records in the store's read, before its cut."""
    await cases.check_linked_records_keep_to_the_dates(kit)


async def test_record_rows_carry_people(kit: cases.Kit) -> None:
    await cases.check_record_rows_carry_people(kit)


async def test_depth_bounded_author_search_from_the_root(kit: cases.Kit, request: pytest.FixtureRequest) -> None:
    if request.node.callspec.params.get("kit") == "arango":
        # The ArangoDB depth-bounded listing drops a record no hierarchy edge places, with or without this filter, as
        # on main; it is fixed apart, with the unfiltered listing. Strict: it turns red when that fix lands.
        request.applymarker(pytest.mark.xfail(
            strict=True, reason="ArangoDB depth-bounded listing drops records only BELONGS_TO places (as on main)",
        ))
    await cases.check_depth_bounded_author_search_from_the_root(kit)


async def test_author_ids_and_other_filters(kit: cases.Kit) -> None:
    await cases.check_author_ids_and_other_filters(kit)


async def test_paging_returns_each_match_once(kit: cases.Kit) -> None:
    await cases.check_paging_returns_each_match_once(kit)


async def test_unknown_or_foreign_id_lists_nothing(kit: cases.Kit) -> None:
    await cases.check_unknown_or_foreign_id_lists_nothing(kit)


async def test_unreadable_record_never_decides(kit: cases.Kit) -> None:
    await cases.check_unreadable_record_never_decides(kit)


async def test_options_only_from_listable_records(kit: cases.Kit) -> None:
    await cases.check_options_only_from_listable_records(kit)


async def test_options_caller_first(kit: cases.Kit) -> None:
    await cases.check_options_caller_first(kit)


async def test_unreadable_matches_past_every_cap(kit: cases.Kit) -> None:
    await cases.check_unreadable_matches_past_every_cap(kit)


async def test_options_keep_to_whole_apps_of_a_limit(kit: cases.Kit) -> None:
    await cases.check_options_keep_to_whole_apps_of_a_limit(kit)


async def test_hidden_and_internal_records_alike(kit: cases.Kit) -> None:
    await cases.check_hidden_and_internal_records_alike(kit)


@pytest.mark.parametrize("seed", [20261203, cases.fresh_seed()], ids=["fixed", "fresh"])
async def test_generated_world(kit: cases.Kit, seed: int) -> None:
    await cases.check_generated_world(kit, seed)


async def test_options_ignore_hidden_unreadable_rows(kit: cases.Kit) -> None:
    await cases.check_options_ignore_hidden_unreadable_rows(kit)


async def test_listing_ignores_hidden_unreadable_rows(kit: cases.Kit) -> None:
    await cases.check_listing_ignores_hidden_unreadable_rows(kit)


async def test_store_outage_raises(kit: cases.Kit) -> None:
    g = kit.provider

    @contextlib.contextmanager
    def down() -> Iterator[None]:
        async def fail(*_a: object, **_k: object) -> None:
            raise ConnectionError("store down")
        target, name = (g.client, "execute_query") if isinstance(g, Neo4jProvider) else (g.http_client, "execute_aql")
        with patch.object(target, name, fail):
            yield

    await cases.check_store_outage_raises(kit, down)
