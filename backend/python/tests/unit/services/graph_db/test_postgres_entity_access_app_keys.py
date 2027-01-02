"""The PostgreSQL entity access context hands each app the keys the Neo4j and ArangoDB reads return, the skipped app
messages included (``_load_access_context`` reads them into ``apps_skipping_app_messages``), so the answer note over such
an app is the same on every store."""
from __future__ import annotations

from typing import Any

import pytest

from app.core import org_context
from app.services.graph_db.postgres import entity_access as ea

_APP = {"name": "Slack", "type": "SLACK WORKSPACE", "permissionModel": "APP_LEVEL", "accessLimit": None,
        "appMessagesSkipped": True}


class _Tx:
    async def fetchrow(self, _sql: str, *_args: Any) -> Any:  # noqa: ANN401 -- the user's row
        return {"node_id": "u1", "doc": {"id": "u1", "userId": "u1", "orgId": "o1"}}

    async def fetch(self, sql: str, *_args: Any) -> list:  # noqa: ANN401
        return [{"id": "s1", "doc": _APP}] if "get_entity_access_context_apps" in sql else []


class _Provider(ea.EntityAccessMixin):
    def __init__(self) -> None:
        pass  # no pool: every read goes to the fake transaction

    async def _q(self, fn: Any, _transaction: Any, **_how: Any) -> Any:  # noqa: ANN401
        return await fn(_Tx())


@pytest.mark.asyncio
async def test_each_app_carries_the_keys_the_other_stores_return() -> None:
    with org_context.for_org("o1", job="test"):
        raw = await _Provider().get_entity_access_context("u1", "o1")
    assert raw is not None
    assert raw["apps"] == [{"id": "s1", **_APP}]
