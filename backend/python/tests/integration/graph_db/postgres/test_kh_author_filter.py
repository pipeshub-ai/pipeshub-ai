"""PostgreSQL: the Knowledge listing's Author filter and Author options give the same answers as Neo4j and ArangoDB
(``kh_author_support``'s oracle, which ``test_kh_author_filter_real_backends.py`` holds both of them to). The filter is a
probe of ``graph.edges`` by its primary key from each listed row (OW-04: no denormalised column).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.core.org_context import OrgMismatch
from app.services.graph_db.postgres import kh_listing
from tests.integration.graph_db import kh_author_support as cases

from .test_kg_read import flip

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
def kit(pg_provider: PostgresGraphProvider, pg_db, org_ctx: Callable[[str], AbstractContextManager]) -> cases.Kit:
    async def promote(org: str) -> None:
        await flip(pg_db, org)

    @contextlib.contextmanager
    def low() -> Iterator[None]:
        """The page loop's scan, time and count bounds far below the unreadable matches."""
        with patch.object(kh_listing, "COUNT_SCAN", 2), patch.object(kh_listing, "MAX_SCANNED", 2), patch.object(kh_listing, "BUDGET_S", 0.0):
            yield

    @contextlib.contextmanager
    def unserved() -> Iterator[None]:
        """As ``low``, with every connector read as kg does not serve it (too many undecided rows): admission by the access check, window by window."""
        with low(), patch.object(kh_listing, "UNDECIDED_MAX", -1):
            yield
    @contextlib.contextmanager
    def hidden_low() -> Iterator[None]:
        """The former hidden-row bound below the world's hidden rows (stood in for a connector hiding more than 100,000): set where
        it exists, so a tree that still counts hidden rows refuses, and created for the test where it does not, where it bounds nothing."""
        with patch.object(kh_listing, "HIDDEN_MAX", 2, create=True):
            yield
    @contextlib.contextmanager
    def scope_cap(n: int) -> Iterator[None]:
        with patch.object(kh_listing, "SCOPE_MAX", n):
            yield
    return cases.Kit(pg_provider, org_ctx, promote, low_caps=(low, unserved), hidden_cap=hidden_low, scope_cap=scope_cap)


async def test_author_ids_lists_p1_k1(kit: cases.Kit) -> None:
    await cases.check_author_ids_lists_p1_k1(kit)


async def test_dates_hold_records_not_containers(kit: cases.Kit) -> None:
    """A chat turn's dates bound records only: an old folder with a new file in it still opens onto that file."""
    await cases.check_dates_hold_records_not_containers(kit)


async def test_a_collection_item_is_dated_by_its_own_date_first(kit: cases.Kit) -> None:
    await cases.check_collection_items_are_dated_by_their_own_date(kit)


async def test_a_dated_listing_keeps_one_clock(kit: cases.Kit) -> None:
    """A dated listing of a Collection filters, prints and sorts each row by the same date, under a chat turn's dates and a call's own."""
    await cases.check_dated_listing_keeps_one_clock(kit)


async def test_linked_records_keep_to_the_dates(kit: cases.Kit) -> None:
    """A chat turn's dates hold the opened record's linked records in the store's read, before its cut."""
    await cases.check_linked_records_keep_to_the_dates(kit)


async def test_record_rows_carry_people(kit: cases.Kit) -> None:
    await cases.check_record_rows_carry_people(kit)


async def test_depth_bounded_author_search_from_the_root(kit: cases.Kit) -> None:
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


async def test_pg_matches_neo4j_on_spec_world(kit: cases.Kit) -> None:
    """TS-KH-07: every answer of the oracle world, as one table, equal to the one Neo4j and ArangoDB are held to."""
    await cases.load(kit)
    got = {
        "priya": sorted(await cases.listing(kit, "arjun", author_ids=[kit.id("priya")])),
        "priya+lena": sorted(await cases.listing(kit, "arjun", author_ids=[kit.id("priya"), kit.id("lena")])),
        "mei": await cases.listing(kit, "arjun", author_ids=[kit.id("mei")]),
        "options": await cases.options(kit, "arjun"),
    }
    assert got == {
        "priya": sorted(cases.PRIYA_AUTHORED), "priya+lena": sorted(cases.PRIYA_AUTHORED | {"P2"}), "mei": [],
        "options": [("LENA", False), ("PRIYA", False)],
    }


async def test_named_nodes_refuse_another_org(kit: cases.Kit) -> None:
    await cases.load(kit)
    with kit.scope(kit.org_a), pytest.raises(OrgMismatch):
        await kit.provider.find_named_nodes(kit.org_b, "priya", limit=10)


async def test_options_ignore_hidden_unreadable_rows(kit: cases.Kit) -> None:
    await cases.check_options_ignore_hidden_unreadable_rows(kit)


async def test_listing_ignores_hidden_unreadable_rows(kit: cases.Kit) -> None:
    await cases.check_listing_ignores_hidden_unreadable_rows(kit)


async def test_store_outage_raises(kit: cases.Kit) -> None:
    @contextlib.contextmanager
    def down() -> Iterator[None]:
        async def fail(*_a: object, **_k: object) -> None:
            raise ConnectionError("store down")
        with patch.object(type(kit.provider), "find_named_nodes", fail), \
                patch.object(type(kit.provider), "get_knowledge_hub_connector_page_v3", fail):
            yield

    await cases.check_store_outage_raises(kit, down)


@pytest.mark.parametrize("author", ["sam", "priya"])
async def test_author_ids_with_a_search_the_name_read_gives_up_on(kit: cases.Kit, monkeypatch: pytest.MonkeyPatch, author: str) -> None:
    """A search the name index cannot narrow pages with the search as a mark, out of name order; under the Author filter the rows are the
    author's records only, a condition of the read: Sam wrote no Q record, Priya wrote all five."""
    await cases.load(kit)
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 0)
    got = sorted(await cases.listing(kit, "arjun", author_ids=[kit.id(author)], sort_by="updatedAt", q="q"))
    assert got == ([] if author == "sam" else ["Q1", "Q2", "Q3", "Q4", "Q5"]), got


async def test_author_ids_with_a_search_the_name_read_gives_up_on_read_the_search_as_a_condition(kit: cases.Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows come out the same whether the search is a window's mark or a condition of the keyed read (the first test above cannot tell them apart), so the path is pinned:
    with the Author scope read by its keys, no window carries the search as a mark (``mark`` None), and the author's matches of "1" (not F1, K1, X1) are listed."""
    await cases.load(kit)
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 0)
    marks: list[object] = []
    real = kh_listing.kgl.page_sql

    def spy(*args: object, **kw: object) -> str:
        marks.append(kw.get("mark"))
        return real(*args, **kw)
    monkeypatch.setattr(kh_listing.kgl, "page_sql", spy)
    got = sorted(await cases.listing(kit, "arjun", author_ids=[kit.id("priya")], sort_by="updatedAt", q="1"))
    assert got == ["C1", "P1", "Q1"], got
    assert marks and all(m is None for m in marks), marks
