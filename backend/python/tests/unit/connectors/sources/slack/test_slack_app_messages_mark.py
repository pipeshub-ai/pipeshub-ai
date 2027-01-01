"""The team connector says on its node when a sync leaves out the records only apps posted, before it writes any, and
clears it only after a sync that read every conversation from its start with app messages indexed."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.registry.filters import (
    BooleanOperator,
    Filter,
    FilterCollection,
    FilterType,
    IndexingFilterKey,
)
from app.connectors.sources.slack.team.connector import SlackConnector
from tests.unit.connectors.sources.test_slack_team_connector import (
    _connector_pipeline_ready,
)


def _filters(app_messages: bool) -> FilterCollection:
    return FilterCollection(filters=[Filter(key=IndexingFilterKey.BOT_MESSAGES, value=app_messages,
                                            type=FilterType.BOOLEAN, operator=BooleanOperator.IS)])


async def _sync(app_messages: bool, *, from_sync_point: bool = False, read_failed: bool = False) -> AsyncMock:
    c = _connector_pipeline_ready()
    filters = _filters(app_messages)
    order: list[str] = []
    mark = AsyncMock(side_effect=lambda _cid, skipped: order.append(f"mark:{skipped}"))
    c.data_entities_processor.mark_app_messages_skipped = mark

    async def read(channel_id: str) -> None:
        order.append(f"read:{channel_id}")
        c._read_from_sync_point = c._read_from_sync_point or from_sync_point
        c._full_sync_read_failed = c._full_sync_read_failed or read_failed

    with (
        patch("app.connectors.sources.slack.team.connector.load_connector_filters", new_callable=AsyncMock,
              return_value=(c.sync_filters, filters)),
        patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_channels", new_callable=AsyncMock,
                     return_value=[MagicMock(external_group_id="C1")]),
        patch.object(SlackConnector, "sync_channel_messages", side_effect=read),
        patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
    ):
        await c.run_sync()
    mark.order = order
    return mark


async def test_a_sync_with_app_messages_off_marks_the_connector_before_reading() -> None:
    mark = await _sync(False)
    assert mark.order == ["mark:True", "read:C1"]


async def test_a_sync_that_read_everything_from_the_start_with_them_on_clears_the_mark() -> None:
    mark = await _sync(True)
    assert mark.order == ["read:C1", "mark:False"]


@pytest.mark.parametrize("kwargs", [{"from_sync_point": True}, {"read_failed": True}])
async def test_an_incremental_or_partial_sync_leaves_the_mark(kwargs: dict) -> None:
    mark = await _sync(True, **kwargs)
    assert mark.order == ["read:C1"]


async def test_a_failed_mark_stops_a_sync_that_skips_app_messages() -> None:
    c = _connector_pipeline_ready()
    c.data_entities_processor.mark_app_messages_skipped = AsyncMock(side_effect=RuntimeError("store down"))
    with (
        patch("app.connectors.sources.slack.team.connector.load_connector_filters", new_callable=AsyncMock,
              return_value=(c.sync_filters, _filters(False))),
        patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock) as users,
        pytest.raises(RuntimeError),
    ):
        await c.run_sync()
    users.assert_not_awaited()


async def test_an_archived_channel_slack_refuses_keeps_the_mark() -> None:
    """Slack refuses the history of an archived channel the app is not in; the channel is kept, no read failed, and its
    app messages were never read: the records only apps posted there are still missing."""
    c = _connector_pipeline_ready()
    c.channel_groups_cache["C1"] = "rg"
    c.data_entities_processor.full_sync_running = MagicMock(return_value=False)
    mark = AsyncMock()
    c.data_entities_processor.mark_app_messages_skipped = mark
    ds = MagicMock()
    ds.conversations_history = AsyncMock(return_value=MagicMock(success=False, error="not_in_channel"))

    async def channels(self: SlackConnector) -> list[MagicMock]:
        self._archived_channel_ids = {"C1"}
        return [MagicMock(external_group_id="C1")]

    with (
        patch("app.connectors.sources.slack.team.connector.load_connector_filters", new_callable=AsyncMock,
              return_value=(c.sync_filters, _filters(True))),
        patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_channels", channels),
        patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
        patch.object(SlackConnector, "_report_unreadable_channels", new_callable=AsyncMock),
    ):
        await c.run_sync()

    assert c._kept_channel_ids == {"C1"} and c._full_sync_read_failed is False
    mark.assert_not_awaited()


async def test_a_thread_left_pending_keeps_the_mark() -> None:
    c = _connector_pipeline_ready()
    mark = AsyncMock()
    c.data_entities_processor.mark_app_messages_skipped = mark

    async def read(channel_id: str) -> None:
        # What the deferred-thread step does when Slack refuses a thread's replies: pending, not failed.
        await c._add_pending_thread(channel_id, "1.0")

    with (
        patch("app.connectors.sources.slack.team.connector.load_connector_filters", new_callable=AsyncMock,
              return_value=(c.sync_filters, _filters(True))),
        patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_channels", new_callable=AsyncMock,
                     return_value=[MagicMock(external_group_id="C1")]),
        patch.object(SlackConnector, "sync_channel_messages", side_effect=read),
        patch.object(SlackConnector, "_read_pending_threads", new_callable=AsyncMock, return_value=[]),
        patch.object(SlackConnector, "_write_pending_threads", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
    ):
        await c.run_sync()

    assert c._full_sync_read_failed is False
    mark.assert_not_awaited()
