"""Archived content on real stores.

Write side, on Neo4j, ArangoDB and PostgreSQL: ``DataSourceEntitiesProcessor.set_content_states`` stores each record's
state in one conditional batch, writes only the states that changed (each one moves the record's ``attrRev``, so the
record index sees it), and never writes another connector's record.

Engine side, on Neo4j and ArangoDB (the stores that serve the record query): rows carry the state, and a query that does
not name ``content_state`` leaves archived records out, its line counting only those the asker can open.

Environment: as ``test_claim_writes_real_backends.py`` and ``test_record_query_real_backends.py``.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.models import content_state
from app.models.content_state import ContentState
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.services.graph_db.conditions import NOT_NULL, Cond
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)
from tests.integration.graph_db.test_record_query_real_backends import (  # noqa: F401 - seeded is a fixture
    Graph,
    _context,
    seeded,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("content-state-it")
RECORDS = CollectionNames.RECORDS.value


@pytest.fixture(params=["neo4j", "postgres", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    monkeypatch.setattr(content_state, "CONTENT_STATE_WRITE", True)
    async with store_with_claims(request.param, monkeypatch) as store:
        yield store


async def _seed(provider: object, org: str, connector: str) -> str:
    key = str(uuid.uuid4())
    record = _ticket(org, key)
    record.connector_id = connector
    await provider.batch_upsert_records([record])
    return key


async def test_states_are_written_once_each_with_the_change_marker_and_only_on_the_connectors_records(graph) -> None:
    provider, org = graph
    mine, theirs = f"cf-{org}", f"other-{org}"
    keys = [await _seed(provider, org, mine), await _seed(provider, org, mine), await _seed(provider, org, theirs)]
    current, archived, foreign = keys
    processor = DataSourceEntitiesProcessor(logger, SimpleNamespace(graph_provider=provider), MagicMock())
    revs = {k: (await provider.get_document(k, RECORDS))["attrRev"] for k in keys}

    written = await processor.set_content_states(mine, {
        current: ContentState.CURRENT, archived: ContentState.ARCHIVED, foreign: ContentState.ARCHIVED,
    })

    docs = {k: await provider.get_document(k, RECORDS) for k in keys}
    assert written == 2
    assert (docs[current]["contentState"], docs[archived]["contentState"]) == ("current", "archived")
    assert docs[foreign].get("contentState") is None, "another connector's record is never written"
    assert docs[current]["attrRev"] == revs[current] + 1 and docs[archived]["attrRev"] == revs[archived] + 1
    assert docs[foreign]["attrRev"] == revs[foreign]

    again = await processor.set_content_states(mine, {current: ContentState.CURRENT, archived: ContentState.ARCHIVED})
    assert again == 0
    assert (await provider.get_document(archived, RECORDS))["attrRev"] == docs[archived]["attrRev"], (
        "an unchanged state moves no change marker"
    )

    assert await processor.set_content_states(mine, {archived: ContentState.CURRENT}) == 1
    assert (await provider.get_document(archived, RECORDS))["contentState"] == "current"


async def test_a_resynced_record_keeps_its_state(graph) -> None:
    """The page sync upserts an edited page without its state; the upsert merges, so the state the reconcile wrote stays."""
    provider, org = graph
    connector = f"cf-{org}"
    key = await _seed(provider, org, connector)
    processor = DataSourceEntitiesProcessor(logger, SimpleNamespace(graph_provider=provider), MagicMock())
    assert await processor.set_content_states(connector, {key: ContentState.ARCHIVED}) == 1

    again = _ticket(org, key)
    again.connector_id = connector
    await provider.batch_upsert_records([again])

    assert (await provider.get_document(key, RECORDS))["contentState"] == "archived"


# ---------------------------------------------------------------- engine


@pytest.fixture
def world(seeded: Graph) -> Graph:  # noqa: F811 - the record query suite's seeded graph, on Neo4j and ArangoDB
    return seeded


async def _set_state(g: Graph, names: list[str], state: str) -> None:
    keys = {g.rid(n): {"contentState": state} for n in names}
    assert sorted(await g.graph.update_nodes_if(RECORDS, keys, [Cond("recordName", NOT_NULL)])) == sorted(keys)


def _tickets(**extra: object) -> RecordQuery:
    return RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["ticket"]}], "limit": 50, **extra})


async def test_archived_records_are_left_out_and_counted_over_readable_ones_only(world: Graph) -> None:
    g = world
    # t1 and t3 are readable to Ann; t2 is not.
    await _set_state(g, ["t1", "t3", "t2"], "archived")
    await _set_state(g, ["t4"], "current")

    result = await run_record_query(g.graph, _context(g), _tickets(), people_and_companies=True)

    assert result.total == 2  # t4 (current) and t5 (no stated state)
    assert {r["record_id"] for r in result.rows} == {g.rid("t4"), g.rid("t5")}
    assert result.archived_not_counted == 2
    assert '2 archived records are not counted; add describe: ["content_state"] to include them.' in result.notes

    named = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"field": "content_state", "in": ["archived"]}], "limit": 50,
    }), people_and_companies=True)
    assert {r["record_id"] for r in named.rows} == {g.rid("t1"), g.rid("t3")}
    assert named.total == 2 and not any("archived" in n for n in named.notes)


async def test_twin_an_unreadable_archived_record_changes_nothing(world: Graph) -> None:
    g = world
    await _set_state(g, ["t1"], "archived")
    before = await run_record_query(g.graph, _context(g), _tickets(), people_and_companies=True)

    await _set_state(g, ["t2"], "archived")  # not readable to Ann
    after = await run_record_query(g.graph, _context(g), _tickets(), people_and_companies=True)

    assert (after.total, after.archived_not_counted, after.notes, after.rows) == (
        before.total, before.archived_not_counted, before.notes, before.rows,
    )
