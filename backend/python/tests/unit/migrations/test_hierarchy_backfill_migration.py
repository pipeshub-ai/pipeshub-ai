"""The hierarchy backfill runs once, is retried after a failure, and skips a
backend that cannot run it."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.migrations.hierarchy_backfill_migration import (
    HierarchyBackfillMigrationService,
)
from tests.support.config_double import bridge_cas


def _service(provider, done=False) -> tuple[HierarchyBackfillMigrationService, MagicMock]:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"done": True} if done else None)
    bridge_cas(config)
    config.set_config = AsyncMock()
    bridge_cas(config)
    return HierarchyBackfillMigrationService(provider, config, MagicMock()), config


ADDED = {
    "collection_roots": 1, "groups": 2, "group_roots": 3, "nested_inheritance": 4, "cross_group_children": 5,
}


@pytest.mark.asyncio
async def test_the_flag_is_set_after_a_successful_run() -> None:
    provider = MagicMock()
    provider.backfill_hierarchy = AsyncMock(return_value={"added": ADDED})
    _one_org_one_connector(provider)
    service, config = _service(provider)
    assert await service.migrate() == {"success": True, "added": ADDED}
    key, flag = config.set_config.await_args.args
    assert key == "/migrations/hierarchy_backfill_v1"
    assert flag["done"] is True and flag["added"] == ADDED
    provider.increment_node_field.assert_awaited_once_with("c1", "apps", "scopeProjectionGeneration")


@pytest.mark.asyncio
async def test_a_failure_is_retried_next_startup() -> None:
    provider = MagicMock()
    provider.backfill_hierarchy = AsyncMock(side_effect=RuntimeError("3 left"))
    service, config = _service(provider)
    assert (await service.migrate())["success"] is False
    config.set_config.assert_not_called()


@pytest.mark.asyncio
async def test_a_backend_without_it_is_skipped_and_not_flagged() -> None:
    provider = MagicMock()
    provider.backfill_hierarchy = AsyncMock(side_effect=NotImplementedError)
    service, config = _service(provider)
    assert (await service.migrate())["unsupported"] is True
    config.set_config.assert_not_called()


@pytest.mark.asyncio
async def test_a_finished_migration_does_not_run_again() -> None:
    provider = MagicMock()
    provider.backfill_hierarchy = AsyncMock()
    service, _ = _service(provider, done=True)
    assert (await service.migrate())["skipped"] is True
    provider.backfill_hierarchy.assert_not_called()


@pytest.mark.asyncio
async def test_a_structure_change_that_could_not_be_recorded_keeps_the_migration_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    """The edges are written but the connectors' generation could not be moved (the organisations cannot be listed): no completion flag,
    so the next start runs it again."""
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    provider = MagicMock()
    provider.backfill_hierarchy = AsyncMock(return_value={"added": ADDED})
    provider.get_all_orgs = AsyncMock(side_effect=RuntimeError("graph down"))
    service, config = _service(provider)
    result = await service.migrate()
    assert result["success"] is False
    config.set_config.assert_not_awaited()


def _one_org_one_connector(provider: MagicMock) -> None:
    """The edges changed the structure of every connector: the migration moves each one's structure generation (scope fields are on)."""
    provider.get_all_orgs = AsyncMock(return_value=[{"_key": "aa" * 12}])
    provider.get_org_apps = AsyncMock(return_value=[{"_key": "c1"}])
    provider.increment_node_field = AsyncMock(return_value=2)

