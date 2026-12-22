"""``DownstreamFeedback``: what services report between two governor samples."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services.messaging.backpressure import BackpressureCoordinator
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    FeedbackWindow,
    get_default_downstream_feedback,
    set_default_downstream_feedback,
)


class TestWindow:
    def test_drain_returns_the_reports_and_resets(self) -> None:
        feedback = DownstreamFeedback()
        feedback.report_throttle("ParsingService")
        feedback.report_timeout("neo4j")
        feedback.report_timeout("neo4j")
        feedback.report_pool_exhausted("redis")
        feedback.report_unavailable("qdrant")

        window = feedback.drain()
        assert window.throttles == {"ParsingService": 1}
        assert window.timeouts == {"neo4j": 2}
        assert window.pool_exhaustions == {"redis": 1}
        assert window.unavailable == {"qdrant": 1}
        assert window.incident
        assert window.timeout_count == 2
        assert not window.is_empty

        assert feedback.drain().is_empty

    def test_timeouts_alone_are_not_an_incident(self) -> None:
        feedback = DownstreamFeedback()
        feedback.report_timeout("neo4j")
        window = feedback.drain()
        assert not window.incident
        assert window.timeout_count == 1

    def test_empty_window(self) -> None:
        window = FeedbackWindow.empty()
        assert window.is_empty
        assert not window.incident
        assert window.timeout_count == 0
        assert window.describe() == "none"

    def test_describe_and_as_dict_are_stable(self) -> None:
        feedback = DownstreamFeedback()
        feedback.report_throttle("b")
        feedback.report_throttle("a")
        feedback.report_timeout("neo4j")
        window = feedback.drain()
        assert window.describe() == "throttled=a:1,b:1 timeouts=neo4j:1"
        assert window.as_dict() == {
            "throttles": {"a": 1, "b": 1},
            "timeouts": {"neo4j": 1},
            "pool_exhaustions": {},
            "unavailable": {},
        }

    def test_reports_from_many_threads_are_all_counted(self) -> None:
        feedback = DownstreamFeedback()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: feedback.report_timeout("neo4j"), range(2000)))
        assert feedback.drain().timeouts == {"neo4j": 2000}


def _mixed_window() -> FeedbackWindow:
    # Built per test so a mutating ``without`` cannot leak into another test.
    return FeedbackWindow(
        throttles={"DoclingService": 1, "ParsingService": 2},
        timeouts={"DoclingService": 3, "neo4j": 1},
        pool_exhaustions={"redis": 1},
        unavailable={"DoclingService": 4},
    )


class TestWindowWithout:

    def test_drops_the_services_from_every_counter_and_keeps_the_rest(self) -> None:
        assert _mixed_window().without({"DoclingService"}).as_dict() == {
            "throttles": {"ParsingService": 2},
            "timeouts": {"neo4j": 1},
            "pool_exhaustions": {"redis": 1},
            "unavailable": {},
        }

    def test_an_empty_set_returns_the_same_window(self) -> None:
        window = _mixed_window()
        assert window.without(frozenset()) is window

    def test_a_window_of_only_those_services_becomes_empty(self) -> None:
        window = FeedbackWindow(unavailable={"DoclingService": 2}, timeouts={"DoclingService": 5})
        rest = window.without({"DoclingService"})
        assert rest.is_empty
        assert not rest.incident
        assert rest.timeout_count == 0

    def test_the_source_is_unchanged_and_an_absent_service_is_a_no_op(self) -> None:
        window = _mixed_window()
        before = window.as_dict()
        window.without({"DoclingService"})
        assert window.as_dict() == before
        assert window.without({"qdrant"}).as_dict() == before


class TestDefaultInstance:
    def test_default_is_created_once_and_can_be_reset(self) -> None:
        set_default_downstream_feedback(None)
        try:
            first = get_default_downstream_feedback()
            assert get_default_downstream_feedback() is first
            replacement = DownstreamFeedback()
            set_default_downstream_feedback(replacement)
            assert get_default_downstream_feedback() is replacement
        finally:
            set_default_downstream_feedback(None)

    def test_a_coordinator_signal_is_reported_as_a_throttle(self) -> None:
        feedback = DownstreamFeedback()
        set_default_downstream_feedback(feedback)
        try:
            coordinator = BackpressureCoordinator(clock=lambda: 100.0)
            coordinator.signal("ParsingService", 5.0)
            coordinator.signal("ParsingService", 0.0)  # a no-op, not a report
        finally:
            set_default_downstream_feedback(None)
        assert feedback.drain().throttles == {"ParsingService": 1}


class TestTotalsAndPoolWait:
    def test_totals_do_not_drain(self) -> None:
        feedback = DownstreamFeedback()
        feedback.report_throttle("a")
        feedback.report_timeout("neo4j")
        feedback.report_pool_exhausted("redis")
        feedback.report_unavailable("qdrant")
        first = feedback.snapshot().totals
        assert feedback.snapshot().totals.as_dict() == first.as_dict()  # a second reader sees the same
        assert first.throttles == {"a": 1} and first.timeouts == {"neo4j": 1}
        drained = feedback.drain()  # the governor's own read is unaffected by the readers
        assert drained.throttles == {"a": 1}
        assert feedback.drain().is_empty
        assert feedback.snapshot().totals.as_dict() == first.as_dict()  # and totals survive the drain

    def test_totals_keep_counting_across_drains(self) -> None:
        feedback = DownstreamFeedback()
        for _ in range(3):
            feedback.report_throttle("a")
            feedback.drain()
        assert feedback.snapshot().totals.throttles == {"a": 3}

    def test_pool_wait_is_cumulative_and_ignores_non_waits(self) -> None:
        feedback = DownstreamFeedback()
        assert dict(feedback.snapshot().pool_waits) == {}
        feedback.report_pool_wait("neo4j", 0.25)
        feedback.report_pool_wait("neo4j", 0.75)
        for bad in (0.0, -1.0, float("nan"), float("inf")):
            feedback.report_pool_wait("neo4j", bad)
        total = feedback.snapshot().pool_waits["neo4j"]
        assert total.count == 2 and total.seconds == pytest.approx(1.0)
        assert feedback.drain().is_empty  # a measurement is not a symptom

    def test_pool_wait_totals_are_a_copy(self) -> None:
        feedback = DownstreamFeedback()
        feedback.report_pool_wait("neo4j", 1.0)
        seen = feedback.snapshot().pool_waits
        feedback.report_pool_wait("neo4j", 1.0)
        assert seen["neo4j"].count == 1
