"""A failed read of the asking user is an error (a 500), never "user not found" (a 404): the lookups that act on a
missing user ask the store to raise, on ArangoDB and Neo4j."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

ORG, USER, KB = "org-1", "user-1", "kb-1"


def _arango() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    p.logger = MagicMock()
    p.http_client = MagicMock()
    p.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("store down"))
    p.http_client.get_document = AsyncMock(return_value=None)
    return p


def _neo4j() -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=RuntimeError("store down"))
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_arango, _neo4j], ids=["arango", "neo4j"])
async def test_folder_creation_and_upload_answer_500_when_the_user_read_fails(make) -> None:
    p = make()
    with for_org(ORG, job="t"):
        folder = await p._validate_folder_creation(KB, USER, org_id=ORG)
        upload = await p._validate_upload_context(KB, USER, ORG)
    assert folder["valid"] is False and folder["code"] == 500
    assert upload["valid"] is False and upload["code"] == 500


@pytest.mark.asyncio
async def test_a_local_fs_delete_does_not_fall_back_to_a_key_lookup_when_the_user_read_fails() -> None:
    p = _arango()
    with for_org(ORG, job="t"):
        result = await p.delete_local_fs_record("rec-1", USER, {"orgId": ORG}, org_id=ORG)
    assert result["success"] is False and result["code"] == 500
    p.http_client.get_document.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_arango, _neo4j], ids=["arango", "neo4j"])
async def test_a_failed_user_read_in_upload_validation_is_logged_once_as_a_provider_failure(make) -> None:
    p = make()
    with patch("app.utils.error_class.log_failure") as logged, for_org(ORG, job="t"):
        await p._validate_upload_context(KB, USER, ORG)
    failures = [c for c in logged.call_args_list if c.args[1] == "graph.provider.failed"]
    assert [c.kwargs.get("op") for c in failures] == ["_validate_upload_context"]
    assert failures[0].kwargs.get("include_error_text") is False
