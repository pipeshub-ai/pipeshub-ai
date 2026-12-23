"""The bucket group link migration on an ArangoDB whose record-group schema is still the one before ``hideWeburl``.

The connector service applies the schemas (``ensure_schema``, in ``initialize_container``) before its start-up migrations run
(``connectors_main`` lifespan). This pins both halves: on the old schema the migration's write is refused and the migration stays
pending (no completion flag, so the next start retries), and once ``ensure_schema`` has widened the schema it sets the flag.

Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.migrations.bucket_group_link_migration import (
    MIGRATION_FLAG_KEY,
    run_bucket_group_link_migration,
)
from app.models.entities import RecordGroup, RecordGroupType
from app.schema.arango.documents import record_group_schema
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

LOG = logging.getLogger("bucket-link-arango")
ARANGO_DB = "bucket_group_link_it"
ORG = "org-bucket-link"


def _previous_schema() -> dict:
    """The record-group schema of generation 1: no ``hideWeburl``."""
    schema = copy.deepcopy(record_group_schema)
    del schema["rule"]["properties"]["hideWeburl"]
    schema["rule"]["$comment"] = "pipeshub-record-group-schema gen=1"
    return schema


class _Config:
    def __init__(self) -> None:
        self.values: dict = {}

    async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
        return self.values.get(key)

    async def set_config(self, key: str, value: object) -> bool:
        self.values[key] = value
        return True


@pytest.fixture
async def provider(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    try:
        graph = await connect_arango(LOG, ARANGO_DB)
    except Exception as exc:
        backend_unavailable("arango", exc)
    monkeypatch.setattr(graph, "get_all_orgs", AsyncMock(return_value=[{"_key": ORG}]))
    try:
        yield graph
    finally:
        with contextlib.suppress(Exception):
            await graph.http_client.update_collection_schema(CollectionNames.RECORD_GROUPS.value, record_group_schema)
            await graph.disconnect()


async def test_the_migration_waits_for_the_widened_schema_and_then_sets_the_flag(provider: object) -> None:
    key = f"bucket-{uuid.uuid4().hex[:12]}"
    collection = CollectionNames.RECORD_GROUPS.value
    client = provider.http_client
    assert await client.update_collection_schema(collection, _previous_schema())
    await client.execute_aql(
        f"INSERT {{_key: @key, orgId: @org, groupName: 'b', groupType: 'BUCKET', connectorName: 'S3', connectorId: 'c1', "
        f"externalGroupId: @key, webUrl: 'https://console.example.com/b', createdAtTimestamp: 1}} INTO {collection}",
        {"key": key, "org": ORG},
    )
    try:
        config = _Config()
        refused = await run_bucket_group_link_migration(config, provider, LOG)
        assert refused["success"] is False and MIGRATION_FLAG_KEY not in config.values
        assert (await provider.get_document(key, collection)).get("hideWeburl") is None

        assert await provider.ensure_schema()
        applied = await run_bucket_group_link_migration(config, provider, LOG)

        assert applied["success"] is True and applied["updated"] >= 1
        assert config.values[MIGRATION_FLAG_KEY]["done"] is True
        assert (await provider.get_document(key, collection))["hideWeburl"] is True
    finally:
        await client.execute_aql(f"FOR g IN {collection} FILTER g._key == @key REMOVE g IN {collection}", {"key": key})


async def test_a_group_that_does_not_set_the_link_flag_is_written_under_the_previous_schema(provider: object) -> None:
    """Until the widened schema is applied, the groups that do not hide their link are still written."""
    key = f"team-{uuid.uuid4().hex[:12]}"
    collection = CollectionNames.RECORD_GROUPS.value
    client = provider.http_client
    assert await client.update_collection_schema(collection, _previous_schema())
    group = RecordGroup(id=key, org_id=ORG, name="team", external_group_id=key, group_type=RecordGroupType.DRIVE,
                        connector_name=Connectors.S3, connector_id="c1", web_url="https://console.example.com/team")
    try:
        await provider.batch_upsert_record_groups([group])
        stored = await provider.get_document(key, collection)
        assert stored is not None and stored["webUrl"] == "https://console.example.com/team" and "hideWeburl" not in stored
    finally:
        await client.execute_aql(f"FOR g IN {collection} FILTER g._key == @key REMOVE g IN {collection}", {"key": key})
