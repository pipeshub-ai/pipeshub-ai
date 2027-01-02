"""Against real servers: Notion data source property values, written the way the connector writes them, answered by the
record query on Neo4j 5.26, PostgreSQL 18 and ArangoDB 3.12 (``docs/record-query.md``, "Attributes").

The rows are page objects in the shapes of https://developers.notion.com/reference/page-property-values (read
2027-01-01): the adapter reads them, the claim writer stores chunk 1 after each row's upsert, and the query reads the
store. Checked here: select, status, multi_select, number, date, checkbox, verification, people (the asker's own
account, linked by the user sync's ``sourceUserId``) and relation (a related row the asker can read) values; a value the page did not list
reads as unknown, never as empty; a key still ``building`` (every key, until a pass reads each data source through
Query a data source) leaves every row unknown and counts no miss; a row the asker cannot read counts nowhere; and a
property that shares its name with another data source's is another key. Every Notion key is restricted, so no asker
names one today: the binding here stands for the audience a grant will give.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_notion_property_values_real_backends.py -m integration

PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.notion.property_attributes import attribute_kit_for
from app.models import entities
from app.models.entities import RecordType, WebpageRecord
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.attributes.values_pass import ChunkRead
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.services.graph_db import attr_rev
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.unit.connectors.attributes import notion_world as world

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.connectors.core.attributes.kit import AttributeKit, DefinitionsPass
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "notion_property_values_it"
logger = logging.getLogger("notion-property-values-it")
C = CollectionNames
NOW = int(dt.datetime(2026, 12, 20, 10, tzinfo=dt.UTC).timestamp() * 1000)
READ_AT = NOW - 60_000
STAGE, STATUS, TAGS, ESTIMATE, DONE, DUE = "St%3Ag", "s%5Ct", "tg", "es", "dn", "du"
OWNER, DEAL, VERIFIED = "ow", "rl", "vf"
#: The Notion user id the fixture rows name as their owner, and the account the asker's user sync link carries.
ANN_NOTION_ID = "u-1"


def _rows() -> dict[str, tuple[dict[str, Any], bool]]:
    """Name -> (page object, readable by the asker)."""
    shipped, retired, empty, deal = (copy.deepcopy(r) for r in world.ROWS[:4])
    # The page lists every property of its data source but this one: its value was not read.
    unlisted = copy.deepcopy(shipped)
    unlisted["properties"].pop("Estimate")
    hidden = copy.deepcopy(shipped)
    return {"shipped": (shipped, True), "retired": (retired, True), "empty": (empty, True), "deal": (deal, True),
            "unlisted": (unlisted, True), "hidden": (hidden, False)}


@dataclass
class Notion:
    graph: IGraphDBProvider
    org: str
    store: str
    app: str = ""
    kit: AttributeKit | None = None
    found: DefinitionsPass | None = None
    ids: dict[str, str] = field(default_factory=dict)

    @property
    def ann(self) -> str:
        return f"{self.org}-ann"

    def key(self, data_source: str, property_id: str) -> str:
        return f"{self.app}/{world.ref(data_source, property_id)}"

    def binding(self, *, building: bool = False) -> attr.AttributeBinding:
        assert self.found is not None
        defs = {d.key: d for d in self.found.definitions}
        return attr.AttributeBinding(defs, frozenset() if building else frozenset(defs))

    def names(self, rows: list[dict[str, Any]]) -> set[str]:
        by_id = {v: k for k, v in self.ids.items()}
        return {by_id[r["record_id"]] for r in rows}


def _edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
            "createdAtTimestamp": 1, **attrs}


def _record(n: Notion, name: str, page: dict[str, Any], i: int) -> WebpageRecord:
    return WebpageRecord(
        id=n.ids[name], org_id=n.org, external_record_id=f"{n.org}-{page['id']}-{name}", record_name=name,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.NOTION, connector_id=n.app, version=1,
        source_created_at=NOW - 86_400_000, source_updated_at=READ_AT - i, source_version=READ_AT,
        weburl=f"https://www.notion.so/{name}", record_type=RecordType.WEBPAGE, source_attributes={},
        indexing_status=ProgressStatus.COMPLETED.value, extraction_status=ProgressStatus.COMPLETED.value,
        parent_external_record_id=(page.get("parent") or {}).get("data_source_id"),
    )


async def _seed(n: Notion) -> None:
    graph = n.graph
    n.app = f"{n.org}-app-notion"
    n.kit = attribute_kit_for(n.app, Connectors.NOTION.value)
    n.found = n.kit.definitions(world.DEFINITIONS)
    rows = _rows()
    n.ids = {name: f"{n.org}-{name}" for name in rows}
    # The relation names the deal row by the external id its record is stored under, as Notion names the related page.
    deal_external = f"{n.org}-{rows['deal'][0]['id']}-deal"
    for page, _ in rows.values():
        for prop in page["properties"].values():
            if prop["type"] == "relation":
                prop["relation"] = [{"id": deal_external} if r["id"] == "row-deal" else r for r in prop["relation"]]
    await graph.batch_upsert_nodes([{"id": n.app, "orgId": n.org, "name": "Notion", "type": "NOTION",
                                     "appGroup": "Notion", "scope": "team", "isActive": True,
                                     "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await graph.batch_upsert_nodes([{"id": n.ann, "userId": n.ann, "orgId": n.org, "email": f"ann@{n.org}.test",
                                     "fullName": "Ann", "isActive": True}], C.USERS.value)
    await graph.batch_create_edges([_edge(n.ann, C.USERS.value, n.app, C.APPS.value, syncState="COMPLETED",
                                          lastSyncUpdate=1, sourceUserId=ANN_NOTION_ID)], C.USER_APP_RELATION.value)
    await graph.batch_upsert_records([_record(n, name, page, i) for i, (name, (page, _)) in enumerate(rows.items())])
    reads = [ChunkRead(n.ids[name], n.kit.values(page, n.found.fetched), READ_AT, n.found.read_gen)
             for name, (page, _) in rows.items()]
    assert await n.kit.write_first_chunk(GraphDataStore(logger, graph), n.found.fetched.values(), reads, logger)
    for read in reads:
        node = await graph.get_document(read.record_id, C.RECORDS.value)
        assert node is not None and decode_map(node, SOURCE_ATTRIBUTES) == dict(read.values)
    await graph.batch_create_edges([_edge(n.app, C.APPS.value, n.ids[m], C.RECORDS.value,
                                          relationshipType="PARENT_CHILD") for m in rows], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([_edge(n.ids[m], C.RECORDS.value, n.app, C.APPS.value) for m in rows],
                                   C.BELONGS_TO.value)
    await graph.batch_create_edges([_edge(n.ann, C.USERS.value, n.ids[m], C.RECORDS.value, type="USER", role="READER")
                                    for m, (_, readable) in rows.items() if readable], C.PERMISSION.value)


async def _cleanup(graph: IGraphDBProvider, org: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId STARTS WITH $org DETACH DELETE n", parameters={"org": org},
        )
        return
    aql = graph.http_client.execute_aql
    for edges in (C.IS_OF_TYPE.value, C.NODE_RELATIONS.value, C.BELONGS_TO.value, C.PERMISSION.value,
                  C.USER_APP_RELATION.value):
        await aql(f"FOR e IN {edges} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges}",
                  {"org": org})
    for docs in (C.RECORDS.value, C.WEBPAGES.value, C.USERS.value, C.APPS.value):
        await aql(f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs}", {"org": org})


@pytest.fixture(params=["neo4j", "postgres", "arango"])
async def notion(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Notion]:
    # Both switches as the release that writes Notion values will have them: the row upsert stores only the source
    # version, the claim writer the values.
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.NOTION}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, _db, org = await stack.enter_async_context(connect_postgres(logger))
            n = Notion(graph, org, "postgres")
            await _seed(n)
            yield n
            return
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                           else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            stack.push_async_callback(disconnect)
        if request.param == "arango":
            await graph.http_client.ensure_computed_values(C.RECORDS.value, attr_rev.ATTR_REV_COMPUTED_VALUES)
        org = f"org-npv-{uuid.uuid4().hex[:10]}"
        n = Notion(graph, org, request.param)
        stack.push_async_callback(_cleanup, graph, org)
        await _seed(n)
        yield n


def _context(n: Notion) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=n.org, user_key=n.ann, app_level_app_ids=frozenset(), record_level_app_ids=frozenset({n.app}),
        record_group_ids=frozenset(), app_names={n.app: "Notion"},
    )


async def _ask(n: Notion, where: list[dict[str, Any]], *, building: bool = False) -> Any:  # noqa: ANN401
    binding = n.binding(building=building)
    query = RecordQuery.model_validate({"where": where, "limit": 50})
    attr.bind(query, binding.definitions)
    return await run_record_query(n.graph, _context(n), query, attributes=binding, anchor=TimeAnchor(NOW), window=3,
                                  people_and_companies=True)


async def test_select_status_and_multi_select_match_by_option_name_over_readable_rows(notion: Notion) -> None:
    n = notion
    for prop, name in ((STAGE, "build"), (STATUS, "Done"), (TAGS, "API")):
        result = await _ask(n, [{"field": n.key(world.DS_TASKS, prop), "in": [name]}])
        # "hidden" holds the same values and is not the asker's; "deal" is another data source's row.
        assert n.names(result.rows) == {"shipped", "unlisted"}, prop
        assert (result.total, result.approximate, result.unknown) == (2, False, {}), prop


async def test_an_option_the_schema_no_longer_lists_is_neither_a_match_nor_empty(notion: Notion) -> None:
    n = notion
    stage = n.key(world.DS_TASKS, STAGE)
    result = await _ask(n, [{"field": stage, "missing": True}])
    # "retired" holds an option removed from the schema: a value, so not missing; "empty" holds none. "deal" is a
    # row of another data source, which the key does not apply to: neither missing nor holding it.
    assert n.names(result.rows) == {"empty"}


async def test_a_number_range_and_missing_count_an_unlisted_value_as_unknown_never_as_empty(notion: Notion) -> None:
    n = notion
    estimate = n.key(world.DS_TASKS, ESTIMATE)
    ranged = await _ask(n, [{"field": estimate, "from": 3, "to": 8}])
    assert n.names(ranged.rows) == {"shipped"}
    assert (ranged.total, ranged.unknown) == (1, {estimate: 1})
    missing = await _ask(n, [{"field": estimate, "missing": True}])
    assert n.names(missing.rows) == {"retired", "empty"}
    assert missing.unknown == {estimate: 1}, "the row whose page did not list the property is unknown"


async def test_a_date_matches_by_its_start_day_with_or_without_a_time(notion: Notion) -> None:
    n = notion
    result = await _ask(n, [{"field": n.key(world.DS_TASKS, DUE), "from": "2026-03-01", "to": "2026-03-01"}])
    assert n.names(result.rows) == {"shipped", "unlisted", "retired"}
    later = await _ask(n, [{"field": n.key(world.DS_TASKS, DUE), "from": "2026-03-02"}])
    # The range's end (the 4th) is not stored: a date value is its start.
    assert later.total == 0


async def test_a_checkbox_is_true_or_false_and_never_empty(notion: Notion) -> None:
    n = notion
    done = n.key(world.DS_TASKS, DONE)
    checked = await _ask(n, [{"field": done, "in": ["true"]}])
    assert n.names(checked.rows) == {"shipped", "unlisted"}
    unchecked = await _ask(n, [{"field": done, "in": ["false"]}])
    assert n.names(unchecked.rows) == {"retired", "empty"}
    # An unchecked box is false, never empty; the row of the other data source is outside the key, so none is missing.
    assert n.names((await _ask(n, [{"field": done, "missing": True}])).rows) == set()


async def test_a_people_property_matches_the_askers_own_notion_account(notion: Notion) -> None:
    n = notion
    owner = n.key(world.DS_TASKS, OWNER)
    result = await _ask(n, [{"field": owner, "in": ["me"]}])
    # "hidden" names the same account and is not the asker's; "retired" and "empty" name nobody.
    assert n.names(result.rows) == {"shipped", "unlisted"}
    assert result.unknown == {}


async def test_a_relation_matches_the_related_row_the_asker_can_read(notion: Notion) -> None:
    n = notion
    deal = n.key(world.DS_TASKS, DEAL)
    result = await _ask(n, [{"field": deal, "in": [n.ids["deal"]]}])
    assert n.names(result.rows) == {"shipped", "unlisted"}
    missing = await _ask(n, [{"field": deal, "missing": True}])
    assert n.names(missing.rows) == {"retired", "empty"}


async def test_a_verification_matches_by_its_state(notion: Notion) -> None:
    n = notion
    result = await _ask(n, [{"field": n.key(world.DS_TASKS, VERIFIED), "in": ["Verified"]}])
    assert n.names(result.rows) == {"shipped", "unlisted"}


async def test_a_name_shared_by_two_data_sources_is_two_keys(notion: Notion) -> None:
    n = notion
    result = await _ask(n, [{"field": n.key(world.DS_DEALS, STAGE), "from": 0.3, "to": 0.5}])
    assert n.names(result.rows) == {"deal"}


async def test_while_a_key_is_building_every_row_is_unknown_and_none_is_a_miss(notion: Notion) -> None:
    n = notion
    stage = n.key(world.DS_TASKS, STAGE)
    result = await _ask(n, [{"field": stage, "in": ["Build"]}], building=True)
    # Every readable Tasks row could hold it: none is counted as a miss. "deal" is outside the key even while it
    # builds, and "hidden" is counted nowhere.
    assert (result.total, result.rows) == (0, [])
    assert result.unknown == {stage: 4}
    missing = await _ask(n, [{"field": stage, "missing": True}], building=True)
    assert (missing.total, missing.unknown) == (0, {stage: 4})


async def test_no_asker_may_name_a_notion_key_until_a_grant_serves_its_audience(notion: Notion) -> None:
    n = notion
    assert n.found is not None and n.found.definitions
    assert attr.visible(n.found.definitions, [n.app]) == {}
