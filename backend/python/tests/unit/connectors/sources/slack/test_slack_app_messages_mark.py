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


DAY_MS = 86_400_000


async def _recovery(
    stored_from: int | None, window_start_ms: int, *, clear_fails: bool = False, history_limited: bool = False,
) -> tuple[AsyncMock, AsyncMock]:
    """A full sync with app messages indexed that read every conversation from ``window_start_ms``."""
    c = _connector_pipeline_ready()
    mark = AsyncMock(side_effect=RuntimeError("store down") if clear_fails else None)
    c.data_entities_processor.mark_app_messages_skipped = mark
    c.data_entities_processor.app_messages_skipped_from = AsyncMock(return_value=stored_from)
    notify = AsyncMock()
    c.notify = notify
    with (
        patch("app.connectors.sources.slack.team.connector.load_connector_filters", new_callable=AsyncMock,
              return_value=(c.sync_filters, _filters(True))),
        patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_channels", new_callable=AsyncMock,
                     return_value=[MagicMock(external_group_id="C1")]),
        patch.object(SlackConnector, "sync_channel_messages", new_callable=AsyncMock,
                     side_effect=lambda _cid: setattr(c, "_history_limited", history_limited)),
        patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
        patch.object(SlackConnector, "_compute_sync_window_oldest", return_value=f"{window_start_ms / 1000:.6f}"),
    ):
        await c.run_sync()
    return mark, notify


async def test_a_recovery_whose_window_starts_after_the_first_skip_keeps_the_mark_and_tells_the_admin() -> None:
    """Skipped with a 30-day window on day 0, an app post 29 days old; recovered on day 2, reading from day -28."""
    day0 = 1_800_000_000_000
    mark, notify = await _recovery(day0 - 29 * DAY_MS, day0 + 2 * DAY_MS - 30 * DAY_MS)
    mark.assert_not_awaited()
    notify.assert_awaited_once()
    # day0 - 29 days is 2026-12-17 (UTC); the advice names the day before, so a read from it starts before the bound.
    assert 'Set "Sync Messages From" to 2026-12-16 or earlier' in notify.call_args.kwargs["message"]


@pytest.mark.parametrize("window_start", [-DAY_MS, -1], ids=["a-day-before", "a-millisecond-before"])
async def test_a_recovery_that_reads_from_before_the_bound_clears_the_mark_and_the_bound(window_start: int) -> None:
    """A Sync Messages From date at or before the bound, or a relative window widened to reach it."""
    bound = 1_800_000_000_000
    mark, notify = await _recovery(bound, bound + window_start)
    mark.assert_awaited_once()
    assert mark.await_args.kwargs == {"skipped": False}
    notify.assert_not_awaited()


async def test_a_mark_with_no_bound_left_out_no_app_message_and_clears() -> None:
    mark, _ = await _recovery(None, 1_800_000_000_000)
    assert mark.await_args.kwargs == {"skipped": False}


async def test_a_failed_clear_keeps_both_and_the_run_ends() -> None:
    bound = 1_800_000_000_000
    mark, _ = await _recovery(bound, bound - DAY_MS, clear_fails=True)
    mark.assert_awaited_once()


async def test_a_failed_read_of_the_bound_stops_the_run_before_any_channel_is_read() -> None:
    c = _connector_pipeline_ready()
    c.data_entities_processor.app_messages_skipped_from = AsyncMock(side_effect=RuntimeError("store down"))
    with (
        patch("app.connectors.sources.slack.team.connector.load_connector_filters", new_callable=AsyncMock,
              return_value=(c.sync_filters, _filters(False))),
        patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock) as users,
        pytest.raises(RuntimeError),
    ):
        await c.run_sync()
    users.assert_not_awaited()


def _skipping_connector(stored_from: int | None) -> SlackConnector:
    c = _connector_pipeline_ready()
    c.indexing_filters = _filters(False)
    c._app_skip_from_stored = c._app_skip_from = stored_from
    return c


async def test_a_skipped_message_stores_its_own_time_and_a_skipped_reply_its_threads_start() -> None:
    c = _skipping_connector(None)
    await c._note_app_skip({"ts": "1700000500.000100", "bot_id": "B1"})
    c.data_entities_processor.lower_app_messages_skipped_from.assert_awaited_once_with(c.connector_id, 1_700_000_500_000)
    await c._note_app_skip({"ts": "1700000900.000000", "thread_ts": "1700000100.000000", "bot_id": "B1"})
    assert c.data_entities_processor.lower_app_messages_skipped_from.await_args.args[1] == 1_700_000_100_000


async def test_a_later_skip_only_lowers_the_bound() -> None:
    c = _skipping_connector(1_700_000_100_000)
    await c._note_app_skip({"ts": "1700000500.000000", "bot_id": "B1"})
    c.data_entities_processor.lower_app_messages_skipped_from.assert_not_awaited()
    await c._note_app_skip({"ts": "1700000000.000000", "bot_id": "B1"})
    await c._note_app_skip({"ts": "1700000050.000000", "bot_id": "B1"})
    c.data_entities_processor.lower_app_messages_skipped_from.assert_awaited_once_with(c.connector_id, 1_700_000_000_000)


async def test_a_single_app_message_left_out_lowers_the_run_bound() -> None:
    c = _skipping_connector(None)
    ctx = MagicMock(channel_id="C1", channel_groups_map={"C1": "rg"})
    recs, _ = await c._process_single({"ts": "1700000300.000000", "bot_id": "B1", "text": "x"}, ctx)
    assert recs == [] and c._app_skip_from == 1_700_000_300_000


async def test_a_failed_bound_write_stops_the_run_before_the_page_is_saved_or_the_checkpoint_moves() -> None:
    from app.connectors.sources.slack.team.connector import AppSkipBoundNotStoredError
    c = _connector_pipeline_ready()
    c.channel_groups_cache["C1"] = "rg"
    c.data_entities_processor.lower_app_messages_skipped_from = AsyncMock(side_effect=RuntimeError("store down"))
    ds = MagicMock()
    ds.conversations_history = AsyncMock(return_value=MagicMock(success=True, data={
        "messages": [{"ts": "1700000300.000000", "bot_id": "B1", "text": "deployed"}], "response_metadata": {}}))
    with (
        patch("app.connectors.sources.slack.team.connector.load_connector_filters", new_callable=AsyncMock,
              return_value=(c.sync_filters, _filters(False))),
        patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
        patch.object(SlackConnector, "_sync_channels", new_callable=AsyncMock,
                     return_value=[MagicMock(external_group_id="C1")]),
        patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
        patch.object(SlackConnector, "_save_and_delete_regrouped", new_callable=AsyncMock) as saved,
        pytest.raises(AppSkipBoundNotStoredError),
    ):
        await c.run_sync()
    saved.assert_not_awaited()
    c.messages_sync_point.update_sync_point.assert_not_awaited()


async def test_a_failed_bound_write_in_thread_growth_stops_the_run_and_leaves_its_checkpoint() -> None:
    """The growth phase logs and goes on past any other failure; this one must reach the run."""
    from app.connectors.sources.slack.team.connector import AppSkipBoundNotStoredError
    c = _skipping_connector(None)
    c.channel_groups_cache["C1"] = "rg"
    c._members_unread_channel_ids = set()
    c.data_entities_processor.lower_app_messages_skipped_from = AsyncMock(side_effect=RuntimeError("store down"))

    async def scan(_cid: str, _oldest: str | None) -> bool:
        await c._note_app_skip({"ts": "1700000300.000000", "bot_id": "B1"})
        return True

    with (
        patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
        patch.object(c, "_scan_channel_thread_growth", new=scan),
        pytest.raises(AppSkipBoundNotStoredError),
    ):
        await c._sync_thread_growth()
    c.audit_log_sync_point.update_sync_point.assert_not_awaited()


async def test_channels_storing_the_bound_side_by_side_never_leave_a_higher_one_stored() -> None:
    """Two channel workers: the one holding the higher value must not write after the one holding the lower."""
    import asyncio
    c = _skipping_connector(3000)
    stored: list[int] = []
    gate = asyncio.Event()

    async def write(_cid: str, value: int) -> None:
        if value == 2000:
            await gate.wait()    # the higher value's write is slow, so the lower one lands first without the lock
        stored.append(value)

    c.data_entities_processor.lower_app_messages_skipped_from = AsyncMock(side_effect=write)
    first = asyncio.create_task(c._note_app_skip({"ts": "2.0", "bot_id": "B1"}))    # 2000: its write is slow
    await asyncio.sleep(0)
    second = asyncio.create_task(c._note_app_skip({"ts": "1.0", "bot_id": "B1"}))   # 1000 while the first waits
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)
    assert stored[-1] == 1000 and c._app_skip_from_stored == 1000


async def test_a_recovery_slack_answered_with_limited_history_keeps_the_mark_and_sends_no_date_advice() -> None:
    """Slack hides history past a plan limit (``is_limited``); no Sync Messages From date reads it back."""
    bound = 1_800_000_000_000
    mark, notify = await _recovery(bound, bound - DAY_MS, history_limited=True)
    mark.assert_not_awaited()
    notify.assert_not_awaited()


async def test_a_channel_read_slack_limits_is_recorded_for_the_run() -> None:
    c = _connector_pipeline_ready()
    c.channel_groups_cache["C1"] = "rg"
    ds = MagicMock()
    ds.conversations_history = AsyncMock(return_value=MagicMock(success=True, data={
        "messages": [], "is_limited": True, "response_metadata": {}}))
    with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await c.sync_channel_messages("C1")
    assert c._history_limited is True


async def test_a_bot_message_parent_the_growth_scan_leaves_out_lowers_the_bound() -> None:
    """Slack's ``bot_message`` subtype is dropped by the subtype guard while bot messages are not indexed; that thread
    was left out like any other app post, so its start lowers the bound."""
    c = _skipping_connector(None)
    ds = MagicMock()
    ds.conversations_history = AsyncMock(return_value=MagicMock(success=True, data={"messages": [
        {"ts": "1700000200.000000", "thread_ts": "1700000200.000000", "subtype": "bot_message", "bot_id": "B1",
         "reply_count": 2, "text": "deploy"}], "response_metadata": {}}))
    with (
        patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock) as handled,
    ):
        await c._scan_channel_thread_growth("C1", "1700000000.000000")
    handled.assert_not_awaited()
    assert c._app_skip_from == 1_700_000_200_000


async def test_a_growth_scan_whose_next_page_fails_has_stored_the_bound_of_the_page_before() -> None:
    """The scan returns early on a failed page; the bound its first page lowered is already stored, so a recovery that
    does not read back to it keeps the mark."""
    c = _skipping_connector(None)
    pages = iter([
        MagicMock(success=True, data={"messages": [{"ts": "1700000200.000000", "bot_id": "B1", "text": "deploy"}],
                                      "response_metadata": {"next_cursor": "p2"}}),
        MagicMock(success=False, error="internal_error", data={}),
    ])
    ds = MagicMock()
    ds.conversations_history = AsyncMock(side_effect=lambda **_kw: next(pages))
    with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await c._scan_channel_thread_growth("C1", "1700000000.000000") is False
    c.data_entities_processor.lower_app_messages_skipped_from.assert_awaited_once_with(c.connector_id, 1_700_000_200_000)
    mark, _ = await _recovery(1_700_000_200_000, 1_700_000_200_000 + DAY_MS)
    mark.assert_not_awaited()


async def test_a_channel_read_that_fails_after_a_skip_has_stored_the_bound() -> None:
    """A failure later in the page (here the link lookup, before anything is saved) leaves the skip's bound stored."""
    import contextlib
    c = _skipping_connector(None)
    c.channel_groups_cache["C1"] = "rg"
    ds = MagicMock()
    ds.conversations_history = AsyncMock(return_value=MagicMock(success=True, data={"messages": [
        {"ts": "1700000300.000000", "bot_id": "B1", "text": "deployed"},
        {"ts": "1700009000.000000", "user": "U1", "text": "thanks"}], "response_metadata": {}}))
    with (
        patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock,
                     side_effect=RuntimeError("lookup failed")),
        contextlib.suppress(Exception),
    ):
        await c.sync_channel_messages("C1")
    c.data_entities_processor.lower_app_messages_skipped_from.assert_awaited_once_with(c.connector_id, 1_700_000_300_000)


async def test_a_recovery_that_reads_from_the_bound_itself_keeps_the_mark() -> None:
    """Slack's ``oldest`` is exclusive: a read from the bound's own time leaves out the conversation that starts there."""
    bound = 1_800_000_000_000
    mark, _ = await _recovery(bound, bound)
    mark.assert_not_awaited()
