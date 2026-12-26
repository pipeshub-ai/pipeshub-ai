"""The dangling team edges migration runs once, is retried after a failure,
and skips a backend that deletes a vertex with its edges."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.migrations.dangling_team_edges_migration import (
    DanglingTeamEdgesMigrationService,
    run_dangling_team_edges_migration,
)
from tests.support.config_double import bridge_cas


def _config(done: bool = False) -> MagicMock:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"done": True} if done else None)
    config.set_config = AsyncMock()
    return bridge_cas(config)  # the flag is written with update_config, through set_config


@pytest.mark.asyncio
async def test_the_flag_is_set_after_a_successful_run() -> None:
    provider = MagicMock()
    provider.remove_dangling_team_edges = AsyncMock(return_value={"removed": 3, "by_collection": {"permission": 3}})
    config = _config()
    result = await run_dangling_team_edges_migration(provider, config, MagicMock())
    assert result == {"success": True, "removed": 3, "by_collection": {"permission": 3}}
    key, flag = config.set_config.await_args.args
    assert key == "/migrations/dangling_team_edges_v1"
    assert flag["done"] is True and flag["removed"] == 3


@pytest.mark.asyncio
async def test_a_failure_is_retried_next_startup() -> None:
    provider = MagicMock()
    provider.remove_dangling_team_edges = AsyncMock(side_effect=RuntimeError("timeout"))
    config = _config()
    assert (await DanglingTeamEdgesMigrationService(provider, config, MagicMock()).migrate())["success"] is False
    config.set_config.assert_not_called()


@pytest.mark.asyncio
async def test_skipped_on_a_backend_that_cannot_keep_a_dangling_edge() -> None:
    provider = MagicMock()
    provider.remove_dangling_team_edges = AsyncMock(side_effect=NotImplementedError)
    config = _config()
    result = await DanglingTeamEdgesMigrationService(provider, config, MagicMock()).migrate()
    assert result["skipped"] is True and result["unsupported"] is True
    config.set_config.assert_not_called()


@pytest.mark.asyncio
async def test_a_second_run_is_skipped() -> None:
    provider = MagicMock()
    provider.remove_dangling_team_edges = AsyncMock()
    result = await DanglingTeamEdgesMigrationService(provider, _config(done=True), MagicMock()).migrate()
    assert result["skipped"] is True
    provider.remove_dangling_team_edges.assert_not_called()
