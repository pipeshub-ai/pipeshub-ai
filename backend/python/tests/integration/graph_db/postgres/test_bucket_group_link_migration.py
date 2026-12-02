"""The start-up migration that hides a bucket group's console link on PostgreSQL, for a group written before bucket
groups hid it. The same on Neo4j and ArangoDB: ``tests/integration/graph_permissions/test_provider_v3_hidden_weburl.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.migrations.bucket_group_link_migration import run_bucket_group_link_migration
from app.services.graph_db.postgres.provider import PostgresGraphProvider

from .pg_support import new_org
from .test_kg_derivation import ctx, edge
from .test_kg_read import flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

LINK = "https://console.example.com/bucket"


class _Config:
    def __init__(self) -> None:
        self.values: dict = {}

    async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
        return self.values.get(key)

    async def set_config(self, key: str, value: object) -> bool:
        self.values[key] = value
        return True


async def test_a_bucket_group_written_before_gets_its_link_hidden_once(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p, org = PostgresGraphProvider(logging.getLogger("bucket-link"), pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Bucket", "type": "S3", "orgId": org}], "apps")
        await p.batch_upsert_nodes([
            {"_key": "old", "groupName": "old", "groupType": "BUCKET", "connectorName": "S3", "connectorId": "app1", "orgId": org,
             "accessRule": "OPEN", "webUrl": LINK},
            {"_key": "space", "groupName": "space", "groupType": "CONFLUENCE_SPACES", "connectorName": "CONFLUENCE",
             "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "webUrl": "https://wiki.example.com/space"},
        ], "recordGroups")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", g, "recordGroups", type="USER", role="READER") for g in ("old", "space")], "permission")
    await flip(pg_db, org)
    monkeypatch.setattr(p, "get_all_orgs", AsyncMock(return_value=[{"_key": org}]))
    config = _Config()

    first = await run_bucket_group_link_migration(config, p, logging.getLogger("bucket-link"))
    again = await run_bucket_group_link_migration(config, p, logging.getLogger("bucket-link"))

    assert (first["success"], first["updated"]) == (True, 1)
    assert again["skipped"] is True
    with ctx(org):
        assert (await p.get_document("old", "recordGroups"))["hideWeburl"] is True
        assert (await p.get_document("space", "recordGroups")).get("hideWeburl") is None
        opened = await p.get_knowledge_hub_node_access("old", "u1", org, [])
    assert opened is not None and opened["webUrl"] is None
