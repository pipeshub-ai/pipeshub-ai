"""Which connection each person last used, on a real PostgreSQL with each service on its own login and key-value access
by prefix enforced. The query service writes the records; the connectors login may not delete them, so a purge that tried
failed every pass and the organisation was never erased. The purge leaves them to the Node API's org erase.

Logins from ``scripts/prepare_pg_test_db.sh`` (``PG_CORE_URL`` connectors, ``PG_QUERY_URL``, ``PG_NODE_URL``)."""

from __future__ import annotations

import os
import secrets

from app.agents.agent_loop.connection_guard import USED_DIRECTORY, _used_path
from app.services.principal_lifecycle.org_purge import delete_org_global_keys
from tests.integration.pg_runtime import test_org_purge_session_ends_pg as base


async def test_the_purge_leaves_the_used_connections_to_the_node_api_which_deletes_them(monkeypatch) -> None:
    monkeypatch.setitem(base.URLS, "query", os.getenv("PG_QUERY_URL", ""))
    org, other = secrets.token_hex(12), secrets.token_hex(12)
    keys = [_used_path(org, "user:u1", "jira"), _used_path(org, "chat:c1", "jira")]
    kept = _used_path(other, "user:u1", "jira")

    query = await base._started(base._service(monkeypatch, "query"))
    try:
        for key in (*keys, kept):
            assert await query.set_config(key, {"instanceId": "i", "at": 1}, ttl_seconds=3600, raise_on_error=True)
    finally:
        await query.close()

    conn = await base._started(base._service(monkeypatch, "connectors"))
    try:
        await delete_org_global_keys(conn, org)
    finally:
        await conn.close()

    node = await base._started(base._service(monkeypatch, "node"))
    try:
        assert sorted(await node.list_keys_in_directory(f"{USED_DIRECTORY}{org}/")) == sorted(keys)
        # the Node API's org erase, on its own login
        for key in await node.list_keys_in_directory(f"{USED_DIRECTORY}{org}/"):
            assert await node.delete_config(key)
        assert await node.list_keys_in_directory(f"{USED_DIRECTORY}{org}/") == []
        assert await node.list_keys_in_directory(f"{USED_DIRECTORY}{other}/") == [kept]
        await node.delete_config(kept)
    finally:
        await node.close()
