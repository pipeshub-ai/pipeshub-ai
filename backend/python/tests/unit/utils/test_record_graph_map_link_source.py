"""A record read from the graph and handed to ``get_record`` as a graph map keeps the source name its document held.

A parser reads a missing or unknown ``connectorName`` as the knowledge base so the record still loads, and the
knowledge base keeps its stored link. The map ``get_record`` reads must carry the stored name (missing stays
missing), or the fetched header, the citation and the retrieval frame print a folder-spelling link again.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from app.models.entities import FileRecord, Record, answered_link
from app.utils import fetch_slack_thread
from app.utils.chat_helpers import (
    create_record_instance_from_dict,
    get_enhanced_metadata,
)

_SHAREPOINT_URL = "https://contoso.sharepoint.com/sites/Board/Shared%20Documents/Board%20Secret/plan.docx"
_BOX_URL = "https://app.box.com/file/42"
_FILE_DOC = {"_key": "r1", "orgId": "o1", "name": "plan.docx", "isFile": True, "extension": "docx"}


def _base_doc(conn: object, web_url: str) -> dict[str, Any]:
    doc = {
        "_key": "r1", "orgId": "o1", "recordName": "plan.docx", "recordType": "FILE",
        "externalRecordId": "ext-1", "version": 1, "origin": "CONNECTOR", "connectorId": "c1",
        "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "webUrl": web_url, "virtualRecordId": "vr1", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        "connectorName": conn,
    }
    return {k: v for k, v in doc.items() if v is not None}


def _parsed(conn: object, web_url: str = _SHAREPOINT_URL) -> FileRecord:
    return FileRecord.from_arango_record(_FILE_DOC, _base_doc(conn, web_url))


class _Graph:
    def __init__(self, record: Record) -> None:
        self._record = record
        # The record's app as the store holds it: the link rule reads it (``learn_app_types`` in ``get_record``).
        self._app_type = "Box" if record.weburl == _BOX_URL else "SharePoint Online"

    async def get_record_by_id(self, record_id: str) -> Record | None:
        return self._record if record_id == "r1" else None

    async def get_document(self, document_key: str, collection: str) -> dict[str, Any] | None:
        if collection == "apps" and document_key == "c1":
            return {"_key": "c1", "type": self._app_type}
        return dict(_FILE_DOC) if collection == "files" and document_key == "r1" else None


class _Reader:
    async def read_record(self, vrid: str, org_id: str, lookup: object = None) -> dict[str, Any]:
        # The stored copy's own fields lose to the graph map's.
        return {"id": "r1", "record_name": "plan.docx", "connector_name": "KB", "weburl": _SHAREPOINT_URL,
                "block_containers": {"blocks": [], "block_groups": []}}


async def _fetched_via_slack_thread(record: Record) -> dict[str, Any]:
    with patch("app.utils.chat_helpers.record_artifact_reader", return_value=_Reader()):
        out = await fetch_slack_thread._fetch_record_by_id("r1", _Graph(record), object(), "o1", {}, None)
    assert out is not None
    return out


def _reader_links(record: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """The header, the citation link and the retrieval frame link a reader is given for a fetched record."""
    citation = get_enhanced_metadata(record, None, {}).get("webUrl")
    frame = answered_link(record.get("weburl"), record.get("hide_weburl"), record.get("connector_name"), record["id"],
                          connector_id=record.get("connector_id"))
    return record.get("context_metadata") or "", citation, frame


@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR"])
@pytest.mark.asyncio
async def test_a_slack_thread_fetch_of_a_record_with_no_known_source_gives_its_page(conn: object) -> None:
    header, citation, frame = _reader_links(await _fetched_via_slack_thread(_parsed(conn)))
    assert "sharepoint.com" not in header and "Board%20Secret" not in header
    assert "Web URL: /record/r1" in header
    assert citation == "/record/r1"
    assert frame == "/record/r1"


@pytest.mark.asyncio
async def test_a_slack_thread_fetch_of_a_source_that_keeps_its_link_keeps_it() -> None:
    header, citation, frame = _reader_links(await _fetched_via_slack_thread(_parsed("BOX", _BOX_URL)))
    assert f"Web URL: {_BOX_URL}" in header
    assert citation is not None and citation.startswith(_BOX_URL)
    assert frame == _BOX_URL


@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR"])
def test_the_graph_map_carries_the_name_the_document_held(conn: object) -> None:
    from app.utils.chat_helpers import record_graph_map

    record = _parsed(conn)
    assert record.connector_name.value == "KB"
    graph_map = record_graph_map(record, "r1")
    assert graph_map["connectorName"] == conn
    assert graph_map["webUrl"] == _SHAREPOINT_URL and graph_map["id"] == "r1"


def test_the_graph_map_of_a_record_a_connector_built_reads_its_own_source() -> None:
    from app.utils.chat_helpers import record_graph_map

    record = _parsed("BOX", _BOX_URL)
    built = Record(**{k: getattr(record, k) for k in ("id", "org_id", "record_name", "record_type",
                                                      "external_record_id", "connector_name", "connector_id",
                                                      "weburl", "origin", "version")})
    assert record_graph_map(built, "r1")["connectorName"] == "BOX"
    # A dump has lost the name the document held (``held_name``): it names no source, so it keeps no link.
    assert record_graph_map(record.model_dump(), "r1")["connectorName"] is None


def test_a_header_built_from_an_unknown_source_name_loads_and_gives_its_page() -> None:
    record = create_record_instance_from_dict(
        {"id": "r1", "record_name": "plan.docx", "record_type": "FILE", "weburl": _SHAREPOINT_URL,
         "connector_name": "NEW_CONNECTOR", "origin": "CONNECTOR", "version": 1},
        dict(_FILE_DOC),
    )
    assert record is not None
    context = record.to_llm_context(frontend_url=None)
    assert "sharepoint.com" not in context and "Web URL: /record/r1" in context
