"""Pausing a custom source stops pushes only: what is stored is still read, by the same people.

Every door that streams content asks ``refuse_connector_state``. A custom source's content is our own stored copy, so
being paused does not refuse it. A source that is being removed, or whose access is still being checked, stays closed,
and every other connector answers as before.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.api import router as router_mod
from app.models.entities import Record, RecordType
from tests.unit.connectors.api.test_record_details_content_open import (
    RECORD_ID,
    InMemoryRecordAccess,
    _details,
    _doc,
    _graph,
)

PAUSED = {"_key": "conn-1", "type": "Custom Source", "isActive": False, "name": "Feed"}
ITEM = _doc(connectorName=Connectors.CUSTOM_SOURCE.value)
GONE = {**PAUSED, "status": "DELETING"}
PENDING = {**PAUSED, "accessCheckPending": True}


def _record() -> Record:
    return Record(
        id=RECORD_ID, org_id="org-1", record_name="item", record_type=RecordType.FILE, external_record_id="e",
        version=1, origin="CONNECTOR", connector_name=Connectors.CUSTOM_SOURCE, connector_id="conn-1",
        mime_type="text/plain",
    )


async def _read(app_doc: dict, *, loaded: bool, monkeypatch: pytest.MonkeyPatch) -> object:
    """Download, Preview and an agent reading the file: the one dispatch they share."""
    connector = SimpleNamespace(stream_record=AsyncMock(return_value="bytes"), set_instance_name=MagicMock())
    monkeypatch.setattr(router_mod, "_ensure_connector_initialized", AsyncMock(return_value=connector))
    monkeypatch.setattr(router_mod, "_tag_instance_name", MagicMock())
    monkeypatch.setattr(router_mod, "_invoke_connector_stream", AsyncMock(return_value="bytes"))
    monkeypatch.setattr(router_mod, "_serve_record_bytes", AsyncMock(return_value="bytes"), raising=False)
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value=app_doc)
    request = SimpleNamespace(
        app=SimpleNamespace(
            container=SimpleNamespace(connectors_map={"conn-1": connector} if loaded else {}),
            state=SimpleNamespace(connector_registry=MagicMock()),
        ),
        headers={},
    )
    return await router_mod._resolve_record_content_response(
        record=_record(), org_id="org-1", user_id="u1", is_admin=False, convert_to=None, version=None,
        request=request, config_service=MagicMock(), graph_provider=graph,
    )


@pytest.mark.parametrize("loaded", [True, False], ids=["loaded", "not-loaded"])
async def test_a_paused_source_is_read(loaded: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _read(PAUSED, loaded=loaded, monkeypatch=monkeypatch) == "bytes"


# No case for a loaded connector with the access check pending: these flags do not judge it, the access check closes its records.
@pytest.mark.parametrize(
    ("app_doc", "loaded"), [(GONE, True), (GONE, False), (PENDING, False)],
    ids=["loaded-being-removed", "not-loaded-being-removed", "not-loaded-access-check-pending"],
)
async def test_a_closed_source_is_not_read(app_doc: dict, loaded: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(HTTPException) as exc:
        await _read(app_doc, loaded=loaded, monkeypatch=monkeypatch)
    assert exc.value.status_code == 409


async def test_a_paused_built_in_connector_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(HTTPException) as exc:
        await _read({**PAUSED, "type": "Slack"}, loaded=False, monkeypatch=monkeypatch)
    assert exc.value.status_code == 409
    assert "currently disabled" in exc.value.detail


async def test_the_details_call_of_a_preview_answers_for_a_paused_source() -> None:
    out = await _details(_graph(ITEM, PAUSED), "1")
    assert out["record"]["id"] == RECORD_ID


async def test_the_details_call_of_a_source_being_removed_is_refused() -> None:
    with pytest.raises(HTTPException) as exc:
        await _details(_graph(ITEM, GONE), "1")
    assert exc.value.status_code == 409


async def test_someone_without_access_still_gets_nothing() -> None:
    graph = _graph(ITEM, PAUSED)
    InMemoryRecordAccess().user("u1", "org-1").record(RECORD_ID, "org-1").serve(graph)
    with pytest.raises(HTTPException) as exc:
        await _details(graph, "1")
    assert exc.value.status_code == 404


async def test_the_buffer_read_refuses_a_source_being_removed_that_is_still_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = SimpleNamespace(stream_record=AsyncMock(return_value="bytes"))
    monkeypatch.setattr(router_mod, "get_record_or_503", AsyncMock(return_value=_record()))
    monkeypatch.setattr(router_mod, "get_org_or_503", AsyncMock(return_value={"_key": "org-1"}))
    monkeypatch.setattr(router_mod, "_get_streaming_connector", AsyncMock(return_value=connector))

    async def get_document(key: str, collection: str, *_a: object, **_k: object) -> dict | None:
        return GONE if collection == CollectionNames.APPS.value else None

    graph = MagicMock()
    graph.get_document = AsyncMock(side_effect=get_document)
    request = SimpleNamespace(app=SimpleNamespace(container=MagicMock(), state=SimpleNamespace(connector_registry=MagicMock())), headers={})

    with pytest.raises(HTTPException) as exc:
        await router_mod.stream_record_internal(
            request, RECORD_ID, graph_provider=graph, config_service=MagicMock(), claims={"orgId": "org-1"},
        )

    assert exc.value.status_code == 409
    connector.stream_record.assert_not_awaited()


@pytest.mark.parametrize("is_custom", [True, False], ids=["custom-source", "built-in"])
async def test_a_reader_who_may_not_change_the_source_opens_one_that_is_not_in_memory(
    is_custom: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused source is taken out of memory. The registry refuses a change by such a reader, and opening the content
    must not need one."""
    connector = SimpleNamespace(test_connection_and_access=AsyncMock(return_value=True), last_action_items=None)
    monkeypatch.setattr(router_mod.ConnectorFactory, "create_connector", AsyncMock(return_value=connector))
    for name in ("resolve_config_service", "build_graph_data_store", "get_data_entities_processor_cls"):
        monkeypatch.setattr(router_mod, name, MagicMock())
    monkeypatch.setattr(router_mod, "init_connector", AsyncMock(return_value=True))
    monkeypatch.setattr(router_mod, "dispose_connector", AsyncMock())
    app_doc = PAUSED if is_custom else {**PAUSED, "type": "Slack"}
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value=app_doc)
    registry = MagicMock()
    registry.update_connector_instance = AsyncMock(return_value=None)  # no right to change it
    container = SimpleNamespace(connectors_map={}, connector_notification_service=MagicMock())

    async def open_it() -> object:
        return await router_mod._ensure_connector_initialized(
            container=container, connector_id="conn-1", connector_type=app_doc["type"], connector_registry=registry,
            graph_provider=graph, user_id="u1", org_id="org-1", is_admin=False, logger=MagicMock(),
        )

    if is_custom:
        assert await open_it() is connector
        registry.update_connector_instance.assert_not_awaited()
    else:
        with pytest.raises(HTTPException) as exc:
            await open_it()
        assert exc.value.status_code == 500


@pytest.mark.parametrize(
    ("now", "status"), [(PAUSED, None), (GONE, 409), (PENDING, 409), (None, 404), ({**PAUSED, "orgId": "org-2"}, 404)],
    ids=["still-paused", "being-removed", "access-check-pending", "gone", "of-another-organization"],
)
async def test_a_source_that_closes_while_a_file_read_loads_it_is_not_kept(
    now: dict | None, status: int | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: list[dict | None] = [PAUSED]
    connector = SimpleNamespace(test_connection_and_access=AsyncMock(return_value=True), last_action_items=None)

    async def init(_connector: object) -> bool:
        stored[0] = now
        return True

    monkeypatch.setattr(router_mod.ConnectorFactory, "create_connector", AsyncMock(return_value=connector))
    for name in ("resolve_config_service", "build_graph_data_store", "get_data_entities_processor_cls"):
        monkeypatch.setattr(router_mod, name, MagicMock())
    monkeypatch.setattr(router_mod, "init_connector", init)
    dispose = AsyncMock()
    monkeypatch.setattr(router_mod, "dispose_connector", dispose)
    graph = MagicMock()
    graph.get_document = AsyncMock(side_effect=lambda *_a, **_k: stored[0])
    container = SimpleNamespace(connectors_map={}, connector_notification_service=MagicMock())

    async def open_it() -> object:
        return await router_mod._get_streaming_connector(
            container, "conn-1", PAUSED, MagicMock(), graph, "u1", "org-1", is_admin=False, logger=MagicMock(),
        )

    monkeypatch.setattr(router_mod, "_tag_instance_name", MagicMock())
    if status is None:
        assert await open_it() is connector
        assert container.connectors_map == {"conn-1": connector}
        return
    with pytest.raises(HTTPException) as exc:
        await open_it()
    assert exc.value.status_code == status
    assert container.connectors_map == {}
    dispose.assert_awaited_once_with(connector)
