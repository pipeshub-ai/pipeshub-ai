"""A full sync after the writer cap: a burst stored whole, with more writers than a record links, is split, and the
old layout leaves nothing behind. Driven over the fake workspace."""

import time

import pytest
from slack_behaviour_fakes import SlackWorkspace
from slack_behaviour_setup import GENERAL, standard_workspace, workspace_connector
from test_slack_full_sync_coverage_behaviour import full_sync

from app.connectors.core.base.data_processor.record_people import MAX_LINKED_PEOPLE
from app.connectors.sources.slack.common.bursts import channel_burst_id
from app.connectors.sources.slack.team import connector as team_connector
from app.models.entities import MessageRecord

WRITERS = MAX_LINKED_PEOPLE + 5


@pytest.fixture
def workspace(slack: SlackWorkspace) -> SlackWorkspace:
    return standard_workspace(slack)


def _channel_records(store) -> list[MessageRecord]:
    return sorted((r for r in store.messages() if r.external_record_group_id == GENERAL),
                  key=lambda r: float(r.start_ts or 0))


def _held(record: MessageRecord) -> list[str]:
    return [b.source_id for b in record.block_containers.blocks]


class TestWriterCapResync:
    async def test_a_full_sync_splits_a_burst_stored_whole_and_keeps_each_message_once(
        self, workspace, store, checkpoints, monkeypatch,
    ) -> None:
        start = time.time() - 2 * 3600
        stamps = [f"{start + i:.6f}" for i in range(WRITERS)]  # a second apart: one burst by time
        for i, ts in enumerate(stamps):
            uid = f"UW{i:04d}"
            workspace.add_user(uid, f"writer{i}@example.com", f"Writer {i}")
            workspace.members[GENERAL].append(uid)
            workspace.post(GENERAL, ts, uid, f"note {i}")
        connector, _ = await workspace_connector(store, checkpoints)
        # The layout before the cap: every writer joined the burst. A scoped patch: undo() would also drop the fake
        # workspace's own.
        with monkeypatch.context() as before_the_cap:
            before_the_cap.setattr(team_connector, "joins_burst", lambda writers, msg: True)
            await connector.run_sync()
        (old,) = _channel_records(store)
        assert _held(old) == stamps

        result = await full_sync(connector, store, checkpoints)

        first, second = _channel_records(store)
        assert result.complete
        assert (first.external_record_id, second.external_record_id) == (
            channel_burst_id(GENERAL, stamps[0]), channel_burst_id(GENERAL, stamps[MAX_LINKED_PEOPLE]))
        assert _held(first) == stamps[:MAX_LINKED_PEOPLE] and _held(second) == stamps[MAX_LINKED_PEOPLE:]
        assert (first.start_ts, first.end_ts) == (stamps[0], stamps[MAX_LINKED_PEOPLE - 1])
        # The old record's id is the first new burst's: it was written again, not left beside the new layout.
        assert first.external_record_id == old.external_record_id
        assert not result.gone & {first.external_record_id, second.external_record_id}
        assert {ts: n for ts, n in store.message_ts_count().items() if ts in stamps} == dict.fromkeys(stamps, 1)
