"""The record API serves the source's version time only while it is valid for the content the record holds.

A stored time read for another revision, a record whose read is still owed, and the two bookkeeping fields
(the revision the time was read for, the marker of an owed read) are never answered. A date an uploader stated
is answered under its own keys.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import jsonschema
import pytest
from fastapi import HTTPException

from app.connectors.api import router as router_mod
from app.services.graph_db.common.utils import (
    INTERNAL_RECORD_FIELDS,
    api_record,
    api_records,
)
from tests.support.openapi_spec import openapi_spec
from tests.support.record_access import InMemoryRecordAccess

RECORD_ID = "rec-file"
SAVED = 1_780_000_000_000

FILE = {
    "id": RECORD_ID, "orgId": "org-1", "recordName": "plan.docx", "externalRecordId": "item-1",
    "externalRevisionId": "etag-2", "connectorId": "conn-1", "connectorName": "DRIVE", "recordType": "FILE",
    "origin": "CONNECTOR", "version": 2, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    "sourceCreatedAtTimestamp": 1, "sourceLastModifiedTimestamp": 1, "indexingStatus": "COMPLETED",
    "extractionStatus": "NOT_STARTED", "isDeleted": False, "isArchived": False,
}
VALID = {"sourceVersionTimestamp": SAVED, "sourceVersionRevisionId": "etag-2"}
STALE = [
    {"sourceVersionTimestamp": SAVED, "sourceVersionRevisionId": "etag-1"},     # read for older content
    {"sourceVersionTimestamp": SAVED},                                           # written by an older image
    {**VALID, "sourceVersionPendingAt": SAVED},                                  # a read is owed
    {**VALID, "externalRevisionId": ""},                                         # an empty revision never matches
]
BOOKKEEPING = ("sourceVersionRevisionId", "sourceVersionPendingAt", "statedDocumentDateBy", "statedDocumentTimestamp")


def _record_schema() -> dict[str, Any]:
    return openapi_spec()["components"]["schemas"]["GetRecordByIdResponseSchema"]["properties"]["record"]


async def _details(stored: dict[str, Any]) -> dict[str, Any]:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"_key": RECORD_ID, "connectorId": "conn-1"})
    InMemoryRecordAccess().readable("u1", "org-1", RECORD_ID, **stored).serve(graph)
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
            patch.object(router_mod, "note_version_time_demand", new=AsyncMock()), \
            patch.object(router_mod, "_stage_states_of", new=AsyncMock(return_value=[])):
        return await router_mod.get_record_by_id(RECORD_ID, request, x_record_content_open=None, graph_provider=graph)


async def test_a_valid_version_time_is_answered() -> None:
    record = (await _details({**FILE, **VALID}))["record"]
    assert record["sourceVersionTimestamp"] == SAVED
    assert not set(BOOKKEEPING) & record.keys()


@pytest.mark.parametrize("stored", STALE)
async def test_a_time_not_valid_for_the_content_held_is_never_answered(stored: dict) -> None:
    record = (await _details({**FILE, **stored}))["record"]
    assert "sourceVersionTimestamp" not in record
    assert not set(BOOKKEEPING) & record.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [VALID, *STALE])
async def test_published_record_details_follows_the_same_rule(stored: dict) -> None:
    doc = {"_key": RECORD_ID, **FILE, **stored}
    record = (await router_mod._published_record_details(RECORD_ID, doc))["record"]
    assert record.get("sourceVersionTimestamp") == (SAVED if stored is VALID else None)
    assert not set(BOOKKEEPING) & record.keys()


def test_search_records_follow_the_same_rule() -> None:
    assert api_records([{**FILE, **VALID}])[0]["sourceVersionTimestamp"] == SAVED
    for stored in STALE:
        assert "sourceVersionTimestamp" not in api_records({"v": {**FILE, **stored}})["v"]


def test_the_stored_document_is_left_untouched() -> None:
    stored = {**FILE, **STALE[0]}
    api_record(stored)
    assert stored["sourceVersionTimestamp"] == SAVED


def test_the_bookkeeping_fields_are_internal() -> None:
    """Pinned: the revision a time was read for, the owed-read marker and who stated a document date are never answered;
    the version time and the stated day are."""
    assert set(BOOKKEEPING) <= INTERNAL_RECORD_FIELDS
    assert not {"sourceVersionTimestamp", "statedDocumentDate", "statedDocumentDateVia"} & INTERNAL_RECORD_FIELDS


async def test_a_stated_document_date_is_answered_under_its_own_keys() -> None:
    kb = {**FILE, "origin": "UPLOAD", "connectorName": "KB", "statedDocumentTimestamp": 1_779_926_400_000,
          "statedDocumentDateBy": "u1", "statedDocumentDateVia": "user"}
    record = (await _details(kb))["record"]
    assert (record["statedDocumentDate"], record["statedDocumentDateVia"]) == ("2026-05-28", "user")
    # Who stated it is never answered to a reader.
    assert "statedDocumentDateBy" not in record
    assert "sourceVersionTimestamp" not in record


def test_the_spec_declares_the_answered_fields() -> None:
    props = _record_schema()["properties"]
    assert props["sourceVersionTimestamp"]["type"] == "integer" and props["sourceVersionTimestamp"]["format"] == "int64"
    assert props["sourceVersionTimestamp"]["nullable"] is True
    stated = props["statedDocumentDate"]
    assert stated["type"] == "string" and stated["format"] == "date" and stated["nullable"] is True
    assert set(props["statedDocumentDateVia"]["enum"]) >= {"user", "app"}
    assert not set(BOOKKEEPING) & props.keys()
    record = openapi_spec()["components"]["schemas"]["Record"]["properties"]
    assert {"sourceVersionTimestamp", "statedDocumentDate", "statedDocumentDateVia"} <= record.keys()
    assert not set(BOOKKEEPING) & record.keys()


async def test_a_recorded_answer_validates_against_the_spec() -> None:
    """The response schema refuses fields it does not list, so the answer with every new field must validate."""
    kb = {**FILE, **VALID, "statedDocumentTimestamp": 1_779_926_400_000, "statedDocumentDateBy": "u1", "statedDocumentDateVia": "app"}
    record = (await _details(kb))["record"]
    schema = _openapi_to_jsonschema(_record_schema())
    jsonschema.validate(record, schema)


async def test_an_answer_whose_stated_origin_is_null_validates_against_the_spec() -> None:
    kb = {**FILE, **VALID, "statedDocumentTimestamp": 1_779_926_400_000, "statedDocumentDateVia": None}
    record = (await _details(kb))["record"]
    assert record["statedDocumentDateVia"] is None
    jsonschema.validate(record, _openapi_to_jsonschema(_record_schema()))
    record_schema = _openapi_to_jsonschema(openapi_spec()["components"]["schemas"]["Record"])
    jsonschema.validate({"statedDocumentDateVia": None}, {**record_schema, "required": []})


def _openapi_to_jsonschema(node: Any) -> Any:  # noqa: ANN401
    """Enough of OpenAPI 3.0 for this schema: `nullable` becomes a null type, `$ref` is resolved."""
    if isinstance(node, list):
        return [_openapi_to_jsonschema(n) for n in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = node["$ref"].rsplit("/", 1)[1]
        return _openapi_to_jsonschema(openapi_spec()["components"]["schemas"][name])
    out = {k: _openapi_to_jsonschema(v) for k, v in node.items() if k not in ("nullable", "example", "format")}
    if node.get("nullable") and "type" in out:
        # As OpenAPI 3.0 validators read it: `nullable` admits null for the type, not for an `enum`, which must list null itself.
        out["type"] = [out["type"], "null"]
    return out


async def test_opening_a_record_notes_it_for_the_demand_lane() -> None:
    """The route hands the stored document to the demand lane, which keeps it only while a read is owed."""
    noted = AsyncMock()
    graph = AsyncMock()
    stored = {"_key": RECORD_ID, "connectorId": "conn-1", "sourceVersionPendingAt": 5}
    graph.get_document = AsyncMock(return_value=stored)
    InMemoryRecordAccess().readable("u1", "org-1", RECORD_ID, **FILE).serve(graph)
    container = SimpleNamespace(logger=lambda: MagicMock(), config_service=lambda: MagicMock())
    request = SimpleNamespace(state=SimpleNamespace(user={"userId": "u1", "orgId": "org-1"}), app=SimpleNamespace(container=container), headers={})
    with patch.object(router_mod, "refuse_hidden_demo_record", new=AsyncMock()), \
            patch.object(router_mod, "refuse_outside_connection", new=AsyncMock()), \
            patch.object(router_mod, "hide_record_parents_outside_connection", new=AsyncMock()), \
            patch.object(router_mod, "hide_source_paths"), \
            patch.object(router_mod, "note_version_time_demand", new=noted), \
            patch.object(router_mod, "_stage_states_of", new=AsyncMock(return_value=[])):
        await router_mod.get_record_by_id(RECORD_ID, request, x_record_content_open=None, graph_provider=graph)
    noted.assert_awaited_once_with([stored])


async def test_a_caller_without_access_leaves_no_lane_entry() -> None:
    """Only a record the caller may read is noted: a caller without a grant gets the 404 and the lane is never written."""
    noted = AsyncMock()
    graph = AsyncMock()
    stored = {"_key": RECORD_ID, "connectorId": "conn-1", "sourceVersionPendingAt": 5}
    graph.get_document = AsyncMock(return_value=stored)
    InMemoryRecordAccess().readable("u1", "org-1", RECORD_ID, **FILE).serve(graph)
    container = SimpleNamespace(logger=lambda: MagicMock(), config_service=lambda: MagicMock())
    request = SimpleNamespace(state=SimpleNamespace(user={"userId": "u2", "orgId": "org-1"}), app=SimpleNamespace(container=container), headers={})
    with patch.object(router_mod, "refuse_hidden_demo_record", new=AsyncMock()), \
            patch.object(router_mod, "refuse_outside_connection", new=AsyncMock()), \
            patch.object(router_mod, "hide_record_parents_outside_connection", new=AsyncMock()), \
            patch.object(router_mod, "hide_source_paths"), \
            patch.object(router_mod, "_publication_raw_read", new=AsyncMock(side_effect=HTTPException(status_code=404))), \
            patch.object(router_mod, "note_version_time_demand", new=noted), \
            patch.object(router_mod, "_stage_states_of", new=AsyncMock(return_value=[])), \
            pytest.raises(HTTPException) as refused:
        await router_mod.get_record_by_id(RECORD_ID, request, x_record_content_open=None, graph_provider=graph)
    assert refused.value.status_code == 404
    noted.assert_not_awaited()


def test_a_stated_day_stays_the_same_day_for_a_client_west_of_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stored as epoch ms at 00:00 UTC of 2026-12-19; answered as "2026-12-19" whatever the process's time zone, so a
    client at UTC-8 that reads the string gets the 19th, not the 18th (which `new Date(ms)` would show it)."""
    import time

    stored = {**FILE, "statedDocumentTimestamp": 1_797_638_400_000, "statedDocumentDateVia": "user"}
    for zone in ("America/Los_Angeles", "Etc/GMT+8", "Pacific/Kiritimati", "UTC"):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        assert api_record(stored)["statedDocumentDate"] == "2026-12-19", zone
    monkeypatch.delenv("TZ")
    time.tzset()


def test_a_stored_value_that_is_no_stated_day_is_not_answered() -> None:
    for bad in (1_797_638_400_001, 1_797_638_400_000.5, float("nan"), float("inf"), "2026-12-19", True, None):
        assert "statedDocumentDate" not in api_record({**FILE, "statedDocumentTimestamp": bad})


async def test_a_reader_admitted_by_a_publication_notes_the_record_too() -> None:
    """A full publication admits a reader without a grant: the record is served to them, so it is noted like any other."""
    noted = AsyncMock()
    graph = AsyncMock()
    stored = {"_key": RECORD_ID, "connectorId": "conn-1", "sourceVersionPendingAt": 5}
    graph.get_document = AsyncMock(return_value=stored)
    InMemoryRecordAccess().readable("u1", "org-1", RECORD_ID, **FILE).serve(graph)
    container = SimpleNamespace(logger=lambda: MagicMock(), config_service=lambda: MagicMock())
    request = SimpleNamespace(state=SimpleNamespace(user={"userId": "u2", "orgId": "org-1"}), app=SimpleNamespace(container=container), headers={})
    with patch.object(router_mod, "refuse_hidden_demo_record", new=AsyncMock()), \
            patch.object(router_mod, "refuse_outside_connection", new=AsyncMock()), \
            patch.object(router_mod, "_publication_raw_read", new=AsyncMock(return_value=None)), \
            patch.object(router_mod, "_published_record_details", return_value={"record": {"_key": RECORD_ID}}), \
            patch.object(router_mod, "note_version_time_demand", new=noted):
        await router_mod.get_record_by_id(RECORD_ID, request, x_record_content_open=None, graph_provider=graph)
    noted.assert_awaited_once_with([stored])
