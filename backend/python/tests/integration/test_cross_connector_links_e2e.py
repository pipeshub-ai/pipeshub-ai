"""A Jira issue that pastes a Confluence page's address is joined to the page, whichever connector syncs first.

Runs the connector save path (``DataSourceEntitiesProcessor.on_new_records``) against a real Neo4j and ArangoDB: no
full sync of either connector is needed when the page arrives after the issue, and no org setting decides it.
The PostgreSQL leg is in ``graph_db/postgres/test_link_order_pg.py``.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    RecordRelations,
)
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor import link_phase2
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.entities import (
    RecordType,
    RelatedExternalRecord,
    TicketRecord,
    WebpageRecord,
)
from tests.integration.test_soft_delete_e2e import _Producer
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("cross-connector-links-it")

SITE = "https://acme.atlassian.net"
PAGE_URL = f"{SITE}/wiki/spaces/ENG/pages/4242/Release+plan"
PASTED = f"{SITE}/wiki/spaces/ENG/pages/4242/Old+title?focusedCommentId=7"
LINKED_TO = RecordRelations.LINKED_TO.value


@dataclass
class _World:
    graph: IGraphDBProvider
    backend: str
    processor: DataSourceEntitiesProcessor
    org_id: str
    run: str

    def rid(self, name: str) -> str:
        return f"{name}-{self.run}"

    def issue(self, pasted: str = PASTED) -> TicketRecord:
        return TicketRecord(
            id=self.rid("issue"), org_id=self.org_id, record_name="PA-1718", record_type=RecordType.TICKET,
            external_record_id=f"jira-{self.run}", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.JIRA, connector_id=f"jira-{self.run}", mime_type=MimeTypes.BLOCKS.value,
            weburl=f"{SITE}/browse/PA-1718",
            related_external_records=[RelatedExternalRecord(
                external_record_id=pasted, record_type=RecordType.WEBPAGE, relation_type=LINKED_TO, weburl=pasted)],
        )

    def page(self) -> WebpageRecord:
        return WebpageRecord(
            id=self.rid("page"), org_id=self.org_id, record_name="Release plan",
            record_type=RecordType.CONFLUENCE_PAGE, external_record_id=f"conf-{self.run}", version=1,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.CONFLUENCE, connector_id=f"conf-{self.run}",
            mime_type=MimeTypes.HTML.value, weburl=PAGE_URL,
        )

    async def joined(self) -> bool:
        """Whether the issue has a ``LINKED_TO`` edge to the page."""
        f, t = self.rid("issue"), self.rid("page")
        if self.backend == "neo4j":
            rows = await self.graph.client.execute_query(
                "MATCH (:Record {id: $f})-[e:RECORD_LINK]->(:Record {id: $t}) WHERE e.relationshipType = $rel "
                "RETURN count(e) AS n", parameters={"f": f, "t": t, "rel": LINKED_TO})
            return rows[0]["n"] > 0
        rows = await self.graph.http_client.execute_aql(
            "FOR e IN recordLinks FILTER e._from == @f AND e._to == @t AND e.relationshipType == @rel "
            "COLLECT WITH COUNT INTO n RETURN n", {"f": f"records/{f}", "t": f"records/{t}", "rel": LINKED_TO})
        return rows[0] > 0


async def _remove(w: _World) -> None:
    ids = [w.rid("issue"), w.rid("page")]
    with contextlib.suppress(Exception):
        if w.backend == "neo4j":
            await w.graph.client.execute_query(
                "MATCH (n) WHERE (n:Record OR n:Ticket OR n:Webpage OR n:LinkState) AND n.id IN $ids DETACH DELETE n",
                parameters={"ids": ids})
            await w.graph.client.execute_query(
                "MATCH (k:LinkKey) WHERE k.orgId = $org DETACH DELETE k", parameters={"org": w.org_id})
            return
        for coll in ("linkRefs", "recordLinks", "isOfType"):
            await w.graph.http_client.execute_aql(
                f"FOR e IN {coll} FILTER PARSE_IDENTIFIER(e._from).key IN @ids REMOVE e IN {coll}", {"ids": ids})
        for coll in ("records", "tickets", "webpages", "linkStates"):
            with contextlib.suppress(Exception):
                await w.graph.http_client.execute_aql(
                    f"FOR d IN {coll} FILTER d._key IN @ids REMOVE d IN {coll}", {"ids": ids})
        await w.graph.http_client.execute_aql(
            "FOR d IN linkKeys FILTER d.orgId == @org REMOVE d IN linkKeys", {"org": w.org_id})


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    from tests.integration.real_graph import (
        backend_unavailable,
        connect_arango,
        connect_neo4j,
    )

    try:
        graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                       else connect_arango(logger, "cross_links_qa"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    run = uuid.uuid4().hex[:10]
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.messaging_producer = _Producer()
    processor.org_id = f"org-xl-{run}"
    monkeypatch.setattr(processor_module, "notify_kb_records_changed", AsyncMock())
    # A loaded test box must not leave the save's link work to the reconciler.
    monkeypatch.setattr(link_phase2, "MAX_LINK_PHASE2_SECONDS", 600)
    w = _World(graph=graph, backend=request.param, processor=processor, org_id=processor.org_id, run=run)
    try:
        yield w
    finally:
        await _remove(w)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            await disconnect()


async def test_an_issue_saved_before_the_page_it_pastes_gets_the_edge(world: _World) -> None:
    await world.processor.on_new_records([(world.issue(), [])])
    assert not await world.joined()

    await world.processor.on_new_records([(world.page(), [])])

    assert await world.joined()


# The forms a ticket pastes a page's address in, by the page's id (4242): its short link is the id's base64.
PAGE_FORMS = {
    "without a title": f"{SITE}/wiki/spaces/ENG/pages/4242",
    "its editor": f"{SITE}/wiki/spaces/ENG/pages/edit-v2/4242",
    "its short link": f"{SITE}/wiki/x/kh",
    "viewpage.action": f"{SITE}/wiki/pages/viewpage.action?pageId=4242",
}


@pytest.mark.parametrize("pasted", list(PAGE_FORMS.values()), ids=list(PAGE_FORMS))
async def test_an_issue_pasting_another_form_of_the_page_address_gets_the_edge(world: _World, pasted: str) -> None:
    await world.processor.on_new_records([(world.issue(pasted), [])])
    await world.processor.on_new_records([(world.page(), [])])

    assert await world.joined()


async def test_a_page_saved_before_the_issue_that_pastes_it_gets_the_edge(world: _World) -> None:
    await world.processor.on_new_records([(world.page(), [])])
    await world.processor.on_new_records([(world.issue(), [])])

    assert await world.joined()


async def test_a_resync_of_the_issue_without_the_address_drops_the_edge(world: _World) -> None:
    await world.processor.on_new_records([(world.issue(), [])])
    await world.processor.on_new_records([(world.page(), [])])
    issue = world.issue()
    issue.related_external_records = []
    issue.version = 2

    await world.processor.on_new_records([(issue, [])])

    assert not await world.joined()
