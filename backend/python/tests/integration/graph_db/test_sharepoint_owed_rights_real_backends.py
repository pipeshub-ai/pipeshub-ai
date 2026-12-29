"""On Neo4j and ArangoDB: what a sync and a reindex note at once for a SharePoint library, both stays.

The PostgreSQL cases are ``postgres/test_sharepoint_owed_rights.py``. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD (backend-matrix sets them; a backend it names that is unreachable fails the test).
"""

from __future__ import annotations

import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import for_org
from tests.integration.graph_db.sharepoint_owed_rights_contract import (
    assert_a_note_between_a_read_and_its_write_stays,
    assert_nothing_noted_at_once_is_lost,
    forget,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("sharepoint-owed-rights-it")


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", os.environ.get("SECRET_KEY") or "9c202e6eab4b7496ecebd9bf06e3bc12ccf5af7ec58935180a7e9aa1fa2c81f0")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                              else connect_arango(logger, "sharepoint_owed_rights_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(provider, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        org = f"org-{uuid.uuid4().hex[:10]}"
        with for_org(org, job="test"):
            yield provider, org
            await forget(provider, org)


async def test_nothing_noted_at_once_is_lost(graph: tuple[IGraphDBProvider, str]) -> None:
    await assert_nothing_noted_at_once_is_lost(*graph)


async def test_a_note_between_a_read_and_its_write_stays(graph: tuple[IGraphDBProvider, str]) -> None:
    await assert_a_note_between_a_read_and_its_write_stays(*graph)
