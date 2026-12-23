"""A user's reindex of a few records publishes them on the priority topic, whichever path publishes them: the reindex of
unchanged records, or the write-and-publish of records whose content changed. Everything else stays on record-events."""
import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    PRIORITY_REINDEX_MAX_RECORDS,
    _record_events_topic,
    priority_reindex,
)


def test_outside_a_users_reindex_every_batch_is_normal() -> None:
    assert _record_events_topic(1) == "record-events"


@pytest.mark.parametrize(("count", "topic"), [(1, "record-events-priority"), (PRIORITY_REINDEX_MAX_RECORDS, "record-events-priority"),
                                              (PRIORITY_REINDEX_MAX_RECORDS + 1, "record-events")])
def test_inside_a_users_reindex_only_a_small_batch_is_priority(count: int, topic: str) -> None:
    with priority_reindex():
        assert _record_events_topic(count) == topic
    assert _record_events_topic(count) == "record-events"
