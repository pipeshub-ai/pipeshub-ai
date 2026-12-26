"""Content indexed before system notes were left out is re-indexed once, for GitLab tickets and merge requests only."""
from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import os
import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import connectors_main
from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.connectors.core.sync.task_manager import reindex_task_manager
from app.connectors.services.event_service import EventService
from app.core import envelope
from app.migrations import gitlab_system_notes_requeue as migration
from app.migrations.gitlab_system_notes_requeue import (
    FLAG_KEY,
    LEASE_KEY,
    OUTBOX_DIRECTORY,
    PROGRESS_KEY,
    run_gitlab_system_notes_requeue,
    run_gitlab_system_notes_requeue_at_startup,
)
from app.models.entities import RecordType, TicketRecord
from tests.support.config_double import bridge_cas_class
from tests.support.log_capture import assert_not_logged, failure_line, logged_line

DONE = ProgressStatus.COMPLETED.value
QUEUED = ProgressStatus.QUEUED.value
ALL_INDEXED = ["m1", "m2", "p1", "t1", "t2", "t3"]


def _rec(key: str, connector: str, record_type: str = "TICKET", status: str = DONE, **flags: bool) -> SimpleNamespace:
    return SimpleNamespace(id=key, org_id="org-1", connector_id=connector, record_type=record_type,
                           indexing_status=status, is_internal=flags.get("internal", False),
                           is_placeholder=flags.get("placeholder", False), queued_at=None)


class FakeGraph:
    def __init__(self, apps: list[dict[str, Any]], records: list[Any]) -> None:
        self.apps = apps
        self.records = records
        self.read_fails = False

    async def get_documents_paginated(self, collection: str, limit: int, sort_field: str, after_key: str | None,
                                      raise_on_error: bool) -> list[dict[str, Any]]:
        rows = sorted(self.apps, key=lambda a: a["_key"])
        return [a for a in rows if after_key is None or a["_key"] > after_key][:limit]

    async def get_records_by_status(self, org_id: str, connector_id: str, status_filters: list[str] | None,
                                    limit: int | None = None, after_key: str | None = None,
                                    is_placeholder: bool | None = None, **_: object) -> list[Any]:
        rows = sorted((r for r in self.records
                       if r.org_id == org_id and r.connector_id == connector_id
                       and (not status_filters or r.indexing_status in status_filters)
                       and (is_placeholder is None or r.is_placeholder == is_placeholder)
                       and r.id > (after_key or "")), key=lambda r: r.id)
        return rows[:limit]

    async def compare_and_set_indexing_status(self, ids: list[str], expected: str, new: str) -> list[str]:
        won = [r.id for r in self.records if r.id in ids and r.indexing_status == expected]
        for r in self.records:
            if r.id in won:
                r.indexing_status = new
        return won

    async def get_records_by_record_ids(self, ids: list[str], org_id: str, *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        if self.read_fails:
            # As the providers: a failed read answers an empty list unless asked to raise.
            if raise_on_error:
                raise ConnectionError("graph down")
            return []
        return [{"_key": r.id, "indexingStatus": r.indexing_status, "queuedAtTimestamp": 0}
                for r in self.records if r.id in ids and r.org_id == org_id]

    def status(self, key: str) -> str:
        return next(r.indexing_status for r in self.records if r.id == key)


@bridge_cas_class
class FakeConfig:
    def __init__(self, *, fail: set[str] | None = None) -> None:
        self.values: dict[str, Any] = {}
        self.fail = fail or set()
        self.refuse: set[str] = set()  # keys, or directories ending in "/", whose writes are answered False
        self.refuse_if: Any = None  # (key, value) -> bool: a write answered False, without raising
        self.keep_on_delete = False  # a delete answered False with the key left in place

    async def get_config(self, key: str, use_cache: bool = True, *, raise_on_error: bool = False,
                         **_: object) -> Any:  # noqa: ANN401
        if key in self.fail:
            # As ConfigurationService: a failed read answers the default unless asked to raise.
            if raise_on_error:
                raise ConnectionError("config store down")
            return None
        return copy.deepcopy(self.values.get(key))  # as a real store: a copy, not the stored object

    async def set_config(self, key: str, value: Any) -> bool:  # noqa: ANN401
        if key in self.fail:
            raise ConnectionError("config store down")
        if any(key == r or (r.endswith("/") and key.startswith(r)) for r in self.refuse):
            return False
        if self.refuse_if is not None and self.refuse_if(key, value):
            return False
        self.values[key] = copy.deepcopy(value)
        return True

    async def delete_config(self, key: str) -> bool:
        if self.keep_on_delete:
            return False
        return self.values.pop(key, None) is not None

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return sorted(k for k in self.values if k.startswith(directory))

    def outbox(self) -> dict[str, Any]:
        return {k: v for k, v in self.values.items() if k.startswith(OUTBOX_DIRECTORY)}


class FakeKafka:
    def __init__(self, *, ack_events: int | None = None, raises: bool = False) -> None:
        self.events: list[dict[str, Any]] = []
        self.ack_events = ack_events  # events acknowledged before the broker starts refusing
        self.raises = raises

    async def publish_event(self, topic: str, event: dict[str, Any]) -> bool:
        if self.raises:
            raise ConnectionError("broker down")
        if self.ack_events is not None and len(self.events) >= self.ack_events:
            return False
        self.events.append({"topic": topic, **event})
        return True

    async def publish_events(self, topic: str, events: list[dict[str, Any]]) -> list[bool]:
        return [await self.publish_event(topic, e) for e in events]

    def ids(self) -> list[str]:
        return sorted(i for e in self.events for i in e["payload"]["recordIds"])


class FakeLock:
    def __init__(self, *, acquire: bool = True, refreshes: int | None = None) -> None:
        self.acquire = acquire
        self.refreshes = refreshes
        self.released = 0
        self.after_acquire = None

    async def try_acquire(self) -> bool:
        if self.acquire and self.after_acquire:
            await self.after_acquire()
        return self.acquire

    async def refresh(self) -> bool:
        if self.refreshes is None:
            return True
        self.refreshes -= 1
        return self.refreshes >= 0

    async def release(self) -> None:
        self.released += 1

    async def close(self) -> None:
        pass


GITLAB = {"_key": "c-gl", "orgId": "org-1", "type": "GitLab", "isActive": True}
PERSONAL = {"_key": "c-glp", "orgId": "org-1", "type": "GitLab Personal", "isActive": True}
JIRA = {"_key": "c-jira", "orgId": "org-1", "type": "Jira", "isActive": True}


async def _run(graph: FakeGraph, config: FakeConfig | None = None, kafka: FakeKafka | None = None,
               lock: FakeLock | None = None) -> tuple[Any, FakeConfig, FakeKafka]:
    config, kafka = config or FakeConfig(), kafka or FakeKafka()
    result = await run_gitlab_system_notes_requeue(
        config, graph, kafka, logging.getLogger("gitlab-notes-requeue-test"), lock=lock or FakeLock(), pause_seconds=0,
    )
    return result, config, kafka


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITLAB_SYSTEM_NOTES_REQUEUE", raising=False)
    # The default age: a value set in the shell (0 resends at once) would make the no-resend checks fail.
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")


def _world() -> FakeGraph:
    return FakeGraph([GITLAB, PERSONAL, JIRA], [
        _rec("t1", "c-gl"), _rec("t2", "c-gl"), _rec("t3", "c-gl"),
        _rec("m1", "c-gl", "PULL_REQUEST"), _rec("m2", "c-gl", "PULL_REQUEST"),
        _rec("t-not-indexed", "c-gl", status=QUEUED),
        _rec("f1", "c-gl", "FILE"),  # an upload: not content built from notes
        _rec("p1", "c-glp"),  # the personal connector is GitLab too
        _rec("j1", "c-jira"),
    ])


async def test_exactly_the_indexed_gitlab_tickets_and_merge_requests_are_queued_and_sent() -> None:
    graph = _world()
    result, _, kafka = await _run(graph)

    assert kafka.ids() == ALL_INDEXED
    assert {e["eventType"] for e in kafka.events} == {"gitlab.reindex", "gitlabpersonal.reindex"}
    assert result.complete
    assert result.requeued == 6
    assert {k: graph.status(k) for k in ("t1", "m1", "p1")} == {"t1": QUEUED, "m1": QUEUED, "p1": QUEUED}
    assert graph.status("f1") == DONE
    assert graph.status("j1") == DONE


FAILED = ProgressStatus.FAILED.value


async def test_failed_tickets_and_merge_requests_are_queued_and_sent_and_other_statuses_are_not() -> None:
    others = [s.value for s in ProgressStatus if s.value not in (DONE, FAILED)]
    graph = FakeGraph([GITLAB, PERSONAL, JIRA], [
        _rec("ft1", "c-gl", status=FAILED), _rec("fm1", "c-gl", "PULL_REQUEST", status=FAILED),
        _rec("fp1", "c-glp", status=FAILED),
        _rec("ff1", "c-gl", "FILE", status=FAILED), _rec("fj1", "c-jira", status=FAILED),
        _rec("fph", "c-gl", status=FAILED, placeholder=True),
        *[_rec(f"o-{s}", "c-gl", status=s) for s in others],
    ])
    result, _, kafka = await _run(graph)

    assert kafka.ids() == ["fm1", "fp1", "ft1"]
    assert {graph.status(k) for k in ("ft1", "fm1", "fp1")} == {QUEUED}
    assert graph.status("ff1") == graph.status("fj1") == graph.status("fph") == FAILED
    assert all(graph.status(f"o-{s}") == s for s in others)
    assert result.complete and result.requeued == 3


async def test_a_failed_record_that_changed_status_before_the_move_keeps_its_new_status() -> None:
    graph = FakeGraph([GITLAB], [_rec("ft1", "c-gl", status=FAILED), _rec("ft2", "c-gl", status=FAILED)])
    real = graph.compare_and_set_indexing_status

    async def racing(ids: list[str], expected: str, new: str) -> list[str]:
        for r in graph.records:
            if r.id == "ft2":
                r.indexing_status = ProgressStatus.IN_PROGRESS.value  # the indexer picked it up first
        return await real(ids, expected, new)

    graph.compare_and_set_indexing_status = racing  # type: ignore[method-assign]
    _, _, kafka = await _run(graph)

    assert kafka.ids() == ["ft1"]
    assert graph.status("ft1") == QUEUED
    assert graph.status("ft2") == ProgressStatus.IN_PROGRESS.value


async def test_a_deleting_connector_a_placeholder_and_an_internal_record_are_left_alone() -> None:
    graph = FakeGraph([{**GITLAB, "isActive": False, "status": "DELETING"}, PERSONAL], [
        _rec("t1", "c-gl"), _rec("p1", "c-glp"), _rec("p2", "c-glp", placeholder=True),
        _rec("p3", "c-glp", internal=True),
    ])
    _, _, kafka = await _run(graph)
    assert kafka.ids() == ["p1"]


async def test_the_event_the_migration_sends_makes_the_connector_reindex_the_records() -> None:
    """The consumer takes only QUEUED records: the event alone, with the records still COMPLETED, re-indexes nothing."""
    records = [
        TicketRecord(id=f"t{i}", org_id="org-1", record_name=f"issue {i}", record_type=RecordType.TICKET,
                     external_record_id=str(i), version=0, origin=OriginTypes.CONNECTOR,
                     connector_name=Connectors.GITLAB, connector_id="c-gl", indexing_status=DONE)
        for i in range(3)
    ]
    for r in records:
        r.is_placeholder = False
    graph = FakeGraph([GITLAB], records)
    _, _, kafka = await _run(graph)
    assert len(kafka.events) == 1

    store = AsyncMock()
    store.get_document = AsyncMock(return_value=GITLAB)
    store.get_typed_records_batch = AsyncMock(side_effect=lambda ids, **_: {r.id: r for r in records if r.id in ids})
    service = EventService(MagicMock(spec=logging.Logger), MagicMock(), store)

    class GitLabLike:
        REQUEUE_PARKED = False

        def __init__(self) -> None:
            self.app = MagicMock()
            self.app.get_app_name.return_value = Connectors.GITLAB
            self.requeue_records = AsyncMock()

    connector = GitLabLike()
    service._ensure_connector = AsyncMock(return_value=connector)  # type: ignore[method-assign]

    event = kafka.events[0]
    assert await service.process_event(event["eventType"], event["payload"]) is True
    for task in list(reindex_task_manager.tasks_with_prefix("reindex:c-gl:")):
        await asyncio.wait_for(task, 5)

    handed = [r.id for c in connector.requeue_records.await_args_list for r in c.args[0]]
    assert sorted(handed) == ["t0", "t1", "t2"]


async def test_a_second_run_sends_nothing() -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config)
    assert config.values[FLAG_KEY]["done"] is True
    assert not config.outbox() or all(e["sent"] for e in config.outbox().values())

    result, _, kafka = await _run(graph, config)

    assert kafka.events == []
    assert result.requeued == 0


async def test_a_run_that_stopped_after_the_first_event_resumes_with_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migration, "PAGE_SIZE", 2)
    graph, config = _world(), FakeConfig()
    first, _, kafka = await _run(graph, config, FakeKafka(ack_events=1))
    assert not first.complete
    assert FLAG_KEY not in config.values
    sent_before = kafka.ids()
    assert sent_before

    second, _, kafka = await _run(graph, config)

    assert second.complete
    assert sorted(sent_before + kafka.ids()) == ALL_INDEXED
    assert not set(sent_before) & set(kafka.ids()), "what was sent before the stop is not sent again"
    assert config.values[FLAG_KEY]["done"] is True


@pytest.mark.parametrize("broker", [FakeKafka(ack_events=0), FakeKafka(raises=True)], ids=["refused", "raised"])
async def test_records_moved_to_queued_before_a_failed_send_are_sent_by_the_next_start(broker: FakeKafka) -> None:
    graph, config = _world(), FakeConfig()
    first, _, kafka = await _run(graph, config, broker)
    assert not first.complete
    assert FLAG_KEY not in config.values
    assert kafka.events == []
    stranded = [r.id for r in graph.records if r.indexing_status == QUEUED and r.id != "t-not-indexed"]
    assert stranded, "the records were moved before the send"
    assert config.outbox(), "and an entry names them"

    second, _, kafka = await _run(graph, config)

    assert second.complete
    assert set(stranded) <= set(kafka.ids())
    assert config.values[FLAG_KEY]["done"] is True


async def test_a_crash_between_the_move_and_the_send_leaves_an_entry_the_next_start_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    graph, config = _world(), FakeConfig()

    async def crash(*_: object, **__: object) -> bool:
        raise asyncio.CancelledError

    with monkeypatch.context() as m:
        m.setattr(migration, "_publish", crash)
        with pytest.raises(asyncio.CancelledError):
            await _run(graph, config)
    assert any(r.indexing_status == QUEUED and r.id != "t-not-indexed" for r in graph.records)

    _, _, kafka = await _run(graph, config)

    assert kafka.ids() == ALL_INDEXED
    assert config.values[FLAG_KEY]["done"] is True


async def test_state_read_under_the_lease_so_a_replica_that_waited_sends_nothing() -> None:
    graph, config = _world(), FakeConfig()
    lock = FakeLock()

    async def other_replica_finishes() -> None:
        await _run(graph, config)

    lock.after_acquire = other_replica_finishes
    result, _, kafka = await _run(graph, config, lock=lock)

    assert kafka.events == []
    assert not result.requeued
    assert lock.released == 1


async def test_a_config_store_outage_marks_nothing_done_and_sends_nothing() -> None:
    graph = _world()
    for failing in (FLAG_KEY, PROGRESS_KEY):
        config = FakeConfig(fail={failing})
        result, _, kafka = await _run(graph, config)
        assert kafka.events == [], failing
        assert not result.complete, failing
        assert FLAG_KEY not in config.values, failing
    assert all(r.indexing_status == DONE for r in graph.records if r.id != "t-not-indexed")


async def test_a_lease_lost_mid_walk_stops_without_the_flag_and_the_next_start_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migration, "PAGE_SIZE", 2)
    graph, config = _world(), FakeConfig()
    lock = FakeLock(refreshes=1)

    first, _, kafka = await _run(graph, config, lock=lock)

    assert not first.complete
    assert FLAG_KEY not in config.values
    assert lock.released == 1
    sent_before = kafka.ids()
    second, _, kafka = await _run(graph, config)
    assert second.complete
    assert sorted(sent_before + kafka.ids()) == ALL_INDEXED


async def test_a_switched_off_connector_is_left_for_a_later_run_and_the_run_is_not_done() -> None:
    graph = FakeGraph([GITLAB, {**PERSONAL, "isActive": False}], [_rec("t1", "c-gl"), _rec("p1", "c-glp")])
    config = FakeConfig()

    first, _, kafka = await _run(graph, config)

    assert kafka.ids() == ["t1"]
    assert graph.status("p1") == DONE
    assert not first.complete
    assert FLAG_KEY not in config.values

    graph.apps[1]["isActive"] = True
    second, _, kafka = await _run(graph, config)

    assert kafka.ids() == ["p1"], "only the connector that was off, not the one already done"
    assert second.complete
    assert config.values[FLAG_KEY]["done"] is True


async def test_nothing_runs_when_another_replica_holds_the_lease_or_the_switch_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _world()
    _, config, kafka = await _run(graph, lock=FakeLock(acquire=False))
    assert kafka.events == [] and not config.values

    monkeypatch.setenv("GITLAB_SYSTEM_NOTES_REQUEUE", "false")
    _, config, kafka = await _run(graph)
    assert kafka.events == [] and not config.values


async def test_the_startup_call_takes_its_own_lease_and_closes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[dict[str, Any]] = []

    class RecordingLock(FakeLock):
        def __init__(self, logger: object, redis_config: object, owner: str, **kwargs: Any) -> None:  # noqa: ANN401
            super().__init__()
            built.append({"owner": owner, **kwargs})
            self.closed = False
            built[-1]["lock"] = self

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("app.modules.indexing.vector_membership_backfill.VectorMembershipBackfillLeaderLock", RecordingLock)

    result = await run_gitlab_system_notes_requeue_at_startup(
        FakeConfig(), _world(), FakeKafka(), logging.getLogger("t"), redis_config=object(),
    )

    assert result.complete
    assert built[0]["key"] == LEASE_KEY
    assert built[0]["owner"].startswith("gitlab_system_notes_requeue:")
    assert built[0]["lock"].closed


def test_the_connectors_service_runs_it_at_startup_after_the_file_type_requeue() -> None:
    source = inspect.getsource(connectors_main)
    assert "run_gitlab_system_notes_requeue_at_startup(" in source
    assert source.index("run_file_type_requeue(") < source.index("run_gitlab_system_notes_requeue_at_startup(")
    # Its failure is logged as a static event without the error text, and startup goes on.
    handler = source[source.index("run_gitlab_system_notes_requeue_at_startup("):].split("except Exception as e:", 1)[1]
    handler = handler.split("\n\n", 1)[0]
    assert 'error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.failed", e, include_error_text=False)' in handler
    assert "raise" not in handler


class _Crash(BaseException):
    """A process death: not caught by ``except Exception``."""


def _flaky_broker(rng: random.Random, crash_at: int | None, *, flaky: bool) -> FakeKafka:
    """A broker that dies on its ``crash_at``-th publish and, while ``flaky``, refuses one in seven."""
    calls = {"n": 0}

    class Broker(FakeKafka):
        async def publish_event(self, topic: str, event: dict[str, Any]) -> bool:
            calls["n"] += 1
            if calls["n"] == crash_at:
                raise _Crash
            if flaky and rng.random() < 0.15:
                return False
            return await super().publish_event(topic, event)

    return Broker()


def _index_all(graph: FakeGraph, received: set[str] | None = None) -> None:
    """The indexer finishes what waits; with ``received``, only the records an event named."""
    for r in graph.records:
        if r.indexing_status == QUEUED and (received is None or r.id in received):
            r.indexing_status = DONE


async def _run_surviving_a_crash(graph: FakeGraph, config: FakeConfig, kafka: FakeKafka | None = None) -> tuple[Any, FakeKafka]:
    kafka = kafka or FakeKafka()
    try:
        result, _, _ = await _run(graph, config, kafka)
    except _Crash:
        result = None
    return result, kafka


async def test_a_crash_between_the_entry_and_the_move_leaves_an_entry_the_next_start_drops_and_walks_again() -> None:
    graph, config = _world(), FakeConfig()
    real = graph.compare_and_set_indexing_status

    async def die(*_: object, **__: object) -> list[str]:
        raise _Crash

    graph.compare_and_set_indexing_status = die  # type: ignore[method-assign]
    await _run_surviving_a_crash(graph, config)
    assert config.outbox()
    assert all(e["sent"] is False for e in config.outbox().values()), "the entry was saved before the move"

    graph.compare_and_set_indexing_status = real  # type: ignore[method-assign]
    result, _, kafka = await _run(graph, config)

    assert result.complete
    assert kafka.ids() == ALL_INDEXED


async def test_sent_entries_are_kept_until_indexed_then_dropped_and_not_resent_early() -> None:
    graph, config = _world(), FakeConfig()
    first, _, _ = await _run(graph, config)
    assert first.complete
    assert config.outbox()
    _, _, kafka = await _run(graph, config)  # the records still wait, and the wait is not over
    assert kafka.events == []
    assert config.outbox()

    _index_all(graph)
    _, _, kafka = await _run(graph, config)

    assert kafka.events == []
    assert not config.outbox(), "an entry whose records are indexed is dropped, also once the run is done"


async def test_a_waiting_page_is_sent_again_at_most_max_resends_times(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "0")
    graph, config = _world(), FakeConfig()
    await _run(graph, config)
    sends = 0
    for _ in range(migration.MAX_RESENDS + 3):
        _, _, kafka = await _run(graph, config)
        sends += len(kafka.events)

    assert not config.outbox(), "given up after the cap"
    assert 0 < sends <= migration.MAX_RESENDS * 2  # two entries (team and personal connector)


async def test_random_crash_and_refusal_schedules_send_every_record_and_strand_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migration, "PAGE_SIZE", 3)
    seed = int(os.environ.get("GITLAB_NOTES_REQUEUE_SEED") or random.randrange(1 << 30))
    rng = random.Random(seed)
    for world in range(30):
        records = [_rec(f"r{i:03d}", rng.choice(["c-gl", "c-glp"]), rng.choice(["TICKET", "PULL_REQUEST", "FILE"]),
                        rng.choice([DONE, DONE, QUEUED, "FAILED"])) for i in range(rng.randrange(1, 30))]
        eligible = {r.id for r in records if r.indexing_status in (DONE, "FAILED") and r.record_type != "FILE"}
        graph, config = FakeGraph([GITLAB, PERSONAL], records), FakeConfig()
        sent: list[str] = []
        for start in range(12):
            crash_at = rng.randrange(0, 8) if start < 6 else None
            result, kafka = await _run_surviving_a_crash(graph, config, _flaky_broker(rng, crash_at, flaky=start < 6))
            sent += kafka.ids()
            if start >= 6:
                _index_all(graph, set(sent))
            if result and result.complete and not config.outbox():
                break
        context = (seed, world)
        assert set(sent) >= eligible, (context, sorted(eligible - set(sent)))
        assert config.values.get(FLAG_KEY, {}).get("done") is True, context
        assert not [r.id for r in records if r.id in eligible and r.indexing_status == QUEUED], context


async def test_a_drain_read_outage_keeps_the_entry_and_the_run_is_not_done() -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    entries = set(config.outbox())
    assert entries

    graph.read_fails = True
    result, _, _ = await _run(graph, config)

    assert set(config.outbox()) == entries, "an unread record state is not read as nothing waiting"
    assert not result.complete
    assert FLAG_KEY not in config.values


async def test_a_start_that_only_drains_the_outbox_says_so(caplog: pytest.LogCaptureFixture) -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    entries = len(config.outbox())
    assert entries
    config.values[FLAG_KEY] = {"done": True}

    with caplog.at_level(logging.INFO, logger="gitlab-notes-requeue-test"):
        await _run(graph, config)

    # A start that only empties the outbox must leave a line an operator can see.
    drained = logged_line(caplog.records, logging.INFO, "migration.gitlab_system_notes_requeue.drained")
    assert drained.entries == entries


async def test_a_lease_lost_while_draining_stops_before_the_next_entry() -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    assert len(config.outbox()) == 2  # the team and the personal connector
    lock = FakeLock(refreshes=0)

    result, _, kafka = await _run(graph, config, lock=lock)

    assert len(kafka.events) == 1, "the second entry was not sent after the lease was lost"
    assert not result.complete
    assert FLAG_KEY not in config.values
    assert lock.released == 1


class _SigningKafka(FakeKafka):
    """Signs as the real producers do (``sign_message`` reads the ambient org) and keeps what would go on the wire."""

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(**kwargs)
        self.wire: list[dict[str, Any]] = []

    async def publish_event(self, topic: str, event: dict[str, Any]) -> bool:
        self.wire.append(envelope.sign_message(topic, dict(event)))
        return await super().publish_event(topic, event)


@pytest.fixture
def _signing(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    old_keys, old_key = envelope._keys, envelope._sign_key
    envelope.configure(None, sign_key=b"k" * 32)
    yield
    envelope.configure(old_keys, sign_key=old_key)


async def test_the_walks_events_are_signed_under_their_org(_signing: None) -> None:
    kafka = _SigningKafka()
    await _run(_world(), kafka=kafka)

    assert kafka.wire
    unsigned = [m["eventType"] for m in kafka.wire if "ctx" not in m]
    assert not unsigned, f"sent unsigned (an enforcing consumer rejects them as stripped): {unsigned}"


async def test_the_drains_events_are_signed_under_their_org(_signing: None) -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    kafka = _SigningKafka()
    await _run(graph, config, kafka)

    assert kafka.wire
    unsigned = [m["eventType"] for m in kafka.wire if "ctx" not in m]
    assert not unsigned, f"the drain sent unsigned: {unsigned}"


async def test_a_done_marker_the_store_refuses_leaves_the_run_not_complete_and_the_next_start_walks_again() -> None:
    graph, config = _world(), FakeConfig()
    config.refuse = {FLAG_KEY}

    first, _, kafka = await _run(graph, config)

    assert kafka.ids() == ALL_INDEXED, "what was sent stays counted"
    assert first.requeued == 6
    assert not first.complete
    assert FLAG_KEY not in config.values

    config.refuse = set()
    second, _, _ = await _run(graph, config)
    assert second.complete
    assert config.values[FLAG_KEY]["done"] is True


async def test_a_resend_whose_entry_update_the_store_refuses_leaves_the_drain_not_complete() -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    assert config.outbox()
    config.values[FLAG_KEY] = {"done": True}
    config.refuse = {OUTBOX_DIRECTORY}

    result, _, kafka = await _run(graph, config)

    assert kafka.events, "the waiting records were sent again"
    assert not result.complete, "the stored entry still shows the old send count"
    assert all(e["sent"] is False for e in config.outbox().values())


@pytest.mark.parametrize("value", ["inf", "1e400", "-5", "nan", "soon"])
def test_a_resend_age_that_is_not_a_finite_duration_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch, value: str,
) -> None:
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", value)
    assert migration._resend_wait_ms(0) == 3600 * 1000
    assert migration._resend_wait_ms(migration.MAX_RESENDS) == 24 * 3600 * 1000


def test_a_huge_resend_age_is_capped_at_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "1e300")
    assert migration._resend_wait_ms(0) == 24 * 3600 * 1000


class _Pauses:
    def __init__(self, kafka: FakeKafka) -> None:
        self.kafka = kafka
        self.at: list[int] = []  # events sent when each pause began

    async def sleep(self, _seconds: float) -> None:
        self.at.append(len(self.kafka.events))


async def test_every_event_is_followed_by_the_pause_in_the_walk_and_in_the_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    # One page holding both statuses: two events from one page.
    graph = FakeGraph([GITLAB], [_rec("t1", "c-gl"), _rec("ft1", "c-gl", status=FAILED)])
    config, kafka = FakeConfig(), FakeKafka()
    pauses = _Pauses(kafka)
    monkeypatch.setattr(migration, "asyncio", SimpleNamespace(sleep=pauses.sleep))
    await run_gitlab_system_notes_requeue(config, graph, kafka, logging.getLogger("t"), lock=FakeLock(), pause_seconds=0.5)
    assert len(kafka.events) == 2
    assert pauses.at == [1, 2]

    # The drain: two entries whose events were refused, sent again by the next start.
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    assert len(config.outbox()) == 2
    kafka = FakeKafka()
    pauses = _Pauses(kafka)
    monkeypatch.setattr(migration, "asyncio", SimpleNamespace(sleep=pauses.sleep))
    await run_gitlab_system_notes_requeue(config, graph, kafka, logging.getLogger("t"), lock=FakeLock(), pause_seconds=0.5)
    assert len(kafka.events) == 2
    assert pauses.at == [1, 2]


async def test_a_refused_send_adds_no_line_of_the_kafka_services_own(caplog: pytest.LogCaptureFixture) -> None:
    """The service passes the producer's answer on: the failure stays the producer's one line (its own tests)."""
    from app.connectors.services.kafka_service import KafkaService

    producer = MagicMock()
    producer.start = AsyncMock()
    # As the producers: the single send raises (the service would log its text and raise again); the batch reports False.
    producer.send_message = AsyncMock(side_effect=ConnectionError("broker 10.9.8.7:9092 refused"))
    producer.send_messages = AsyncMock(return_value=[False])
    service_logger = MagicMock(spec=logging.Logger)
    service = KafkaService(MagicMock(), service_logger, producer)

    with caplog.at_level(logging.DEBUG, logger="gitlab-notes-requeue-test"):
        result = await run_gitlab_system_notes_requeue(
            FakeConfig(), _world(), service, logging.getLogger("gitlab-notes-requeue-test"), lock=FakeLock(),
            pause_seconds=0,
        )

    assert not result.complete
    assert producer.send_messages.await_count >= 1
    warned = [c for c in service_logger.mock_calls if c[0] in ("error", "warning", "exception", "critical")]
    assert warned == [], warned
    assert_not_logged(caplog.records, "10.9.8.7")


async def test_a_raising_batch_call_is_logged_once_without_its_text(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="gitlab-notes-requeue-test"):
        result, _, _ = await _run(FakeGraph([GITLAB], [_rec("t1", "c-gl")]), kafka=FakeKafka(raises=True))
    assert not result.complete
    failure_line(caplog.records, "migration.gitlab_system_notes_requeue.publish_failed", "unavailable",
                 logging.WARNING, "broker down", handler="_publish")


async def test_an_entry_the_store_does_not_delete_leaves_the_drain_not_complete() -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config)
    _index_all(graph)
    assert config.outbox()
    config.keep_on_delete = True

    result, _, _ = await _run(graph, config)

    assert config.outbox(), "the store kept the entries"
    assert not result.complete

    config.keep_on_delete = False
    result, _, _ = await _run(graph, config)
    assert result.complete and not config.outbox(), "an entry already gone counts as dropped"


async def test_a_send_whose_outbox_mark_is_refused_leaves_the_run_not_complete_and_the_next_start_sends_it() -> None:
    graph, config = _world(), FakeConfig()
    config.refuse_if = lambda key, value: key.startswith(OUTBOX_DIRECTORY) and value.get("sent") is True

    first, _, kafka = await _run(graph, config)

    assert kafka.ids() == ALL_INDEXED
    assert first.requeued == 6, "what the broker took stays counted"
    assert not first.complete
    assert FLAG_KEY not in config.values
    assert all(e["sent"] is False for e in config.outbox().values())

    config.refuse_if = None
    second, _, kafka = await _run(graph, config)
    assert second.complete
    assert kafka.ids() == ALL_INDEXED, "sent again at once: the entries never said sent"


async def test_each_resend_stores_the_time_it_was_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    assert len(config.outbox()) == 2
    ticks = iter(range(10**12, 10**12 + 10**6, 1000))
    monkeypatch.setattr(migration, "get_epoch_timestamp_in_ms", lambda: next(ticks))

    await _run(graph, config)

    sent_at = sorted(e["sentAt"] for e in config.outbox().values())
    assert sent_at[0] > 10**12, "read after the send, not at the drain's start"
    assert sent_at[0] != sent_at[1]


async def test_the_outbox_is_drained_when_the_walks_own_state_cannot_be_read() -> None:
    graph, config = _world(), FakeConfig()
    await _run(graph, config, FakeKafka(ack_events=0))
    assert config.outbox()
    graph.get_documents_paginated = AsyncMock(side_effect=ConnectionError("graph down"))  # type: ignore[method-assign]

    result, _, kafka = await _run(graph, config)

    assert kafka.ids() == ALL_INDEXED, "what waited was sent again"
    assert not result.complete, "the walk did not run"
    assert FLAG_KEY not in config.values

    config.values[FLAG_KEY] = {"done": True}
    _, _, kafka = await _run(graph, config)
    assert kafka.events == [], "a done run reads nothing of the walk's"


async def test_an_entry_kept_after_a_move_that_won_nothing_leaves_the_run_not_complete() -> None:
    graph, config = FakeGraph([GITLAB], [_rec("t1", "c-gl")]), FakeConfig()

    async def lost_race(ids: list[str], expected: str, new: str) -> list[str]:
        return []  # another operation moved every record first

    graph.compare_and_set_indexing_status = lost_race  # type: ignore[method-assign]
    config.keep_on_delete = True

    result, _, kafka = await _run(graph, config)

    assert kafka.events == []
    assert config.outbox(), "the store kept the entry"
    assert not result.complete
    assert FLAG_KEY not in config.values
