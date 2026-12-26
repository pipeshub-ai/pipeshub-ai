# ruff: noqa: ANN401
"""A deterministic world for the follower runtime: a fake graph of records with owed markers, the real
stage-state store fake, a fake broker for follower messages, and the real ``FollowerEnrichment``,
``FollowerJobHandler``, ``FollowerPublisher`` and ``FollowerSweep`` over them.

Every store write passes through ``World.write`` so a test can inject a crash after the Nth write, a failing
write by name, or a poison copy whose settle always raises. The broker can drop an accepted message.
"""

import logging
from collections.abc import Mapping
from typing import Any

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.coordinator import (
    Coordinator,
    FollowerRedrive,
    Representative,
)
from app.modules.pipeline.followers import (
    FOLLOWER_EVENT,
    FOLLOWER_TOPIC,
    FollowerEnrichment,
    FollowerJobHandler,
    FollowerPublisher,
    FollowerSweep,
    RepresentativePicker,
)
from app.modules.pipeline.models import StageJob, StageState
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.registry import StageRegistry
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    OWED_FIELDS,
)
from app.services.messaging.config import StreamMessage
from app.services.resource_governor.models import ParseTier
from tests.unit.modules.pipeline.fakes import (
    ClassifyStage,
    Clock,
    InMemoryStageStateStore,
    RecordingHeadlines,
    RecordingProducer,
)

ORG = "org-1"
VRID = "vr-1"
REV = "rev-a"
QUIET = logging.getLogger("followers-world")


class Crash(BaseException):
    """An injected process stop after a store write."""


class FakeGraph:
    """Records with owed markers; the owed-copy queries and the fenced CASs of ``IGraphDBProvider``."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.rows: dict[str, dict[str, Any]] = {}

    async def get_document(self, key: str, collection: str, **_: object) -> dict[str, Any] | None:
        row = self.rows.get(key)
        return dict(row) if row is not None else None

    async def get_records_by_virtual_record_id(self, vrid: str, **_: object) -> list[str]:
        return [k for k, r in self.rows.items() if r.get("virtualRecordId") == vrid]

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: object) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows.values() if r.get(field) in values]

    def has_owed_copy_schema_gate(self) -> bool:
        return False

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any], *args: object, unset: tuple[str, ...] = (), **_: object
    ) -> bool:
        row = self.rows.get(key)
        if row is None or any(row.get(name) != value for name, value in expected.items()):
            return False
        await self.world.write(f"if_match:{key}")
        row.update({name: value for name, value in updates.items() if not (value is None and name in unset)})
        for name in unset:
            row.pop(name, None)
        return True

    async def owed_copies_for_revision(
        self, org_id: str, vrid: str, rev: str, stage: str, after_key: str, limit: int
    ) -> list[dict[str, Any]]:
        marker, _ = OWED_FIELDS[stage]
        self.world.reads["owed_for_revision"] += 1
        rows = [
            dict(r) for k, r in sorted(self.rows.items())
            if r.get("orgId") == org_id and r.get("virtualRecordId") == vrid and r.get("contentRev") == rev
            and r.get(marker) and k > after_key
        ]
        self.world.reads["rows_read"] += min(len(rows), limit)
        return rows[:limit]

    async def owed_copies_due(
        self, org_id: str, stage: str, due_at_or_before_ms: int, after: tuple[int, str] | None, limit: int
    ) -> list[dict[str, Any]]:
        _, due = OWED_FIELDS[stage]
        rows = sorted(
            (r[due], k, dict(r)) for k, r in self.rows.items()
            if r.get("orgId") == org_id and isinstance(r.get(due), int) and r[due] <= due_at_or_before_ms
            and (after is None or (r[due], k) > after)
        )[:limit]
        self.world.reads["rows_read"] += len(rows)
        self.world.reads["sweep_rows"] += len(rows)
        for _d, k, _r in rows:
            self.world.sweep_visits[(k, stage)] += 1
        return [r for _d, _k, r in rows]

    async def settle_owed_copy(
        self, record_id: str, rev: str, stage: str, fields: dict[str, Any], *, keep_marker: bool = False,
        expected_due_ms: int | None = None, fence_due: bool = False,
    ) -> bool:
        marker, due = OWED_FIELDS[stage]
        row = self.rows.get(record_id)
        if row is None or row.get("indexingStatus") != "COMPLETED" or row.get("contentRev") != rev or not row.get(marker):
            return False
        if fence_due and row.get(due) != expected_due_ms:
            return False
        await self.world.write(f"settle_cas:{record_id}")
        row.update({k: v for k, v in fields.items() if v is not None})      # the stores drop a field a write sets to null
        for key in [k for k, v in fields.items() if v is None]:
            row.pop(key, None)
        row.pop(due, None)
        if not keep_marker:
            row.pop(marker, None)
        self.world.reads["settle_cas"] += 1
        return True

    async def set_owed_due_time(
        self, record_id: str, rev: str, stage: str, due_at_ms: int | None, *, expected_due_ms: int | None = None,
        fence_due: bool = False,
    ) -> bool:
        marker, due = OWED_FIELDS[stage]
        row = self.rows.get(record_id)
        if row is None or row.get("contentRev") != rev or not row.get(marker):
            return False
        if fence_due and row.get(due) != expected_due_ms:
            return False
        await self.world.write(f"due_time:{record_id}")
        if due_at_ms is None:
            row.pop(due, None)
        else:
            row[due] = due_at_ms
        return True

    async def remove_orphan_owed_markers(self, record_id: str, rev: str) -> bool:
        row = self.rows.get(record_id)
        if row is None or row.get("indexingStatus") == "COMPLETED" or row.get("contentRev") != rev:
            return False
        await self.world.write(f"orphan:{record_id}")
        for marker, due in OWED_FIELDS.values():
            row.pop(marker, None)
            row.pop(due, None)
        return True

    async def copy_document_relationships(self, source: str, target: str, transaction: str | None = None, *, fence: object = None) -> bool:
        self.world.twin_copies.append((source, target))
        return True


class FakeIO:
    """The per-copy writers: record what they wrote, count resolver and model calls, fail on a poison copy."""

    def __init__(self, world: "World") -> None:
        self.world = world

    async def _maybe_fail(self, copy_id: str) -> None:
        if copy_id in self.world.poison:
            raise RuntimeError("poison copy: the write always fails")
        if self.world.fail_next_writes:
            self.world.fail_next_writes -= 1
            raise RuntimeError("write error")

    async def write_classification(self, job: StageJob, copy_id: str, output: str, snapshot: Mapping[str, Any] | None) -> bool:
        await self._maybe_fail(copy_id)
        row = self.world.graph.rows.get(copy_id)
        if row is None or row.get("contentRev") != job.rev:
            return False
        self.world.outputs[(copy_id, "classify")] = output
        return True

    async def write_mentions(self, job: StageJob, copy_id: str, snapshot: Mapping[str, Any]) -> bool:
        await self._maybe_fail(copy_id)
        row = self.world.graph.rows.get(copy_id)
        if row is None or row.get("contentRev") != job.rev:
            return False
        self.world.outputs[(copy_id, "entities")] = "mentions"
        return True

    async def copy_from_twin(self, job: StageJob, twin_id: str, copy_id: str, stage: str) -> bool:
        await self._maybe_fail(copy_id)
        self.world.outputs[(copy_id, stage)] = f"twin:{twin_id}"
        return True

    async def resolve_snapshot(self, job: StageJob, copy_id: str, output: str) -> dict[str, Any] | None:
        self.world.resolver_calls += 1
        return {"entries": []}

    async def persist_for_copy(self, job: StageJob, copy_id: str, output: str) -> bool:
        self.world.resolver_calls += 1
        self.world.outputs[(copy_id, "entities")] = "persisted"
        return True


class FakeRedriver:
    """Stands in for ``Coordinator.redrive_for_followers``: records the picks; one claim per revision."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.picks: list[Representative] = []
        self.claimed: set[tuple[str, str, str]] = set()

    async def redrive_for_followers(self, vrid: str, rev: str, stage: str, representative: Representative, *, org_id: str) -> FollowerRedrive:
        self.picks.append(representative)
        key = (vrid, rev, stage)
        if key in self.claimed:
            return FollowerRedrive.REFUSED
        self.claimed.add(key)
        self.world.model_calls += 1
        return FollowerRedrive.CLAIMED

    async def has_seen_revision(self, vrid: str, rev: str, *, org_id: str | None = None) -> bool:
        return True


def real_coordinator(world: "World") -> tuple[Coordinator, RecordingProducer]:
    """The real ``Coordinator`` over the world's states, with an external ``embed`` and a ``classify`` stage."""
    registry, producer = StageRegistry(), RecordingProducer()
    registry.register_external("embed")
    registry.register(ClassifyStage())
    coordinator = Coordinator(
        registry, world.states, RecordingHeadlines(), producer,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=QUIET, clock_ms=world.clock,
    )
    return coordinator, producer


class World:
    """One revision's worth of copies and the real follower code over fakes."""

    def __init__(self, *, copies: int = 3, page: int = 64, stage: str = "classify", drop_publishes: int = 0) -> None:
        self.clock = Clock()
        self.states = InMemoryStageStateStore(self.clock)
        self.graph = FakeGraph(self)
        self.stage = stage
        self.twin_copies: list[tuple[str, str]] = []
        self.outputs: dict[tuple[str, str], str] = {}
        self.poison: set[str] = set()
        self.fail_next_writes = 0
        self.resolver_calls = 0
        self.model_calls = 0
        self.writes = 0
        self.crash_after: int | None = None
        self.write_log: list[str] = []
        self.queue: list[dict[str, Any]] = []
        self.sent = 0
        self.drop_publishes = drop_publishes
        self.concurrent = 0
        self.peak = 0
        self.sweep_visits = _Counter()
        self.reads = _Counter()
        io = FakeIO(self)
        self.enrichment = FollowerEnrichment(
            self.graph, self.states, lambda _job: io, logger=QUIET, clock_ms=self.clock  # type: ignore[arg-type]
        )
        self.broker = _Broker(self)
        self.publisher = FollowerPublisher(self.broker, self.states, logger=QUIET, clock_ms=self.clock)  # type: ignore[arg-type]
        self.redriver = FakeRedriver(self)
        self.picker = RepresentativePicker()
        self.handler = FollowerJobHandler(
            self.graph, self.states, self.enrichment, self.publisher, self.redriver, self.picker,  # type: ignore[arg-type]
            logger=QUIET, page=page,
        )
        self.sweep = FollowerSweep(
            self.graph, self.states, self.enrichment, self.redriver, self.picker,  # type: ignore[arg-type]
            logger=QUIET, clock_ms=self.clock,
        )
        for index in range(copies):
            self.add_copy(f"copy-{index:03d}")

    # --- seeding ---
    def add_copy(self, copy_id: str, *, rev: str = REV, stages: tuple[str, ...] = ("classify",)) -> None:
        row: dict[str, Any] = {
            "id": copy_id, "orgId": ORG, "virtualRecordId": VRID, "contentRev": rev,
            "indexingStatus": "COMPLETED", "extractionStatus": "NOT_STARTED", "connectorId": "conn-1",
        }
        for stage in stages:
            marker, due = OWED_FIELDS[stage]
            row[marker] = True
            row[due] = self.clock() + DUPLICATE_RECONCILE_GRACE_MS
        self.graph.rows[copy_id] = row

    def seed_state(
        self, status: ProgressStatus, *, stage: str | None = None, output: str | None = '{"resolutionSnapshot": {}}',
        attempt: int = 1, **fields: Any,
    ) -> StageState:
        stage = stage or self.stage
        job = StageJob.model_validate({
            "stage": stage, "stage_version": 1, "org_id": ORG, "virtual_record_id": VRID, "rev": REV,
            "record_ids": ("owner",), "connector_id": "conn-1", "tier": ParseTier.LIGHT, "priority": "bulk",
            "trigger": "embed", "text_digest": "t", "blocks_digest": "b", "text_chars": 10,
            "has_tables": False, "has_images": False,
        })
        state = StageState.from_job(job, status, self.clock()).model_copy(
            update={"attempt": attempt, "output": output, "followers_due": True, **fields}
        )
        self.states.put(state)
        return state

    # --- fault injection ---
    async def write(self, name: str) -> None:
        self.writes += 1
        self.write_log.append(name)
        if self.crash_after is not None and self.writes >= self.crash_after:
            self.crash_after = None
            raise Crash(name)

    # --- delivery ---
    def message(self, payload: dict[str, Any]) -> StreamMessage:
        return StreamMessage(eventType=FOLLOWER_EVENT, payload=payload)

    async def drain(self, *, max_deliveries: int = 200) -> int:
        """Deliver queued follower messages like the consumer: a delivery that raises is not acked and comes
        back. Returns the number of deliveries."""
        deliveries = 0
        while self.queue and deliveries < max_deliveries:
            payload = self.queue.pop(0)
            deliveries += 1
            self.concurrent += 1
            self.peak = max(self.peak, self.concurrent)
            try:
                _ = [event async for event in self.handler(self.message(payload))]
            except (Exception, Crash):
                self.queue.append(payload)
            finally:
                self.concurrent -= 1
        return deliveries

    def owed(self, stage: str | None = None) -> list[str]:
        marker, _ = OWED_FIELDS[stage or self.stage]
        return sorted(k for k, r in self.graph.rows.items() if r.get(marker))


class _Counter(dict):
    def __missing__(self, key: Any) -> int:
        return 0


class _Broker:
    """Accepts follower messages; the first ``drop_publishes`` are accepted and then lost."""

    def __init__(self, world: World) -> None:
        self.world = world

    async def send_event(self, topic: str, event_type: str, payload: dict[str, Any], key: str | None = None) -> bool:
        assert topic == FOLLOWER_TOPIC and event_type == FOLLOWER_EVENT
        self.world.sent += 1
        if self.world.drop_publishes > 0:
            self.world.drop_publishes -= 1
            return True
        self.world.queue.append(payload)
        return True
