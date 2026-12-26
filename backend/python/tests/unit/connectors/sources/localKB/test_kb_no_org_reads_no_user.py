"""With no organization bound, the knowledge-base service reads no user at all and answers as the routes do for a
missing orgId (400): a person in two orgs has a record in each, and an unscoped read could pick the wrong one."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.core.org_context import for_org

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[None]:
    """No org is bound here (the package's fixture binds one): each test binds what it needs."""
    yield


def _service() -> KnowledgeBaseService:
    graph = MagicMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "here", "orgId": "org-1"})
    graph.get_document = AsyncMock(return_value={"_key": "kb-1", "type": "KB"})
    graph.get_user_kb_permission = AsyncMock(return_value="OWNER")
    return KnowledgeBaseService(MagicMock(), graph, None)


@pytest.mark.asyncio
async def test_the_access_check_refuses_without_an_org_and_reads_no_user() -> None:
    service = _service()
    _, _, err = await service._resolve_user_and_kb_access("kb-1", "person")
    assert err == {"success": False, "code": 400, "reason": "userId and orgId are required"}
    service.graph_provider.get_user_by_user_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleting_a_collection_refuses_without_an_org_and_reads_no_user() -> None:
    service = _service()
    result = await service.delete_knowledge_base(kb_id="kb-1", user_id="person", org_id="")
    assert result["success"] is False and result["code"] == 400
    service.graph_provider.get_user_by_user_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_with_the_org_bound_the_user_is_read_in_that_org() -> None:
    service = _service()
    with for_org("org-1", job="t"):
        user_key, role, err = await service._resolve_user_and_kb_access("kb-1", "person")
    assert (user_key, role, err) == ("here", "OWNER", None)
    assert service.graph_provider.get_user_by_user_id.await_args.kwargs.get("org_id") == "org-1"
