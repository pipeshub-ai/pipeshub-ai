"""The harness knowledge service and the connector stats gate pass the org to the collection role check."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames
from app.connectors.api import connector_resolvers
from app.harness.knowledge.service import Caller, Container, KnowledgePublications

pytestmark = pytest.mark.asyncio


class _Store:
    def __init__(self) -> None:
        self.asked: list[str | None] = []

    async def get_user_kb_permission(self, kb_id: str, user_id: str, transaction: str | None = None, *, org_id: str | None = None) -> str | None:
        self.asked.append(org_id)
        return "OWNER" if org_id == "org-A" else None


async def test_the_harness_owner_check_passes_the_caller_org() -> None:
    store = _Store()
    store.get_user_by_user_id = AsyncMock(return_value={"id": "u1", "orgId": "org-A"})
    service = KnowledgePublications.__new__(KnowledgePublications)
    service._graph = store
    container = Container("q", CollectionNames.APPS.value, "kb1", "kb1")
    assert await service._is_owner(Caller("m1", "org-A", False), container) is True
    store.get_user_by_user_id = AsyncMock(return_value={"id": "u1", "orgId": "org-B"})
    assert await service._is_owner(Caller("m1", "org-B", False), container) is False


async def test_the_connector_stats_gate_passes_the_org(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    monkeypatch.setattr(connector_resolvers, "get_document_or_503", AsyncMock(return_value={"type": "KB"}))
    monkeypatch.setattr(connector_resolvers, "get_user_or_503", AsyncMock(return_value={"_key": "u1"}))
    monkeypatch.setattr(connector_resolvers, "is_request_admin", lambda request: False)
    registry = MagicMock()
    registry.belongs_to_org = AsyncMock(return_value=True)
    request = SimpleNamespace(state=SimpleNamespace(user={"userId": "m1"}))
    await connector_resolvers.authorize_connector_stats(request, store, registry, "kb1", "org-A")        # a same-org user: allowed
    with pytest.raises(HTTPException) as refused:
        await connector_resolvers.authorize_connector_stats(request, store, registry, "kb1", "org-B")    # another org: nothing
    assert refused.value.status_code == 404 and store.asked == ["org-A", "org-B"]


