"""The one-time setting of the link-visibility flag on bucket groups that a full sync has not rewritten yet."""
import logging
from unittest.mock import AsyncMock

import pytest

from app.migrations.bucket_group_link_migration import (
    MIGRATION_FLAG_KEY,
    run_bucket_group_link_migration,
)

LOGGER = logging.getLogger("test-bucket-group-link-migration")
ORG = "org-1"

pytestmark = pytest.mark.asyncio


class _Config:
    def __init__(self, values: dict | None = None) -> None:
        self.values = dict(values or {})

    async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
        return self.values.get(key)

    async def set_config(self, key: str, value: object) -> bool:
        self.values[key] = value
        return True


def _graph(groups_by_connector: dict[str, list[dict]], *, update_ok: bool = True) -> AsyncMock:
    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": ORG}])
    graph.get_nodes_by_filters = AsyncMock(
        side_effect=lambda collection, filters, **_: [
            g for g in groups_by_connector.get(filters["connectorName"], []) if filters["groupType"] == "BUCKET"
        ]
    )
    graph.update_node = AsyncMock(return_value=update_ok)
    return graph


async def test_every_bucket_group_without_the_flag_gets_it_once() -> None:
    graph = _graph({
        "S3": [{"_key": "b1", "orgId": ORG}, {"_key": "b2", "orgId": ORG, "hideWeburl": True}],
        "MINIO": [{"_key": "m1", "orgId": ORG, "hideWeburl": False}],
        "CLOUDFLARE R2": [{"_key": "r1", "orgId": ORG}],
    })
    config = _Config()

    result = await run_bucket_group_link_migration(config, graph, LOGGER)

    assert result == {"success": True, "skipped": False, "updated": 3, "failures": 0}
    assert sorted(c.args[0] for c in graph.update_node.await_args_list) == ["b1", "m1", "r1"]
    assert all(c.args[1:] == ("recordGroups", {"hideWeburl": True}) for c in graph.update_node.await_args_list)
    assert config.values[MIGRATION_FLAG_KEY] == {"done": True, "updated": 3}


async def test_a_done_migration_does_not_run_again() -> None:
    graph = _graph({"S3": [{"_key": "b1", "orgId": ORG}]})

    result = await run_bucket_group_link_migration(_Config({MIGRATION_FLAG_KEY: {"done": True}}), graph, LOGGER)

    assert result["skipped"] is True
    graph.update_node.assert_not_awaited()


async def test_a_failed_update_leaves_the_migration_pending() -> None:
    graph = _graph({"S3": [{"_key": "b1", "orgId": ORG}]}, update_ok=False)
    config = _Config()

    result = await run_bucket_group_link_migration(config, graph, LOGGER)

    assert result["success"] is False and result["failures"] == 1
    assert MIGRATION_FLAG_KEY not in config.values


async def test_a_failed_group_list_leaves_the_migration_pending() -> None:
    graph = _graph({})
    graph.get_nodes_by_filters = AsyncMock(side_effect=TimeoutError("graph down"))
    config = _Config()

    result = await run_bucket_group_link_migration(config, graph, LOGGER)

    assert result["success"] is False
    assert MIGRATION_FLAG_KEY not in config.values
