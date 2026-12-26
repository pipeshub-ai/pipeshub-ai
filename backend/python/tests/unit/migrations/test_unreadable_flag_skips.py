"""a completion flag that cannot be read means skip and alert, never re-run.

The three migrations below used to treat an unreadable flag as "not done", run again, and write the flag over
whatever was there.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.migrations import code_block_name_folded_migration as name_folded
from app.migrations import code_graph_backfill
from app.migrations import s3_created_date_filter_migration as s3_filter
from app.utils.encryption.encryption_service import SecretUnavailable
from tests.support.config_double import bridge_cas

log = MagicMock(spec=logging.Logger)


def _unreadable_config() -> MagicMock:
    svc = MagicMock()
    svc.get_config = AsyncMock(side_effect=SecretUnavailable("/migrations/flag", "tag_failure"))
    bridge_cas(svc)
    svc.set_config = AsyncMock(return_value=True)
    bridge_cas(svc)
    return svc


async def test_s3_created_date_filter_skips_when_the_flag_is_unreadable() -> None:
    svc, graph = _unreadable_config(), MagicMock()
    graph.get_nodes_by_filters = AsyncMock(return_value=[])

    result = await s3_filter.run_s3_created_date_filter_migration(svc, graph, MagicMock())

    assert result["skipped"] is True and result["success"] is False
    graph.get_nodes_by_filters.assert_not_called()
    svc.set_config.assert_not_called()


async def test_code_graph_backfill_skips_when_the_flag_is_unreadable(monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_BACKFILL", "true")
    monkeypatch.setattr(code_graph_backfill.code_graph_switch, "CODE_GRAPH_ENABLED", True)
    svc, kafka = _unreadable_config(), MagicMock()
    kafka.publish_event = AsyncMock()
    find = AsyncMock(return_value=[])
    monkeypatch.setattr(code_graph_backfill, "find_stale_repos", find)

    assert await code_graph_backfill.run_code_graph_backfill(svc, MagicMock(), kafka, MagicMock()) == 0

    find.assert_not_called()
    kafka.publish_event.assert_not_called()
    svc.set_config.assert_not_called()


async def test_code_block_name_folded_skips_when_the_flag_is_unreadable() -> None:
    svc, graph = _unreadable_config(), MagicMock()
    graph.backfill_block_name_folded = AsyncMock(return_value=0)

    assert await name_folded.run_code_block_name_folded_backfill(svc, graph, MagicMock()) == 0

    graph.backfill_block_name_folded.assert_not_called()
    svc.set_config.assert_not_called()


@pytest.mark.parametrize("error", [ConnectionError("down"), SecretUnavailable("/k", "unknown_format")])
async def test_any_unreadable_flag_is_alerted_not_assumed_done(error) -> None:
    svc, logger = _unreadable_config(), MagicMock()
    svc.get_config = AsyncMock(side_effect=error)
    bridge_cas(svc)
    await name_folded.run_code_block_name_folded_backfill(svc, MagicMock(), logger)
    logger.error.assert_called_once()
