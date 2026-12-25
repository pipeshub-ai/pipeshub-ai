"""A failed read of a person's teams: no teams by default, raised (and not logged here) when the caller asks for it."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.identity import IdentityMixin


def _neo4j(failure: Exception) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock())
    provider.client = MagicMock(execute_query=AsyncMock(side_effect=failure))
    return provider


def _arango(failure: Exception) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = MagicMock(execute_aql=AsyncMock(side_effect=failure))
    return provider


def _postgres(failure: Exception) -> IdentityMixin:
    provider = IdentityMixin.__new__(IdentityMixin)
    provider.logger = MagicMock()
    provider._id_rows = AsyncMock(side_effect=failure)
    return provider


@pytest.mark.parametrize("store", [_neo4j, _arango, _postgres])
async def test_a_failed_read_is_raised_only_when_asked_for(store) -> None:  # noqa: ANN001
    provider = store(RuntimeError("store unreachable"))
    with for_org("org-1", job="test"):
        assert await provider.get_user_teams("u1") == ([], 0)
        assert provider.logger.method_calls
        provider.logger.reset_mock()
        with pytest.raises(RuntimeError, match="store unreachable"):
            await provider.get_user_teams("u1", raise_on_error=True)
    assert not provider.logger.method_calls
