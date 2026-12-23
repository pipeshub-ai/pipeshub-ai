"""The reads a publication check makes answer "nothing there" when they fail, unless the caller asks them to raise: then
the failure reaches it on every store, so it can tell "no" from "not known"."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.identity import IdentityMixin
from app.services.graph_db.postgres.lookups import LookupsMixin
from app.services.graph_db.postgres.records import RecordsMixin

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

pytestmark = pytest.mark.asyncio

READS: dict[str, tuple[Callable[..., Awaitable[Any]], object]] = {
    "teams": (lambda p, **k: p.get_user_teams("u1", **k), ([], 0)),
    "group records": (lambda p, **k: p.get_records_by_record_group("rg-1", "c1", "org-1", -1, **k), []),
    "virtual ids": (lambda p, **k: p.get_virtual_record_ids_for_record_ids(["r1"], **k), {}),
}


def _neo4j() -> Neo4jProvider:
    provider = Neo4jProvider(logger=logging.getLogger("t"), config_service=MagicMock())
    provider.client = MagicMock(execute_query=AsyncMock(side_effect=ConnectionError("store down")))
    return provider


def _arango() -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(logger=logging.getLogger("t"), config_service=MagicMock())
    provider.http_client = MagicMock(execute_aql=AsyncMock(side_effect=ConnectionError("store down")))
    return provider


class _Postgres(IdentityMixin, LookupsMixin, RecordsMixin):
    def __init__(self) -> None:
        self.logger = logging.getLogger("t")

    async def _q(self, *_: object, **__: object) -> list:
        raise ConnectionError("store down")


@pytest.fixture(autouse=True)
def _org() -> Iterator[None]:
    with (
        patch("app.services.graph_db.postgres.identity.current_org_id", return_value="org-1"),
        patch("app.services.graph_db.postgres.lookups.current_org_id", return_value="org-1"),
        patch("app.services.graph_db.postgres.records.current_org_id", return_value="org-1"),
        patch("app.services.graph_db.postgres.lookups.kg_hier.answer", AsyncMock(side_effect=ConnectionError("store down"))),
    ):
        yield


@pytest.mark.parametrize("store", [_neo4j, _arango, _Postgres])
@pytest.mark.parametrize("read", list(READS))
async def test_a_failed_read_raises_only_when_asked(store: Callable[[], Any], read: str) -> None:
    call, nothing = READS[read]
    assert await call(store()) == nothing
    with pytest.raises(ConnectionError):
        await call(store(), raise_on_error=True)
