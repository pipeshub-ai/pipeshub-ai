from __future__ import annotations

import threading
import uuid
from unittest.mock import patch

from app.models.entities import Record
from app.utils import time_ordered_id as m
from app.utils.time_ordered_id import new_time_ordered_id


def test_ids_are_valid_version_7_uuids_and_sort_in_creation_order() -> None:
    ids = [new_time_ordered_id() for _ in range(20_000)]
    assert all(uuid.UUID(i).version == 7 and uuid.UUID(i).variant == uuid.RFC_4122 for i in ids[:100])
    assert ids == sorted(ids), "an id minted later sorts after one minted earlier, within a millisecond too"
    assert len(set(ids)) == len(ids)


def test_a_clock_that_moves_back_does_not_move_ids_back() -> None:
    first = new_time_ordered_id()
    with patch.object(m.time, "time_ns", return_value=1_000_000):       # 1 ms after the epoch
        later = [new_time_ordered_id() for _ in range(5)]
    assert first < later[0] and later == sorted(later)


def test_more_than_the_counter_holds_in_one_millisecond_borrows_the_next() -> None:
    with patch.object(m.time, "time_ns", return_value=m._clock.last_ms * 1_000_000 + 10_000_000):
        ids = [new_time_ordered_id() for _ in range(m._COUNTER_MAX + 50)]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)


def test_ids_from_threads_are_unique() -> None:
    out: list[str] = []

    def work() -> None:
        out.extend(new_time_ordered_id() for _ in range(2000))

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(out)) == len(out) == 16_000


def test_a_new_record_takes_a_time_ordered_id() -> None:
    first = Record.model_fields["id"].default_factory()
    second = Record.model_fields["id"].default_factory()
    assert uuid.UUID(first).version == 7 and first < second
