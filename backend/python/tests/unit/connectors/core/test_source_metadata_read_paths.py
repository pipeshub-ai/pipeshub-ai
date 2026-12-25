"""Every async read path readies the source metadata reader for the record's own org before it shows the record, gives
it a copy of the fields, and goes on without them when the reader cannot be readied."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.navigator import GraphNavigator
from app.agents.actions.knowledge_graph.resolver import RecordResolver
from app.api.routes.search import SearchQuery, search
from app.connectors.api import router
from app.connectors.core.base import source_metadata as hook
from app.connectors.sources.localKB.api.kb_router import update_record
from app.models.entities import Record
from app.services.graph_db.common.utils import api_record
from app.utils import chat_helpers
from app.utils.chat_helpers import (
    _build_linked_record_context_metadata,
    _build_record_dict_from_graph_base,
    create_record_instance_from_dict,
    describe_search_records,
    get_record,
)
from tests.support.record_access import InMemoryRecordAccess

FIELDS = {"version": "2.3", "hidden": "secret"}
DOC = {
    "_key": "r1", "id": "r1", "orgId": "org-a", "recordName": "Plan", "recordType": "FILE", "connectorName": "DRIVE",
    "connectorId": "c1", "origin": "CONNECTOR", "version": 1, "externalRecordId": "x1", "mimeType": "application/pdf",
    "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
}


class _Settings(hook.KeepHeldMetadata):
    """A reader that decides by settings it loads in ``ready``, and hides a key by dropping it from the map it is given."""

    def __init__(self, *, down: bool = False) -> None:
        self.loaded: list[str | None] = []
        self.down = down

    async def ready(self, org_id: str | None) -> None:
        if self.down:
            raise ConnectionError("settings store is down")
        self.loaded.append(org_id)

    def shown_fields(self, fields: dict[str, Any], org_id: str | None) -> dict[str, Any]:
        assert org_id in self.loaded, f"asked for {org_id!r} before it was ready"
        fields.pop("hidden", None)
        return fields

    def context_lines(self, fields: dict[str, Any]) -> list[str]:
        return [f"{name}: {value}" for name, value in fields.items()]


@pytest.fixture(params=[False, True], ids=["ready", "settings down"])
def reader(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> _Settings:
    made = _Settings(down=request.param)
    monkeypatch.setattr(hook, "source_metadata", lambda: made)
    monkeypatch.setattr(chat_helpers, "source_metadata", lambda: made)
    return made


def _doc(**fields: object) -> dict[str, Any]:
    return {**DOC, "editionFields": dict(FIELDS), **fields}


def _shown(reader: _Settings) -> dict[str, str] | None:
    return None if reader.down else {"version": "2.3"}


def _request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "org-a"}
    request.app.container.logger.return_value = MagicMock()
    return request


def _in_header(reader: _Settings, header: str | None) -> None:
    assert header and "Plan" in header
    assert "secret" not in header
    assert ("version: 2.3" in header) is not reader.down


def test_a_reader_may_drop_a_key_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _Settings()
    reader.loaded.append("org-a")
    monkeypatch.setattr(hook, "source_metadata", lambda: reader)
    stored = _doc()
    assert api_record(stored)["editionFields"] == {"version": "2.3"}
    assert stored["editionFields"] == FIELDS


def test_a_reader_may_change_a_nested_value_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    class _EmptiesLists(hook.KeepHeldMetadata):
        def shown_fields(self, fields: dict[str, Any], org_id: str | None) -> dict[str, Any]:
            fields["labels"].clear()
            return fields

    monkeypatch.setattr(hook, "source_metadata", _EmptiesLists)
    stored = _doc(editionFields={"labels": ["internal"]})
    assert api_record(stored)["editionFields"] == {"labels": []}
    record = Record.from_arango_base_record(stored)
    record.to_llm_context()
    assert stored["editionFields"] == record.edition_fields == {"labels": ["internal"]}


async def test_a_search_document_is_shown_without_what_a_reader_dropped_in_place(reader: _Settings) -> None:
    doc = _doc()
    await describe_search_records([doc], None, "org-a", user_id="u1")
    assert doc.get("editionFields") == _shown(reader)
    assert doc.get("headerDetails") == (None if reader.down else ["version: 2.3"])


async def test_a_reader_that_is_down_is_not_asked_for_records_without_fields_and_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    down = _Settings(down=True)
    down.ready = AsyncMock(side_effect=ConnectionError("settings store is down"))
    monkeypatch.setattr(hook, "source_metadata", lambda: down)
    with caplog.at_level(logging.WARNING):
        await hook.prepare_shown_fields([dict(DOC), None, _doc(), _doc(_key="r2")])
    down.ready.assert_awaited_once_with("org-a")
    lines = [r for r in caplog.records if r.getMessage().startswith("source_metadata.withheld")]
    assert len(lines) == 1 and "settings store" not in lines[0].getMessage()


async def test_the_details_of_a_published_record(reader: _Settings) -> None:
    graph = MagicMock()
    InMemoryRecordAccess().user("u1", "org-a").record("r1", "org-a").serve(graph)
    graph.get_document = AsyncMock(return_value=_doc())
    with patch.object(router, "_publication_raw_read", AsyncMock()), \
            patch.object(router, "refuse_hidden_demo_record", AsyncMock()), \
            patch.object(router, "refuse_outside_connection", AsyncMock()), \
            patch.object(router, "note_version_time_demand", AsyncMock()):
        details = await router.get_record_by_id("r1", _request(), x_record_content_open=None, graph_provider=graph)
    assert details["permissions"][0]["accessType"] == "PUBLICATION"
    assert details["record"].get("editionFields") == _shown(reader)


async def test_the_answer_of_a_record_update(reader: _Settings) -> None:
    graph = MagicMock(_get_kb_context_for_record=AsyncMock(return_value=None))
    request = _request()
    request.app.state.graph_provider = graph
    request.json = AsyncMock(return_value={"updates": {"recordName": "Plan"}})
    service = MagicMock(update_record=AsyncMock(return_value={"success": True, "updatedRecord": _doc()}))
    response = await update_record("r1", request, kb_service=service, kafka_service=MagicMock())
    assert response["updatedRecord"].get("editionFields") == _shown(reader)


async def test_a_search_response_with_records_the_retrieval_did_not_describe(reader: _Settings) -> None:
    found = {
        "searchResults": [{"content": "x", "score": 0.9, "virtual_record_id": "v1", "block_index": 0,
                           "metadata": {"recordId": "r1", "virtualRecordId": "v1"}}],
        "records": [_doc(virtualRecordId="v1")], "virtual_to_record_map": {"v1": _doc(virtualRecordId="v1")},
        "status": "success", "status_code": 200, "message": "ok",
    }
    retrieval = SimpleNamespace(search_with_filters=AsyncMock(return_value=found))
    response = await search(
        request=_request(), body=SearchQuery(query="q", rewriteQuery=False), retrieval_service=retrieval,
        graph_provider=MagicMock(),
    )
    body = json.loads(response.body)
    assert response.status_code == 200
    assert body["records"][0].get("editionFields") == _shown(reader)
    assert body["virtual_to_record_map"]["v1"].get("editionFields") == _shown(reader)


async def test_a_record_read_for_the_model(reader: _Settings) -> None:
    blob = AsyncMock()
    blob.get_record_from_storage = AsyncMock(return_value={
        "id": "r1", "virtual_record_id": "v1", "record_name": "Plan", "record_type": "FILE",
        "block_containers": {"blocks": [], "block_groups": []},
    })
    found: dict[str, Any] = {}
    # No type document, as for a page or a comment: the header is built by the generic constructor.
    await get_record("v1", found, blob, "org-a", {"v1": _doc()})
    assert found["v1"].get("edition_fields") == _shown(reader)
    _in_header(reader, found["v1"]["context_metadata"])


async def test_a_linked_record(reader: _Settings) -> None:
    graph = MagicMock(get_document=AsyncMock(return_value=None))
    _in_header(reader, await _build_linked_record_context_metadata("r1", graph, {"r1": _doc()}, None))


async def test_a_record_looked_up_and_one_browsed_to(reader: _Settings) -> None:
    def typed() -> Record:
        return Record.from_arango_base_record(_doc())

    match = await RecordResolver(AsyncMock(), AsyncMock(), "org-a", "u1", "ukey", [])._match(typed(), "r1")
    assert match is not None
    _in_header(reader, match.context_block)
    navigator = GraphNavigator.__new__(GraphNavigator)
    navigator._graph = MagicMock(get_record_by_id=AsyncMock(return_value=typed()))
    navigator._frontend_url = None
    _in_header(reader, await navigator._context_block("r1"))


@pytest.mark.parametrize("record_type", ["CONFLUENCE_PAGE", "FILE"])
def test_a_record_built_from_its_graph_document_keeps_its_org(record_type: str) -> None:
    built = create_record_instance_from_dict(_build_record_dict_from_graph_base({**DOC, "recordType": record_type}))
    assert built is not None and built.org_id == "org-a"
