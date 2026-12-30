"""The setting, at every start, of the link-visibility flag on bucket groups that a full sync has not rewritten yet."""
import logging
from unittest.mock import AsyncMock

import pytest

from app.migrations.bucket_group_link_migration import run_bucket_group_link_migration

LOGGER = logging.getLogger("test-bucket-group-link-migration")
ORG = "org-1"

pytestmark = pytest.mark.asyncio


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


async def test_every_bucket_group_without_the_flag_gets_it() -> None:
    graph = _graph({
        "S3": [{"_key": "b1", "orgId": ORG}, {"_key": "b2", "orgId": ORG, "hideWeburl": True}],
        "MINIO": [{"_key": "m1", "orgId": ORG, "hideWeburl": False}],
        "CLOUDFLARE R2": [{"_key": "r1", "orgId": ORG}],
    })
    result = await run_bucket_group_link_migration(graph, LOGGER)

    assert result == {"success": True, "updated": 3, "failures": 0}
    assert sorted(c.args[0] for c in graph.update_node.await_args_list) == ["b1", "m1", "r1"]
    assert all(c.args[1:] == ("recordGroups", {"hideWeburl": True}) for c in graph.update_node.await_args_list)


async def test_a_group_written_without_the_flag_after_a_completed_run_gets_it_at_the_next_start() -> None:
    """An older build (a rolling upgrade or a rollback) can write a bucket group without the flag after a run finished."""
    groups = {"S3": [{"_key": "b1", "orgId": ORG, "hideWeburl": True}]}
    graph = _graph(groups)
    assert (await run_bucket_group_link_migration(graph, LOGGER))["updated"] == 0

    groups["S3"].append({"_key": "b2", "orgId": ORG})
    result = await run_bucket_group_link_migration(graph, LOGGER)

    assert (result["success"], result["updated"]) == (True, 1)
    assert [c.args[0] for c in graph.update_node.await_args_list] == ["b2"]


async def test_a_failed_update_is_reported() -> None:
    graph = _graph({"S3": [{"_key": "b1", "orgId": ORG}]}, update_ok=False)
    result = await run_bucket_group_link_migration(graph, LOGGER)

    assert result["success"] is False and result["failures"] == 1


async def test_a_failed_group_list_is_reported() -> None:
    graph = _graph({})
    graph.get_nodes_by_filters = AsyncMock(side_effect=TimeoutError("graph down"))
    result = await run_bucket_group_link_migration(graph, LOGGER)

    assert result["success"] is False
