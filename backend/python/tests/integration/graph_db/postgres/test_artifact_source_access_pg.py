"""A file made in a chat follows its reader's present access to what it was made from, on PostgreSQL: the twin of
../test_artifact_source_access_real_backends.py, with the cases in ../artifact_source_access_support.py.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none; without it each case skips.
"""
from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from tests.integration.graph_db import artifact_source_access_support as cases
from tests.integration.graph_db.authenticator_link_support import failing

from .pg_support import round_trips
from .test_grants import in_org
from .test_identity import w  # noqa: F401  (the fixture)

if TYPE_CHECKING:
    import contextlib
    from collections.abc import Callable

    from .test_access import World

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(w: World, monkeypatch: pytest.MonkeyPatch) -> cases.SourceWorld:  # noqa: F811
    source_world = cases.SourceWorld(w.p, w.org, uuid.uuid4().hex[:10], monkeypatch)      # `w` deletes the whole org afterwards
    await source_world.seed(with_foreign=False)
    return source_world


def _owner_read_fails(source_world: cases.SourceWorld) -> contextlib.AbstractContextManager[None]:
    """Only the single-edge read fails, below the provider: the file and the person are found first."""
    return failing(source_world.graph, "_q", when=lambda fn, *_a, **_k: any(
        isinstance(c, str) and "pipeshub:graph.get_edge */" in c for c in fn.__code__.co_consts
    ))


async def test_the_maker_loses_the_file_with_its_source_and_gets_it_back(world: cases.SourceWorld) -> None:
    await cases.the_maker_loses_the_file_with_its_source_and_gets_it_back(world)


async def test_a_reader_is_judged_by_their_own_access(world: cases.SourceWorld) -> None:
    await cases.a_reader_is_judged_by_their_own_access(world)


async def test_a_file_of_unknown_sources_is_the_maker_s_while_the_named_ones_open(world: cases.SourceWorld) -> None:
    await cases.a_file_of_unknown_sources_is_the_maker_s_while_the_named_ones_open(world)


async def test_a_reader_is_given_what_is_known_to_have_no_source_and_not_what_is_unknown(world: cases.SourceWorld) -> None:
    await cases.a_reader_is_given_what_is_known_to_have_no_source_and_not_what_is_unknown(world)


async def test_a_record_this_organization_does_not_hold_opens_nothing(world: cases.SourceWorld) -> None:
    await cases.a_record_of_another_organization_opens_nothing(world)


async def test_another_organization_s_record_under_the_same_ids_opens_nothing(
    orgs: Callable[[], World], world: cases.SourceWorld, monkeypatch: pytest.MonkeyPatch,      # `orgs` first: it cleans up last, with no org bound
) -> None:
    """The other organization holds the same people and records by the same ids, and the source named here only there."""
    org = orgs().org
    with in_org(org), monkeypatch.context() as patch:      # its file store is gone again afterwards
        there = cases.SourceWorld(world.graph, org, world.run, patch)
        await there.graph.batch_upsert_nodes([{"id": org, "isActive": True, "accountType": "enterprise"}], CollectionNames.ORGS.value)
        await there.seed(with_foreign=False)
        await there.record("foreign")
        assert await there.opens(await there.make(["foreign"]), there.maker)      # so nothing but the organization closes it here
    await cases.a_record_of_another_organization_opens_nothing(world)


async def test_the_files_page_follows_the_same_rule(world: cases.SourceWorld) -> None:
    await cases.the_files_page_follows_the_same_rule(world)


async def test_a_source_lost_while_the_run_works_is_named_and_a_deleted_one_is_not(world: cases.SourceWorld) -> None:
    await cases.a_source_lost_while_the_run_works_is_named_and_a_deleted_one_is_not(world)


async def test_a_failed_owner_read_is_no_answer_and_no_copy_is_made_on_it(world: cases.SourceWorld) -> None:
    await cases.a_failed_owner_read_is_no_answer_and_no_copy_is_made_on_it(world, lambda: _owner_read_fails(world))


async def test_of_several_files_of_a_name_the_one_written_to_last_is_taken(world: cases.SourceWorld) -> None:
    await cases.of_several_files_of_a_name_the_one_written_to_last_is_taken(world)


async def test_a_turn_kept_to_its_own_files_saves_onto_its_own_among_many(world: cases.SourceWorld) -> None:
    await cases.a_turn_kept_to_its_own_files_saves_onto_its_own_among_many(world)


async def test_a_file_is_found_by_name_with_one_read_a_hundred(world: cases.SourceWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.a_file_is_found_by_name_with_one_read_a_hundred(world, monkeypatch)


async def test_every_grant_on_a_file_is_read_with_many(world: cases.SourceWorld) -> None:
    await cases.every_grant_on_a_file_is_read_with_many(world)


async def test_a_file_is_a_chats_only_where_no_other_edge_gives_it(world: cases.SourceWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def one_more_edge(edge: dict[str, Any]) -> None:
        """Beside those that are there: the store tells edges of one pair apart by a key that every write derives from the grant's type."""
        ends = ("from_collection", "from_id", "to_collection", "to_id")
        doc = {k: v for k, v in edge.items() if v is not None and k not in ends}
        await world.graph._q(lambda tx: tx.execute(
            "INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc) VALUES ($1, 'permission', $2, $3, $4, $5, $6, $7::jsonb)",
            world.org_id, *(edge[end] for end in ends), uuid.uuid4().hex, json.dumps(doc)), None, write=True)

    await cases.a_file_is_a_chats_only_where_no_other_edge_gives_it(world, one_more_edge, monkeypatch)


async def test_opening_many_files_costs_the_statements_of_one(
    world: cases.SourceWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with round_trips(monkeypatch) as trips:
        await cases.opening_many_files_costs_the_statements_of_one(
            world, trips.total, monkeypatch, above_a_source=5,
        )
