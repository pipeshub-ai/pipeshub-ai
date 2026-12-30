"""A stateful world for the real record handler, and one rig per broker.

The world is the handler's `Harness` (tests/support/record_event_harness.py)
with a graph that remembers records and connector apps, and an `on_event` that does what the indexing sink does at the
end of a run (COMPLETED + lastIndexTimestamp + indexedRevisionId, and one entry in a fake vector index). Every name the
tests create starts with `recev-`.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections import defaultdict
from contextlib import aclosing
from typing import Any
from unittest.mock import AsyncMock, patch

from app.config.constants.arangodb import CollectionNames, EventTypes, ProgressStatus

try:
    from app.modules.indexing.connector_off_events import indexed_revision_fields
except ImportError:  # the baseline has no revision stamp
    def indexed_revision_fields(record_id: str) -> dict:
        return {}
from app.services.graph_db.conditions import Cond, holds
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.messaging.kafka.handlers import record as record_module
from app.services.resource_governor.models import ParseTier
from tests.support.record_event_harness import Harness

LOG = logging.getLogger("recev")
RECORDS = CollectionNames.RECORDS.value
APPS = CollectionNames.APPS.value
NEW, UPDATE, REINDEX, DELETE = (EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value,
                                EventTypes.REINDEX_RECORD.value, EventTypes.DELETE_RECORD.value)
ORG = "recev-org"


def now_ms() -> int:
    return int(time.time() * 1000)


class World(Harness):
    """Records, connector apps, a fake vector index, and a log of every run of the pipeline."""

    def __init__(self, sfx: str | None = None) -> None:
        super().__init__(None)
        self.sfx = sfx or uuid.uuid4().hex[:6]
        self.conn = f"recev-{self.sfx}-c1"
        self.records: dict[str, dict[str, Any]] = {}
        self.apps: dict[str, dict[str, Any]] = {self.conn: {"_key": self.conn, "id": self.conn, "isActive": True, "name": "Drive"}}
        self.index: dict[str, Any] = {}          # virtualRecordId -> content revision the vectors were built from
        self.runs: list[dict[str, Any]] = []     # one per on_event call
        self.active: dict[str, int] = defaultdict(int)
        self.overlaps: list[tuple[str, str]] = []
        self.holds: dict[str, threading.Event] = {}      # tag -> gate: the run waits for it after it started
        self.started: dict[str, threading.Event] = defaultdict(threading.Event)
        self.fails: dict[str, Exception] = {}    # tag -> raised after the hold
        self.entity_deletes: list[tuple[str, str]] = []
        self.paid_deletes: list[str] = []
        self.status_writes: list[tuple[str, str]] = []
        self.finished: dict[str, int] = defaultdict(int)  # tag -> deliveries the wrapper completed without an exception
        self.raised: dict[str, list[str]] = defaultdict(list)  # tag -> exception class names
        self.entered: dict[str, int] = defaultdict(int)
        self.graph.update_node = AsyncMock(side_effect=self._update)
        self.graph.update_node_fields_if = AsyncMock(side_effect=self._update_if)
        self.graph.update_node_fields_if_match = AsyncMock(side_effect=self._update_if_match)
        self.graph.get_document = AsyncMock(side_effect=self._get)
        self.pipeline.bulk_delete_embeddings = AsyncMock(side_effect=self._bulk_delete)
        h = self.handler
        h._redact_conversations = AsyncMock()
        h._hand_over_shared_copy = AsyncMock()
        h._request_code_edge_build_for_deleted = AsyncMock()
        h._forget_replay_set = AsyncMock()
        h._replay_entries = AsyncMock(return_value=None)
        h._entity_vector_store = lambda: self  # `delete_entity` below
        self.graph_latency = 0.0
        self.stubborn: set[str] = set()
        self.once: set[str] = set()   # tags whose failure is raised only the first time
        self.delay = 0.005      # how long a run takes
        self.crash_after: dict[str, int] = {}   # tag -> deliveries that end in an exception after the handler finished (a crash before the ack)
        self.finish_order: list[str] = []
        self.entered_at: dict[str, list[float]] = defaultdict(list)
        self.seen: dict[str, dict[str, Any]] = {}

    # entity store face
    async def delete_entity(self, org_id: str, kind: str, record_id: str) -> None:
        self.entity_deletes.append((org_id, record_id))

    class _Paid:
        def __init__(self, w: World) -> None:
            self.w = w

        async def read_markers(self, *a: Any, **k: Any) -> Any:  # noqa: ANN401
            return None

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            async def noop(*a: object, **k: object) -> None:
                return None

            return noop

        async def delete_record(self, org: str, rid: str) -> None:
            self.w.paid_deletes.append(rid)

    # --- connector side -------------------------------------------------------------------------------------------
    def put(self, rid: str, rev: str, vrid: str | None = None, **extra: object) -> None:
        """What a connector's write does: the record at a revision, queued."""
        old = self.records.get(rid, {})
        self.records[rid] = {
            "_key": rid, "id": rid, "orgId": ORG, "connectorId": self.conn, "connectorName": "DRIVE", "origin": "CONNECTOR",
            "recordName": f"{rid}.txt", "mimeType": "text/plain", "extension": "txt", "isFile": True,
            "virtualRecordId": vrid or old.get("virtualRecordId") or f"vr-{rid}", "externalRevisionId": rev,
            "indexingStatus": ProgressStatus.QUEUED.value, "extractionStatus": ProgressStatus.NOT_STARTED.value,
            **{k: v for k, v in old.items() if k in ("indexedRevisionId", "lastIndexTimestamp")},
            **extra,
        }

    def purge(self, rid: str) -> None:
        self.records.pop(rid, None)

    def payload(self, rid: str, tag: str, **extra: object) -> dict[str, Any]:
        rec = self.records.get(rid) or {}
        return {"recordId": rid, "orgId": ORG, "connectorId": self.conn, "connectorName": "DRIVE", "mimeType": "text/plain",
                "extension": "txt", "virtualRecordId": rec.get("virtualRecordId") or f"vr-{rid}", "qaTag": tag, **extra}

    # --- the graph and the pipeline ---------------------------------------------------------------------------------
    async def _get(self, key: str, collection: str, **_: object) -> dict[str, Any] | None:
        if self.graph_latency:
            await asyncio.sleep(self.graph_latency)
        src = self.apps if collection == APPS else self.records
        doc = src.get(key)
        return None if doc is None else dict(doc)

    async def _update(self, key: str, collection: str, updates: dict[str, Any]) -> bool:
        if self.graph_latency:
            await asyncio.sleep(self.graph_latency)
        src = self.apps if collection == APPS else self.records
        if key not in src:
            return False
        src[key].update(updates)
        if collection == RECORDS and "indexingStatus" in updates:
            self.status_writes.append((key, updates["indexingStatus"]))
        return True

    async def _update_if(self, key: str, collection: str, updates: dict[str, Any], conditions: list[Cond], *_: object, **__: object) -> bool:
        """The conditional write: the conditions are checked against the stored row in the same step as the write."""
        if self.graph_latency:
            await asyncio.sleep(self.graph_latency)
        src = self.apps if collection == APPS else self.records
        if key not in src or not all(holds(c, src[key]) for c in conditions):
            return False
        src[key].update(updates)
        if collection == RECORDS and "indexingStatus" in updates:
            self.status_writes.append((key, updates["indexingStatus"]))
        return True

    async def _update_if_match(self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any], *_: object) -> bool:
        doc = (self.apps if collection == APPS else self.records).get(key)
        return doc is not None and all(doc.get(k) == v for k, v in expected.items()) and await self._update(key, collection, updates)

    async def _bulk_delete(self, vrids: list[str], **_: object) -> dict[str, Any]:
        for v in vrids:
            self.index.pop(v, None)
        return {"success": True}

    async def _hold(self, tag: str) -> None:
        self.started[tag].set()
        gate = self.holds.get(tag)
        while gate is not None and not gate.is_set():
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                if tag in self.stubborn:  # stuck where a cancel cannot reach (a blocking call): the run goes on until its gate opens
                    continue
                raise
        await asyncio.sleep(self.delay)  # also gives distinct millisecond stamps

    async def _on_event(self, event_data: dict[str, Any]):  # noqa: ANN202
        p = event_data["payload"]
        rid, tag = p["recordId"], p.get("qaTag", "?")
        yield PipelineEvent(event=IndexingEvent.START_PARSING, data=PipelineEventData(tier=ParseTier.LIGHT))
        self.active[rid] += 1
        if self.active[rid] > 1:
            self.overlaps.append((rid, tag))
        run = {"rid": rid, "tag": tag, "force": bool(p.get("forceReindex")), "t0": time.monotonic(), "done": False}
        self.runs.append(run)
        try:
            await self._hold(tag)
            rec = self.records.get(rid)
            if tag in self.fails:
                exc = self.fails[tag]
                if tag in self.once:
                    self.fails.pop(tag)
                raise exc
            if rec is None:
                run["gone"] = True
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=rid))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=rid))
                return
            content = rec.get("externalRevisionId")  # the bytes are downloaded after the hold, after the run read the record
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=rid))
            rec.update(indexingStatus=ProgressStatus.COMPLETED.value, extractionStatus=ProgressStatus.COMPLETED.value,
                       lastIndexTimestamp=now_ms(), **indexed_revision_fields(rid))
            self.status_writes.append((rid, ProgressStatus.COMPLETED.value))
            self.index[rec["virtualRecordId"]] = content
            run.update(done=True, content=content)
            self.finish_order.append(tag)
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=rid))
        finally:
            self.active[rid] -= 1

    # --- running -------------------------------------------------------------------------------------------------
    def installed(self):  # noqa: ANN201
        """Patches that last for the whole test (concurrent runs must not nest `patch` blocks)."""
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch.object(record_module, "generate_jwt", AsyncMock(return_value="token")))
        stack.enter_context(patch.object(record_module, "make_api_call", AsyncMock(return_value={"data": b"hello"})))
        stack.enter_context(patch.object(record_module.paid_cache_access, "paid_cache_for", lambda *a, **k: World._Paid(self)))
        stack.enter_context(patch.object(record_module, "schedule_paid_repurge", AsyncMock()))
        stack.enter_context(patch.object(record_module, "delete_unreached_taxonomy_points", AsyncMock()))
        stack.enter_context(patch.object(record_module, "HELD_FOR_DELETE_DELAY_S", 1.0))
        return stack

    async def call(self, event_type: str, payload: dict[str, Any], *, final: bool = True) -> str:
        """One delivery through the real handler, as the consumer's wrapper does. Returns 'ok' or the exception's class name."""
        tag = payload.get("qaTag", "?")
        self.entered[tag] += 1
        p = dict(payload)
        p["is_final_failure"] = final
        try:
            async with aclosing(self.handler.process_event(event_type, p)) as events:
                async for _ in events:
                    pass
        except Exception as e:
            self.raised[tag].append(type(e).__name__)
            return type(e).__name__
        self.finished[tag] += 1
        return "ok"

    def message_handler(self):  # noqa: ANN201
        """What a consumer is given: the production wrapper (kafka/utils/utils.py) without the call scope."""
        world = self

        async def handle(message):  # noqa: ANN202
            tag = message.payload.get("qaTag", "?")
            world.entered[tag] += 1
            world.entered_at[tag].append(time.monotonic())
            world.seen[tag] = dict(message.payload)
            p = dict(message.payload)
            p["is_final_failure"] = message.is_final_failure
            try:
                async with aclosing(world.handler.process_event(message.eventType, p)) as events:
                    async for e in events:
                        yield e
            except BaseException as e:
                world.raised[tag].append(type(e).__name__)
                raise
            if world.crash_after.get(tag, 0) > 0:
                world.crash_after[tag] -= 1
                world.raised[tag].append("crash-before-ack")
                raise ConnectionError("recev: crash before the ack")
            world.finished[tag] += 1

        return handle

    # --- reading -------------------------------------------------------------------------------------------------
    def status(self, rid: str) -> str | None:
        r = self.records.get(rid)
        return None if r is None else r.get("indexingStatus")

    def runs_of(self, rid: str) -> list[dict[str, Any]]:
        return [r for r in self.runs if r["rid"] == rid]


async def until(cond, timeout: float = 40.0, what="condition") -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError(f"timed out: {what() if callable(what) else what}")
        await asyncio.sleep(0.05)


def envelope(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"eventType": event_type, "timestamp": now_ms(), "payload": payload}
