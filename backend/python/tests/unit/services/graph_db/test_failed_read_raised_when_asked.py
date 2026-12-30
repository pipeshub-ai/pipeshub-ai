"""A failed read the publications depend on: nothing found by default, raised (and not logged here) when the caller asks for it."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.identity import IdentityMixin
from app.services.graph_db.postgres.lookups import LookupsMixin
from app.services.graph_db.postgres.records import RecordsMixin


def _neo4j(failure: Exception) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock())
    provider.client = MagicMock(execute_query=AsyncMock(side_effect=failure))
    return provider


def _arango(failure: Exception) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = MagicMock(execute_aql=AsyncMock(side_effect=failure))
    return provider


class _Postgres(IdentityMixin, LookupsMixin, RecordsMixin):
    """The three mixins the reads are in."""


def _postgres(failure: Exception) -> _Postgres:
    provider = _Postgres.__new__(_Postgres)
    provider.logger = MagicMock()
    provider._id_rows = AsyncMock(side_effect=failure)
    provider._q = AsyncMock(side_effect=failure)
    return provider


def _reported(provider) -> list:
    return [call for call in provider.logger.method_calls if call[0] != "debug"]


@pytest.mark.parametrize("store", [_neo4j, _arango, _postgres])
@pytest.mark.parametrize(
    ("read", "args", "nothing"),
    [
        ("get_user_teams", ("u1",), ([], 0)),
        ("get_virtual_record_ids_for_record_ids", (["r1"],), {}),
        ("get_records_by_record_group", ("rg-1", "c1", "org-1", -2), []),  # a depth no store takes
    ],
)
async def test_a_failed_read_is_raised_only_when_asked_for(store, read, args, nothing) -> None:
    provider = store(RuntimeError("store unreachable"))
    with for_org("org-1", job="test"):
        assert await getattr(provider, read)(*args) == nothing
        assert _reported(provider)
        provider.logger.reset_mock()
        with pytest.raises((RuntimeError, ValueError), match="store unreachable|Depth must be"):
            await getattr(provider, read)(*args, raise_on_error=True)
    assert not _reported(provider)
