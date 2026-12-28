"""The App orgId backfill: runs once, is retried after a failure, and skips a
backend that cannot run it."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.migrations.app_org_id_migration import AppOrgIdMigrationService
from tests.support.config_double import bridge_cas


def _service(provider, done=False) -> tuple[AppOrgIdMigrationService, MagicMock]:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"done": True} if done else None)
    bridge_cas(config)
    config.set_config = AsyncMock()
    bridge_cas(config)
    return AppOrgIdMigrationService(provider, config, MagicMock()), config


@pytest.mark.asyncio
async def test_the_flag_is_set_after_a_successful_run() -> None:
    provider = MagicMock()
    provider.backfill_app_org_ids = AsyncMock(return_value={"backfilled": 3, "ambiguous": 1})
    service, config = _service(provider)
    assert await service.migrate() == {"success": True, "backfilled": 3, "ambiguous": 1}
    assert config.set_config.await_args.args[0] == "/migrations/app_org_id_v1"


@pytest.mark.asyncio
async def test_a_failure_is_retried_next_startup() -> None:
    provider = MagicMock()
    provider.backfill_app_org_ids = AsyncMock(side_effect=RuntimeError("down"))
    service, config = _service(provider)
    assert (await service.migrate())["success"] is False
    config.set_config.assert_not_called()


@pytest.mark.asyncio
async def test_a_backend_without_it_is_skipped_and_not_flagged() -> None:
    provider = MagicMock()
    provider.backfill_app_org_ids = AsyncMock(side_effect=NotImplementedError)
    service, config = _service(provider)
    assert (await service.migrate())["unsupported"] is True
    config.set_config.assert_not_called()


@pytest.mark.asyncio
async def test_a_finished_migration_does_not_run_again() -> None:
    provider = MagicMock()
    provider.backfill_app_org_ids = AsyncMock()
    service, _ = _service(provider, done=True)
    assert (await service.migrate())["skipped"] is True
    provider.backfill_app_org_ids.assert_not_called()


@pytest.mark.asyncio
async def test_connectors_whose_creator_has_no_account_are_named() -> None:
    provider = MagicMock()
    ids = [f"app-{i}" for i in range(201)]
    provider.backfill_app_org_ids = AsyncMock(return_value={"backfilled": 201, "ambiguous": 0, "unowned": [], "unchecked": ids})
    service, _ = _service(provider)
    assert await service.migrate() == {"success": True, "backfilled": 201, "ambiguous": 0}
    [line] = [c.args[0] for c in service.logger.warning.call_args_list]
    assert "app-0, app-1," in line and "app-199 and 1 more" in line and "app-200" not in line


@pytest.mark.asyncio
async def test_an_earlier_run_that_left_some_unset_is_run_once_more_and_names_what_is_left() -> None:
    provider = MagicMock()
    provider.backfill_app_org_ids = AsyncMock(return_value={"backfilled": 1, "ambiguous": 1, "unowned": ["app-7"]})
    service, config = _service(provider)
    config.get_config = AsyncMock(return_value={"done": True, "backfilled": 3, "ambiguous": 2})
    assert (await service.migrate())["backfilled"] == 1
    flag = config.set_config.await_args.args[1]
    assert "app-7" in service.logger.warning.call_args.args[0]

    config.get_config = AsyncMock(return_value=flag)
    assert (await service.migrate())["skipped"] is True
    provider.backfill_app_org_ids.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_earlier_run_that_did_not_count_unlinked_connectors_is_run_once_more() -> None:
    """Earlier versions looked at linked connectors only, so their "none left" says nothing of the others."""
    provider = MagicMock()
    provider.backfill_app_org_ids = AsyncMock(return_value={"backfilled": 1, "ambiguous": 1, "unowned": ["app-8"]})
    service, config = _service(provider)
    config.get_config = AsyncMock(return_value={"done": True, "backfilled": 3, "ambiguous": 0, "timestamp": 1})
    assert (await service.migrate())["backfilled"] == 1
    line = service.logger.warning.call_args.args[0]
    assert "app-8" in line and "set orgId on its App" in line

    config.get_config = AsyncMock(return_value=config.set_config.await_args.args[1])
    assert (await service.migrate())["skipped"] is True
    provider.backfill_app_org_ids.assert_awaited_once()
