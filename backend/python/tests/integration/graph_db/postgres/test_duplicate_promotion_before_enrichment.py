# ruff: noqa: ANN401
"""A duplicate copy is searchable when its twin is indexed, and owes its enrichment: the PostgreSQL half of the promotion tests, against a real database.

The same answers as the Neo4j and ArangoDB ones give in ``tests/integration/graph_db/test_duplicate_promotion_before_enrichment_real_backends.py``:

* the promotion writes COMPLETED and the owed markers in ONE statement, only on QUEUED rows (a trigger logs every state a copy row passes through);
* the fenced settle CAS (a moved revision, a cleared marker or a copy that is not COMPLETED is a no-op) removes the marker (absent, never false);
* the due time can be set and removed under the same fence; an orphaned marker is removed;
* the keyset reads (the owed copies of one revision; the copies due, in ``(dueAt, id)`` order) and the indexes they use;
* the stage state's follower progress is fenced on ``(attempt, followersAfterKey read)``, not on ``updatedAtMs`` (two chains of one stage);
* a write that moves a record to another revision drops the markers in the same statement;
* a failed bookkeeping write answers -1 and promotes nothing; every new call without an org raises.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_ADMIN_URL (the trigger), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from app.core.org_context import MissingOrgContext
from app.modules.pipeline.followers import (
    FollowerEnrichment,
    FollowerSweep,
    RepresentativePicker,
)
from app.modules.pipeline.models import stage_state_key
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.copy_fence import CopyFence, CopyFenceError
from app.utils.user_errors import CONNECTOR_OFF, ENRICHMENT_FAILED
from tests.support import plan_gate

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

MD5 = "md5-dup"
VRID = "vrid-dup"
REV = "rev-1"
STAGES = ("classify", "entities")
MARKER = {"classify": "classifyOwed", "entities": "entitiesOwed"}
DUE = {"classify": "classifyOwedDueAt", "entities": "entitiesOwedDueAt"}


class World:
    def __init__(self, p: Any, org: str) -> None:
        self.p, self.org = p, org

    async def record(self, key: str, **doc: object) -> None:
        await self.p.batch_upsert_nodes([{"_key": key, "recordName": key, "connectorId": "c1", "orgId": self.org, **doc}], "records")

    async def get(self, key: str) -> dict:
        found = await self.p.get_document(key, "records")
        assert found is not None
        return found

    async def owed(self, key: str, *, rev: str | None = REV, stages: tuple[str, ...] = STAGES, due: int = 1_000, status: str = "COMPLETED", **doc: object) -> None:
        fields: dict[str, object] = {"indexingStatus": status, "virtualRecordId": VRID, "extractionStatus": "NOT_STARTED"}
        if rev is not None:
            fields["contentRev"] = rev  # None: a copy with no revision at all (the key is absent)
        for stage in stages:
            fields[MARKER[stage]] = True
            fields[DUE[stage]] = due
        await self.record(key, **{**fields, **doc})


@pytest.fixture
async def w(pg_provider, pg_db, org_ctx) -> AsyncIterator[World]:
    org = uuid.uuid4().hex[:24]
    with org_ctx(org):
        yield World(pg_provider, org)
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.fixture
async def audit() -> AsyncIterator[asyncpg.Connection]:
    """Every state a record row passes through, kept by a trigger: ``audit_log`` rows are (id, indexingStatus, classifyOwed, entitiesOwed)."""
    url = os.environ.get("PG_ADMIN_URL")
    assert url, "PG_ADMIN_URL is required (the trigger that audits the promotion)"
    con = await asyncpg.connect(url)
    await con.execute("""
        CREATE TABLE IF NOT EXISTS public.dup_audit_log (n bigserial PRIMARY KEY, org text, id text, status text, classify text, entities text, ext text);
        CREATE OR REPLACE FUNCTION public.dup_audit() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $f$
        BEGIN
          IF NEW.coll = 'records' THEN
            INSERT INTO public.dup_audit_log (org, id, status, classify, entities, ext)
              VALUES (NEW.org_id, NEW.id, NEW.doc->>'indexingStatus', NEW.doc->>'classifyOwed', NEW.doc->>'entitiesOwed', NEW.doc->>'extractionStatus');
          END IF;
          RETURN NEW;
        END $f$;
        DROP TRIGGER IF EXISTS dup_audit_trg ON graph.nodes;
        CREATE TRIGGER dup_audit_trg AFTER INSERT OR UPDATE ON graph.nodes FOR EACH ROW EXECUTE FUNCTION public.dup_audit();
    """)
    await con.execute("TRUNCATE public.dup_audit_log")
    yield con
    await con.execute("DROP TRIGGER IF EXISTS dup_audit_trg ON graph.nodes; DROP TABLE IF EXISTS public.dup_audit_log; DROP FUNCTION IF EXISTS public.dup_audit()")
    await con.close()


# ---- the promotion --------------------------------------------------------------------------------------------------
@pytest.mark.pg_table_lock  # the audit fixture installs a trigger on graph.nodes: it runs alone
async def test_the_promotion_writes_status_and_markers_in_one_statement(w: World, audit: asyncpg.Connection) -> None:
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="QUEUED", md5Checksum=MD5, virtualRecordId=VRID, contentRev="rev-twin")
    for key in ("c1", "c2"):
        await w.record(key, indexingStatus="QUEUED", md5Checksum=MD5)
    await w.record("held", indexingStatus="QUEUED", md5Checksum=MD5, refreshIntentId="intent")
    await w.record("done", indexingStatus="COMPLETED", md5Checksum=MD5, extractionStatus="COMPLETED")
    await audit.execute("TRUNCATE public.dup_audit_log")

    assert await w.p.update_queued_duplicates_status("twin", "COMPLETED", VRID, entities_owed=True, run_md5=MD5) == 2

    for key in ("c1", "c2"):
        copy = await w.get(key)
        assert (copy["indexingStatus"], copy["virtualRecordId"], copy["extractionStatus"]) == ("COMPLETED", VRID, "NOT_STARTED")
        assert copy["classifyOwed"] is True and copy["entitiesOwed"] is True
        assert isinstance(copy["classifyOwedDueAt"], int) and isinstance(copy["entitiesOwedDueAt"], int)
        assert "lastExtractionTimestamp" not in copy
        assert copy["contentRev"] == "rev-twin", "the copy follows its twin's revision: followers find it by (vrid, rev)"
        # no state of the row was COMPLETED without the markers
        states = await audit.fetch("SELECT status, classify, entities FROM public.dup_audit_log WHERE org = $1 AND id = $2 ORDER BY n", w.org, key)
        assert [(r["status"], r["classify"], r["entities"]) for r in states] == [("COMPLETED", "true", "true")]
    assert (await w.get("twin"))["duplicateReconcileToken"] == 1, "every arm increments the token the clears compare"
    assert (await w.get("held"))["indexingStatus"] == "QUEUED" and "classifyOwed" not in await w.get("held")
    assert "classifyOwed" not in await w.get("done")


async def test_a_copy_of_a_deferred_twin_or_without_named_entities_owes_only_what_applies(w: World) -> None:
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="NOT_STARTED", extractionDeferred=True, md5Checksum=MD5, virtualRecordId=VRID)
    await w.record("c1", indexingStatus="QUEUED", md5Checksum=MD5)
    assert await w.p.update_queued_duplicates_status("twin", "COMPLETED", VRID, run_md5=MD5) == 1
    copy = await w.get("c1")
    assert copy["extractionStatus"] == "NOT_STARTED" and "classifyOwed" not in copy and "entitiesOwed" not in copy


async def test_the_promotion_passes_the_strict_records_schema(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    required = {"externalRecordId": "x", "recordType": "FILE", "origin": "CONNECTOR", "createdAtTimestamp": 1}
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="IN_PROGRESS", md5Checksum=MD5, virtualRecordId=VRID, **required)
    await w.record("c1", indexingStatus="QUEUED", md5Checksum=MD5, **required)
    try:
        assert await w.p.update_queued_duplicates_status("twin", "COMPLETED", VRID, entities_owed=True, run_md5=MD5) == 1
    except SchemaValidationError as exc:      # a field missing from the strict schema
        pytest.fail(f"the promotion SET is refused by the records schema: {exc}")
    assert (await w.get("c1"))["classifyOwed"] is True


async def test_a_failed_bookkeeping_write_answers_minus_one_and_promotes_nothing(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="QUEUED", md5Checksum=MD5, virtualRecordId=VRID)
    await w.record("c1", indexingStatus="QUEUED", md5Checksum=MD5)

    async def refuse(*_a: object, **_k: object) -> bool:
        raise RuntimeError("the store refused the write")

    monkeypatch.setattr(w.p, "batch_update_nodes", refuse)
    assert await w.p.update_queued_duplicates_status("twin", "COMPLETED", VRID, run_md5=MD5) == -1
    assert (await w.get("c1"))["indexingStatus"] == "QUEUED"

    async def not_ok(*_a: object, **_k: object) -> bool:
        return False

    monkeypatch.setattr(w.p, "batch_update_nodes", not_ok)
    assert await w.p.update_queued_duplicates_status("twin", "COMPLETED", VRID, run_md5=MD5) == -1
    assert (await w.get("c1"))["indexingStatus"] == "QUEUED"


# ---- the fenced settle ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("stage", STAGES)
async def test_the_settle_cas_writes_the_outcome_and_removes_the_marker(w: World, stage: str) -> None:
    await w.owed("c1")
    assert await w.p.settle_owed_copy("c1", REV, stage, {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5}) is True
    copy = await w.get("c1")
    assert copy["extractionStatus"] == "COMPLETED" and copy["lastExtractionTimestamp"] == 5
    assert MARKER[stage] not in copy and DUE[stage] not in copy       # absent, never false
    other = next(s for s in STAGES if s != stage)
    assert copy[MARKER[other]] is True and copy[DUE[other]] == 1_000
    assert await w.p.settle_owed_copy("c1", REV, stage, {"extractionStatus": "FAILED"}) is False       # the marker is gone: a no-op
    assert (await w.get("c1"))["extractionStatus"] == "COMPLETED"


async def test_the_settle_cas_is_a_noop_on_a_moved_revision_or_a_copy_that_is_not_completed(w: World) -> None:
    await w.owed("moved", rev="rev-2")
    await w.owed("queued", status="QUEUED")
    for key in ("moved", "queued"):
        assert await w.p.settle_owed_copy(key, REV, "classify", {"extractionStatus": "COMPLETED"}) is False
        copy = await w.get(key)
        assert copy["extractionStatus"] == "NOT_STARTED" and copy["classifyOwed"] is True
    assert await w.p.settle_owed_copy("missing", REV, "classify", {"extractionStatus": "COMPLETED"}) is False


async def test_a_failed_settle_keeps_the_marker_and_drops_the_due_time(w: World) -> None:
    await w.owed("c1", stages=("classify",))
    assert await w.p.settle_owed_copy("c1", REV, "classify", {"extractionStatus": "FAILED", "reason": "x"}, keep_marker=True) is True
    copy = await w.get("c1")
    assert copy["extractionStatus"] == "FAILED" and copy["classifyOwed"] is True and "classifyOwedDueAt" not in copy


@pytest.mark.parametrize("stage", STAGES)
async def test_the_due_time_is_set_and_removed_under_the_same_fence(w: World, stage: str) -> None:
    await w.owed("c1")
    await w.owed("moved", rev="rev-2")
    assert await w.p.set_owed_due_time("c1", REV, stage, 777) is True
    assert (await w.get("c1"))[DUE[stage]] == 777
    assert await w.p.set_owed_due_time("c1", REV, stage, None) is True
    assert DUE[stage] not in await w.get("c1") and (await w.get("c1"))[MARKER[stage]] is True
    assert await w.p.set_owed_due_time("moved", REV, stage, 5) is False
    assert (await w.get("moved"))[DUE[stage]] == 1_000
    await w.p.settle_owed_copy("c1", REV, stage, {})
    assert await w.p.set_owed_due_time("c1", REV, stage, 9) is False      # no marker, no due time
    assert DUE[stage] not in await w.get("c1")


@pytest.mark.parametrize("stage", STAGES)
async def test_a_due_time_removal_applies_only_to_the_due_time_it_read(w: World, stage: str) -> None:
    """A settle or removal that read the copy earlier must not erase a due time a follower wrote since."""
    await w.owed("c1", due=1_000)
    assert await w.p.set_owed_due_time("c1", REV, stage, 5_000) is True      # a follower pushes the due time out
    assert await w.p.set_owed_due_time("c1", REV, stage, None, fence_due=True, expected_due_ms=1_000) is False
    assert (await w.get("c1"))[DUE[stage]] == 5_000
    assert await w.p.settle_owed_copy("c1", REV, stage, {"extractionStatus": "FAILED"}, keep_marker=True, fence_due=True, expected_due_ms=1_000) is False
    copy = await w.get("c1")
    assert copy[DUE[stage]] == 5_000 and copy["extractionStatus"] == "NOT_STARTED"
    assert await w.p.set_owed_due_time("c1", REV, stage, None, fence_due=True, expected_due_ms=5_000) is True
    assert DUE[stage] not in await w.get("c1") and (await w.get("c1"))[MARKER[stage]] is True
    await w.owed("c2", due=7)
    assert await w.p.settle_owed_copy("c2", REV, stage, {"extractionStatus": "COMPLETED"}, fence_due=True, expected_due_ms=7) is True
    assert MARKER[stage] not in await w.get("c2")


@pytest.mark.parametrize("stage", STAGES)
async def test_a_null_read_of_the_due_time_means_must_be_absent(w: World, stage: str) -> None:
    """Null case: a removal that read no due time must not erase one written since."""
    await w.owed("c1", due=1_000)
    assert await w.p.set_owed_due_time("c1", REV, stage, None) is True     # the read found no due time
    assert await w.p.set_owed_due_time("c1", REV, stage, 5_000) is True    # a follower wrote one since
    assert await w.p.set_owed_due_time("c1", REV, stage, None, fence_due=True, expected_due_ms=None) is False
    assert await w.p.settle_owed_copy("c1", REV, stage, {"extractionStatus": "FAILED"}, keep_marker=True,
                                      fence_due=True, expected_due_ms=None) is False
    copy = await w.get("c1")
    assert copy[DUE[stage]] == 5_000 and copy["extractionStatus"] == "NOT_STARTED"
    assert await w.p.set_owed_due_time("c1", REV, stage, None) is True     # absent again: the null read is current
    assert await w.p.settle_owed_copy("c1", REV, stage, {"extractionStatus": "FAILED"}, keep_marker=True,
                                      fence_due=True, expected_due_ms=None) is True
    assert DUE[stage] not in await w.get("c1") and (await w.get("c1"))[MARKER[stage]] is True


async def test_an_orphaned_marker_is_removed_only_from_a_record_on_the_revision_that_is_not_completed(w: World) -> None:
    await w.owed("live")
    await w.owed("moved", rev="rev-2")
    await w.owed("queued", status="QUEUED")
    assert await w.p.remove_orphan_owed_markers("live", REV) is False
    assert await w.p.remove_orphan_owed_markers("moved", REV) is False, "the markers of a newer revision are not the cleanup's to take"
    for key in ("live", "moved"):
        assert (await w.get(key))["classifyOwed"] is True
    assert await w.p.remove_orphan_owed_markers("queued", REV) is True
    copy = await w.get("queued")
    assert not any(k in copy for pair in zip(MARKER.values(), DUE.values(), strict=True) for k in pair)


# ---- the keyset reads -----------------------------------------------------------------------------------------------
async def test_the_owed_copies_of_a_revision_page_by_key_whatever_their_due_time(w: World) -> None:
    for key, due in (("a", 5), ("b", 10**15), ("c", 1)):
        await w.owed(key, due=due, stages=("classify",))
    await w.owed("no-due", stages=("classify",))
    await w.p.set_owed_due_time("no-due", REV, "classify", None)
    await w.owed("other-rev", rev="rev-2", stages=("classify",))
    await w.owed("entities-only", stages=("entities",))
    await w.record("not-owing", virtualRecordId=VRID, contentRev=REV, indexingStatus="COMPLETED")
    keys = [d["_key"] for d in await w.p.owed_copies_for_revision(w.org, VRID, REV, "classify", "", 10)]
    assert keys == ["a", "b", "c", "no-due"]
    assert [d["_key"] for d in await w.p.owed_copies_for_revision(w.org, VRID, REV, "classify", "a", 2)] == ["b", "c"]
    assert [d["_key"] for d in await w.p.owed_copies_for_revision(w.org, VRID, REV, "entities", "", 10)] == ["entities-only"]
    assert await w.p.owed_copies_for_revision("another-org", VRID, REV, "classify", "", 10) == []


async def test_the_copies_due_come_in_due_time_then_key_order_and_rows_without_a_due_time_are_not_read(w: World) -> None:
    for key, due in (("d", 30), ("b", 20), ("a", 20), ("c", 20), ("future", 10**15), ("e", 10)):
        await w.owed(key, due=due, stages=("classify",))
    await w.owed("no-due", stages=("classify",))
    await w.p.set_owed_due_time("no-due", REV, "classify", None)
    first = await w.p.owed_copies_due(w.org, "classify", 1_000, None, 3)
    assert [d["_key"] for d in first] == ["e", "a", "b"]
    last = first[-1]
    second = await w.p.owed_copies_due(w.org, "classify", 1_000, (last["classifyOwedDueAt"], last["_key"]), 10)
    assert [d["_key"] for d in second] == ["c", "d"]
    assert await w.p.owed_copies_due(w.org, "entities", 1_000, None, 10) == []


class _Recorder:
    """The statements one call sends, with their arguments."""

    def __init__(self, p: Any) -> None:
        self.p, self.calls = p, []
        self._q = p._q
        p._q = self.q

    async def q(self, fn: Any, transaction: Any, **kw: Any) -> Any:
        calls = self.calls

        class Tx:
            def __init__(self, tx: Any) -> None:
                self.tx = tx

            def __getattr__(self, name: str) -> Any:
                inner = getattr(self.tx, name)

                async def run(sql: str, *args: Any) -> Any:
                    calls.append((sql, args))
                    return await inner(sql, *args)
                return run
        return await self._q(lambda tx: fn(Tx(tx)), transaction, **kw)

    def restore(self) -> None:
        self.p._q = self._q


async def _plans(org: str, sql: str, args: tuple) -> list[Any]:
    """The plans of a recorded statement and of every statement it runs (a vetted function's body), as the indexing service runs it: its role, the
    org bound, so row-level security applies (a condition the policy cannot pass to an index, one that is not leakproof, stays a filter). Sequential
    scans are discouraged, so a small table shows which index conditions the statement's predicates can give. JSON plans, from auto_explain."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    plans: list[Any] = []
    con.add_log_listener(lambda _c, msg: plans.append(msg.message.split("\n", 1)[1]) if "Query Text" in msg.message else None)
    try:
        async with con.transaction():
            await con.execute("LOAD 'auto_explain'")
            for setting in ("auto_explain.log_min_duration = 0", "auto_explain.log_nested_statements = on", "auto_explain.log_level = notice",
                            "auto_explain.log_format = json", "enable_seqscan = off", "ROLE pipeshub_indexing"):
                await con.execute(f"SET LOCAL {setting}")
            await con.execute("SELECT set_config('app.org_id', $1, true)", org)
            await con.fetch(sql, *args)
    finally:
        await con.close()
    return plans


def _keyed_reads(plans: list[Any], key: str) -> list[str]:
    """What is wrong with the reads of graph.nodes in ``plans``: none at all, a sequential scan, or one that no index condition on ``key`` bounds."""
    reads = [scan for plan in plans for scan in plan_gate.scans(plan_gate.root(json.loads(plan)["Plan"] if isinstance(plan, str) else plan), "nodes")]
    if not reads:
        return ["graph.nodes is not read"]
    return [f"{r['Node Type']} on {r.get('Relation Name')}: {plan_gate.bounds(r) or 'no index condition'}" for r in reads if not plan_gate.keyed(r, key)]


@pytest.mark.pg_table_lock  # ANALYZE writes the shared planner statistics
async def test_the_due_time_query_seeks_its_due_bound_under_row_level_security(w: World) -> None:
    for i in range(20):
        await w.owed(f"r{i:02}", due=i)
    await _analysed_volume(w)
    rec = _Recorder(w.p)
    try:
        await w.p.owed_copies_due(w.org, "classify", 10, None, 5)
        await w.p.owed_copies_due(w.org, "entities", 10, (3, "r03"), 5)
    finally:
        rec.restore()
    sqls = [(s, a) for s, a in rec.calls if "owed_copies_due" in s]
    assert len(sqls) == 2
    assert _keyed_reads(await _plans(w.org, *sqls[0]), r"classifyOwedDueAt") == []
    assert _keyed_reads(await _plans(w.org, *sqls[1]), r"entitiesOwedDueAt") == []


async def _analysed_volume(w: World, rows: int = 5000) -> None:
    """Records of other content in the org, and fresh planner statistics: the plan a real org gets, not a tiny table's."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'records', 'v' || g, jsonb_build_object('orgId', $1::text,
            'virtualRecordId', 'vr-other-' || g, 'contentRev', 'rev-1', 'indexingStatus', 'COMPLETED') FROM generate_series(1, $2) g""", w.org, rows)
        await con.execute("ANALYZE graph.nodes")
    finally:
        await con.close()


@pytest.mark.pg_table_lock  # ANALYZE writes the shared planner statistics
@pytest.mark.parametrize("rev", [REV, ""])
async def test_the_owed_copies_of_a_revision_are_read_by_their_virtual_record_under_row_level_security(w: World, rev: str) -> None:
    for i in range(5):
        await w.owed(f"c{i}", rev=rev or None, stages=("classify",))
    await _analysed_volume(w)
    rec = _Recorder(w.p)
    try:
        assert [d["_key"] for d in await w.p.owed_copies_for_revision(w.org, VRID, rev, "classify", "c1", 2)] == ["c2", "c3"]
    finally:
        rec.restore()
    sqls = [(s, a) for s, a in rec.calls if "owed_copies_for_revision" in s]
    assert len(sqls) == 1
    assert _keyed_reads(await _plans(w.org, *sqls[0]), r"virtualRecordId") == []


async def test_the_followers_due_query_uses_its_partial_index(w: World) -> None:
    await w.p.stage_state_create(_state("s1", "classify", attempt=1, followersDue=True))
    rec = _Recorder(w.p)
    try:
        await w.p.stage_states_followers_due(10**15, 10)
    finally:
        rec.restore()
    sqls = [(s, a) for s, a in rec.calls if "followers_due" in s]
    assert sqls and _keyed_reads(await _plans(w.org, *sqls[0]), r"org_id") == []


# ---- the stage state's follower progress ----------------------------------------------------------------------------
def _state(vrid: str, stage: str, *, attempt: int, rev: str = REV, status: str = "COMPLETED", updated: int = 100, **extra: object) -> dict:
    return {"id": stage_state_key(vrid, rev, stage), "virtualRecordId": vrid, "rev": rev, "stage": stage, "status": status, "stageVersion": 1,
            "recordIds": ["r"], "connectorId": "c1", "tier": "heavy", "priority": "bulk", "trigger": "test", "attempt": attempt, "updatedAtMs": updated, **extra}


async def _stage(w: World, key: str) -> dict:
    found = await w.p.stage_state_get(key)
    assert found is not None
    return found


async def test_two_chains_of_one_stage_fence_each_other_on_the_attempt_and_the_key_they_read(w: World) -> None:
    doc = _state("v", "classify", attempt=2, followersDue=True)
    key = doc["id"]
    await w.p.stage_state_create(doc)
    cas = w.p.stage_state_followers_cas
    # both chains read (attempt 2, no key); the first writes a page's progress, the second's clear is refused: the flag stays
    assert await cas(key, expected_attempt=2, expected_after_key=None, after_key="k1", clear_due=False) is True
    assert await cas(key, expected_attempt=2, expected_after_key=None, after_key=None, clear_due=True) is False
    state = await _stage(w, key)
    assert state["followersDue"] is True and state["followersAfterKey"] == "k1"
    # a stale chain of an older attempt is refused whatever key it read
    assert await cas(key, expected_attempt=1, expected_after_key="k1", after_key=None, clear_due=True) is False
    # the page writes move updatedAtMs: a clear fenced on the key it read still wins (the fence is not on updatedAt)
    assert await cas(key, expected_attempt=2, expected_after_key="k1", after_key="k2", clear_due=False) is True
    assert (await _stage(w, key))["updatedAtMs"] > 100
    assert await cas(key, expected_attempt=2, expected_after_key="k2", after_key=None, clear_due=True) is True
    done = await _stage(w, key)
    assert "followersDue" not in done and "followersAfterKey" not in done


async def test_a_later_terminal_attempt_keeps_its_own_flag(w: World) -> None:
    doc = _state("v", "entities", attempt=1, followersDue=True)
    await w.p.stage_state_create(doc)
    key = doc["id"]
    # a second terminal CAS (a new attempt) sets the flag again and resets the progress
    assert await w.p.stage_state_compare_and_set(key, "COMPLETED", "COMPLETED", {"followersDue": True, "followersAfterKey": None, "attempt": 2}) is True
    assert await w.p.stage_state_followers_cas(key, expected_attempt=1, expected_after_key=None, after_key=None, clear_due=True) is False
    state = await _stage(w, key)
    assert state["followersDue"] is True and state["attempt"] == 2


async def test_the_followers_due_read_lists_unfinished_terminal_states_oldest_first(w: World) -> None:
    for stage, updated, due in (("classify", 300, True), ("entities", 100, True)):
        await w.p.stage_state_create(_state("v1", stage, attempt=1, updated=updated, **({"followersDue": True} if due else {})))
    await w.p.stage_state_create(_state("v2", "classify", attempt=1, updated=50))
    await w.p.stage_state_create(_state("v3", "classify", attempt=1, updated=10**12, followersDue=True))
    rows = await w.p.stage_states_followers_due(1_000, 10)
    assert [r["id"] for r in rows] == [stage_state_key("v1", REV, "entities"), stage_state_key("v1", REV, "classify")]
    assert [r["id"] for r in await w.p.stage_states_followers_due(1_000, 1)] == [stage_state_key("v1", REV, "entities")]


# ---- a revision change drops the markers ----------------------------------------------------------------------------
async def test_a_write_that_moves_the_record_to_another_revision_drops_the_markers_in_the_same_statement(w: World) -> None:
    await w.owed("moved", pageCount=3)
    await w.owed("same", pageCount=3)
    assert await w.p.write_attempt_start("moved", {"indexingStatus": "IN_PROGRESS", "contentRev": "rev-2"}) is True
    moved = await w.get("moved")
    assert moved["contentRev"] == "rev-2" and "pageCount" not in moved
    assert not any(k in moved for pair in zip(MARKER.values(), DUE.values(), strict=True) for k in pair)
    assert await w.p.write_attempt_start("same", {"indexingStatus": "IN_PROGRESS", "contentRev": REV}) is True
    same = await w.get("same")
    assert same["classifyOwed"] is True and same["entitiesOwedDueAt"] == 1_000 and same["pageCount"] == 3


# ---- no org ---------------------------------------------------------------------------------------------------------
NO_ORG_CALLS = [
    ("owed_copies_for_revision", ("o", VRID, REV, "classify", "", 1), {}),
    ("owed_copies_due", ("o", "classify", 1, None, 1), {}),
    ("settle_owed_copy", ("k", REV, "classify", {}), {}),
    ("set_owed_due_time", ("k", REV, "classify", 1), {}),
    ("remove_orphan_owed_markers", ("k", REV), {}),
    ("stage_state_followers_cas", ("k",), {"expected_attempt": 1, "expected_after_key": None, "after_key": None, "clear_due": True}),
    ("stage_states_followers_due", (1, 1), {}),
    ("update_queued_duplicates_status", ("k", "COMPLETED", "v"), {"run_md5": MD5}),
]


@pytest.mark.parametrize(("name", "args", "kwargs"), NO_ORG_CALLS, ids=[c[0] for c in NO_ORG_CALLS])
async def test_a_call_without_an_org_fails_instead_of_answering_empty(pg_provider, name: str, args: tuple, kwargs: dict) -> None:
    with pytest.raises(MissingOrgContext):
        await getattr(pg_provider, name)(*args, **kwargs)


# ---- a revision the stage runtime never recorded ----------------------------------------------------------
class _NoStageRuntimeState:
    """What the stage-state store and the coordinator answer for content indexed before the stage runtime existed."""

    async def get(self, key: str) -> None:
        return None

    async def get_many(self, vrid: str, rev: str) -> dict:
        return {}

    async def has_seen_revision(self, vrid: str, rev: str) -> bool:
        return False

    async def redrive_for_followers(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("nothing is recorded for the revision: there is nothing to redrive")


async def _legacy_sweep(w: World, passes: int = 3) -> list[int]:
    from app.services.graph_db.interface.graph_db_provider import (
        DUPLICATE_RECONCILE_GRACE_MS,
    )

    none = _NoStageRuntimeState()
    clock = [int(time.time() * 1000)]
    log = logging.getLogger("dup-legacy-pg")
    enrichment = FollowerEnrichment(w.p, none, lambda _job: None, logger=log, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    sweep = FollowerSweep(w.p, none, enrichment, none, RepresentativePicker(), logger=log, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    visits = []
    for _ in range(passes):
        clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
        visits.append(await sweep.run_org(w.org))
    return visits


@pytest.mark.parametrize("rev", [REV, None], ids=["twin-has-rev", "twin-no-rev"])
async def test_copies_of_a_revision_the_runtime_never_recorded_end_final_with_no_marker_left(w: World, rev: str | None) -> None:
    twin: dict[str, object] = {"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5, "virtualRecordId": VRID}
    if rev:
        twin["contentRev"] = rev
    await w.record("twin", **twin)
    for i in range(3):
        key = f"copy{i}"
        await w.owed(key, rev=rev, due=int(time.time() * 1000) - 10)
        assert rev is not None or "contentRev" not in await w.get(key)

    assert await _legacy_sweep(w) == [6, 0, 0], "each marked copy is read once"

    for i in range(3):
        copy = await w.get(f"copy{i}")
        assert copy["extractionStatus"] == "COMPLETED"
        assert not any(copy.get(name) is not None for name in (*MARKER.values(), *DUE.values()))


async def test_a_legacy_copy_with_no_live_final_twin_ends_final_and_unowed(w: World) -> None:
    await w.owed("lone", due=int(time.time() * 1000) - 10)

    assert await _legacy_sweep(w) == [2, 0, 0]

    copy = await w.get("lone")
    assert copy["extractionStatus"] == "SKIPPED"
    assert not any(copy.get(name) is not None for name in (*MARKER.values(), *DUE.values()))


# ---- the reconcile flag's clear is fenced on the arm token (the PostgreSQL half) ---------------------------
async def test_the_reconcile_flag_clear_acts_only_on_the_token_it_read(w: World) -> None:
    await w.record("twin", indexingStatus="COMPLETED", duplicateReconcilePending=True, duplicateReconcileToken=2)

    assert not await w.p.update_node_fields_if_match("twin", "records", {"duplicateReconcilePending": False}, {"duplicateReconcileToken": 1})
    assert (await w.get("twin"))["duplicateReconcilePending"] is True, "a clear made with an older token leaves the flag"
    assert await w.p.update_node_fields_if_match("twin", "records", {"duplicateReconcilePending": False}, {"duplicateReconcileToken": 2})
    assert (await w.get("twin"))["duplicateReconcilePending"] is False


# ---- keep-old-copy and parser-identity writes meet a copy that owes enrichment ----------------------------
async def test_a_keep_old_copy_repoint_moves_an_owing_copy_and_keeps_its_markers_and_revision(w: World) -> None:
    from app.services.graph_db.common.record_visibility import PENDING_VIRTUAL_RECORD_ID
    from app.services.graph_db.conditions import EQ, IS_NULL, Cond

    await w.owed("copy", md5Checksum=MD5, virtualRecordId="vr-old")
    await w.owed("moved", md5Checksum=MD5, virtualRecordId="vr-other")

    def conditions(vrid: str) -> list[Cond]:
        return [Cond("virtualRecordId", EQ, vrid), Cond("md5Checksum", EQ, MD5), Cond("indexingStatus", EQ, "COMPLETED"),
                Cond(PENDING_VIRTUAL_RECORD_ID, IS_NULL)]

    assert await w.p.update_node_fields_if("copy", "records", {"virtualRecordId": "vr-new"}, conditions("vr-old"))
    assert not await w.p.update_node_fields_if("moved", "records", {"virtualRecordId": "vr-new"}, conditions("vr-old"))
    copy = await w.get("copy")
    assert copy["virtualRecordId"] == "vr-new" and copy["contentRev"] == REV
    assert all(copy.get(name) for name in (*MARKER.values(), *DUE.values()))
    rows = await w.p.owed_copies_for_revision(w.org, "vr-new", REV, "classify", "", 10)
    assert [r.get("id") or r.get("_key") for r in rows] == ["copy"]
    assert await w.p.owed_copies_for_revision(w.org, "vr-old", REV, "classify", "", 10) == []
    assert await w.p.settle_owed_copy("copy", REV, "classify", {"extractionStatus": "COMPLETED"})


async def test_parser_identity_adoption_leaves_the_markers_and_is_fenced_on_the_revision(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.pipeline import parser_identity
    from app.services.graph_db.conditions import EQ, IS_NULL, Cond

    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "true")
    await w.owed("copy", lastIndexTimestamp=1000)
    await w.owed("moved", lastIndexTimestamp=1000, rev="rev-2")
    fields = parser_identity.indexed_parser_fields("inproc:txt@1", parser_identity.SOURCE_ADOPTED, at=1000, vrid=VRID)
    assert fields

    def conditions(rev: str) -> list[Cond]:
        return [Cond("contentRev", EQ, rev), Cond("lastIndexTimestamp", EQ, 1000), Cond("virtualRecordId", EQ, VRID),
                Cond(parser_identity.IDENTITY_FIELD, IS_NULL)]

    assert await w.p.update_node_fields_if("copy", "records", fields, conditions(REV))
    assert not await w.p.update_node_fields_if("moved", "records", fields, conditions(REV))
    assert not await w.p.update_node_fields_if("copy", "records", fields, conditions(REV)), "adopted once"
    copy = await w.get("copy")
    assert copy[parser_identity.IDENTITY_FIELD] == "inproc:txt@1" and copy["contentRev"] == REV and copy["extractionStatus"] == "NOT_STARTED"
    assert all(copy.get(name) for name in (*MARKER.values(), *DUE.values()))
    assert (await w.get("moved")).get(parser_identity.IDENTITY_FIELD) is None


# ---- the legacy path's guards; PostgreSQL scopes a vrid read by org itself, so no cross-org case ----
class _Rig:
    def __init__(self, w: World, sync_entities: Any = None) -> None:
        from unittest.mock import MagicMock

        from app.modules.pipeline.followers import FollowerJobHandler

        self.w = w
        self.none = _NoStageRuntimeState()
        self.clock = [int(time.time() * 1000)]
        log = logging.getLogger("dup-legacy-pg")
        self.enrichment = FollowerEnrichment(w.p, self.none, lambda _job: None, logger=log, clock_ms=lambda: self.clock[0], sync_entities=sync_entities)  # type: ignore[arg-type]
        self.sweep = FollowerSweep(w.p, self.none, self.enrichment, self.none, RepresentativePicker(), logger=log, clock_ms=lambda: self.clock[0])  # type: ignore[arg-type]
        self.handler = FollowerJobHandler(w.p, self.none, self.enrichment, MagicMock(), self.none, RepresentativePicker(), logger=log)  # type: ignore[arg-type]

    async def sweep_pass(self) -> int:
        from app.services.graph_db.interface.graph_db_provider import (
            DUPLICATE_RECONCILE_GRACE_MS,
        )

        self.clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
        return await self.sweep.run_org(self.w.org)


def _no_marker(copy: dict) -> bool:
    return not any(copy.get(name) is not None for name in (*MARKER.values(), *DUE.values()))


async def test_a_copy_beside_a_twin_whose_handoff_is_pending_is_deferred_not_skipped(w: World) -> None:
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="QUEUED", virtualRecordId=VRID, contentRev=REV)
    for i in range(3):
        await w.owed(f"copy{i}", due=int(time.time() * 1000) - 10)
    rig = _Rig(w)

    assert await rig.sweep_pass() == 6
    for i in range(3):
        copy = await w.get(f"copy{i}")
        assert copy["extractionStatus"] == "NOT_STARTED" and "reason" not in copy
        assert copy[MARKER["classify"]] is True and copy[DUE["classify"]] > rig.clock[0]
    assert await rig.sweep_pass() == 6
    assert (await w.get("copy0"))["extractionStatus"] == "NOT_STARTED"
    await w.p.update_node("twin", "records", {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5})
    assert await rig.sweep_pass() == 6
    for i in range(3):
        copy = await w.get(f"copy{i}")
        assert copy["extractionStatus"] == "COMPLETED" and _no_marker(copy)


@pytest.mark.parametrize(
    "twin_fields",
    [
        {"contentRev": "rev-other"}, {"extractionStatus": "SKIPPED", "reason": "no_enrichment_source"},
        {"classifyOwed": True, "classifyOwedDueAt": 4_000_000_000_000}, {"indexingStatus": "FAILED"},
        {"indexingStatus": "AUTO_INDEX_OFF"},  # parked by the connector's indexing filters (no reason): it is not coming back
    ],
    ids=["other-rev", "no-source-copy", "owing-sibling", "failed", "filter-parked"],
)
async def test_a_sibling_that_is_not_a_source_lends_nothing(w: World, twin_fields: dict[str, Any]) -> None:
    await w.record("twin", **{"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5, "virtualRecordId": VRID, "contentRev": REV, **twin_fields})
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    copy = await w.get("copy")
    assert (copy["extractionStatus"], copy.get("reason")) == ("SKIPPED", "no_enrichment_source")
    assert _no_marker(copy)


async def test_a_failed_entity_sync_keeps_the_legacy_copy_owed_until_it_succeeds(w: World) -> None:
    from unittest.mock import AsyncMock

    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastExtractionTimestamp=5, virtualRecordId=VRID, contentRev=REV)
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    sync = AsyncMock(return_value=False)
    rig = _Rig(w, sync_entities=sync)
    await rig.sweep_pass()
    copy = await w.get("copy")
    assert copy["extractionStatus"] == "COMPLETED" and copy.get(MARKER["classify"]) is None
    assert copy[MARKER["entities"]] is True
    sync.return_value = True
    await rig.sweep_pass()
    assert (await w.get("copy")).get(MARKER["entities"]) is None


async def test_the_follower_handler_and_the_inline_settle_take_the_legacy_path_too(w: World) -> None:
    from app.modules.pipeline.models import FollowerJob

    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastExtractionTimestamp=5, virtualRecordId=VRID, contentRev=REV)
    for key in ("handler", "inline"):
        await w.owed(key, due=int(time.time() * 1000) - 10)
    rig = _Rig(w)
    assert (await rig.sweep.settle_copy("inline", "classify")).value == "settled"
    assert (await w.get("handler"))[MARKER["classify"]] is True
    await rig.handler.handle(FollowerJob(org_id=w.org, virtual_record_id=VRID, rev=REV, stage="classify", row=False))
    for key in ("handler", "inline"):
        copy = await w.get(key)
        assert copy["extractionStatus"] == "COMPLETED" and copy.get(MARKER["classify"]) is None, key


async def test_a_due_time_is_set_on_a_copy_with_no_revision_by_the_empty_revision(w: World) -> None:
    await w.owed("copy", rev=None)
    assert await w.p.set_owed_due_time("copy", "", "classify", 12345)
    assert (await w.get("copy"))[DUE["classify"]] == 12345


async def test_the_real_twin_repoint_keeps_an_owing_copys_markers_and_revision(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``SwapCommitter._repoint_twins`` itself moves the twin that holds the old copy; an owing copy keeps its markers and revision."""
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.indexing import keep_old_copy
    from app.modules.transformers.swap_commit import SwapCommitter

    await w.p.batch_upsert_nodes([{"_key": "c1", "orgId": w.org, "name": "Drive", "type": "Drive", "isActive": True}], "apps")
    await w.record("committer", indexingStatus="COMPLETED", virtualRecordId="vr-new", extractionStatus="COMPLETED", md5Checksum=MD5)
    await w.owed("copy", md5Checksum=MD5, virtualRecordId="vr-old", lastIndexTimestamp=1000)
    await w.record("other", indexingStatus="COMPLETED", virtualRecordId="vr-old", md5Checksum="md5-different")
    monkeypatch.setattr("app.modules.transformers.swap_commit.sync_vector_membership", AsyncMock())
    monkeypatch.setattr("app.modules.transformers.swap_commit.notify_record_vrid_moved", AsyncMock())
    orchestrator = MagicMock()
    orchestrator.graph_provider = w.p
    orchestrator.vector_store.collection_registry.resolve_write_collection.return_value = "records"
    orchestrator.blob_storage.get_record_from_storage = AsyncMock(return_value={"md5_hash": MD5})
    ctx = MagicMock()
    ctx.record.id = "committer"
    await SwapCommitter(orchestrator)._repoint_twins(ctx, keep_old_copy.SwapRun(record_id="committer", org_id=w.org, old_vrid="vr-old", new_vrid="vr-new"))

    copy = await w.get("copy")
    assert copy["virtualRecordId"] == "vr-new" and copy["contentRev"] == REV
    assert all(copy.get(name) for name in (*MARKER.values(), *DUE.values()))
    assert [r.get("id") or r.get("_key") for r in await w.p.owed_copies_for_revision(w.org, "vr-new", REV, "classify", "", 10)] == ["copy"]
    assert (await w.get("other"))["virtualRecordId"] == "vr-old"


@pytest.mark.parametrize(
    "twin_fields",
    [{"indexingStatus": "IN_PROGRESS"}, {"indexingStatus": "QUEUED"}, {"extractionStatus": "IN_PROGRESS", "processingStartedAt": int(time.time() * 1000)},
     {"extractionStatus": "PAUSED"},
     {"indexingStatus": "AUTO_INDEX_OFF", "reason": CONNECTOR_OFF}],
    ids=["indexing-in-progress", "indexing-queued", "extraction-in-progress", "extraction-paused", "connector-turned-off"],
)
async def test_every_state_in_which_a_sibling_can_still_produce_an_outcome_is_pending(w: World, twin_fields: dict[str, Any]) -> None:
    await w.record("twin", **{"indexingStatus": "COMPLETED", "extractionStatus": "QUEUED", "virtualRecordId": VRID, "contentRev": REV, **twin_fields})
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    rig = _Rig(w)
    await rig.sweep_pass()
    copy = await w.get("copy")
    assert copy["extractionStatus"] == "NOT_STARTED" and "reason" not in copy and copy[MARKER["classify"]] is True
    assert copy[DUE["classify"]] > rig.clock[0]


async def test_the_pending_deferral_never_overwrites_a_due_time_written_after_it_was_read(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="QUEUED", virtualRecordId=VRID, contentRev=REV)
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    rig = _Rig(w)
    newer = int(time.time() * 1000) + 777_000
    real = w.p.get_document
    raced = []

    async def racing(key: str, *args: Any, **kwargs: Any) -> Any:
        found = await real(key, *args, **kwargs)
        if key == "twin" and not raced:
            raced.append(key)
            assert await w.p.set_owed_due_time("copy", REV, "classify", newer)
        return found

    monkeypatch.setattr(w.p, "get_document", racing)
    await rig.sweep_pass()
    monkeypatch.undo()
    assert raced and (await w.get("copy"))[DUE["classify"]] == newer


# ---- the stranded-record sweep recovers a lost hand-off at its root ----------------------------------------
async def test_the_stranded_sweep_finds_the_lost_handoffs_of_indexed_records_by_keyset(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.indexing_main as indexing_main
    from app.indexing_main import _republish_stranded_records

    indexed_at = int(time.time() * 1000) - 7_200_000
    for key, active in (("app-live", True), ("app-off", False)):
        await w.p.batch_upsert_nodes([{"_key": key, "orgId": w.org, "name": "Drive", "type": "Drive", "isActive": active}], "apps")
    base = {"indexingStatus": "COMPLETED", "extractionStatus": "QUEUED", "lastIndexTimestamp": indexed_at, "contentRev": REV, "connectorId": "app-live"}

    async def twin(key: str, **fields: Any) -> None:
        await w.record(key, **{**base, "virtualRecordId": f"vr-{key}", **fields})

    await twin("queued")
    await twin("deferred", extractionStatus="NOT_STARTED", extractionDeferred=True)
    await twin("classified", extractionStatus="COMPLETED")
    await twin("off", connectorId="app-off")
    await twin("recorded", contentRev="rev-recorded")
    await w.owed("copy", virtualRecordId="vr-queued")
    sent: list[str] = []

    class Producer:
        async def send_event(self, topic: str, event_type: str, payload: dict, key: str | None = None) -> bool:
            sent.append(str(key))
            return True

    async def lost(record: Any) -> bool:
        return record.get("contentRev") != "rev-recorded" and record.get("extractionStatus") in ("QUEUED", "NOT_STARTED")

    async def run_coordination(coro: Any) -> Any:
        return await coro

    indexing_main._handoff_walks.clear()
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")
    await _republish_stranded_records(
        graph_provider=w.p, logger=logging.getLogger("dup-sweep-pg"), producer=Producer(), run_coordination=run_coordination,  # type: ignore[arg-type]
        concurrency_manager=None, page_size=2, org_id=w.org, handoff_lost=lost,
    )
    assert sorted(sent) == ["deferred", "queued"]
    assert (await w.get("queued"))["republishCount"] == 1 and "republishCount" not in await w.get("classified")
    assert (await w.get("copy"))["extractionStatus"] == "NOT_STARTED"


# ---- the extraction-waiting page: the lost-hand-off walk reads its own set ----------------------------------------
async def _waiting(w: World, others: int = 20) -> None:
    base = {"indexingStatus": "COMPLETED", "contentRev": REV}
    for i in range(7):
        await w.record(f"q{i}", **base, extractionStatus="QUEUED")
        await w.record(f"d{i}", **base, extractionStatus="NOT_STARTED", extractionDeferred=True)
    await w.record("qx", indexingStatus="IN_PROGRESS", extractionStatus="QUEUED", contentRev=REV)
    await w.record("dx", **base, extractionStatus="COMPLETED", extractionDeferred=True)
    await w.record("nx", **base, extractionStatus="NOT_STARTED")
    for i in range(others):
        await w.record(f"o{i}", **base, extractionStatus="COMPLETED")


async def test_the_extraction_waiting_page_returns_exactly_its_set_in_key_order_by_keyset(w: World) -> None:
    await _waiting(w)
    for kind, prefix in (("queued", "q"), ("deferred", "d")):
        seen: list[str] = []
        after = None
        while True:
            page = await w.p.get_extraction_waiting_page(w.org, kind, after, 3)
            seen += [r["_key"] for r in page]
            if len(page) < 3:
                break
            after = page[-1]["_key"]
        assert seen == sorted(f"{prefix}{i}" for i in range(7)), (kind, seen)
    with pytest.raises(ValueError):
        await w.p.get_extraction_waiting_page(w.org, "everything", None, 3)
    assert await w.p.get_extraction_waiting_page("another-org", "queued", None, 3) == [], "only the bound organisation is read"


@pytest.mark.parametrize("kind", ["queued", "deferred"])
async def test_the_extraction_waiting_page_uses_its_partial_index(w: World, kind: str) -> None:
    await _waiting(w)
    rec = _Recorder(w.p)
    try:
        await w.p.get_extraction_waiting_page(w.org, kind, None, 3)
    finally:
        rec.restore()
    sqls = [(s, a) for s, a in rec.calls if "extraction_waiting_page" in s]
    assert len(sqls) == 1
    plans = await _plans(w.org, *sqls[0])
    assert _keyed_reads(plans, r"\bid > ") == []
    assert f"nodes_record_extraction_{kind}" in str(plans)


# ---- the copy takes the revision's outcome, from a sibling of the same content, fenced on the revisions it read -------------------
async def _give_topic(w: World, record: str, name: str = "topic") -> str:
    await w.p.batch_upsert_nodes([{"_key": name, "name": name, "orgId": w.org, "normalizedName": name, "createdAtTimestamp": 1}], "topics")
    await w.p.batch_create_edges([{"from_collection": "records", "from_id": record, "to_collection": "topics", "to_id": name, "createdAtTimestamp": 1}], "belongsToTopic")
    return name


async def _topics_of(w: World, key: str) -> list[str]:
    return sorted(link["entityId"] for link in await w.p.get_record_taxonomy_links([key]))


async def test_a_twin_with_no_revision_is_the_source_of_a_copy_that_has_one(w: World) -> None:
    """Same virtual record and same org is the same content: a twin indexed before revisions were recorded lends its outcome and its edges."""
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastExtractionTimestamp=5, virtualRecordId=VRID)
    topic = await _give_topic(w, "twin")
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    copy = await w.get("copy")
    assert (copy["extractionStatus"], copy.get("reason")) == ("COMPLETED", None) and _no_marker(copy)
    assert await _topics_of(w, "copy") == [topic]


@pytest.mark.parametrize(
    ("status", "reason"), [("SKIPPED", "password_protected"), ("SKIPPED", None), ("FAILED", "parse_error")],
    ids=["skipped-with-reason", "skipped", "failed"],
)
async def test_a_siblings_final_outcome_without_enrichment_is_the_copys_outcome(w: World, status: str, reason: str | None) -> None:
    """SKIPPED is final; FAILED keeps the classification marker without a due time, as a recorded FAILED state settles."""
    fields = {"reason": reason} if reason else {}
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus=status, virtualRecordId=VRID, contentRev=REV, **fields)
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    copy = await w.get("copy")
    # a FAILED outcome shows the user-facing sentence, not the sibling's internal reason, as the twin's own record does
    assert (copy["extractionStatus"], copy.get("reason")) == (status, ENRICHMENT_FAILED if status == "FAILED" else reason)
    assert copy.get(MARKER["entities"]) is None and copy.get(DUE["entities"]) is None
    if status == "FAILED":
        assert copy[MARKER["classify"]] is True and copy.get(DUE["classify"]) is None
    else:
        assert copy.get(MARKER["classify"]) is None and copy.get(DUE["classify"]) is None


async def test_a_completed_sibling_outranks_a_final_one_and_a_pending_one_outranks_both(w: World) -> None:
    base = {"indexingStatus": "COMPLETED", "virtualRecordId": VRID, "contentRev": REV}
    await w.record("a-failed", **base, extractionStatus="FAILED", reason="parse_error")
    await w.record("b-done", **base, extractionStatus="COMPLETED", lastExtractionTimestamp=5)
    topic = await _give_topic(w, "b-done")
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    assert (await w.get("copy"))["extractionStatus"] == "COMPLETED" and await _topics_of(w, "copy") == [topic]

    await w.record("c-skipped", **{**base, "virtualRecordId": "vr-2"}, extractionStatus="SKIPPED")
    await w.record("d-queued", **{**base, "virtualRecordId": "vr-2"}, extractionStatus="QUEUED")
    await w.owed("copy2", due=int(time.time() * 1000) - 10, virtualRecordId="vr-2")
    await _Rig(w).sweep_pass()
    pending = await w.get("copy2")
    assert pending["extractionStatus"] == "NOT_STARTED" and pending[MARKER["classify"]] is True


async def test_the_relationship_copy_runs_only_while_both_records_hold_the_revision_it_was_read_against(w: World) -> None:
    base = {"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": VRID}
    await w.record("twin", **base, contentRev=REV)
    await w.record("bare", **base)
    topic = await _give_topic(w, "twin")
    other = await _give_topic(w, "bare", name="other")
    for key, rev in (("ok", REV), ("moved", "rev-moved"), ("twin-moved", REV), ("bare", None), ("bare-vs-rev", None)):
        await w.owed(f"{key}-copy", rev=rev)

    async def copy(source: str, target: str, target_rev: str, source_rev: str) -> bool:
        return await w.p.copy_document_relationships(source, f"{target}-copy", fence=CopyFence(target_rev=target_rev, source_rev=source_rev))

    async def refused(source: str, target: str, target_rev: str, source_rev: str) -> None:
        with pytest.raises(CopyFenceError):
            await copy(source, target, target_rev, source_rev)

    assert await copy("twin", "ok", REV, REV) is True
    await refused("twin", "moved", REV, REV)  # the copy is on another revision
    await refused("twin", "twin-moved", REV, "rev-older")  # the source is on another revision
    assert await copy("bare", "bare", "", "") is True, "no revision on either side is the empty revision"
    await refused("twin", "bare-vs-rev", REV, REV)  # a copy with no revision is not on the revision the settle read
    with pytest.raises(CopyFenceError):
        await w.p.copy_document_relationships("twin", "missing", fence=CopyFence(REV, REV))
    assert await _topics_of(w, "ok-copy") == [topic] and await _topics_of(w, "bare-copy") == [other]
    for refused in ("moved", "twin-moved", "bare-vs-rev"):
        assert await _topics_of(w, f"{refused}-copy") == [], f"{refused}: nothing written"


@pytest.mark.parametrize("who", ["twin", "copy"])
async def test_a_legacy_copy_whose_twin_or_own_revision_moves_while_it_settles_gets_nothing_and_stays_owed(
    w: World, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """The source is chosen for the copy's revision; before the edges are copied the twin (or the copy) moves to another revision.
    The copy must not take the newer edges, and must not settle."""
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastExtractionTimestamp=5, virtualRecordId=VRID, contentRev=REV)
    await _give_topic(w, "twin")
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    original = w.p.get_document
    moved: list[str] = []

    async def racing(key: str, collection: str, *args: Any, **kwargs: Any) -> Any:
        found = await original(key, collection, *args, **kwargs)
        if key == "twin" and collection == "records" and not moved:
            moved.append(key)
            assert await w.p.update_node(who, "records", {"contentRev": "rev-moved"})
        return found

    monkeypatch.setattr(w.p, "get_document", racing)
    await _Rig(w).sweep_pass()

    assert moved, "the race ran"
    assert await _topics_of(w, "copy") == [], "none of the twin's edges were written"
    if who == "twin":
        copy = await w.get("copy")
        assert copy["extractionStatus"] == "NOT_STARTED" and copy[MARKER["classify"]] is True


# ---- a re-index waits for the copy's commit; precedence among final siblings -----------------------------------------------------------


class _Tx:
    """The copy's transaction, with a hook after it has read both records (the statement the fence reads them with)."""

    def __init__(self, tx: Any, after_fence: Any) -> None:
        self._tx, self._after = tx, after_fence

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tx, name)

    async def fetch(self, sql: str, *args: Any) -> Any:
        rows = await self._tx.fetch(sql, *args)
        if "_fence */" in sql:
            await self._after()
        return rows


async def _copy_with_a_reindex_waiting(w: World, monkeypatch: pytest.MonkeyPatch, who: str, copy: Any) -> list[bool]:
    real_q = w.p._q
    blocked: list[bool] = []
    go = asyncio.Event()

    timed_out: list[bool] = []

    async def move() -> bool:  # created outside the copy's unit of work, released from inside it
        from app.core.db.errors import LockTimeout

        await go.wait()
        while True:
            try:
                return await w.p.update_node(who, "records", {"contentRev": "rev-2"})
            except LockTimeout:  # the re-index waited out its lock timeout behind the copy: blocked all the same, and it retries
                timed_out.append(True)

    mover = asyncio.create_task(move())

    async def after_fence() -> None:
        go.set()
        await asyncio.sleep(1.5)
        blocked.append(not mover.done() or bool(timed_out))

    async def q(fn: Any, transaction: Any, **kw: Any) -> Any:
        return await real_q(lambda tx: fn(_Tx(tx, after_fence)), transaction, **kw)

    monkeypatch.setattr(w.p, "_q", q)
    await copy()
    monkeypatch.undo()
    assert await mover
    return blocked


@pytest.mark.parametrize("who", ["twin", "copy"])
async def test_a_reindex_during_the_relationship_copy_waits_for_its_commit(w: World, monkeypatch: pytest.MonkeyPatch, who: str) -> None:
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastExtractionTimestamp=5, virtualRecordId=VRID, contentRev=REV)
    topic = await _give_topic(w, "twin")
    await w.owed("copy")

    async def copy() -> None:
        assert await w.p.copy_document_relationships("twin", "copy", fence=CopyFence(REV, REV)) is True

    assert await _copy_with_a_reindex_waiting(w, monkeypatch, who, copy) == [True], "the re-index did not wait for the copy's commit (no FOR SHARE)"
    assert await _topics_of(w, "copy") == [topic]
    assert (await w.get(who))["contentRev"] == "rev-2"


async def test_a_reindex_during_the_mention_copy_waits_for_its_commit(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastExtractionTimestamp=5, virtualRecordId=VRID, contentRev=REV)
    await w.owed("copy")

    async def copy() -> None:
        await w.p.copy_named_entity_mentions("twin", "copy", fence=CopyFence(REV, REV))

    assert await _copy_with_a_reindex_waiting(w, monkeypatch, "twin", copy) == [True], "the re-index did not wait for the mention copy's commit (no FOR SHARE)"


async def test_a_skipped_sibling_outranks_a_failed_one_whatever_the_key_order(w: World) -> None:
    base = {"indexingStatus": "COMPLETED", "virtualRecordId": VRID, "contentRev": REV}
    await w.record("a-skipped", **base, extractionStatus="SKIPPED", reason="password_protected")
    await w.record("b-failed", **base, extractionStatus="FAILED", reason="parse_error")
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    copy = await w.get("copy")
    assert (copy["extractionStatus"], copy.get("reason")) == ("SKIPPED", "password_protected")


async def test_a_sibling_finalised_for_want_of_a_source_does_not_hide_a_failed_one(w: World) -> None:
    base = {"indexingStatus": "COMPLETED", "virtualRecordId": VRID, "contentRev": REV}
    await w.record("a-nosrc", **base, extractionStatus="SKIPPED", reason="no_enrichment_source")
    await w.record("b-failed", **base, extractionStatus="FAILED", reason="parse_error")
    await w.owed("copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    copy = await w.get("copy")
    assert (copy["extractionStatus"], copy.get("reason")) == ("FAILED", ENRICHMENT_FAILED)


async def test_the_entities_legacy_settle_is_fenced_too(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The twin moves to another revision after the entities settle chose it: the copy gets none of its mentions and stays owed."""
    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastExtractionTimestamp=5, virtualRecordId=VRID, contentRev=REV)
    await w.p.create_named_entities_if_absent([{"id": "ent", "orgId": w.org, "kind": "org", "name": "Acme", "normKey": "acme", "aliases": ["Acme"],
                                                "normalizedAliases": ["acme"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1}])
    await w.p.batch_create_edges([{"from_collection": "records", "from_id": "twin", "to_collection": "namedEntities", "to_id": "ent", "orgId": w.org,
                                   "mentionCount": 1}], "mentionsEntity")
    await w.owed("copy", stages=("entities",), due=int(time.time() * 1000) - 10)
    real = w.p.get_document
    moved: list[int] = []

    async def racing(key: str, collection: str, *args: Any, **kwargs: Any) -> Any:
        found = await real(key, collection, *args, **kwargs)
        if key == "twin" and collection == "records" and not moved:
            moved.append(1)
            assert await w.p.update_node("twin", "records", {"contentRev": "rev-moved"})
        return found

    monkeypatch.setattr(w.p, "get_document", racing)
    await _Rig(w).sweep_pass()
    assert moved
    assert await w.p.get_named_entities_for_record("copy") == [], "none of the twin's mentions were written"
    assert (await w.get("copy"))[MARKER["entities"]] is True


# ---- a copy attached while the live schema could not take the owed markers ---------------------------------------------------------------


class _MemoryPlaces:
    def __init__(self) -> None:
        self.place: Any = None

    async def load(self, org_id: str) -> Any:
        from app.modules.pipeline.owed_repair import RepairPlace

        return self.place or RepairPlace()

    async def save(self, org_id: str, place: Any) -> None:
        self.place = place


async def test_a_copy_attached_in_the_upgrade_window_is_marked_owed_and_filled_once_the_schema_takes_the_markers(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.pipeline.owed_repair import repair_unmarked_copies
    from app.services.graph_db.interface.graph_db_provider import copy_enrichment_fields

    await w.record("twin", indexingStatus="COMPLETED", extractionStatus="QUEUED", virtualRecordId=VRID, contentRev=REV)
    shape = copy_enrichment_fields("COMPLETED", {"extractionStatus": "QUEUED", "contentRev": REV}, 1, entities_owed=True, owed_markers=False)
    await w.record("copy", indexingStatus="COMPLETED", contentRev=REV, virtualRecordId=VRID, hasIndexedCopy=True, **shape)
    places, rig = _MemoryPlaces(), _Rig(w)
    monkeypatch.setattr(w.p, "has_owed_copy_schema_gate", lambda: True)  # only ArangoDB can narrow; the mechanics are the same on every store

    first = await repair_unmarked_copies(w.p, w.org, places, entities_owed=False, now_ms=int(time.time() * 1000), seconds=20.0)
    assert first.marked == 1 and first.done
    marked = await w.get("copy")
    assert marked[MARKER["classify"]] is True and marked["extractionStatus"] == "NOT_STARTED" and marked["indexingStatus"] == "COMPLETED"
    await rig.sweep_pass()
    assert (await w.get("copy"))["extractionStatus"] == "NOT_STARTED", "the twin's classification has not ended: the copy waits"

    topic = await _give_topic(w, "twin")
    assert await w.p.update_node("twin", "records", {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5})
    await rig.sweep_pass()
    filled = await w.get("copy")
    assert (filled["extractionStatus"], filled["indexingStatus"]) == ("COMPLETED", "COMPLETED") and filled.get("lastExtractionTimestamp") and _no_marker(filled)
    assert await _topics_of(w, "copy") == [topic]
    again = await repair_unmarked_copies(w.p, w.org, places, entities_owed=False, now_ms=int(time.time() * 1000), seconds=20.0)
    assert (again.marked, again.done) == (0, True)


async def test_the_repair_leaves_records_with_no_enrichment_to_take_alone(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.pipeline.owed_repair import repair_unmarked_copies

    monkeypatch.setattr(w.p, "has_owed_copy_schema_gate", lambda: True)
    await w.record("lone", indexingStatus="COMPLETED", extractionStatus="COMPLETED", contentRev=REV, virtualRecordId=VRID)
    result = await repair_unmarked_copies(w.p, w.org, _MemoryPlaces(), entities_owed=True, now_ms=int(time.time() * 1000), seconds=20.0)
    assert result.marked == 0 and result.done
    lone = await w.get("lone")
    assert lone["extractionStatus"] == "COMPLETED" and _no_marker(lone)


async def test_an_unmarked_window_copy_is_not_taken_as_the_source_of_an_owed_copy(w: World) -> None:
    base = {"indexingStatus": "COMPLETED", "virtualRecordId": VRID, "contentRev": REV}
    await w.record("z-twin", **base, extractionStatus="COMPLETED", lastExtractionTimestamp=5)
    topic = await _give_topic(w, "z-twin")
    await w.record("a-window", **base, extractionStatus="COMPLETED", hasIndexedCopy=True)
    await w.owed("m-copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    copy = await w.get("m-copy")
    assert copy["extractionStatus"] == "COMPLETED" and _no_marker(copy)
    assert await _topics_of(w, "m-copy") == [topic], "the owed copy took the twin's edges"


async def test_a_copy_with_only_an_unmarked_window_copy_beside_it_has_no_source_and_is_ended_for_want_of_one(w: World) -> None:
    await w.record("a-window", indexingStatus="COMPLETED", extractionStatus="COMPLETED", virtualRecordId=VRID, contentRev=REV, hasIndexedCopy=True)
    await w.owed("m-copy", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    copy = await w.get("m-copy")
    assert (copy["extractionStatus"], copy.get("reason")) == ("SKIPPED", "no_enrichment_source")


async def test_an_old_release_copy_with_edges_is_a_source_when_its_original_is_gone(w: World) -> None:
    """A duplicate promoted by a release up to 1.3.0 is COMPLETED and unstamped but holds the edges the reconciler copied onto it."""
    await w.record("a-old", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastIndexTimestamp=1, isDirty=False, virtualRecordId=VRID, contentRev=REV)
    topic = await _give_topic(w, "a-old")
    await w.owed("m-new", due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    new = await w.get("m-new")
    assert (new["extractionStatus"], new.get("reason")) == ("COMPLETED", None) and _no_marker(new)
    assert await _topics_of(w, "m-new") == [topic]


async def test_an_old_release_copy_with_only_mentions_is_a_source_too(w: World) -> None:
    await w.record("a-old", indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastIndexTimestamp=1, virtualRecordId=VRID, contentRev=REV)
    await w.p.create_named_entities_if_absent([{"id": "ent", "orgId": w.org, "kind": "org", "name": "Acme", "normKey": "acme", "aliases": ["Acme"],
                                                "normalizedAliases": ["acme"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1}])
    await w.p.batch_create_edges([{"from_collection": "records", "from_id": "a-old", "to_collection": "namedEntities", "to_id": "ent", "orgId": w.org,
                                   "mentionCount": 1}], "mentionsEntity")
    await w.owed("m-new", stages=("entities",), due=int(time.time() * 1000) - 10)
    await _Rig(w).sweep_pass()
    new = await w.get("m-new")
    assert new["extractionStatus"] != "SKIPPED" and new.get(MARKER["entities"]) is None
    assert [row["name"] for row in await w.p.get_named_entities_for_record("m-new")] == ["Acme"]



# ---- the heal of copies a legacy settle finalised (reowe_finalised_copies) ----------------------------------------------------------------
_HEAL_TWIN = {"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5, "virtualRecordId": VRID, "contentRev": REV}
_HEAL_FINAL = {"indexingStatus": "COMPLETED", "extractionStatus": "SKIPPED", "reason": "no_enrichment_source", "virtualRecordId": VRID, "contentRev": REV}


async def test_the_heal_marks_finalised_copies_once_and_the_next_pass_gives_them_the_topic(w: World) -> None:
    await w.record("twin", **_HEAL_TWIN)
    topic = await _give_topic(w, "twin")
    await w.record("skip", **_HEAL_FINAL)
    await w.record("fail", **{**_HEAL_FINAL, "extractionStatus": "FAILED", "reason": None})
    rig = _Rig(w)
    assert await rig.enrichment.reowe_finalised_copies(w.org, VRID, REV) == 2
    assert await rig.enrichment.reowe_finalised_copies(w.org, VRID, REV) == 0
    for key in ("skip", "fail"):
        row = await w.get(key)
        assert row.get("classifyOwed") is True and row.get("reason") is None
    await rig.sweep_pass()
    for key in ("skip", "fail"):
        assert (await w.get(key))["extractionStatus"] == "COMPLETED" and await _topics_of(w, key) == [topic]


async def test_the_heal_cannot_reach_another_organisations_record(w: World, pg_db) -> None:
    """Row-level security: inside the bound organisation another one's record cannot even be written, and the group read filters the organisation."""
    import json

    import asyncpg

    other = "heal-other-" + w.org[:10]
    doc = {"_key": "foreign", "id": "foreign", "orgId": other, **_HEAL_FINAL}
    with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
        await pg_db.run(
            lambda tx: tx.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'records', 'foreign', $2::jsonb)", other, json.dumps(doc)),
            write=True,
        )
    await w.record("twin", **_HEAL_TWIN)
    assert await _Rig(w).enrichment.reowe_finalised_copies(w.org, VRID, REV) == 0


@pytest.mark.parametrize("variant", ["other_rev", "deleted", "mid_attach", "failed_kept_marker"])
async def test_the_heal_leaves_these_records_as_they_are(w: World, variant: str) -> None:
    await w.record("twin", **_HEAL_TWIN)
    fields = {
        "other_rev": {**_HEAL_FINAL, "contentRev": "rev-other"},
        "deleted": {**_HEAL_FINAL, "isDeleted": True},
        "mid_attach": {**_HEAL_FINAL, "indexingStatus": "IN_PROGRESS"},
        "failed_kept_marker": {**_HEAL_FINAL, "extractionStatus": "FAILED", "classifyOwed": True, "classifyOwedDueAt": 10**13},
    }[variant]
    await w.record("c", **fields)
    before = await w.get("c")
    assert await _Rig(w).enrichment.reowe_finalised_copies(w.org, VRID, REV) == 0
    after = await w.get("c")
    assert {k: (before.get(k), after.get(k)) for k in set(before) | set(after) if before.get(k) != after.get(k)} == {}


async def test_the_heal_does_not_overwrite_a_copy_that_changed_after_the_group_read(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.pipeline import followers as followers_mod

    await w.record("twin", **_HEAL_TWIN)
    await w.record("c", **_HEAL_FINAL)
    real = followers_mod.FollowerEnrichment.read_legacy_group

    async def changed_after_the_read(self: object, vrid: str) -> object:
        group = await real(self, vrid)  # type: ignore[arg-type]
        assert await w.p.update_node("c", "records", {"reason": "changed_meanwhile"})
        return group

    monkeypatch.setattr(followers_mod.FollowerEnrichment, "read_legacy_group", changed_after_the_read)
    assert await _Rig(w).enrichment.reowe_finalised_copies(w.org, VRID, REV) == 0
    row = await w.get("c")
    assert row["reason"] == "changed_meanwhile" and not row.get("classifyOwed")


# ---- owedSince leaves with the last marker ------------------------------------------------------------------------------
async def test_owed_since_leaves_with_the_last_marker_and_with_an_orphan_cleanup(w: World) -> None:
    await w.owed("both", owedSince=1)
    assert await w.p.settle_owed_copy("both", REV, "classify", {"extractionStatus": "COMPLETED"})
    assert (await w.get("both"))["owedSince"] == 1, "the entities marker is still owed"
    assert await w.p.settle_owed_copy("both", REV, "entities", {})
    assert "owedSince" not in await w.get("both")

    await w.owed("kept", stages=("classify",), owedSince=1)
    assert await w.p.settle_owed_copy("kept", REV, "classify", {"extractionStatus": "FAILED"}, keep_marker=True)
    assert (await w.get("kept"))["owedSince"] == 1, "a FAILED classification keeps its marker, so it still owes"

    await w.owed("orphan", status="QUEUED", owedSince=1)
    assert await w.p.remove_orphan_owed_markers("orphan", REV)
    assert "owedSince" not in await w.get("orphan")
