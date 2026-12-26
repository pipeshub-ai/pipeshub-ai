"""A Slack full sync hands every message record to the save with its links read.

A full sync deletes the connector's sync points first, then runs ``run_sync``.
Link repair after a rollback relies on that: a message unchanged in Slack since
the last sync, and already stored, must still reach ``on_new_records`` with
``related_external_records`` set, or its stored links are kept as they were and
the repair never happens. Both connectors run over the fake workspace with the
real SDK client.
"""

from slack_behaviour_fakes import (
    FakeCheckpoints,
    FakeSlackStore,
    SlackWorkspace,
    ts_minutes_ago,
)
from slack_behaviour_setup import (
    ALICE,
    BOB,
    GENERAL,
    personal_connector,
    standard_workspace,
    workspace_connector,
)
from test_slack_personal_full_sync_coverage_behaviour import KeepingSlackStore

from app.connectors.core.base.data_processor.record_links import related_for_urls
from app.models.entities import MessageRecord

ISSUE_URL = "https://github.com/acme/widgets/issues/7"
PR_URL = "https://github.com/acme/widgets/pull/9"


def _post_message_and_thread_with_links(slack: SlackWorkspace) -> tuple[str, str]:
    """A channel message naming an issue, and a thread under another message whose reply names a pull request."""
    single = ts_minutes_ago(300)
    parent = ts_minutes_ago(200)
    slack.post(GENERAL, single, ALICE, f"see <{ISSUE_URL}>")
    slack.post(GENERAL, parent, BOB, "a question")
    slack.reply(GENERAL, parent, ts_minutes_ago(190), ALICE, f"fixed in <{PR_URL}>")
    return single, parent


def _handed_over(store: FakeSlackStore, since_batch: int) -> list[MessageRecord]:
    return [
        record for batch in store.record_batches[since_batch:] for record in batch
        if isinstance(record, MessageRecord)
    ]


def _holding(records: list[MessageRecord], ts: str) -> list[MessageRecord]:
    return [r for r in records if any(b.source_id == ts for b in r.block_containers.blocks)]


async def _second_run_as_full_sync(connector: object, store: FakeSlackStore, checkpoints: FakeCheckpoints) -> int:
    await connector.run_sync()
    before = len(store.record_batches)
    # Nothing changed in Slack; the full-sync prep deleted every sync point.
    checkpoints.sync_points.clear()
    store.full_sync_in_progress = True
    await connector.run_sync()
    return before


def _assert_links_read(records: list[MessageRecord], url: str) -> None:
    assert records, "the unchanged message was not handed to the save"
    for record in records:
        assert record.related_external_records is not None
        assert record.related_external_records == related_for_urls([url])
        assert record.related_external_records


class TestWorkspaceFullSync:
    async def test_a_full_sync_hands_an_unchanged_channel_message_to_the_save_with_its_links_read(
        self, slack: SlackWorkspace, store: FakeSlackStore, checkpoints: FakeCheckpoints,
    ) -> None:
        standard_workspace(slack)
        single, _ = _post_message_and_thread_with_links(slack)
        connector, _ = await workspace_connector(store, checkpoints)

        before = await _second_run_as_full_sync(connector, store, checkpoints)

        _assert_links_read(_holding(_handed_over(store, before), single), ISSUE_URL)

    async def test_a_full_sync_hands_an_unchanged_thread_reply_to_the_save_with_its_links_read(
        self, slack: SlackWorkspace, store: FakeSlackStore, checkpoints: FakeCheckpoints,
    ) -> None:
        standard_workspace(slack)
        _, parent = _post_message_and_thread_with_links(slack)
        reply_ts = slack.replies[(GENERAL, parent)][0]["ts"]
        connector, _ = await workspace_connector(store, checkpoints)

        before = await _second_run_as_full_sync(connector, store, checkpoints)

        _assert_links_read(_holding(_handed_over(store, before), reply_ts), PR_URL)


class TestPersonalFullSync:
    async def test_a_full_sync_hands_an_unchanged_channel_message_to_the_save_with_its_links_read(
        self, slack: SlackWorkspace, checkpoints: FakeCheckpoints,
    ) -> None:
        store = KeepingSlackStore()
        standard_workspace(slack)
        slack.auth_user_id = ALICE
        single, _ = _post_message_and_thread_with_links(slack)
        connector, _ = await personal_connector(store, checkpoints)

        before = await _second_run_as_full_sync(connector, store, checkpoints)

        _assert_links_read(_holding(_handed_over(store, before), single), ISSUE_URL)

    async def test_a_full_sync_hands_an_unchanged_thread_reply_to_the_save_with_its_links_read(
        self, slack: SlackWorkspace, checkpoints: FakeCheckpoints,
    ) -> None:
        store = KeepingSlackStore()
        standard_workspace(slack)
        slack.auth_user_id = ALICE
        _, parent = _post_message_and_thread_with_links(slack)
        reply_ts = slack.replies[(GENERAL, parent)][0]["ts"]
        connector, _ = await personal_connector(store, checkpoints)

        before = await _second_run_as_full_sync(connector, store, checkpoints)

        _assert_links_read(_holding(_handed_over(store, before), reply_ts), PR_URL)
