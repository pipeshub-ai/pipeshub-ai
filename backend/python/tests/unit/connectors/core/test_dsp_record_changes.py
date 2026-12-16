"""Record change listeners hear what the processor's writes created or changed, once those writes committed.

The store (``_Store`` of test_dsp_run_stats) stages each transaction's upserts and keeps them only when it commits, so a
retry sees what an earlier attempt really stored.
"""
from __future__ import annotations

import contextlib
import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.core.base.data_processor import (
    data_source_entities_processor as dsep,
)
from app.connectors.core.sync.record_changes import (
    RecordChange,
    register_record_change_listener,
    unregister_record_change_listener,
)
from app.connectors.core.sync.run_context import RecordOutcome
from tests.unit.connectors.core.test_data_source_entities_processor import (
    _make_ctx,
    _make_processor,
    _make_record,
    _make_tx_store,
)
from tests.unit.connectors.core.test_dsp_run_stats import (
    _batch,
    _deadlock,
    _deleted,
    _no_retry_wait,
    _Store,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Sequence

pytestmark = pytest.mark.asyncio

NEW, UPDATED = RecordOutcome.NEW, RecordOutcome.UPDATED


class _Listener:
    def __init__(
        self, *, wants: bool = True, report: Callable[[Sequence[RecordChange]], Collection[str]] = lambda _c: (),
        fail: bool = False, log: list[str] | None = None,
    ) -> None:
        self._wants, self._report, self._fail, self._log = wants, report, fail, log
        self.asked = 0
        self.calls: list[list[RecordChange]] = []

    def wants(self) -> bool:
        self.asked += 1
        return self._wants

    def on_changes(self, changes: Sequence[RecordChange]) -> Collection[str]:
        self.calls.append(list(changes))
        if self._log is not None:
            self._log.append("heard")
        if self._fail:
            raise RuntimeError("listener broke")
        return self._report(changes)

    def heard(self) -> list[tuple[str, RecordOutcome]]:
        return [(c.record_id, c.outcome) for changes in self.calls for c in changes]


@contextlib.contextmanager
def _listening(*listeners: _Listener) -> Iterator[None]:
    for listener in listeners:
        register_record_change_listener(listener)
    try:
        yield
    finally:
        for listener in listeners:
            unregister_record_change_listener(listener)


def _published(proc: dsep.DataSourceEntitiesProcessor) -> dict[str, dict]:
    """Every record-events payload sent after a commit, by record id."""
    return {
        payload["payload"]["recordId"]: payload["payload"]
        for call in proc.messaging_producer.send_messages.await_args_list
        if call.args[0] == "record-events"
        for _key, payload in call.args[1]
    }


class TestCommittedWrites:
    async def test_new_and_updated_records_are_heard_once_the_slice_commits_and_unchanged_ones_are_not(self) -> None:
        proc = _make_processor()
        _Store(proc, [
            _make_record(external_record_id="edited", external_revision_id="r1"),
            _make_record(external_record_id="same", external_revision_id="r1"),
        ])
        fresh = _make_record(external_record_id="fresh")
        edited = _make_record(external_record_id="edited", external_revision_id="r2")
        listener = _Listener()

        with _listening(listener):
            await proc.on_new_records([
                (fresh, []), (edited, []), (_make_record(external_record_id="same", external_revision_id="r1"), []),
            ])

        assert len(listener.calls) == 1
        assert listener.heard() == [(fresh.id, NEW), (edited.id, UPDATED)]

    async def test_a_change_carries_ids_only_never_a_name_path_link_or_source_id(self) -> None:
        proc = _make_processor()
        _Store(proc)
        record = _make_record(external_record_id="ext-secret", record_name="salaries.xlsx", external_revision_id="rev-secret")
        listener = _Listener()

        with _listening(listener):
            await proc.on_new_records([(record, [])])

        [[change]] = listener.calls
        assert dataclasses.asdict(change) == {"record_id": record.id, "org_id": "org-1", "origin": "CONNECTOR", "outcome": NEW}

    async def test_a_write_that_rolled_back_is_not_heard(self) -> None:
        proc = _make_processor()
        _Store(proc, t1=RuntimeError("commit failed"))
        listener = _Listener()

        with _listening(listener), pytest.raises(RuntimeError):
            await proc.on_new_records(_batch(3))

        assert listener.calls == []

    async def test_a_nested_transaction_is_heard_with_the_outer_one_at_its_commit(self) -> None:
        proc = _make_processor()
        _Store(proc)
        inner, outer = _make_record(external_record_id="inner"), _make_record(external_record_id="outer")
        listener = _Listener()

        with _listening(listener):
            async with proc._sync_transaction():
                async with proc._sync_transaction():
                    dsep._PENDING_RECORD_CHANGES.get().append((inner, NEW))
                assert listener.calls == [], "not before the outer commit"
                dsep._PENDING_RECORD_CHANGES.get().append((outer, UPDATED))

        assert len(listener.calls) == 1 and listener.heard() == [(inner.id, NEW), (outer.id, UPDATED)]

    async def test_a_nested_transaction_goes_with_the_outer_rollback(self) -> None:
        proc = _make_processor()
        _Store(proc, t1=RuntimeError("outer commit failed"))
        listener = _Listener()

        with _listening(listener), pytest.raises(RuntimeError):
            async with proc._sync_transaction():
                async with proc._sync_transaction():
                    dsep._PENDING_RECORD_CHANGES.get().append((_make_record(), NEW))

        assert listener.calls == []

    async def test_a_nested_rollback_inside_a_committed_outer_transaction_is_not_heard(self) -> None:
        proc = _make_processor()
        _Store(proc, t2=RuntimeError("inner commit failed"))
        kept = _make_record(external_record_id="kept")
        listener = _Listener()

        with _listening(listener):
            async with proc._sync_transaction():
                dsep._PENDING_RECORD_CHANGES.get().append((kept, NEW))
                with contextlib.suppress(RuntimeError):
                    async with proc._sync_transaction():
                        dsep._PENDING_RECORD_CHANGES.get().append((_make_record(external_record_id="lost"), NEW))

        assert listener.heard() == [(kept.id, NEW)]

    async def test_a_deadlock_retry_is_heard_once(self) -> None:
        proc = _make_processor()
        _Store(proc, t1=_deadlock())
        listener = _Listener()

        with _listening(listener), _no_retry_wait() as delay:
            await proc.on_new_records(_batch(3))

        assert delay.call_count == 1, "the retry happened"
        assert len(listener.calls) == 1 and [o for _, o in listener.heard()] == [NEW] * 3

    async def test_a_retry_after_a_partial_commit_hears_each_record_once(self) -> None:
        """The slice that committed is written again by the retry, and comes back unchanged."""
        proc = _make_processor()
        _Store(proc, t2=_deadlock())
        listener = _Listener()

        with _listening(listener), _no_retry_wait() as delay:
            await proc.on_new_records(_batch(150))

        assert delay.call_count == 1
        assert [len(changes) for changes in listener.calls] == [100, 50]
        ids = [record_id for record_id, _ in listener.heard()]
        assert len(set(ids)) == 150


class TestListenerContract:
    async def test_without_a_listener_nothing_is_collected(self) -> None:
        proc = _make_processor()
        _Store(proc)

        async with proc._sync_transaction():
            assert dsep._PENDING_RECORD_CHANGES.get() is None

    async def test_a_listener_that_does_not_want_the_write_hears_nothing_and_nothing_is_collected(self) -> None:
        proc = _make_processor()
        _Store(proc)
        listener = _Listener(wants=False)

        with _listening(listener):
            async with proc._sync_transaction():
                assert dsep._PENDING_RECORD_CHANGES.get() is None
            await proc.on_new_records(_batch(2))

        assert listener.asked and listener.calls == []
        assert all("recordEvents" not in payload for payload in _published(proc).values())

    async def test_a_listener_that_raises_does_not_fail_the_write_or_the_other_listeners(self) -> None:
        proc = _make_processor()
        _Store(proc)
        broken, other = _Listener(fail=True), _Listener()

        with _listening(broken, other):
            await proc.on_new_records(_batch(2))

        assert len(_published(proc)) == 2
        assert len(broken.calls) == 1 and len(other.heard()) == 2


class TestIndexRequestsCarryTheAnswer:
    async def test_only_the_records_a_listener_named_ask_for_their_outcome(self) -> None:
        proc = _make_processor()
        _Store(proc)
        named, other = _make_record(external_record_id="named"), _make_record(external_record_id="other")
        listener = _Listener(report=lambda changes: {named.id})

        with _listening(listener):
            await proc.on_new_records([(named, []), (other, [])])

        published = _published(proc)
        assert published[named.id]["recordEvents"] is True
        assert "recordEvents" not in published[other.id]

    async def test_the_listener_hears_a_slice_before_its_requests_are_published(self) -> None:
        proc = _make_processor()
        _Store(proc)
        order: list[str] = []
        acks = proc.messaging_producer.send_messages.side_effect
        proc.messaging_producer.send_messages = AsyncMock(
            side_effect=lambda topic, messages: order.append(f"published {topic}") or acks(topic, messages)
        )
        listener = _Listener(log=order)

        with _listening(listener):
            await proc.on_new_records(_batch(2))

        assert order == ["heard", "published record-events"]

    async def test_a_later_unchanged_write_of_the_same_record_does_not_keep_the_earlier_answer(self) -> None:
        proc = _make_processor()
        _Store(proc)
        record = _make_record(external_record_id="again", external_revision_id="r1")
        listener = _Listener(report=lambda changes: {c.record_id for c in changes})

        with _listening(listener):
            await proc.on_new_records([(record, [])])
            await proc.on_record_content_update(record)

        assert _published(proc)[record.id]["recordEvents"] is True
        sent = proc.messaging_producer.send_message.await_args
        assert sent.args[0] == "record-events" and "recordEvents" not in sent.args[1]["payload"]
        assert listener.heard() == [(record.id, NEW)]


class TestDeletes:
    async def test_a_delete_is_never_heard(self) -> None:
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(return_value={
            "success": True, "successfully_deleted": 1, "deleted_records": _deleted("folder", "a"),
        })
        proc = _make_processor()
        proc.data_store_provider.transaction.side_effect = lambda **_: _make_ctx(tx_store)
        listener = _Listener()

        with _listening(listener), patch.object(dsep, "is_soft_delete_enabled", AsyncMock(return_value=False)):
            await proc.on_records_deleted_cascade(["folder"], "conn-1")

        assert listener.calls == []
