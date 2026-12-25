"""The routes that hand a record's blocks to a reader, over a graph that decides access: the answer names the linked
records this reader can open and no other, and a run of a connected app with a limit gets no more than the limit."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.api import router
from app.models.entities import RecordType
from tests.support.record_access import InMemoryRecordAccess

DEAL, APP = "lr-deal", "lr-app"
LINKED = {"lr-own": "Alpha case", "lr-other-app": "Beta file", "lr-closed": "Gamma contract"}
CLAIMS = {"orgId": "org-1", "userId": "u1", "scopes": ["record:content"]}


def world(monkeypatch: pytest.MonkeyPatch, user: dict[str, Any]) -> tuple[MagicMock, SimpleNamespace, AsyncMock]:
    """u1 reads the deal, a case beside it and a file of another app; the contract is u2's."""
    access = InMemoryRecordAccess().user("u1", "org-1").user("u2", "org-1")
    access.readable("u1", "org-1", DEAL, "lr-own", connectorId=APP)
    access.readable("u1", "org-1", "lr-other-app", connectorId="lr-app-2")
    access.readable("u2", "org-1", "lr-closed", connectorId=APP)
    deal = SimpleNamespace(
        id=DEAL, org_id="org-1", connector_id=APP, connector_name=Connectors.SALESFORCE, record_name="Deal", record_type=RecordType.DEAL,
        mime_type="application/blocks", is_placeholder=False, is_deleted=False,
    )

    async def document(key: str, collection: str, *_a: object, **_k: object) -> dict[str, Any]:
        return {"_key": key, "isActive": True, "type": "SALESFORCE", "name": "CRM"} if collection != CollectionNames.RECORDS.value else {}

    graph = MagicMock(get_record_by_id=AsyncMock(return_value=deal), get_document=AsyncMock(side_effect=document))
    access.serve(graph)
    body = json.dumps({"blocks": [], "block_groups": [{
        "index": 0, "type": "text_section", "data": "The deal",
        "children_records": [{"child_type": "record", "child_id": i, "child_name": name} for i, name in LINKED.items()],
    }]})
    stream = AsyncMock(side_effect=lambda *_a: StreamingResponse(iter([body]), media_type="application/blocks"))
    monkeypatch.setattr(router, "_get_streaming_connector", AsyncMock(return_value=MagicMock(rate_budget=None, stream_record=stream)))
    monkeypatch.setattr(router, "refuse_hidden_demo_record", AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(container=MagicMock(), state=SimpleNamespace(connector_registry=MagicMock())),
        state=SimpleNamespace(user=user), headers={},
    )
    return graph, request, stream


async def named(response: Any) -> set[str]:  # noqa: ANN401
    text = "".join([c if isinstance(c, str) else c.decode() async for c in response.body_iterator])
    assert "The deal" in text
    found = {i for i in LINKED if i in text}
    assert found == {i for i, name in LINKED.items() if name in text}
    return found


async def agent_content(graph: MagicMock, request: SimpleNamespace, claims: dict[str, Any]) -> Any:  # noqa: ANN401
    return await router.get_record_content_internal(
        request=request, record_id=DEAL, version=None, graph_provider=graph, config_service=MagicMock(), claims=claims,
    )


async def test_a_persons_stream_names_what_they_can_open(monkeypatch: pytest.MonkeyPatch) -> None:
    graph, request, _ = world(monkeypatch, {"userId": "u1", "orgId": "org-1", "role": "member"})
    out = await router.stream_record(
        request, DEAL, convertTo=None, version=None, textLayer=False, graph_provider=graph, config_service=MagicMock(),
    )
    assert await named(out) == {"lr-own", "lr-other-app"}


@pytest.mark.parametrize(("limit", "expected"), [
    ({}, {"lr-own", "lr-other-app"}),
    ({"readerLimit": {"apps": [APP, "lr-app-2"]}}, {"lr-own", "lr-other-app"}),
    ({"readerLimit": {"apps": [APP], "recordGroups": [], "records": []}}, {"lr-own"}),
    ({"readerLimit": {"apps": [], "recordGroups": [], "records": [DEAL]}}, set()),
], ids=["no limit", "both apps", "one app", "the deal alone"])
async def test_an_agents_read_names_what_its_run_may_see(
    monkeypatch: pytest.MonkeyPatch, limit: dict[str, Any], expected: set[str],
) -> None:
    claims = {**CLAIMS, **limit}
    graph, request, _ = world(monkeypatch, claims)
    assert await named(await agent_content(graph, request, claims)) == expected


async def test_the_source_ids_of_the_records_are_read_in_the_callers_org(monkeypatch: pytest.MonkeyPatch) -> None:
    graph, request, _ = world(monkeypatch, {"userId": "u1", "orgId": "org-1", "role": "member"})
    graph.get_records_by_record_ids = AsyncMock(return_value=[{"_key": "lr-own", "externalRecordId": "page-1"}, {"_key": "lr-closed"}])
    openable = router._openable_by_caller(request, graph, "u1", "org-1")
    assert await openable.source_ids({"lr-own"}) == {"lr-own": "page-1", "lr-closed": None}
    graph.get_records_by_record_ids.assert_awaited_once_with(["lr-own"], "org-1", raise_on_error=True, fields=("externalRecordId",))

    graph.get_records_by_record_ids.side_effect = ConnectionError("down")
    with pytest.raises(HTTPException) as refused:
        await openable.source_ids({"lr-own"})
    assert refused.value.status_code == 503


@pytest.mark.parametrize("limit", [{"apps": ["lr-app-2"]}, {"apps": []}, {}, "everything", []])
async def test_a_record_outside_the_limit_is_answered_as_a_missing_one(monkeypatch: pytest.MonkeyPatch, limit: object) -> None:
    claims = {**CLAIMS, "readerLimit": limit}
    graph, request, stream = world(monkeypatch, claims)
    with pytest.raises(HTTPException) as refused:
        await agent_content(graph, request, claims)
    assert (refused.value.status_code, refused.value.detail) == (404, "Record not found")
    stream.assert_not_awaited()
