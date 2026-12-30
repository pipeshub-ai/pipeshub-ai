"""The record query on PostgreSQL, through the product's own access context, access check and stores, against the reference that shares no code with it
(``tests/unit/modules/retrieval/record_query_reference``): generated worlds of tickets, files, mails and comments in nested containers with grants, inheritance breaks, groups, an
app everyone of which reaches and one switched off, asked by a person who reads much, one who reads little and one who reads almost nothing.

- Conditions, hierarchies and groups: the total, the matched ids and the groups are the reference's for every asker.
- What the assistant's ``find_records`` says of a tile (due dates, state categories, people, measures, months) is what the reference counts.
- Hidden twin: for the person who reads little, the world and the world without the records they cannot read give the same answer, with a cap and with none.
- Canary: a word in every field of a record a person cannot read is in no part of their answer.

A pull request runs a few worlds of each; PG_REFERENCE_WORLDS asks for more and PG_REFERENCE_SEED for others. Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

import contextlib
import logging
import os
import random
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.knowledge_graph.ops.record_query import render
from app.modules.retrieval.entity_permissions import get_entity_access_context
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import RecordQuery
from tests.integration.graph_db.postgres import reference_world as store
from tests.integration.graph_db.postgres.pg_support import copy_kg_of_org
from tests.integration.real_graph import connect_postgres
from tests.unit.modules.dashboards import (
    test_reference_equals_find_records as tiles_suite,
)
from tests.unit.modules.dashboards.find_records import ask
from tests.unit.modules.retrieval.record_query_reference import (
    test_record_query_permissions_reference as suite,
)
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tests.integration.graph_db.postgres.pg_support import OrgBound

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("record-query-reference-pg")
WORLDS = int(os.environ.get("PG_REFERENCE_WORLDS") or 6)
SEED = int(os.environ.get("PG_REFERENCE_SEED") or 0)
SEEDS = range(SEED, SEED + WORLDS)


@pytest.fixture(params=["graph", "kg"])
def copied(request: pytest.FixtureRequest) -> bool:
    """Whether the typed copy of the connectors is finished, so that a scan starts from it."""
    return request.param == "kg"


@contextlib.asynccontextmanager
async def in_store(records: list[w.Record], *, copied: bool) -> AsyncIterator[OrgBound]:
    async with connect_postgres(logger) as (graph, db, org):
        await store.load(graph, records)
        assert await store.backfill_carriers(graph) == store.carried(records)
        await store.every_role_is_kept(graph)
        if copied:
            await copy_kg_of_org(db, org)
        yield graph


async def run(graph: OrgBound, asker: str, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
    context = await get_entity_access_context(graph, org_id=graph.org, user_id=asker)
    return await engine.run_record_query(graph, context, query, people_and_companies=True, **kw)


@pytest.mark.parametrize("seed", SEEDS)
async def test_every_asker_gets_the_reference_answer(seed: int, copied: bool) -> None:
    records, tree, hierarchy, group_by = suite._hierarchy_case(seed)
    async with in_store(records, copied=copied) as graph:
        for asker in w.ASKERS:
            for below, by in ((None, "status"), (hierarchy, group_by)):
                want = w.expected(records, tree, asker, below)
                result = await run(graph, asker, suite._query(tree, below, by))
                case = (asker, tree, below, by)
                assert (result.total, result.matched_ids, result.approximate) == (want.total, want.ids, False), case
                assert bool(result.not_exact) is want.unconfirmed_zero, case
                groups = {g.key: g.count for g in result.groups}
                expected = {k: n for k, n in want.by_parent.items() if k} if by == "parent" else want.by_status
                assert len(groups) == min(suite.TOP, len(expected)) and all(expected.get(k) == n for k, n in groups.items()), case
                assert suite._parts(result) == result.total, case


@pytest.mark.parametrize("seed", SEEDS)
async def test_find_records_says_what_the_reference_counts(seed: int, copied: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    case = t.generate_case(seed)
    async with in_store(case.records, copied=copied) as graph:
        async def ask_store(patch: pytest.MonkeyPatch, records: list[w.Record], tile: t.Tile, request: t.Request) -> Any:  # noqa: ANN401
            return await ask(patch, records, tile, request, provider=graph, org=graph.org)
        monkeypatch.setattr(tiles_suite, "ask", ask_store)
        await tiles_suite._compare(case, monkeypatch)


@pytest.mark.parametrize("seed", SEEDS)
async def test_a_person_gets_the_answer_of_the_world_without_the_records_they_cannot_read(seed: int, copied: bool) -> None:
    records, tree, hierarchy, group_by = suite._hierarchy_case(seed)
    query = suite._query(tree, hierarchy, group_by)
    async with in_store(records, copied=copied) as full, in_store(w.without_unreadable(records, w.RESTRICTED), copied=copied) as twin:
        answers = [suite._answer(await run(graph, w.RESTRICTED, query)) for graph in (full, twin)]
        assert answers[0] == answers[1], (tree, hierarchy, group_by)


@pytest.mark.parametrize("seed", SEEDS)
async def test_a_hidden_record_leaves_no_trace_in_an_answer(seed: int, copied: bool) -> None:
    records, _ = suite._case(seed)
    # Every hidden record matches, so a leak cannot hide behind a condition that drops it.
    tree = {"any_of": [{"field": "points", "missing": True}, {"field": "points", "missing": False}]}
    asker = random.Random(seed).choice((w.RESTRICTED, w.NO_ACCESS))
    async with in_store(w.with_canaries(records, asker), copied=copied) as graph:
        for group_by in ({"field": "status"}, {"field": "parent"}, {"field": "labels"}, {"person_role": "assignee"}, {"by_person": True}):
            query = RecordQuery.model_validate({"where": [tree], "group_by": group_by, "aggregate": {"op": "sum", "field": "points"}, "limit": 50, "top": 20})
            result = await run(graph, asker, query)
            assert w.SENTINEL not in result.model_dump_json() + repr(result.matched_ids) + render(query, result), group_by
            readable = [r for r in records if w.readable(r, asker)]
            assert (result.total, result.value or 0) == (len(readable), sum(r.points or 0 for r in readable))
