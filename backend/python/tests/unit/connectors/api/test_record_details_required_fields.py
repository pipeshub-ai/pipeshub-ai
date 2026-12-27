"""The record-details route answers every field GetRecordByIdResponseSchema requires.

Neo4j stores no null properties, so a record whose model value is null (a ticket's
`sizeInBytes`, a link's `mimeType`) comes back from the graph without the key. The spec
lists those fields as required and nullable, and the generated SDKs reject a 200 that
leaves one out.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.connectors.api import router as router_mod
from tests.support.openapi_spec import openapi_spec
from tests.support.record_access import InMemoryRecordAccess

RECORD_ID = "rec-ticket"

# A Jira ticket as Neo4j returns it: the null-valued fields are absent.
TICKET = {
    "id": RECORD_ID, "orgId": "org-1", "recordName": "PROJ-1 Fix login", "externalRecordId": "10001",
    "connectorId": "conn-1", "connectorName": "JIRA", "recordType": "TICKET", "origin": "CONNECTOR",
    "version": 0, "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "sourceCreatedAtTimestamp": 1,
    "sourceLastModifiedTimestamp": 1, "indexingStatus": "COMPLETED", "extractionStatus": "NOT_STARTED",
    "isDeleted": False, "isArchived": False,
}


def _record_schema() -> dict[str, Any]:
    return openapi_spec()["components"]["schemas"]["GetRecordByIdResponseSchema"]["properties"]["record"]


async def _details(stored: dict[str, Any]) -> dict[str, Any]:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"_key": RECORD_ID, "connectorId": "conn-1"})
    InMemoryRecordAccess().readable("u1", "org-1", RECORD_ID, **stored, ticketRecord={"status": "Open"}).serve(graph)
    container = SimpleNamespace(logger=lambda: MagicMock(), config_service=lambda: MagicMock())
    request = SimpleNamespace(
        state=SimpleNamespace(user={"userId": "u1", "orgId": "org-1"}),
        app=SimpleNamespace(container=container),
        headers={},
    )
    with patch.object(router_mod, "refuse_hidden_demo_record", new=AsyncMock()), \
            patch.object(router_mod, "refuse_outside_connection", new=AsyncMock()), \
            patch.object(router_mod, "hide_record_parents_outside_connection", new=AsyncMock()), \
            patch.object(router_mod, "hide_source_paths"), \
            patch.object(router_mod, "_stage_states_of", new=AsyncMock(return_value=[])):
        return await router_mod.get_record_by_id(RECORD_ID, request, x_record_content_open=None, graph_provider=graph)


async def test_a_ticket_without_size_answers_it_as_null() -> None:
    record = (await _details(TICKET))["record"]
    assert record["sizeInBytes"] is None
    assert record["mimeType"] is None
    assert record["webUrl"] is None
    assert record["isVLMOcrProcessed"] is None
    assert record["ticketRecord"] == {"status": "Open"}


async def test_the_answer_carries_every_field_the_spec_requires() -> None:
    record = (await _details(TICKET))["record"]
    missing = sorted(set(_record_schema()["required"]) - set(record))
    assert missing == [], "GetRecordByIdResponseSchema requires these: " + ", ".join(missing)


async def test_a_stored_value_is_kept() -> None:
    record = (await _details({**TICKET, "sizeInBytes": 42, "mimeType": "text/html"}))["record"]
    assert record["sizeInBytes"] == 42
    assert record["mimeType"] == "text/html"


def test_the_defaulted_fields_are_the_spec_s_required_nullable_ones() -> None:
    """A field the spec makes required and nullable later is defaulted here too, or this fails."""
    schema = _record_schema()
    required_nullable = {k for k in schema["required"] if schema["properties"][k].get("nullable")}
    assert required_nullable == set(router_mod.RECORD_FIELDS_ANSWERED_AS_NULL)


@pytest.mark.asyncio
async def test_a_ticket_read_through_a_publication_answers_every_required_field() -> None:
    record = (await router_mod._published_record_details(RECORD_ID, {"_key": RECORD_ID, **TICKET}))["record"]
    missing = sorted(set(_record_schema()["required"]) - set(record))
    assert missing == [], "GetRecordByIdResponseSchema requires these: " + ", ".join(missing)
    assert record["sizeInBytes"] is None
