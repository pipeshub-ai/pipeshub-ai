"""Slack Workspace message sync, driven over a fake Slack workspace with the real SDK client.

The connector, ``SlackClient``, ``SlackDataSource`` and ``slack_sdk.WebClient`` are
real; Slack's HTTP answers come from ``SlackWorkspace`` and our databases are
in-memory fakes. Timestamps are relative to now because the connector's first
sync looks back 30 days from the real clock.
"""

import pytest
from slack_behaviour_fakes import (
    HttpFailure,
    SlackError,
    SlackWorkspace,
    ts_minutes_ago,
)
from slack_behaviour_setup import (
    ALICE,
    BOB,
    BOT,
    GENERAL,
    SECRET,
    boolean_filter,
    standard_workspace,
    workspace_config,
    workspace_connector,
)

from app.connectors.sources.slack.common.bursts import channel_burst_id, thread_burst_id
from app.models.entities import MessageRecord, RecordGroupType, RecordType


def channel_records(store, channel: str) -> list[MessageRecord]:
    return [r for r in store.messages() if r.external_record_group_id == channel]


def thread_records(store, channel: str, thread_ts: str) -> list[MessageRecord]:
    return [r for r in store.messages() if r.external_record_group_id == f"thread_{channel}_{thread_ts}"]


def block_ts(records: list[MessageRecord]) -> list[str]:
    return [b.source_id for r in records for b in r.block_containers.blocks]


def history_calls(slack, channel: str, *, growth_scan: bool = False) -> list:
    """Message-sync reads have no ``latest``; the thread-growth scan always sends one."""
    return [
        c for c in slack.calls_to("conversations.history")
        if c.params.get("channel") == channel and ("latest" in c.params) == growth_scan
    ]


@pytest.fixture
def workspace(slack: SlackWorkspace) -> SlackWorkspace:
    return standard_workspace(slack)


class TestIncrementalSync:
    async def test_first_sync_stores_each_message_once_and_checkpoints_the_newest(self, workspace, store, checkpoints) -> None:
        stamps = [ts_minutes_ago(m) for m in (300, 200, 100)]
        for ts in stamps:
            workspace.post(GENERAL, ts, ALICE, f"note {ts}")
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert sorted(block_ts(channel_records(store, GENERAL))) == sorted(stamps)
        assert checkpoints.value(f"slack_messages/{GENERAL}")["last_sync_time"] == stamps[-1]

    async def test_the_next_sync_asks_only_for_newer_messages_and_writes_only_those(self, workspace, store, checkpoints) -> None:
        first = ts_minutes_ago(300)
        workspace.post(GENERAL, first, ALICE, "old news")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        written_before = len(store.written_ts())

        newer = [ts_minutes_ago(m) for m in (60, 30)]
        for ts in newer:
            workspace.post(GENERAL, ts, BOB, f"fresh {ts}")
        await connector.run_sync()

        assert history_calls(workspace, GENERAL)[-1].params["oldest"] == first
        assert sorted(store.written_ts()[written_before:]) == sorted(newer)
        assert all(n == 1 for n in store.message_ts_count().values())
        assert checkpoints.value(f"slack_messages/{GENERAL}")["last_sync_time"] == newer[-1]

    async def test_a_sync_with_nothing_new_writes_nothing(self, workspace, store, checkpoints) -> None:
        workspace.post(GENERAL, ts_minutes_ago(90), ALICE, "only message")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        batches = len(store.record_batches)

        await connector.run_sync()

        assert len(store.record_batches) == batches

    async def test_messages_older_than_the_sync_window_are_not_fetched(self, workspace, store, checkpoints) -> None:
        workspace.post(GENERAL, ts_minutes_ago(60 * 24 * 40), ALICE, "ancient")
        recent = ts_minutes_ago(60)
        workspace.post(GENERAL, recent, ALICE, "recent")
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert block_ts(channel_records(store, GENERAL)) == [recent]

    async def test_messages_minutes_apart_become_one_conversation_record(self, workspace, store, checkpoints) -> None:
        stamps = [ts_minutes_ago(m) for m in (30, 28, 27)]
        for ts, user in zip(stamps, (ALICE, BOB, ALICE)):
            workspace.post(GENERAL, ts, user, f"chat {ts}")
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        (record,) = channel_records(store, GENERAL)
        assert block_ts([record]) == stamps
        assert set(record.involved_user_source_ids) == {ALICE, BOB}
        assert [a.source_id for a in record.authors] == [ALICE, BOB]
        assert record.block_containers.blocks[1].data.startswith("**Bob**:")

    async def test_a_thread_reply_record_names_its_writers_as_authors(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(300)
        workspace.post(GENERAL, parent, ALICE, "who is on call?")
        workspace.reply(GENERAL, parent, ts_minutes_ago(299), BOB, "me")
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        authors = {a.source_id for r in thread_records(store, GENERAL, parent) for a in r.authors or []}
        assert BOB in authors
        assert all(r.authors is not None for r in thread_records(store, GENERAL, parent))


class TestPagination:
    async def test_history_is_read_to_the_last_page(self, workspace, store, checkpoints) -> None:
        stamps = [ts_minutes_ago(m) for m in (500, 400, 300, 200, 100)]
        for ts in stamps:
            workspace.post(GENERAL, ts, ALICE, f"note {ts}")
        workspace.page_size["conversations.history"] = 2
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert sorted(block_ts(channel_records(store, GENERAL))) == sorted(stamps)
        assert [c.params.get("cursor") for c in history_calls(workspace, GENERAL)] == [None, "page:2", "page:4"]

    async def test_every_page_of_the_channel_list_is_synced(self, workspace, store, checkpoints) -> None:
        workspace.page_size["conversations.list"] = 1
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert {GENERAL, SECRET, "G0PARTNER"} <= set(store.record_groups)

    async def test_thread_replies_are_read_to_the_last_page(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(300)
        workspace.post(GENERAL, parent, ALICE, "question")
        replies = [ts_minutes_ago(m) for m in (290, 280, 270, 260, 250)]
        for ts in replies:
            workspace.reply(GENERAL, parent, ts, BOB, f"answer {ts}")
        workspace.page_size["conversations.replies"] = 2
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert sorted(set(block_ts(thread_records(store, GENERAL, parent))) - {parent}) == sorted(replies)


class TestThreads:
    async def test_replies_live_in_a_thread_group_under_their_channel_and_are_stored_once(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(300)
        workspace.post(GENERAL, parent, ALICE, "who is on call?")
        replies = [ts_minutes_ago(290), ts_minutes_ago(200)]
        for ts in replies:
            workspace.reply(GENERAL, parent, ts, BOB, f"me {ts}")
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        thread = store.record_groups[f"thread_{GENERAL}_{parent}"]
        assert thread.group_type == RecordGroupType.SLACK_THREAD
        assert thread.parent_external_group_id == GENERAL
        assert thread.inherit_permissions is True
        counts = store.message_ts_count()
        assert [counts[ts] for ts in replies] == [1, 1]
        assert block_ts(channel_records(store, GENERAL)) == [parent]
        assert checkpoints.value(f"slack_thread/{GENERAL}_{parent}")["last_reply_ts"] == replies[-1]

    async def test_a_thread_started_after_the_last_sync_arrives_with_its_replies(self, workspace, store, checkpoints) -> None:
        workspace.post(GENERAL, ts_minutes_ago(600), ALICE, "before")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        parent = ts_minutes_ago(20)
        workspace.post(GENERAL, parent, BOB, "new thread")
        reply = ts_minutes_ago(10)
        workspace.reply(GENERAL, parent, reply, ALICE, "reply")
        await connector.run_sync()

        assert reply in block_ts(thread_records(store, GENERAL, parent))

    async def test_a_reply_posted_while_the_sync_runs_is_caught_by_the_same_run(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(300)
        workspace.post(GENERAL, parent, ALICE, "status?")
        workspace.reply(GENERAL, parent, ts_minutes_ago(290), BOB, "green")
        late = ts_minutes_ago(1)

        def reply_during_growth_scan(params: dict[str, str]) -> None:
            if "latest" in params and workspace.replies[(GENERAL, parent)][-1]["ts"] != late:
                workspace.reply(GENERAL, parent, late, BOB, "now red")

        workspace.on_call("conversations.history", reply_during_growth_scan)
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert store.message_ts_count().get(late) == 1
        assert checkpoints.value(f"slack_thread/{GENERAL}_{parent}")["last_reply_ts"] == late

    async def test_a_new_reply_to_an_older_thread_arrives_on_the_next_sync(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(300)
        workspace.post(GENERAL, parent, ALICE, "incident thread")
        workspace.reply(GENERAL, parent, ts_minutes_ago(290), BOB, "looking")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        follow_up = ts_minutes_ago(1)
        workspace.reply(GENERAL, parent, follow_up, BOB, "fixed")
        await connector.run_sync()

        assert store.message_ts_count().get(follow_up) == 1

    async def test_replies_that_could_not_be_read_arrive_on_the_next_sync(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(300)
        workspace.post(GENERAL, parent, ALICE, "question")
        answer = ts_minutes_ago(290)
        workspace.reply(GENERAL, parent, answer, BOB, "answer")
        workspace.fail("conversations.replies", SlackError("internal_error"), times=None)
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace._faults.clear()
        await connector.run_sync()

        assert store.message_ts_count().get(answer) == 1


class TestRegroupedMessages:
    """A re-read groups messages into 5-minute records again; a message is never left
    in an earlier record beside the one that now holds it."""

    async def test_a_message_read_again_with_a_newer_one_minutes_later_is_stored_once(self, workspace, store, checkpoints) -> None:
        first, reply, second = ts_minutes_ago(10), ts_minutes_ago(9.5), ts_minutes_ago(8)
        workspace.post(GENERAL, first, ALICE, "deploying")
        workspace.reply(GENERAL, first, reply, BOB, "ok")
        # An unread thread holds the channel checkpoint back, so the next sync reads `first` again.
        workspace.fail("conversations.replies", SlackError("internal_error"), times=None)
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert block_ts(channel_records(store, GENERAL)) == [first]

        workspace._faults.clear()
        workspace.post(GENERAL, second, BOB, "done")
        await connector.run_sync()

        (record,) = channel_records(store, GENERAL)
        assert block_ts([record]) == [first, second]

    async def test_a_thread_read_in_full_again_keeps_each_reply_once(self, workspace, store, checkpoints) -> None:
        parent, early, late = ts_minutes_ago(30), ts_minutes_ago(29), ts_minutes_ago(28)
        workspace.post(GENERAL, parent, ALICE, "question")
        workspace.reply(GENERAL, parent, early, BOB, "answer")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        workspace.reply(GENERAL, parent, late, ALICE, "thanks")
        await connector.run_sync()
        assert len(thread_records(store, GENERAL, parent)) == 2

        checkpoints.sync_points.clear()
        await connector.run_sync()

        (record,) = thread_records(store, GENERAL, parent)
        assert block_ts([record]) == [parent, early, late]
        counts = store.message_ts_count()
        assert [counts[ts] for ts in (early, late)] == [1, 1]

    @pytest.mark.parametrize("read_first", [3, 4], ids=["cut_inside_a_burst", "cut_after_its_first_reply"])
    async def test_a_thread_read_only_in_part_keeps_the_replies_it_did_not_read(
        self, workspace, store, checkpoints, read_first,
    ) -> None:
        """The stored burst of the thread's last replies is not rewritten or deleted from a
        read that stopped part way through it."""
        parent, answer, before, follow, last = (ts_minutes_ago(m) for m in (60, 59, 12, 10, 9))
        workspace.post(GENERAL, parent, ALICE, "question")
        workspace.reply(GENERAL, parent, answer, BOB, "answer")
        workspace.reply(GENERAL, parent, follow, BOB, "follow-up")
        workspace.reply(GENERAL, parent, last, ALICE, "last word")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert block_ts(thread_records(store, GENERAL, parent)) == [parent, answer, follow, last]

        if read_first == 4:
            # Joins the follow-up's burst, so the read below ends one reply into it.
            workspace.reply(GENERAL, parent, before, ALICE, "one more")
        workspace.page_size["conversations.replies"] = read_first
        workspace.fail("conversations.replies", SlackError("internal_error"), times=None,
                       when=lambda p: bool(p.get("cursor")))
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert store.message_ts_count().get(last) == 1

    async def test_a_regrouped_burst_the_schema_rejects_keeps_the_records_it_would_replace(
        self, workspace, store, checkpoints,
    ) -> None:
        # 4.5 minutes from each side, so the time between reading the clock for each ts cannot split the burst.
        parent, answer, late, between = (ts_minutes_ago(m) for m in (30, 29, 20, 24.5))
        workspace.post(GENERAL, parent, ALICE, "question")
        workspace.reply(GENERAL, parent, answer, BOB, "answer")
        workspace.reply(GENERAL, parent, late, ALICE, "later")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.reply(GENERAL, parent, between, BOB, "in between")
        # The one burst the thread now is: written, it would replace the record holding `late`.
        store.leaves_unwritten = lambda r: isinstance(r, MessageRecord) and between in block_ts([r])
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert block_ts(thread_records(store, GENERAL, parent)) == [parent, answer, late]

    async def test_a_burst_whose_later_messages_went_unsaved_on_another_page_is_kept(
        self, workspace, store, checkpoints,
    ) -> None:
        first, second, third = (ts_minutes_ago(m) for m in (10, 9, 8))
        for ts, who in ((first, BOB), (second, ALICE), (third, BOB)):
            workspace.post(GENERAL, ts, who, f"message {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert block_ts(channel_records(store, GENERAL)) == [first, second, third]

        # Read newest-first two at a time: the page holding the later two saves nothing, the
        # page holding the first saves it alone, named as the stored burst's first message.
        workspace.page_size["conversations.history"] = 2
        store.leaves_unwritten = lambda r: isinstance(r, MessageRecord) and second in block_ts([r])
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert {second, third} <= set(block_ts(channel_records(store, GENERAL)))

    async def test_a_burst_is_not_overwritten_by_a_shorter_read_while_its_tail_is_saved_nowhere(
        self, workspace, store, checkpoints,
    ) -> None:
        stamps = [ts_minutes_ago(m) for m in (10, 9, 8, 7)]
        for ts in stamps:
            workspace.post(GENERAL, ts, BOB, f"message {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert block_ts(channel_records(store, GENERAL)) == stamps

        # Read newest-first two at a time: the page holding the last two saves nothing, and the
        # older page builds the first two under the stored burst's id.
        workspace.page_size["conversations.history"] = 2
        store.leaves_unwritten = lambda r: isinstance(r, MessageRecord) and stamps[2] in block_ts([r])
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert block_ts(channel_records(store, GENERAL)) == stamps

    async def test_a_thread_whose_new_replies_are_read_only_in_part_keeps_what_an_earlier_part_stored(
        self, workspace, store, checkpoints,
    ) -> None:
        parent, answer = ts_minutes_ago(300), ts_minutes_ago(290)
        new = [ts_minutes_ago(m) for m in (5, 4, 3, 2)]
        workspace.post(GENERAL, parent, ALICE, "question")
        workspace.reply(GENERAL, parent, answer, BOB, "answer")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        for i, ts in enumerate(new):
            workspace.reply(GENERAL, parent, ts, BOB if i % 2 else ALICE, f"reply {i}")
        workspace.fail("conversations.replies", SlackError("internal_error"), times=None,
                       when=lambda p: bool(p.get("cursor")))
        stored = []
        for read_first in (4, 3):  # the parent and three new replies, then two
            workspace.page_size["conversations.replies"] = read_first
            await connector.run_sync()
            stored.append(set(block_ts(thread_records(store, GENERAL, parent))))
        assert stored[0] <= stored[1]

        workspace._faults.clear()
        workspace.page_size.pop("conversations.replies")
        await connector.run_sync()
        assert block_ts(thread_records(store, GENERAL, parent)) == [parent, answer, *new]


class TestCheckpoints:
    async def test_a_failed_later_page_does_not_move_the_checkpoint_past_unread_messages(self, workspace, store, checkpoints) -> None:
        stamps = [ts_minutes_ago(m) for m in (400, 300, 200, 100)]
        for ts in stamps:
            workspace.post(GENERAL, ts, ALICE, f"note {ts}")
        workspace.page_size["conversations.history"] = 2
        workspace.fail("conversations.history", HttpFailure(500), when=lambda p: p.get("cursor") == "page:2")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        await connector.run_sync()

        assert sorted(block_ts(channel_records(store, GENERAL))) == sorted(stamps)

    async def test_a_failed_first_page_leaves_no_checkpoint_and_the_next_sync_catches_up(self, workspace, store, checkpoints) -> None:
        stamps = [ts_minutes_ago(m) for m in (300, 100)]
        for ts in stamps:
            workspace.post(GENERAL, ts, ALICE, f"note {ts}")
        workspace.fail("conversations.history", SlackError("internal_error"), when=lambda p: p.get("channel") == GENERAL)
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()
        assert checkpoints.value(f"slack_messages/{GENERAL}") is None
        assert channel_records(store, GENERAL) == []

        await connector.run_sync()
        assert sorted(block_ts(channel_records(store, GENERAL))) == sorted(stamps)


class TestPartialFailures:
    async def test_one_unreadable_channel_does_not_stop_the_others(self, workspace, store, checkpoints) -> None:
        general_ts, secret_ts = ts_minutes_ago(100), ts_minutes_ago(90)
        workspace.post(GENERAL, general_ts, ALICE, "public")
        workspace.post(SECRET, secret_ts, BOB, "private")
        workspace.fail("conversations.history", HttpFailure(500), times=None, when=lambda p: p.get("channel") == SECRET)
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert block_ts(channel_records(store, GENERAL)) == [general_ts]
        assert channel_records(store, SECRET) == []
        assert checkpoints.value(f"slack_messages/{SECRET}") is None

    async def test_one_failing_thread_does_not_stop_the_other_threads(self, workspace, store, checkpoints) -> None:
        broken, healthy = ts_minutes_ago(300), ts_minutes_ago(200)
        for parent in (broken, healthy):
            workspace.post(GENERAL, parent, ALICE, f"thread {parent}")
        workspace.reply(GENERAL, broken, ts_minutes_ago(290), BOB, "lost")
        healthy_reply = ts_minutes_ago(190)
        workspace.reply(GENERAL, healthy, healthy_reply, BOB, "kept")
        workspace.fail("conversations.replies", HttpFailure(500), times=None, when=lambda p: p.get("ts") == broken)
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert store.message_ts_count().get(healthy_reply) == 1

    async def test_a_public_channel_the_bot_is_not_in_is_joined_and_synced(self, workspace, store, checkpoints) -> None:
        workspace.channels[GENERAL]["is_member"] = False
        ts = ts_minutes_ago(50)
        workspace.post(GENERAL, ts, ALICE, "hello bot")
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert [c.params["channel"] for c in workspace.calls_to("conversations.join")] == [GENERAL]
        assert block_ts(channel_records(store, GENERAL)) == [ts]

    async def test_a_private_channel_the_bot_cannot_join_is_skipped(self, workspace, store, checkpoints) -> None:
        workspace.channels[SECRET]["is_member"] = False
        workspace.post(SECRET, ts_minutes_ago(50), ALICE, "hidden")
        general_ts = ts_minutes_ago(40)
        workspace.post(GENERAL, general_ts, ALICE, "visible")
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert channel_records(store, SECRET) == []
        assert checkpoints.value(f"slack_messages/{SECRET}") is None
        assert block_ts(channel_records(store, GENERAL)) == [general_ts]


class TestDeletedMessages:
    """Slack's history and replies leave a deleted message out, so the next sync reads the
    last day of each channel again and drops the records of what is no longer there."""

    async def test_a_deleted_message_loses_its_record_on_the_next_sync(self, workspace, store, checkpoints) -> None:
        kept, deleted = ts_minutes_ago(120), ts_minutes_ago(60)
        workspace.post(GENERAL, kept, ALICE, "stays")
        workspace.post(GENERAL, deleted, BOB, "regretted")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert deleted in store.records

        workspace.delete(GENERAL, deleted)
        await connector.run_sync()

        assert deleted not in store.records
        assert block_ts(channel_records(store, GENERAL)) == [kept]

    async def test_a_burst_that_lost_a_middle_message_is_written_again_under_its_id(
        self, workspace, store, checkpoints,
    ) -> None:
        stamps = [ts_minutes_ago(m) for m in (30, 29, 28)]
        for ts in stamps:
            workspace.post(GENERAL, ts, ALICE, f"chat {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        burst_id = channel_burst_id(GENERAL, stamps[0])
        revision = store.records[burst_id].external_revision_id

        workspace.delete(GENERAL, stamps[1])
        await connector.run_sync()

        (record,) = channel_records(store, GENERAL)
        assert record.external_record_id == burst_id
        assert block_ts([record]) == [stamps[0], stamps[2]]
        assert record.external_revision_id != revision

    async def test_a_burst_that_lost_its_first_message_is_stored_under_the_next_ones_id(
        self, workspace, store, checkpoints,
    ) -> None:
        stamps = [ts_minutes_ago(m) for m in (30, 29, 28)]
        for ts in stamps:
            workspace.post(GENERAL, ts, ALICE, f"chat {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.delete(GENERAL, stamps[0])
        await connector.run_sync()

        (record,) = channel_records(store, GENERAL)
        assert record.external_record_id == channel_burst_id(GENERAL, stamps[1])
        assert block_ts([record]) == stamps[1:]
        assert channel_burst_id(GENERAL, stamps[0]) not in store.records

    async def test_a_burst_reaching_back_before_the_last_day_is_kept_whole(self, workspace, store, checkpoints) -> None:
        # The day the next sync reads again starts between these two: their burst begins before it.
        straddling = [ts_minutes_ago(24 * 60 + 1), ts_minutes_ago(24 * 60 - 2)]
        deleted = ts_minutes_ago(60)
        for ts in [*straddling, deleted]:
            workspace.post(GENERAL, ts, ALICE, f"note {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.delete(GENERAL, deleted)
        await connector.run_sync()

        (record,) = channel_records(store, GENERAL)
        assert record.external_record_id == channel_burst_id(GENERAL, straddling[0])
        assert block_ts([record]) == straddling
        assert all(n == 1 for n in store.message_ts_count().values())

    async def test_nothing_is_deleted_while_a_page_of_the_last_day_fails(self, workspace, store, checkpoints) -> None:
        deleted = ts_minutes_ago(60)
        workspace.post(GENERAL, ts_minutes_ago(120), ALICE, "stays")
        workspace.post(GENERAL, deleted, BOB, "regretted")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        workspace.delete(GENERAL, deleted)
        workspace.fail(
            "conversations.history", SlackError("internal_error"), times=None,
            when=lambda params: "latest" in params,
        )

        await connector.run_sync()
        assert deleted in store.records

        workspace._faults.clear()
        await connector.run_sync()
        assert deleted not in store.records

    async def test_nothing_is_deleted_while_slack_limits_the_history(self, workspace, store, checkpoints) -> None:
        deleted = ts_minutes_ago(60)
        workspace.post(GENERAL, ts_minutes_ago(120), ALICE, "stays")
        workspace.post(GENERAL, deleted, BOB, "regretted")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        workspace.delete(GENERAL, deleted)
        workspace.history_limited = True

        await connector.run_sync()
        assert deleted in store.records

        workspace.history_limited = False
        await connector.run_sync()
        assert deleted not in store.records

    async def test_nothing_is_deleted_while_the_stored_records_cannot_be_read(self, workspace, store, checkpoints) -> None:
        deleted = ts_minutes_ago(60)
        workspace.post(GENERAL, ts_minutes_ago(120), ALICE, "stays")
        workspace.post(GENERAL, deleted, BOB, "regretted")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        workspace.delete(GENERAL, deleted)
        read_span = store.get_slack_message_records_in_span

        async def unreadable(*_args: object) -> list:
            raise RuntimeError("graph down")

        store.get_slack_message_records_in_span = unreadable
        await connector.run_sync()
        assert deleted in store.records

        store.get_slack_message_records_in_span = read_span
        await connector.run_sync()
        assert deleted not in store.records

    async def test_a_deleted_reply_loses_its_thread_record(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        replies = [ts_minutes_ago(m) for m in (110, 100, 90)]
        for ts in replies:
            workspace.reply(GENERAL, parent, ts, BOB, f"answer {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        gone_id = thread_burst_id(GENERAL, parent, replies[1])
        assert gone_id in store.records

        # Not the latest reply: only the thread's reply count tells.
        workspace.delete(GENERAL, replies[1], thread_ts=parent)
        await connector.run_sync()

        assert gone_id not in store.records
        assert sorted(block_ts(thread_records(store, GENERAL, parent))) == sorted([parent, replies[0], replies[2]])

    async def test_a_deleted_reply_is_seen_when_the_channel_read_lists_its_parent_again(
        self, workspace, store, checkpoints,
    ) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        replies = [ts_minutes_ago(m) for m in (110, 100, 90)]
        for ts in replies:
            workspace.reply(GENERAL, parent, ts, BOB, f"answer {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        gone_id = thread_burst_id(GENERAL, parent, replies[1])
        assert gone_id in store.records

        # The channel read starts over (its checkpoint is gone), so it lists the parent and
        # reads the thread before the last-day scan does: that read must not store the
        # smaller reply count without dropping the deleted reply, or the scan never looks.
        workspace.delete(GENERAL, replies[1], thread_ts=parent)
        for key in [k for k in checkpoints.sync_points if k.endswith(f"slack_messages/{GENERAL}")]:
            del checkpoints.sync_points[key]
        await connector.run_sync()

        assert gone_id not in store.records
        assert sorted(block_ts(thread_records(store, GENERAL, parent))) == sorted([parent, replies[0], replies[2]])

    async def test_a_thread_whose_stored_records_cannot_be_read_is_read_again_on_the_next_sync(
        self, workspace, store, checkpoints,
    ) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        replies = [ts_minutes_ago(m) for m in (110, 100, 90)]
        for ts in replies:
            workspace.reply(GENERAL, parent, ts, BOB, f"answer {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        gone_id = thread_burst_id(GENERAL, parent, replies[1])
        workspace.delete(GENERAL, replies[1], thread_ts=parent)
        read_span = store.get_slack_message_records_in_span

        async def thread_unreadable(connector_id: str, group: str, *args: object) -> list:
            if group.startswith("thread_"):
                raise RuntimeError("graph down")
            return await read_span(connector_id, group, *args)

        store.get_slack_message_records_in_span = thread_unreadable
        await connector.run_sync()
        assert gone_id in store.records

        store.get_slack_message_records_in_span = read_span
        await connector.run_sync()
        assert gone_id not in store.records

    async def test_a_reply_record_that_failed_to_delete_is_deleted_on_the_next_sync(
        self, workspace, store, checkpoints,
    ) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        replies = [ts_minutes_ago(m) for m in (110, 100, 90)]
        for ts in replies:
            workspace.reply(GENERAL, parent, ts, BOB, f"answer {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        gone_id = thread_burst_id(GENERAL, parent, replies[1])
        workspace.delete(GENERAL, replies[1], thread_ts=parent)
        delete_record = store.on_record_deleted
        gone_record_id = store.records[gone_id].id

        async def refuse_gone(record_id: str) -> bool:
            if record_id == gone_record_id:
                raise RuntimeError("graph down")
            return await delete_record(record_id)

        store.on_record_deleted = refuse_gone
        await connector.run_sync()
        assert gone_id in store.records

        store.on_record_deleted = delete_record
        await connector.run_sync()
        assert gone_id not in store.records

    async def test_a_thread_that_lost_its_last_reply_loses_the_reply_record(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        reply = ts_minutes_ago(100)
        workspace.reply(GENERAL, parent, reply, BOB, "answer")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert reply in store.message_ts_count()

        workspace.delete(GENERAL, reply, thread_ts=parent)
        await connector.run_sync()

        assert reply not in store.message_ts_count()
        assert parent in store.message_ts_count()

    async def test_a_thread_that_lost_its_last_reply_under_an_older_sync_point_loses_the_reply_record(
        self, workspace, store, checkpoints,
    ) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        reply = ts_minutes_ago(100)
        workspace.reply(GENERAL, parent, reply, BOB, "answer")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        # A sync point written before the reply count was stored.
        (key,) = [k for k in checkpoints.sync_points if k.endswith(f"slack_thread/{GENERAL}_{parent}")]
        checkpoints.sync_points[key] = {"last_reply_ts": reply}

        workspace.delete(GENERAL, reply, thread_ts=parent)
        await connector.run_sync()

        assert reply not in store.message_ts_count()
        assert parent in store.message_ts_count()

    async def test_a_link_of_a_deleted_reply_goes_when_a_full_read_merges_the_bursts_around_it(
        self, workspace, store, checkpoints,
    ) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        first = ts_minutes_ago(100)
        workspace.reply(GENERAL, parent, first, BOB, "answer")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        # Read after the first reply's sync point: a burst of their own.
        second, third = ts_minutes_ago(99), ts_minutes_ago(98)
        workspace.reply(GENERAL, parent, second, ALICE, "thanks")
        workspace.reply(GENERAL, parent, third, BOB, "see https://gone.example/page")
        await connector.run_sync()
        assert thread_burst_id(GENERAL, parent, second) in store.records
        assert any(r.weburl == "https://gone.example/page" for r in store.records.values())

        workspace.delete(GENERAL, third, thread_ts=parent)
        await connector.run_sync()

        assert thread_burst_id(GENERAL, parent, second) not in store.records
        assert not any(r.record_type == RecordType.LINK for r in store.records.values())

    async def test_a_deleted_parent_leaves_its_replies_and_takes_its_text(self, workspace, store, checkpoints) -> None:
        parent = ts_minutes_ago(120)
        workspace.post(GENERAL, parent, ALICE, "question")
        replies = [ts_minutes_ago(m) for m in (110, 100)]
        for ts in replies:
            workspace.reply(GENERAL, parent, ts, BOB, f"answer {ts}")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.delete(GENERAL, parent)
        await connector.run_sync()

        assert parent not in store.message_ts_count()
        assert sorted(block_ts(thread_records(store, GENERAL, parent))) == sorted(replies)
        assert not any("was deleted" in (r.content or "") for r in store.messages())

    async def test_a_new_message_whose_parent_was_deleted_before_the_sync_is_not_stored_as_text(
        self, workspace, store, checkpoints,
    ) -> None:
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        parent = ts_minutes_ago(30)
        workspace.post(GENERAL, parent, ALICE, "question")
        reply = ts_minutes_ago(20)
        workspace.reply(GENERAL, parent, reply, BOB, "answer")
        workspace.delete(GENERAL, parent)

        await connector.run_sync()

        assert block_ts(thread_records(store, GENERAL, parent)) == [reply]
        assert channel_records(store, GENERAL) == []

    async def test_a_file_of_a_deleted_message_is_kept_while_slack_keeps_it(self, workspace, store, checkpoints) -> None:
        deleted = ts_minutes_ago(60)
        fd = workspace.add_file("F0KEEP", "shared.pdf")
        workspace.post(GENERAL, deleted, ALICE, "see attached", files=[fd])
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.delete(GENERAL, deleted)
        await connector.run_sync()

        assert deleted not in store.records
        assert "F0KEEP" in store.records

    async def test_a_file_slack_deleted_goes_with_its_message(self, workspace, store, checkpoints) -> None:
        deleted = ts_minutes_ago(60)
        fd = workspace.add_file("F0GONE", "gone.pdf")
        workspace.post(GENERAL, deleted, ALICE, "see attached", files=[fd])
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.delete(GENERAL, deleted)
        workspace.files["F0GONE"]["is_deleted"] = True
        await connector.run_sync()

        assert deleted not in store.records
        assert "F0GONE" not in store.records

    async def test_a_file_is_kept_when_slack_cannot_say_whether_it_is_deleted(self, workspace, store, checkpoints) -> None:
        deleted = ts_minutes_ago(60)
        fd = workspace.add_file("F0UNSURE", "unsure.pdf")
        workspace.post(GENERAL, deleted, ALICE, "see attached", files=[fd])
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.delete(GENERAL, deleted)
        workspace.fail("files.info", SlackError("internal_error"), times=None)
        await connector.run_sync()

        assert deleted not in store.records
        assert "F0UNSURE" in store.records

    async def test_a_link_of_a_deleted_message_goes_with_it_unless_another_message_pastes_it(
        self, workspace, store, checkpoints,
    ) -> None:
        deleted = ts_minutes_ago(60)
        workspace.post(GENERAL, ts_minutes_ago(120), BOB, "also https://shared.example/doc")
        workspace.post(GENERAL, deleted, ALICE, "see https://gone.example/page and https://shared.example/doc")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        links = {r.weburl: r for r in store.records.values() if r.record_type == RecordType.LINK}
        assert set(links) == {"https://gone.example/page", "https://shared.example/doc"}

        workspace.delete(GENERAL, deleted)
        await connector.run_sync()

        remaining = {r.weburl for r in store.records.values() if r.record_type == RecordType.LINK}
        assert remaining == {"https://shared.example/doc"}

    async def test_a_link_of_a_message_whose_deletion_split_its_burst_goes_with_it(
        self, workspace, store, checkpoints,
    ) -> None:
        # Four minutes apart: one burst. Without the middle one, the gap splits it in two.
        first, middle, last = (ts_minutes_ago(m) for m in (38, 34, 30))
        workspace.post(GENERAL, first, ALICE, "one")
        workspace.post(GENERAL, middle, ALICE, "see https://gone.example/page")
        workspace.post(GENERAL, last, ALICE, "three")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert channel_burst_id(GENERAL, first) in store.records
        assert any(r.weburl == "https://gone.example/page" for r in store.records.values())

        workspace.delete(GENERAL, middle)
        await connector.run_sync()

        assert sorted(r.external_record_id for r in channel_records(store, GENERAL)) == sorted([first, last])
        assert not any(r.record_type == RecordType.LINK for r in store.records.values())

    async def test_a_link_of_a_deleted_middle_message_goes_when_its_burst_is_written_again(
        self, workspace, store, checkpoints,
    ) -> None:
        first, middle, last = (ts_minutes_ago(m) for m in (32, 31, 30))
        workspace.post(GENERAL, first, ALICE, "one")
        workspace.post(GENERAL, middle, ALICE, "see https://gone.example/page")
        workspace.post(GENERAL, last, ALICE, "and https://kept.example/doc")
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        links = {r.weburl for r in store.records.values() if r.record_type == RecordType.LINK}
        assert links == {"https://gone.example/page", "https://kept.example/doc"}

        workspace.delete(GENERAL, middle)
        await connector.run_sync()

        (record,) = channel_records(store, GENERAL)
        assert record.external_record_id == channel_burst_id(GENERAL, first)
        remaining = {r.weburl for r in store.records.values() if r.record_type == RecordType.LINK}
        assert remaining == {"https://kept.example/doc"}

    async def test_a_bot_message_no_longer_indexed_is_not_taken_for_deleted(self, workspace, store, checkpoints) -> None:
        bot_ts, deleted = ts_minutes_ago(120), ts_minutes_ago(60)
        workspace.post(GENERAL, bot_ts, BOT, "deploy done", bot_id="B0BOT")
        workspace.post(GENERAL, deleted, ALICE, "regretted")
        connector, config = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert bot_ts in store.records

        config.config = workspace_config(filters={"indexing": {"values": {"bot_messages": boolean_filter(False)}}})
        workspace.delete(GENERAL, deleted)
        await connector.run_sync()

        assert deleted not in store.records
        assert bot_ts in store.records
