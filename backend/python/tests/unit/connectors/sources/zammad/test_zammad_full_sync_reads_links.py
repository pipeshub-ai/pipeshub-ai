"""A full Zammad sync hands every ticket to the save with its links read, changed or not.

A full sync starts with the connector's sync points deleted. A link repair relies on
that sync re-reading the links of a ticket unchanged since the last sync: a ticket
skipped as unchanged, or handed over with ``related_external_records`` None, keeps
whatever links were stored.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.sources.zammad.connector import (
    ZAMMAD_LINK_TYPE_MAP,
    ZammadConnector,
)
from app.models.entities import RecordGroup, RecordGroupType, RecordType, TicketRecord

UPDATED_AT = "2026-01-01T00:00:00Z"


def _response(data: object) -> MagicMock:
    resp = MagicMock()
    resp.success = True
    resp.data = data
    resp.error = None
    resp.message = None
    return resp


@pytest.fixture()
def connector(mock_config_service: MagicMock) -> ZammadConnector:
    processor = MagicMock()
    processor.org_id = "org-zm-1"
    processor.on_new_records = AsyncMock()
    with patch("app.connectors.sources.zammad.connector.ZammadApp"):
        zammad = ZammadConnector(
            logger=logging.getLogger("test.zammad.full_sync_links"),
            data_entities_processor=processor,
            data_store_provider=MagicMock(),
            config_service=mock_config_service,
            connector_id="zm-conn-1",
            scope="team",
            created_by="test-user",
        )
    # A full sync runs after its sync points were deleted.
    zammad.tickets_sync_point = MagicMock()
    zammad.tickets_sync_point.read_sync_point = AsyncMock(return_value=None)
    zammad.tickets_sync_point.update_sync_point = AsyncMock()
    zammad.sync_filters = None
    zammad.indexing_filters = None
    zammad._fetch_ticket_attachments = AsyncMock(return_value=[])
    zammad._remove_tickets_gone_from_group = AsyncMock()

    # Stored as the last sync left it: same updated time as Zammad gives now.
    stored = MagicMock()
    stored.id = "stored-ticket-1"
    stored.version = 3
    stored.source_updated_at = zammad._parse_zammad_datetime(UPDATED_AT)
    processor.get_record_by_external_id = AsyncMock(return_value=stored)

    pages = iter([[{"id": 1, "title": "Printer down", "group_id": 5, "updated_at": UPDATED_AT}]])
    datasource = MagicMock()
    datasource.search_tickets = AsyncMock(side_effect=lambda **_: _response(next(pages, [])))
    datasource.list_links = AsyncMock(return_value=_response({
        "links": [{"link_type": "parent", "link_object": "Ticket", "link_object_value": 7}],
        "assets": {},
    }))
    zammad._get_fresh_datasource = AsyncMock(return_value=datasource)
    return zammad


@pytest.mark.asyncio
async def test_a_full_sync_hands_an_unchanged_ticket_to_the_save_with_its_links_read(connector: ZammadConnector) -> None:
    group = RecordGroup(
        name="Support",
        external_group_id="group_5",
        connector_name=connector.connector_name,
        connector_id=connector.connector_id,
        group_type=RecordGroupType.PROJECT,
    )

    await connector._sync_tickets_for_groups([(group, [])])

    saved = [
        record
        for call in connector.data_entities_processor.on_new_records.await_args_list
        for record, _ in call.args[0]
        if isinstance(record, TicketRecord)
    ]
    assert [r.external_record_id for r in saved] == ["1"]
    ticket = saved[0]
    assert ticket.id == "stored-ticket-1"
    assert ticket.version == 3
    assert ticket.related_external_records is not None
    assert [(r.external_record_id, r.record_type, r.relation_type) for r in ticket.related_external_records] == [
        ("7", RecordType.TICKET, ZAMMAD_LINK_TYPE_MAP["parent"]),
    ]
