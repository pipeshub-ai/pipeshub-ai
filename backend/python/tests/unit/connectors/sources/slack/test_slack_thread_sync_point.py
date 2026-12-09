"""What a Slack Workspace thread's sync point holds, and when it says the thread lost messages."""

from app.connectors.sources.slack.team.connector import SlackConnector

TOMBSTONE = {"ts": "1.0", "subtype": "tombstone", "thread_ts": "1.0", "reply_count": 2, "latest_reply": "3.0"}
PARENT = {"ts": "1.0", "thread_ts": "1.0", "reply_count": 2, "latest_reply": "3.0"}


def value(parent: dict, *, parent_dropped: bool) -> dict:
    return SlackConnector._thread_sync_point_value(None, parent, "3.0", parent_dropped=parent_dropped)  # type: ignore[arg-type]


def test_the_sync_point_keeps_the_reply_count_and_a_parent_dropped_from_the_records() -> None:
    assert value(PARENT, parent_dropped=True) == {"last_reply_ts": "3.0", "parent_deleted": False, "reply_count": 2}
    assert value(TOMBSTONE, parent_dropped=True)["parent_deleted"] is True
    # An incremental read left the parent's text where it was: the next scan must still drop it.
    assert value(TOMBSTONE, parent_dropped=False)["parent_deleted"] is False
    assert "reply_count" not in value({"ts": "1.0"}, parent_dropped=True)


def test_a_thread_lost_messages_when_its_count_or_latest_reply_went_back_or_its_parent_went() -> None:
    lost = SlackConnector._thread_lost_messages
    stored = {"last_reply_ts": "3.0", "reply_count": 2, "parent_deleted": False}

    assert not lost(PARENT, stored)
    assert lost({**PARENT, "reply_count": 1}, stored)
    assert lost({**PARENT, "reply_count": 1, "latest_reply": "2.0"}, {"last_reply_ts": "3.0"})
    assert not lost({**PARENT, "reply_count": 1}, {"last_reply_ts": "3.0"})  # an old sync point holds no count
    assert lost(TOMBSTONE, stored)
    assert not lost(TOMBSTONE, {**stored, "parent_deleted": True})
    assert not lost({**PARENT, "reply_count": 3, "latest_reply": "4.0"}, stored)
