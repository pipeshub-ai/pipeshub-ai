"""The record of the connection an app was last used through, on the PostgreSQL store, run as the query service.

``platform.kv_may`` refuses a write outside a service's prefixes (enforce mode, the default), and the record is only
useful when the service that runs the tools can write it.
"""

import asyncio

from app.agents.agent_loop.connection_guard import _used_path
from tests.integration.pg_runtime.test_configuration_service import make


async def test_the_query_service_writes_and_reads_the_record(monkeypatch, query_runtime, uid) -> None:
    service = make(monkeypatch, query_runtime)
    path = _used_path(f"o{uid}", f"owner-u{uid}", "jira")
    try:
        assert await service.set_config(
            path, {"instanceId": "a", "at": 1}, ttl_seconds=600, keep_in_cache=False, raise_on_error=True,
        )
        assert await service.set_config(
            path, {"instanceId": "b", "at": 2}, ttl_seconds=600, keep_in_cache=False, raise_on_error=True,
        )
        assert await service.get_config(path, use_cache=False, raise_on_error=True) == {"instanceId": "b", "at": 2}
    finally:
        await asyncio.wait_for(service.close(), 10)
