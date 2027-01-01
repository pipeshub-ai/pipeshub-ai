"""On Neo4j, ArangoDB and PostgreSQL: a chat record's row carries its message node's thread flag, and none for a message saved before it was read.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.graph_db.test_chat_channel_fields_real_backends import (
    _message,
    store_on,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


# Here and not taken from the file above: a file's PostgreSQL cases are found by its own fixture (scripts/pg_shared_graph_files.py).
@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str, str, dict]]:
    async with store_on(request.param, monkeypatch) as made:
        yield made


async def test_a_chat_row_carries_whether_it_is_part_of_a_thread(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    reply, top, old = (_message(org, run, name, None) for name in ("reply", "top", "old"))
    reply.in_thread, top.in_thread = True, False
    # A record saved before the flag was read: isReply stays at its default, and that False was never read.
    old.is_reply = False
    await graph.batch_upsert_records([reply, top, old])
    made[CollectionNames.RECORDS.value] = {reply.id, top.id, old.id}
    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [reply.id, top.id, old.id]), pushdown=Pushdown())}
    assert (rows[reply.id].get("message") or {}).get("inThread") is True
    assert (rows[top.id].get("message") or {}).get("inThread") is False
    assert (rows[old.id].get("message") or {}).get("inThread") is None
