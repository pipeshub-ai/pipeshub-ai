"""Against real servers (Neo4j 5.26, ArangoDB 3.12): the record-filter engine's reader driver. The bounded readable walk
(``record_filter_readable``) equals the copies enumeration restricted to the search's connectors and answers incomplete
past its ceiling; both drivers give the same full answer as each other and as the deleted world, on three seed
families; the registry's kinds driven from the reader equal the model. Cases in ``record_filter_driver_support``;
PostgreSQL in ``postgres/test_record_filter_driver.py``."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import record_filter_access_paths_support as paths
from tests.integration.graph_db import record_filter_driver_support as drivers
from tests.integration.graph_db import record_filter_oracle_support as oracle
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


async def test_the_readable_walk_equals_the_copies_enumeration(store: GraphStore) -> None:
    await drivers.check_readable_equals_the_copies_walk(store, range(4))


async def test_a_narrow_filter_over_a_wide_reach_is_complete(store: GraphStore) -> None:
    await drivers.check_a_narrow_filter_over_a_wide_reach_is_complete(store, range(4))


async def test_a_narrow_filter_over_inherited_records_is_complete(store: GraphStore) -> None:
    await drivers.check_a_narrow_filter_over_inherited_records_is_complete(store)


async def test_narrow_searches_are_complete_on_every_access_path(store: GraphStore) -> None:
    await drivers.check_narrow_searches_by_access_path(store)


async def test_a_reach_past_the_walk_bound_is_complete_when_the_search_reads_little(store: GraphStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The walk's memory bound (what it holds, never the answer's ceiling) is lowered under the reach: a narrow search still completes, as on the other stores."""
    from app.services.graph_db.postgres import access

    monkeypatch.setattr(access, "WALK_NODE_BOUND", 20)
    await drivers.check_narrow_searches_by_access_path(store, sizes=(26, 40, 61))


async def test_a_plain_tree_past_the_work_bound_is_complete(store: GraphStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows the walk may read again are bounded, not the first reads: with the bound at 20 (400 rows) a tree of 450 records under a space is read whole, as on the other stores."""
    from app.services.graph_db.postgres import access

    monkeypatch.setattr(access, "WALK_NODE_BOUND", 20)
    await drivers.check_narrow_searches_by_access_path(store, sizes=(450,))


async def test_a_reach_wider_than_the_answer_is_complete(store: GraphStore) -> None:
    await drivers.check_a_reach_wider_than_the_answer_is_complete(store)


@pytest.mark.parametrize("family", drivers.FAMILIES)
async def test_both_drivers_give_the_same_full_answer(store: GraphStore, family: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await drivers.check_drivers_agree(store, family, monkeypatch)


@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_every_kind_driven_from_the_reader_equals_the_deleted_world(
    store: GraphStore, spec: oracle.Spec, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await drivers.check_kinds_with_the_reader_driver(store, spec, monkeypatch)


@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_the_delete_unreadable_oracle_holds_with_the_reader_driver(
    store: GraphStore, spec: oracle.Spec, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RECORD_FILTER_DRIVER", "reader")
    spy = drivers.WalkSpy(store, monkeypatch)
    await oracle.assert_oracle(store, spec, "ready", monkeypatch)
    assert spy.complete > 0


@pytest.mark.parametrize("variant", paths.VARIANTS)
async def test_every_access_path_gives_the_same_answer_on_both_drivers(
    store: GraphStore, variant: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group, role, org, user-app relation, app-level, access limits, a creator with only a user-app relation: both
    drivers equal check_access's model and the deleted world, and the walk holds every record check_access admits."""
    print(await paths.check_access_path(store, variant, monkeypatch))
