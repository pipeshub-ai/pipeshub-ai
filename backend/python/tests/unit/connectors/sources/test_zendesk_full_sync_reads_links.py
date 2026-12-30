"""A full Zendesk sync hands every ticket to the save with its links read, changed or not.

A full sync starts with the connector's sync points deleted. A link repair relies on
that sync re-reading the links of a ticket unchanged since the last sync: a ticket
skipped as unchanged, or handed over with ``related_external_records`` None, keeps
whatever links were stored.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    SavedRecords,
)
from app.connectors.sources.zendesk.connector import SYNC_POINT_KEY, ZendeskConnector
from app.models.entities import RecordType, TicketRecord
from tests.support.data_store import runs_in_its_transaction

UPDATED_AT = "2026-01-01T00:00:00Z"


def _response(data: dict | None = None, success: bool = True) -> MagicMock:
    resp = MagicMock()
    resp.success = success
    resp.data = data
    resp.error = None
    resp.status_code = 200
    resp.headers = {}
    return resp


def _saved_as_sent(batch: list, *, report: bool = False, **_: object) -> list | SavedRecords:
    saved = [record for record, _ in batch]
    return SavedRecords(saved, []) if report else saved


@pytest.fixture()
def connector() -> ZendeskConnector:
    processor = MagicMock()
    processor.org_id = "org-zd-1"
    processor.on_new_records = AsyncMock(side_effect=_saved_as_sent)
    processor.on_updated_record_permissions = AsyncMock()
    processor.clear_projected_properties = AsyncMock(return_value=0)
    processor.get_records_by_parent = AsyncMock(return_value=[])
    processor.get_groups_with_permission_to_node = AsyncMock(return_value=[])
    processor.skips_permission_writes = AsyncMock(return_value=False)

    config = AsyncMock()
    config.get_config = AsyncMock(return_value={
        "auth": {"authType": "OAUTH", "subdomain": "acme"},
        "credentials": {"access_token": "tok"},
    })
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=tx)
    tx.__aexit__ = AsyncMock(return_value=None)
    tx.get_edges_from_node = AsyncMock(return_value=[])
    tx.get_edges_to_node = AsyncMock(return_value=[])
    tx.get_records_by_record_type = AsyncMock(return_value=[])
    provider = runs_in_its_transaction(MagicMock())
    provider.transaction.return_value = tx

    with patch("app.connectors.sources.zendesk.connector.ZendeskApp"):
        zendesk = ZendeskConnector(
            logger=logging.getLogger("test.zendesk.full_sync_links"),
            data_entities_processor=processor,
            data_store_provider=provider,
            config_service=config,
            connector_id="zd-conn-1",
            scope="team",
            created_by="test-user",
        )
    zendesk._group_id_to_data = {"7": {"id": 7, "name": "Technical Support"}}

    # A full sync runs after its sync points were deleted.
    states: dict = {}

    async def read(key: str) -> dict:
        return dict(states.get(key, {}))

    async def update(key: str, value: dict) -> dict:
        states[key] = dict(value)
        return states[key]

    zendesk.records_sync_point.read_sync_point = AsyncMock(side_effect=read)
    zendesk.records_sync_point.update_sync_point = AsyncMock(side_effect=update)

    # Stored as the last sync left it: same updated time as Zendesk gives now.
    stored = MagicMock()
    stored.id = "stored-ticket-1"
    stored.version = 3
    stored.source_updated_at = zendesk._parse_datetime(UPDATED_AT)
    stored.external_record_id = "1"
    processor.get_record_by_external_id = AsyncMock(
        side_effect=lambda connector_id, external_record_id: stored if external_record_id == "1" else None
    )

    zendesk.external_client = MagicMock()
    zendesk.external_client.get_subdomain.return_value = "acme"
    zendesk.external_client.get_client.return_value.access_token = "tok"
    datasource = MagicMock()
    datasource.list_comments = AsyncMock(return_value=_response({"comments": []}))
    datasource.incremental_tickets = AsyncMock(return_value=_response({
        "tickets": [{
            "id": 1,
            "subject": "Printer down",
            "status": "open",
            "group_id": 7,
            "updated_at": UPDATED_AT,
            "problem_id": 9,
        }],
        "end_of_stream": True,
    }))
    zendesk.data_source = datasource
    return zendesk


@pytest.mark.asyncio
async def test_a_full_sync_hands_an_unchanged_ticket_to_the_save_with_its_links_read(connector: ZendeskConnector) -> None:
    # As _run_sync decides it: no ticket sync point means the sync points were reset.
    connector._rebuild_ticket_edges = not (
        await connector.records_sync_point.read_sync_point(SYNC_POINT_KEY)
    ).get("lastEndTime")

    await connector._sync_tickets()

    saved = [
        record
        for call in connector.data_entities_processor.on_new_records.await_args_list
        for record, _ in call.args[0]
        if isinstance(record, TicketRecord)
    ]
    assert [r.external_record_id for r in saved] == ["1"]
    ticket = saved[0]
    assert ticket.id == "stored-ticket-1"
    assert ticket.related_external_records is not None
    assert [(r.external_record_id, r.record_type, r.relation_type) for r in ticket.related_external_records] == [
        ("9", RecordType.TICKET, RecordRelations.CAUSED_BY),
    ]
