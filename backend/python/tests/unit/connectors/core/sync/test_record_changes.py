"""The record change listener registry.

The processor side (what is collected, and when it is handed on) is in tests/unit/connectors/core/test_dsp_record_changes.py.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from app.connectors.core.sync import record_changes
from app.connectors.core.sync.record_changes import (
    RecordChange,
    register_record_change_listener,
    unregister_record_change_listener,
)
from app.connectors.core.sync.run_context import RecordOutcome
from tests.support.log_capture import assert_text_free

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    import pytest

# Error texts a failure line must not carry; kept off the raising lines, which a logged stack shows.
_WANTS_ERROR, _LISTENER_ERROR = "wants broke", "listener broke"


class _Listener:
    def __init__(self, *, wants: object = True, answer: Collection[str] = (), fail: bool = False) -> None:
        self._wants, self._answer, self._fail = wants, answer, fail
        self.calls: list[Sequence[RecordChange]] = []

    def wants(self) -> bool:
        if isinstance(self._wants, Exception):
            raise self._wants
        return self._wants  # type: ignore[return-value]

    def on_changes(self, changes: Sequence[RecordChange]) -> Collection[str]:
        self.calls.append(changes)
        if self._fail:
            raise RuntimeError(_LISTENER_ERROR)
        return self._answer


@contextlib.contextmanager
def _listening(*listeners: _Listener) -> Iterator[None]:
    for listener in listeners:
        register_record_change_listener(listener)
    try:
        yield
    finally:
        for listener in listeners:
            unregister_record_change_listener(listener)


def _change(record_id: str = "r1") -> RecordChange:
    return RecordChange(record_id, "org-1", "CONNECTOR", RecordOutcome.NEW)


class TestRegistry:
    def test_with_no_listener_nothing_collects_and_a_dispatch_is_a_no_op(self) -> None:
        assert record_changes.collecting() is False
        assert record_changes.dispatch([_change()]) == set()

    def test_a_listener_registered_twice_hears_once_and_unregistering_an_unknown_one_is_harmless(self) -> None:
        listener = _Listener()
        register_record_change_listener(listener)
        try:
            with _listening(listener):
                record_changes.dispatch([_change()])
        finally:
            unregister_record_change_listener(listener)
        unregister_record_change_listener(listener)
        assert len(listener.calls) == 1

    def test_collecting_needs_one_listener_that_wants_the_write(self) -> None:
        with _listening(_Listener(wants=False)):
            assert record_changes.collecting() is False
            with _listening(_Listener(wants=True)):
                assert record_changes.collecting() is True

    def test_a_truthy_answer_that_is_not_true_is_no(self) -> None:
        with _listening(_Listener(wants="yes")):
            assert record_changes.collecting() is False

    def test_the_answers_of_the_listeners_that_want_the_write_are_joined(self) -> None:
        a, b, deaf = _Listener(answer={"r1"}), _Listener(answer=["r2"]), _Listener(wants=False, answer={"r3"})
        with _listening(a, b, deaf):
            assert record_changes.dispatch([_change("r1"), _change("r2")]) == {"r1", "r2"}
        assert deaf.calls == []

    def test_a_listener_that_raises_is_logged_and_skipped(self, caplog: pytest.LogCaptureFixture) -> None:
        broken_wants, broken_call, fine = _Listener(wants=RuntimeError(_WANTS_ERROR)), _Listener(fail=True), _Listener(answer={"r1"})
        with _listening(broken_wants, broken_call, fine):
            assert record_changes.collecting() is True
            assert record_changes.dispatch([_change()]) == {"r1"}
        assert broken_wants.calls == [] and len(broken_call.calls) == 1 and len(fine.calls) == 1
        failures = [r for r in caplog.records if r.getMessage().startswith("record_changes.")]
        assert {r.getMessage() for r in failures} == {"record_changes.wants_failed", "record_changes.listener_failed"}
        # A listener's error text can carry what it was handling: the line names the error type only.
        assert_text_free(failures, _WANTS_ERROR, _LISTENER_ERROR)
        assert all(getattr(r, "error_type", None) for r in failures)


def test_a_written_change_reads_only_safe_fields_of_the_record() -> None:
    from tests.unit.connectors.core.test_data_source_entities_processor import (
        _make_record,
    )

    record = _make_record(external_record_id="ext-secret", record_name="salaries.xlsx", external_revision_id="rev-secret")
    change = RecordChange.written(record, RecordOutcome.UPDATED)
    assert "secret" not in repr(change) and "salaries" not in repr(change)
    assert (change.record_id, change.outcome) == (record.id, RecordOutcome.UPDATED)
