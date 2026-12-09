"""Contract of ``SignalSource``: every source gives an immutable, repeatable snapshot, reads nothing away, and says nothing it does not know."""
from __future__ import annotations

import dataclasses
import threading
from typing import TYPE_CHECKING, Any

import pytest

from app.services.llm_gateway.embed_window import EmbedWindow
from app.services.llm_gateway.rate_bucket import Cost, RateLimits
from app.services.resource_governor.feedback import DownstreamFeedback
from app.services.resource_governor.signals import (
    LeaseWaitMeter,
    RecordLeadMeter,
    SignalSource,
    VectorWriteStats,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def _feedback() -> DownstreamFeedback:
    f = DownstreamFeedback()
    f.report_throttle("a")
    f.report_pool_wait("neo4j", 0.5)
    return f


def _window() -> EmbedWindow:
    w = EmbedWindow(limits=lambda: RateLimits(tpm=100_000))
    w.note_admitted(0.0, Cost(1, 10), bucket_wait_s=0.0)
    return w


def _lead() -> RecordLeadMeter:
    m = RecordLeadMeter()
    for s in range(8):
        m.observe(float(s))
    return m


def _lease() -> LeaseWaitMeter:
    m = LeaseWaitMeter(clock=lambda: 100.0)  # a level (the age of a waiting record) moves with the clock, so the clock is held
    m.immediate("indexing")
    m.entered("indexing")
    return m


def _writes() -> VectorWriteStats:
    w = VectorWriteStats()
    for _ in range(40):
        w.note_flush(500, 0.5, ok=True)
    return w


SOURCES: list[Callable[[], Any]] = [_feedback, _window, _lead, _lease, _writes]
EMPTY: list[Callable[[], Any]] = [DownstreamFeedback, lambda: EmbedWindow(), RecordLeadMeter, LeaseWaitMeter, VectorWriteStats]


@pytest.mark.parametrize("make", SOURCES + EMPTY)
def test_the_source_implements_the_protocol_and_snapshots_an_immutable_value(make: Callable[[], Any]) -> None:
    source = make()
    assert isinstance(source, SignalSource)
    snap = source.snapshot()
    assert dataclasses.is_dataclass(snap) and snap.__dataclass_params__.frozen  # type: ignore[attr-defined]
    field = dataclasses.fields(snap)[0].name
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(snap, field, None)


@pytest.mark.parametrize("make", SOURCES)
def test_reading_changes_nothing_and_every_reader_sees_the_same(make: Callable[[], Any]) -> None:
    source = make()
    first = source.snapshot()
    for _ in range(5):
        assert source.snapshot() == first


@pytest.mark.parametrize("make", SOURCES)
def test_snapshots_are_safe_from_many_threads(make: Callable[[], Any]) -> None:
    source = make()
    expected = source.snapshot()
    seen: list[Any] = []
    errors: list[BaseException] = []

    def reader() -> None:
        try:
            seen.extend(source.snapshot() for _ in range(200))
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=reader) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and all(s == expected for s in seen)


def test_a_source_with_nothing_to_say_says_so_and_does_not_guess() -> None:
    assert EmbedWindow().snapshot().share is None
    assert VectorWriteStats().snapshot().ratio is None
    assert RecordLeadMeter().snapshot().prior is True
    assert LeaseWaitMeter().snapshot().wait_s == 0.0
    assert dict(DownstreamFeedback().snapshot().pool_waits) == {}


def test_the_feedback_snapshot_does_not_take_what_the_governor_drains() -> None:
    f = _feedback()
    f.snapshot()
    assert f.drain().throttles == {"a": 1}
    assert f.snapshot().totals.throttles == {"a": 1}
