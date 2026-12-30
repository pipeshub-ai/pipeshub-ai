"""The keyset page of the waiting records (``get_waiting_record_page``) on each graph store: the walk is exact, shifts nothing when records
leave the status, costs a page whatever the store holds, and refuses to be mistaken for an empty store.

Runs in backend-matrix on both graph jobs (NEO4J_IT_URI, ARANGO_IT_URL): the ``world`` fixture here has those two stores, so each case id names the stores
of its leg. The PostgreSQL half is ``postgres/test_waiting_record_pages_pg.py``, which runs these same cases in pg-runtime (PG_CORE_URL). The scale cases read WAITING_PAGES_SMALL and WAITING_PAGES_LARGE (records in the store, default 20,000 and 200,000).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.waiting_pages_support import (  # noqa: F401  (world is a fixture)
    RECORDS,
    World,
    leaves_autovacuum_off,
    record_doc,
    world,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

PAGE_ROWS = 100      # the rows of the page the cost cases read
QUEUED = ProgressStatus.QUEUED.value
NOT_STARTED = ProgressStatus.NOT_STARTED.value
COMPLETED = ProgressStatus.COMPLETED.value


async def small_world(w: World) -> dict[str, Any]:
    """Two organisations sharing a connector id, several statuses, ids with equal prefixes and upper case."""
    c1, c2 = w.connector("c1"), w.connector("c2")
    names = ["a", "a1", "a10", "a2", "B", "b", "x%C3%A9", "x%C3%A91", "z" * 30, "0", "00", "9"]
    docs = []
    expected: dict[tuple[str, str, str], list[str]] = {}
    for i, name in enumerate(names):
        for org, connector in ((w.org, c1), (w.org, c2), (w.other_org, c1)):
            status = (QUEUED, NOT_STARTED, COMPLETED)[(i + len(connector)) % 3] if connector != c2 else QUEUED
            key = f"{name}-{connector}-{org}"
            docs.append(record_doc(key, org, connector, status))
            expected.setdefault((org, connector, status), []).append(key)
    await w.seed(docs)
    return {"c1": c1, "c2": c2, "expected": expected}


def by_store_order(w: World, keys: list[str]) -> list[str]:
    """The order each store returns keys in: byte order (all three compare keys byte by byte (ArangoDB keys are ASCII, so the non-ASCII case is a percent-encoded one))."""
    return sorted(keys, key=lambda k: k.encode("utf-8"))


@pytest.mark.parametrize("limit", [1, 2, 3, 7, 11, 12, 13, 24, 1000])
async def test_the_walk_returns_every_waiting_record_of_the_org_once_in_key_order_for_any_page_size(world: World, limit: int) -> None:  # noqa: F811
    s = await small_world(world)
    for (org, connector, status), keys in s["expected"].items():
        if status not in (QUEUED, NOT_STARTED):
            continue
        got = await world.walk(org, connector, status, limit)
        # ArangoDB sorts and compares keys by its collation, not by bytes: the order is the store's own, asked of the store.
        expected = by_store_order(world, keys)
        if world.store == "arango":
            expected = await world.provider.http_client.execute_aql(
                "FOR r IN @@c FILTER r.orgId == @o AND r.connectorId == @c AND r.indexingStatus == @s SORT r._key RETURN r._key",
                {"@c": CollectionNames.RECORDS.value, "o": org, "c": connector, "s": status})
        assert got == expected, (org, connector, status, limit)
        assert sorted(got) == sorted(keys) and len(got) == len(set(got)), (org, connector, status, limit)


async def test_a_page_is_never_longer_than_its_limit_and_the_last_is_short(world: World) -> None:  # noqa: F811
    s = await small_world(world)
    queued = s["expected"][(world.org, s["c2"], QUEUED)]
    page = await world.page(world.org, s["c2"], QUEUED, None, 5)
    assert len(page) == 5 and len(queued) == 12
    walked = await world.walk(world.org, s["c2"], QUEUED, 5)
    assert await world.page(world.org, s["c2"], QUEUED, walked[-1], 5) == []


async def test_another_orgs_records_of_the_same_connector_id_are_never_returned_and_are_counted_where_the_read_sees_them(world: World) -> None:  # noqa: F811
    s = await small_world(world)
    got = await world.walk(world.org, s["c1"], QUEUED, 4) + await world.walk(world.org, s["c1"], NOT_STARTED, 4)
    assert got
    assert all(k.endswith(world.org) for k in got)
    other = await world.walk(world.other_org, s["c1"], QUEUED, 4) + await world.walk(world.other_org, s["c1"], NOT_STARTED, 4)
    assert other and all(k.endswith(world.other_org) for k in other)
    # The rows of the other org on this connector are read by the connector's seek where the store's index does not lead with the org (Neo4j): they are
    # counted and not returned, and the cursor moves past them. ArangoDB's index leads with the org and PostgreSQL's partition is the org's: nothing foreign is seen.
    page = await world.page(world.org, s["c1"], QUEUED, None, 1000)
    mine = [d for d in page if d["_key"].endswith(world.org)]
    assert len(mine) == len(page)
    if world.store == "neo4j":
        assert page.foreign_org_rows >= 1 and page.rows_read == len(page) + page.foreign_org_rows
        assert page.last_key and page.last_key >= max(d["_key"] for d in page)
    else:
        assert page.foreign_org_rows == 0 and page.rows_read == len(page)
    # A walk of a connector that belongs to no org asks not to count (nor read) the other orgs' rows.
    with for_org(world.org, job="test"):
        unowned = await world.provider.get_waiting_record_page(world.org, s["c1"], QUEUED, None, 1000, count_foreign=False)
    assert unowned.foreign_org_rows == 0 and unowned.rows_read == len(unowned) == len(page)


async def test_a_status_that_is_not_waiting_is_refused_not_answered_empty(world: World) -> None:  # noqa: F811
    s = await small_world(world)
    for status in (COMPLETED, ProgressStatus.IN_PROGRESS.value, "queued", ""):
        with pytest.raises(ValueError):  # the message names the statuses
            await world.page(world.org, s["c1"], status, None, 5)


async def test_the_whole_document_comes_back_with_its_key(world: World) -> None:  # noqa: F811
    c = world.connector("c1")
    await world.seed([record_doc(world.key("only"), world.org, c, QUEUED, queuedAtTimestamp=123)])
    [doc] = await world.page(world.org, c, QUEUED, None, 10)
    assert doc["_key"] == world.key("only")
    assert doc["connectorId"] == c and doc["indexingStatus"] == QUEUED and doc["queuedAtTimestamp"] == 123 and doc["orgId"] == world.org


async def test_a_republish_claim_on_the_page_snapshot_applies_once_and_not_again_on_any_store(world: World) -> None:  # noqa: F811
    """The sweep's claim is ``update_node_fields_if_match`` on (indexingStatus, lastRepublishedAt, republishCount) as the page read them, absent fields
    as None: the first claim applies, a second sweep holding the same snapshot is refused, and a row that left its status is refused."""
    c = world.connector("c1")
    await world.seed([record_doc(world.key("claim"), world.org, c, QUEUED), record_doc(world.key("moved"), world.org, c, QUEUED)])
    key, moved = world.key("claim"), world.key("moved")
    snapshot = {"indexingStatus": QUEUED, "lastRepublishedAt": None, "republishCount": None}
    claim = {"lastRepublishedAt": 1234, "republishCount": 1}
    with for_org(world.org, job="test"):
        assert await world.provider.update_node_fields_if_match(key, RECORDS, claim, snapshot) is True
        assert await world.provider.update_node_fields_if_match(key, RECORDS, {"lastRepublishedAt": 5678, "republishCount": 2}, snapshot) is False
        doc = await world.provider.get_document(key, RECORDS)
        assert doc["lastRepublishedAt"] == 1234 and doc["republishCount"] == 1
        # The next scan reads the claimed values and claims against them.
        assert await world.provider.update_node_fields_if_match(key, RECORDS, {"republishCount": 2}, {"indexingStatus": QUEUED, "lastRepublishedAt": 1234, "republishCount": 1}) is True
        # A row a writer moved to another status since the page was read is refused.
        assert await world.provider.update_node(moved, RECORDS, {"indexingStatus": COMPLETED})
        assert await world.provider.update_node_fields_if_match(moved, RECORDS, claim, snapshot) is False


async def test_a_record_carries_the_two_flags_and_the_clear_removes_the_pending_one_on_any_store(world: World) -> None:  # noqa: F811
    """The fields are accepted by each store's schema (strict on ArangoDB and PostgreSQL), read back as written, and a ``None`` removes the pending flag."""
    store = world
    c = store.connector("flags")
    key = store.key("flagged")
    await store.seed([record_doc(key, store.org, c, "QUEUED")])
    with for_org(store.org, job="test"):
        assert await store.provider.update_node(key, RECORDS, {"deferralPending": True, "retryNotBefore": 5, "strandRepublish": True})
        doc = await store.provider.get_document(key, RECORDS)
        assert doc["deferralPending"] is True and doc["strandRepublish"] is True and doc["retryNotBefore"] == 5
        assert await store.provider.update_node_fields_if_match(key, RECORDS, {"deferralPending": None}, {"deferralPending": True})
        doc = await store.provider.get_document(key, RECORDS)
        assert not doc.get("deferralPending") and doc["retryNotBefore"] == 5 and doc["strandRepublish"] is True


async def test_every_provider_write_that_puts_a_record_in_line_sets_the_clock_the_sweep_ages_it_from(world: World) -> None:  # noqa: F811
    """The three status writers of the provider that move records to NOT_STARTED (a Force reindex's clear, a connector's reset, the move out of
    AUTO_INDEX_OFF) and the one to QUEUED stamp ``queuedAtTimestamp``: a waiting row without it is outside the due index of every store."""
    c = world.connector("clock")
    names = ["by-ids", "by-connector", "by-cas", "to-queued"]
    keys = {n: world.key(n) for n in names}
    await world.seed([
        record_doc(keys["by-ids"], world.org, c, COMPLETED),
        record_doc(keys["by-connector"], world.org, c, COMPLETED),
        record_doc(keys["by-cas"], world.org, c, ProgressStatus.AUTO_INDEX_OFF.value),
        record_doc(keys["to-queued"], world.org, c, ProgressStatus.AUTO_INDEX_OFF.value),
    ])
    before = int(time.time() * 1000) - 1
    p = world.provider
    with for_org(world.org, job="test"):
        await p.update_indexing_status_for_record_ids([keys["by-ids"]], NOT_STARTED)
        # the connector's reset takes the records not excluded; only the one record of the connector still COMPLETED is left for it to reach
        await p.reset_indexing_status_for_connector(c, NOT_STARTED, exclude_statuses=[ProgressStatus.AUTO_INDEX_OFF.value, NOT_STARTED])
        assert await p.compare_and_set_indexing_status([keys["by-cas"]], ProgressStatus.AUTO_INDEX_OFF.value, NOT_STARTED) == [keys["by-cas"]]
        assert await p.compare_and_set_indexing_status([keys["to-queued"]], ProgressStatus.AUTO_INDEX_OFF.value, QUEUED) == [keys["to-queued"]]
        for name, want in (("by-ids", NOT_STARTED), ("by-connector", NOT_STARTED), ("by-cas", NOT_STARTED), ("to-queued", QUEUED)):
            doc = await p.get_document(keys[name], RECORDS)
            assert doc["indexingStatus"] == want, name
            assert isinstance(doc.get("queuedAtTimestamp"), (int, float)) and doc["queuedAtTimestamp"] >= before, (name, doc.get("queuedAtTimestamp"))


async def _entering(p, org: str, writer: str, key: str, c: str, status: str) -> None:
    """One provider write of ``status`` on the record ``key`` of connector ``c``, by the entry point ``writer`` names."""
    if writer == "update_node":
        assert await p.update_node(key, RECORDS, {"indexingStatus": status})
    elif writer == "batch_update_nodes":
        assert await p.batch_update_nodes([{"id": key, "indexingStatus": status}], RECORDS)
    elif writer == "batch_upsert_nodes":
        assert await p.batch_upsert_nodes([{**record_doc(key, org, c, status), "_key": key}], RECORDS)
    elif writer == "update_node_fields_if_match":
        assert await p.update_node_fields_if_match(key, RECORDS, {"indexingStatus": status}, {"orgId": org})
    elif writer == "update_nodes_fields_if_match":
        assert await p.update_nodes_fields_if_match(RECORDS, [(key, {"indexingStatus": status}, {"orgId": org})]) == [key]
    elif writer == "update_node_if_match":
        assert await p.update_node_if_match(key, RECORDS, {**record_doc(key, org, c, status), "contentRev": "rev1"}, "orgId", org)
    elif writer == "update_node_fields_if":
        from app.services.graph_db.conditions import Cond

        assert await p.update_node_fields_if(key, RECORDS, {"indexingStatus": status}, [Cond("orgId", "eq", org)])
    elif writer == "compare_and_set_record_fields":
        assert await p.compare_and_set_record_fields([key], "rev1", {"indexingStatus": status}) == [key]
    elif writer == "update_record_fields_for_ids":
        assert await p.update_record_fields_for_ids([key], {"indexingStatus": status}) == 1
    elif writer == "update_indexing_status_for_record_ids":
        await p.update_indexing_status_for_record_ids([key], status)
    elif writer == "compare_and_set_indexing_status":
        current = (await p.get_document(key, RECORDS))["indexingStatus"]
        assert await p.compare_and_set_indexing_status([key], current, status) == [key]
    elif writer == "reset_indexing_status_for_connector":
        await p.reset_indexing_status_for_connector(c, status)
    elif writer == "write_attempt_start":
        assert status == ProgressStatus.IN_PROGRESS.value
        assert await p.write_attempt_start(key, {"indexingStatus": status})
    else:
        raise AssertionError(writer)


# Every provider entry point that can write a record's status. The sweep's due index holds a record only while it carries the waiting marker, so each
# must set it when the status written is a waiting one and remove it for any other: a record that waits without the marker is never found by the due seek.
MARKER_WRITERS = [
    "update_node", "batch_update_nodes", "batch_upsert_nodes", "update_node_fields_if_match", "update_nodes_fields_if_match",
    "update_record_fields_for_ids", "update_indexing_status_for_record_ids", "compare_and_set_indexing_status", "reset_indexing_status_for_connector",
    "update_node_if_match", "update_node_fields_if", "compare_and_set_record_fields",
]


@pytest.mark.parametrize("writer", MARKER_WRITERS)
async def test_a_status_write_keeps_the_waiting_marker_exactly_while_the_record_waits(world: World, writer: str) -> None:  # noqa: F811
    c = world.connector("marker")
    key = world.key("marked")
    await world.seed([record_doc(key, world.org, c, COMPLETED, contentRev="rev1")])
    p = world.provider
    with for_org(world.org, job="test"):
        assert await world.waiting_marked(key) in (False, None)
        await _entering(p, world.org, writer, key, c, QUEUED)
        assert await world.waiting_marked(key) in (True, None), f"{writer}: QUEUED set no marker"
        await _entering(p, world.org, writer, key, c, COMPLETED) if writer != "reset_indexing_status_for_connector" else await p.update_node(key, RECORDS, {"indexingStatus": COMPLETED})
        assert await world.waiting_marked(key) in (False, None), f"{writer}: COMPLETED left the marker"
        await _entering(p, world.org, writer, key, c, NOT_STARTED)
        assert await world.waiting_marked(key) in (True, None), f"{writer}: NOT_STARTED set no marker"


async def test_a_record_taken_for_an_attempt_leaves_the_waiting_marker(world: World) -> None:  # noqa: F811
    c = world.connector("marker")
    key = world.key("attempt")
    await world.seed([record_doc(key, world.org, c, QUEUED)])
    with for_org(world.org, job="test"):
        await world.provider.update_node(key, RECORDS, {"indexingStatus": QUEUED})            # marks a record seeded without the write path
        assert await world.waiting_marked(key) in (True, None)
        await _entering(world.provider, world.org, "write_attempt_start", key, c, ProgressStatus.IN_PROGRESS.value)
        assert await world.waiting_marked(key) in (False, None)


async def test_a_record_restored_from_the_trash_into_a_waiting_status_carries_the_waiting_marker(world: World) -> None:  # noqa: F811
    c = world.connector("restore")
    key = world.key("restored")
    await world.seed([record_doc(key, world.org, c, COMPLETED, isDeleted=True, deleteBatchId="b1")])
    with for_org(world.org, job="test"):
        assert await world.waiting_marked(key) in (False, None)
        restored = await world.provider.restore_records(
            [{"id": key, "set": {"indexingStatus": NOT_STARTED, "queuedAtTimestamp": int(time.time() * 1000)}}], "b1", connector_id=c
        )
        assert restored == [key]
        assert await world.waiting_marked(key) in (True, None)


async def test_a_queued_duplicate_promoted_with_its_twin_leaves_the_waiting_marker(world: World) -> None:  # noqa: F811
    c = world.connector("dup")
    ref, dup = world.key("ref"), world.key("dup")
    await world.seed([
        record_doc(ref, world.org, c, COMPLETED, md5Checksum="md5-dup", virtualRecordId="vr-dup"),
        record_doc(dup, world.org, c, QUEUED, md5Checksum="md5-dup"),
    ])
    with for_org(world.org, job="test"):
        await world.provider.update_node(dup, RECORDS, {"indexingStatus": QUEUED})        # a record queued through the write path carries the marker
        assert await world.waiting_marked(dup) in (True, None)
        promoted = await world.provider.update_queued_duplicates_status(ref, COMPLETED, "vr-dup", run_md5="md5-dup")
        assert promoted == 1, "the duplicate was not found: the case does not exercise the promotion"
        assert (await world.provider.get_document(dup, RECORDS))["indexingStatus"] == COMPLETED
        assert await world.waiting_marked(dup) in (False, None), "the promoted copy kept the waiting marker"


async def test_a_record_created_if_absent_in_a_waiting_status_carries_the_waiting_marker(world: World) -> None:  # noqa: F811
    c = world.connector("cina")
    key = world.key("created")
    with for_org(world.org, job="test"):
        assert await world.provider.create_node_if_absent(key, RECORDS, {**record_doc(key, world.org, c, QUEUED), "_key": key})
        assert await world.waiting_marked(key) in (True, None)


async def _walk_split(w: World, kind: str, status: str, connector: str | None, bound: float, limit: int) -> list[str]:
    keys: list[str] = []
    cursor = None
    with for_org(w.org, job="test"):
        while True:
            page = await w.provider.get_waiting_split_page(w.org, kind, status, connector, bound, cursor, limit)
            keys += [d["_key"] for d in page]
            if page.rows_read < limit or not page.last_key:
                return keys
            cursor = (page.last_clock or 0, page.last_key)


async def test_the_three_split_seeks_return_what_their_reference_does_in_order_for_any_page_size(world: World) -> None:  # noqa: F811
    """The seeks read the marker, the clock and the flags that the providers keep; the reference (tests/support/waiting_split_reference.py) reads the same facts
    from the records. Each page size walks every page, so a cursor that repeats or skips a row at a clock tie shows."""
    from tests.support.waiting_split_reference import split_page

    c1, c2 = world.connector("sa"), world.connector("sb")
    now = int(time.time() * 1000)
    rows: list[dict] = []

    def add(name: str, connector: str, status: str, **extra: object) -> None:
        rows.append(record_doc(world.key(name), world.org, connector, status, **extra))

    for i in range(7):
        add(f"tie{i}", c1, QUEUED, queuedAtTimestamp=now - 5000)                 # equal clocks: the id breaks the tie
    for i in range(5):
        add(f"old{i}", c1, QUEUED, queuedAtTimestamp=now - 9000 - i)
    add("young", c1, QUEUED, queuedAtTimestamp=now + 5000)                       # past the bound
    add("ns", c1, NOT_STARTED, queuedAtTimestamp=now - 7000)
    add("other-connector", c2, QUEUED, queuedAtTimestamp=now - 7000)
    if world.store != "arango":                                                   # its schema refuses a text clock; Neo4j and PostgreSQL still hold them
        add("text-clock", c1, QUEUED, queuedAtTimestamp="123")                   # a legacy clock: in none of the due seeks
    add("no-clock", c1, QUEUED)
    add("done", c1, COMPLETED, queuedAtTimestamp=now - 7000, deferralPending=True, retryNotBefore=now - 10, strandRepublish=True)    # not waiting: in no seek
    for i in range(4):
        add(f"wait{i}", c1, QUEUED, queuedAtTimestamp=now - 8000, deferralPending=True, retryNotBefore=now - 100 - (i % 2))        # ends tie at i%2
    add("wait-later", c2, QUEUED, queuedAtTimestamp=now - 8000, deferralPending=True, retryNotBefore=now + 600_000)
    add("spent", c1, QUEUED, queuedAtTimestamp=now - 8000, retryNotBefore=now - 100)                                              # no flag
    for i in range(5):
        add(f"up{i}", c1, NOT_STARTED, strandRepublish=True)
    add("up-other", c2, NOT_STARTED, strandRepublish=True)
    await world.seed(rows)
    with for_org(world.org, job="test"):              # the markers come from the provider's own write path, as they do in service
        for row in rows:
            # A write that queues a record carries its queue time (the run rule stamps it), and the marker's clock is that time. A row without a numeric one
            # is a legacy row: unmarked, in none of the due seeks.
            clock = row.get("queuedAtTimestamp")
            if row["indexingStatus"] in (QUEUED, NOT_STARTED) and isinstance(clock, (int, float)):
                assert await world.provider.update_node(row["id"], RECORDS, {"indexingStatus": row["indexingStatus"], "queuedAtTimestamp": clock})
    docs = [{**{k: v for k, v in r.items() if k != "id"}, "_key": r["id"]} for r in rows]
    for kind, connector, status in (("due", c1, QUEUED), ("due", c1, NOT_STARTED), ("due", c2, QUEUED), ("deferral", None, QUEUED), ("upload", c1, NOT_STARTED), ("upload", c2, NOT_STARTED)):
        want = [d["_key"] for d in split_page(docs, world.org, kind, status, connector, float(now), None, 1000)]
        assert want, f"{kind} {connector} {status}: the world has none, the case would pass for any seek"
        for limit in (1, 3, 4, 1000):
            got = await _walk_split(world, kind, status, connector, float(now), limit)
            assert got == want, (kind, connector, status, limit, got, want)


async def test_the_backfill_marks_legacy_waiting_rows_so_the_due_seek_finds_them_and_leaves_other_rows_alone(world: World) -> None:  # noqa: F811
    from app.modules.indexing.waiting_backfill import (
        BackfillState,
        backfill_waiting_markers,
    )

    c = world.connector("legacy")
    now = int(time.time() * 1000)
    old = now - 7_200_000
    legacy = {"unmarked": {"queuedAtTimestamp": old}, "no-clock": {"updatedAtTimestamp": old - 5}}
    if world.store != "arango":                     # its schema refuses a text clock
        legacy["text-clock"] = {"queuedAtTimestamp": str(old - 9)}
    rows = [record_doc(world.key(k), world.org, c, QUEUED, **v) for k, v in legacy.items()]
    rows.append(record_doc(world.key("done"), world.org, c, COMPLETED, queuedAtTimestamp=old))
    await world.seed(rows)
    with for_org(world.org, job="test"):
        before = await _walk_split(world, "due", QUEUED, c, float(now), 100)
        assert world.store == "postgres" and len(before) >= 1 or before == [], "legacy rows are in the due seek before the backfill"
        state = BackfillState()
        while not state.cycle_done([c]):
            await backfill_waiting_markers(world.provider, __import__("logging").getLogger("bf"), world.org, [c], state, page_size=2, max_pages=3, now_ms=now)
        after = await _walk_split(world, "due", QUEUED, c, float(now), 100)
        assert sorted(after) == sorted(world.key(k) for k in legacy), after
        for k in legacy:
            assert await world.waiting_marked(world.key(k)) in (True, None)
        done = await world.provider.get_document(world.key("done"), RECORDS)
        assert done["indexingStatus"] == COMPLETED and await world.waiting_marked(world.key("done")) in (False, None)
        doc = await world.provider.get_document(world.key("no-clock"), RECORDS)
        assert doc["queuedAtTimestamp"] == old - 5          # from its updatedAt


async def test_the_backfill_keeps_a_pending_rate_limit_wait_due_on_every_store(world: World) -> None:  # noqa: F811
    """A record an earlier release queued with a wait pending has no deferralPending, or has no queue time and an update time after the end of the wait. The backfill
    sets the flag and holds the repaired clock below the end of the wait, so the deferral seek finds the record and the rule still reads its wait as due."""
    from app.modules.indexing.rate_limit_deferral import deferral_due
    from app.modules.indexing.waiting_backfill import (
        BackfillState,
        backfill_waiting_markers,
    )

    c = world.connector("wait")
    now = int(time.time() * 1000)
    ended = now - 1000
    rows = [
        record_doc(world.key("flagless"), world.org, c, QUEUED, queuedAtTimestamp=ended - 7_200_000, retryNotBefore=ended),
        record_doc(world.key("noclock"), world.org, c, QUEUED, retryNotBefore=ended, updatedAtTimestamp=now - 100),
    ]
    await world.seed(rows)
    with for_org(world.org, job="test"):
        assert await _walk_split(world, "deferral", QUEUED, None, float(now), 100) == []
        state = BackfillState()
        while not state.cycle_done([c]):
            await backfill_waiting_markers(world.provider, __import__("logging").getLogger("bf"), world.org, [c], state, page_size=5, max_pages=3, now_ms=now)
        assert sorted(await _walk_split(world, "deferral", QUEUED, None, float(now), 100)) == sorted([world.key("flagless"), world.key("noclock")])
        for name in ("flagless", "noclock"):
            doc = await world.provider.get_document(world.key(name), RECORDS)
            assert doc["deferralPending"] is True and deferral_due(doc, now) is True, (name, doc.get("queuedAtTimestamp"), doc.get("retryNotBefore"))


async def test_a_connector_saving_a_waiting_record_again_does_not_move_its_due_time(world: World) -> None:  # noqa: F811
    """A save of a record in the status it already has carries no queue time. The due seek must still find it at its original queue time (on ArangoDB the seek reads
    the marker, which a save must not move to the time of the save): otherwise a lost record of a connector that syncs more often than the age cutoff is never due."""
    c = world.connector("resave")
    key = world.key("resaved")
    t0 = int(time.time() * 1000) - 7_200_000
    await world.seed([record_doc(key, world.org, c, QUEUED)])
    with for_org(world.org, job="test"):
        assert await world.provider.update_node(key, RECORDS, {"indexingStatus": QUEUED, "queuedAtTimestamp": t0})
        assert await _walk_split(world, "due", QUEUED, c, float(t0 + 1), 100) == [key]
        for _ in range(2):                                   # the connector's sync saves the unchanged record: status, no queue time
            assert await world.provider.batch_upsert_nodes([{**record_doc(key, world.org, c, QUEUED), "_key": key, "recordName": "renamed"}], RECORDS)
        doc = await world.provider.get_document(key, RECORDS)
        assert doc["queuedAtTimestamp"] == t0 and doc["recordName"] == "renamed"
        assert await _walk_split(world, "due", QUEUED, c, float(t0 + 1), 100) == [key], "the save moved the record's due time"


async def test_a_walk_whose_page_ends_on_a_row_at_the_bound_still_reads_the_rest_of_that_clock_on_every_store(world: World) -> None:  # noqa: F811
    """Three due rows share the bound's clock, the page holds two: the second page starts at a cursor whose clock is the bound, so nothing lies after it within the bound. On ArangoDB
    that empty range made the optimizer drop the index and the forced hint fail, which ended the walk with the third row unread until the next pass."""
    c = world.connector("atbound")
    bound = int(time.time() * 1000) - 3_600_000
    rows = [record_doc(world.key(f"b{i}"), world.org, c, QUEUED, queuedAtTimestamp=bound - 5) for i in range(1)]
    rows += [record_doc(world.key(f"t{i}"), world.org, c, QUEUED, queuedAtTimestamp=bound) for i in range(3)]
    rows += [record_doc(world.key("late"), world.org, c, QUEUED, queuedAtTimestamp=bound + 1)]
    await world.seed(rows)
    with for_org(world.org, job="test"):
        for r in rows:
            assert await world.provider.update_node(r["id"], RECORDS, {"indexingStatus": QUEUED, "queuedAtTimestamp": r["queuedAtTimestamp"]})
    want = [world.key("b0"), *sorted(world.key(f"t{i}") for i in range(3))]
    for limit in (1, 2, 3):
        assert await _walk_split(world, "due", QUEUED, c, float(bound), limit) == want, limit


async def test_many_due_rows_of_one_clock_are_walked_once_each_and_a_deep_page_costs_a_page(world: World) -> None:  # noqa: F811
    """Three thousand due rows share one queue time (a bulk import). Every store returns each once, in order; on Neo4j a page deep into the tie costs what the first does:
    the cursor starts the seek at (clock, id), so the rows already consumed are not read again and discarded."""
    c = world.connector("ties")
    bound = int(time.time() * 1000) - 3_600_000
    clock = bound - 1_000
    keys = [world.key(f"t{i:05d}") for i in range(3000)]
    await world.seed([record_doc(k, world.org, c, QUEUED, queuedAtTimestamp=clock) for k in keys])
    if world.store != "postgres":
        # The due index is keyed on a marker (the RecordWaiting label, the waitingMarker flag) which the provider's own write path sets (a raw seed does not).
        with for_org(world.org, job="test"):
            assert await world.provider.mark_waiting_records(world.org, [(k, float(clock)) for k in keys]) == len(keys)
    assert await _walk_split(world, "due", QUEUED, c, float(bound), 100) == sorted(keys)
    if world.store != "neo4j":
        return
    from app.services.graph_db.neo4j.neo4j_provider import waiting_split_query

    async def hits(after: str) -> int:
        n, _ops = await neo4j_profile(
            world, waiting_split_query("due", hinted=True, branch="at_clock"),
            connector_id=c, status=QUEUED, bound=float(bound), clock=float(clock), after=after, org_id=world.org, limit=100,
        )
        return n

    first, deep = await hits(""), await hits(keys[2850])
    assert deep <= first * 1.5 + 50, f"a page 2,850 rows into the tie read {deep} db hits, the first page {first}"
    # Also an absolute bound: a read that costs the whole tie on every page would pass the comparison (the first page would cost as much).
    assert max(first, deep) <= 12 * 100 + 100, f"a due page read {first} / {deep} db hits for 100 rows"

    # The same for the deferral seek: three thousand rate-limit waits that end at one time.
    ends = bound - 2_000
    wait_keys = [world.key(f"w{i:05d}") for i in range(3000)]
    await world.seed([record_doc(k, world.org, c, QUEUED, queuedAtTimestamp=clock, retryNotBefore=ends, deferralPending=True) for k in wait_keys])
    assert sorted(await _walk_split(world, "deferral", QUEUED, None, float(bound), 100)) == sorted(wait_keys)

    async def deferral_hits(after: str) -> int:
        n, _ops = await neo4j_profile(
            world, waiting_split_query("deferral", hinted=True, branch="at_clock"),
            status=QUEUED, bound=float(bound), clock=float(ends), after=after, org_id=world.org, limit=100,
        )
        return n

    first_d, deep_d = await deferral_hits(""), await deferral_hits(sorted(wait_keys)[2850])
    assert deep_d <= first_d * 1.5 + 50, f"a deferral page 2,850 rows into the tie read {deep_d} db hits, the first page {first_d}"
    assert max(first_d, deep_d) <= 12 * 100 + 100, f"a deferral page read {first_d} / {deep_d} db hits for 100 rows"


async def test_records_that_leave_the_status_during_a_walk_shift_nothing(world: World) -> None:  # noqa: F811
    """A consumer picks records up while the sweep walks. Every record that stays is returned exactly once, wherever the departures are
    (before the cursor, at it, after it). The offset walk this replaces skipped the record after each one that left behind it."""
    c = world.connector("c1")
    keys = [world.key(f"r{i:03d}") for i in range(60)]
    await world.seed([record_doc(k, world.org, c, QUEUED) for k in keys])
    leaving = {keys[2], keys[3], keys[9], keys[10], keys[11], keys[40], keys[41], keys[59]}

    changed: set[str] = set()

    async def move_out(page_number: int, so_far: list[str]) -> None:
        if page_number == 1:
            changed.update([k for k in leaving if k in so_far] + [keys[40], keys[41]])
            await world.set_status(world.org, sorted(changed), COMPLETED)

    got = await world.walk(world.org, c, QUEUED, 10, between=move_out)
    assert changed, "the departures ran"
    staying = [k for k in keys if k not in changed]      # every record that was not moved is still waiting, wherever it is
    assert sorted(set(got)) == sorted(got), "a record was returned twice"
    assert set(staying) <= set(got), f"lost: {sorted(set(staying) - set(got))}"
    assert not ({keys[40], keys[41]} & set(got)), "a record that left before the cursor reached it was returned"


async def test_the_offset_walk_loses_a_record_per_departure_which_is_why_the_sweep_does_not_use_one(world: World) -> None:  # noqa: F811
    """Negative control, on main's read: get_documents_paginated with skip. The same departures lose records there."""
    c = world.connector("c1")
    keys = [world.key(f"r{i:03d}") for i in range(40)]
    await world.seed([record_doc(k, world.org, c, QUEUED) for k in keys])
    seen: list[str] = []
    offset = 0
    with for_org(world.org, job="test"):
        first = await world.provider.get_documents_paginated(RECORDS, skip=offset, limit=10, filters={"indexingStatus": QUEUED, "orgId": world.org}, sort_field="_key")
    seen += [d["_key"] for d in first]
    await world.set_status(world.org, [d["_key"] for d in first[:5]], COMPLETED)   # five already-read records are picked up
    offset = len(first)
    while True:
        with for_org(world.org, job="test"):
            page = await world.provider.get_documents_paginated(RECORDS, skip=offset, limit=10, filters={"indexingStatus": QUEUED, "orgId": world.org}, sort_field="_key")
        seen += [d["_key"] for d in page]
        if len(page) < 10:
            break
        offset += len(page)
    still_waiting = {d for d in keys if d not in {x["_key"] for x in first[:5]}}
    assert still_waiting - set(seen), "the offset walk was expected to lose records here"


async def test_a_read_that_fails_raises_and_is_not_an_empty_page(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    c = world.connector("c1")
    if world.store == "neo4j":
        monkeypatch.setattr(world.provider.client, "execute_query", _boom)
    elif world.store == "arango":
        monkeypatch.setattr(world.provider.http_client, "execute_aql", _boom)
    else:
        monkeypatch.setattr(world.provider, "_q", _boom)
    with pytest.raises(GraphQueryError):
        await world.page(world.org, c, QUEUED, None, 5)


async def _boom(*_args: object, **_kwargs: object) -> None:
    raise ConnectionError("the store is down")


# ---- the plan: no sort, the index named for the page, whatever the store holds ---------------------------------------------------


async def neo4j_profile(w: World, query: str, **params: Any) -> tuple[int, list[str]]:  # noqa: ANN401
    """Db hits and operator names of a statement, read from PROFILE with the provider's own driver."""
    assert isinstance(w.provider, Neo4jProvider)
    driver = w.provider.client.driver
    async with driver.session(database=w.provider.client.database) as session:
        result = await session.run("PROFILE " + query, params)
        summary = await result.consume()

    def walk(p: dict[str, Any]) -> tuple[int, list[str]]:
        hits, ops = int(p.get("dbHits") or 0), [str(p["operatorType"]).split("@")[0]]
        for child in p.get("children", []):
            h, o = walk(child)
            hits, ops = hits + h, ops + o
        return hits, ops

    if os.environ.get('PROFILE_DUMP'):
        print(summary.profile['args'].get('string-representation'))
    return walk(summary.profile)


def waiting_page_plan_ok(ops: list[str]) -> bool:
    return not any(o in ("Sort", "Top", "PartialTop", "Skip", "NodeByLabelScan") for o in ops) and "NodeIndexSeek" in ops


# ANALYZE (PostgreSQL) changes the statistics every concurrent statement plans by: the case runs alone, as the folder's other plan gates do.
@pytest.mark.pg_table_lock
async def test_the_plan_reads_the_connectors_index_in_order_without_sorting(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    c = world.connector("c1")
    await world.seed([record_doc(world.key(f"r{i:03d}"), world.org, c, QUEUED) for i in range(300)]
                     + [record_doc(world.key(f"o{i:03d}"), world.other_org, c, QUEUED) for i in range(300)]
                     + [record_doc(world.key(f"d{i:03d}"), world.org, world.connector("c2"), COMPLETED) for i in range(300)])
    if world.store == "neo4j":
        from app.services.graph_db.neo4j import neo4j_provider as m

        query = m.waiting_record_page_query(m._WAITING_PAGE_HINT)
        hits, ops = await neo4j_profile(world, query, connector_id=c, status=QUEUED, after="", org_id=world.org, limit=100)
        assert waiting_page_plan_ok(ops), ops
    elif world.store == "arango":
        # The statement the provider sends, as it sends it (captured at the client), explained: not a copy of its text.
        client = world.provider.http_client
        session = await client._get_session()
        sent: list[tuple[str, dict[str, Any]]] = []
        real = client.execute_aql

        async def spy(query: str, bind_vars: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            sent.append((query, dict(bind_vars or {})))
            return await real(query, bind_vars, *args, **kwargs)

        monkeypatch.setattr(client, "execute_aql", spy)
        await world.page(world.org, c, QUEUED, "", 100)
        query, bind = sent[-1]
        assert "forceIndexHint" in query and bind.get("index"), "the provider forces the index it was written for"
        async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": query, "bindVars": bind}) as resp:
            plan = (await resp.json())["plan"]["nodes"]
        kinds = [n["type"] for n in plan]
        assert "IndexNode" in kinds and "SortNode" not in kinds, kinds
    else:
        # The function's own statement is planned inside it, with the bound org as a constant: read what it used, not a copy of its text. The scans of
        # the partial index (its partitions' indexes) counted within the transaction that calls the function tell whether the page was served from it.
        # (On a few hundred rows the planner's own cost choice is a scan: the world needs the size at which an index is the plan.)
        await world.seed([record_doc(world.key(f"f{i:06d}"), world.org, world.connector(f"c{i % 7}"), COMPLETED) for i in range(30_000)])
        async with leaves_autovacuum_off(world):          # as the owner: the connectors login's ANALYZE is refused; autovacuum comes back on leaving

            async def served_by_the_partial_index(tx: Any) -> int:  # noqa: ANN401
                await tx.fetch("SELECT node_id FROM graph.records_waiting_page($1, 'QUEUED', '', 100)", c)
                rows = await tx.fetch("SELECT coalesce(sum(pg_stat_get_xact_numscans(oid)), 0)::bigint AS n FROM pg_class WHERE relkind = 'i' AND relname LIKE '%nodes_record_waiting'")
                return int(rows[0]["n"])

            with for_org(world.org, job="test"):
                assert await world.provider._q(served_by_the_partial_index, None) >= 1, "the page was not served from the partial index of the waiting records"
            buffers = await postgres_buffers(world, c, None)
            assert buffers < 1500, f"a page of 100 rows read {buffers} buffers"


async def explained_buffers(tx: Any, connector: str, after: str | None) -> int:  # noqa: ANN401
    """Shared buffers (hit + read) of one call of the vetted function in ``tx``, as EXPLAIN (ANALYZE, BUFFERS) measures them at the call."""
    rows = await tx.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT node_id, doc FROM graph.records_waiting_page($1, 'QUEUED', $2, 100)",
                          connector, after or "")
    plan = rows[0][0]
    plan = json.loads(plan) if isinstance(plan, str) else plan
    root = plan[0]["Plan"]
    return int(root.get("Shared Hit Blocks", 0)) + int(root.get("Shared Read Blocks", 0))


async def postgres_buffers(world: World, connector: str, after: str | None, calls: int = 3) -> int:  # noqa: F811 - the parameter is the fixture's value
    """The least of ``calls`` calls of the vetted function after one that warms the session, all made in the one connection. A session's first call
    on the partitioned table also reads its catalog entries (about 2,400 buffers with two partitions, 3,700 with four hundred, whatever the
    statement), so calls spread over the pool's connections would measure that load and not the page."""
    # Imported here, so that the other stores' jobs need not import that store.
    from app.services.graph_db.postgres.records import WAITING_READ_PLAN

    async def measure(tx: Any) -> list[int]:  # noqa: ANN401
        await tx.execute(WAITING_READ_PLAN)      # the provider's own call path
        return [await explained_buffers(tx, connector, after) for _ in range(calls + 1)][1:]

    with for_org(world.org, job="test"):
        return min(await world.provider._q(measure, None))


async def postgres_plan_report(world: World, connector: str, after: str) -> str:  # noqa: F811
    """What a failed bound needs to be read from the log alone: the server, the number of partitions of graph.nodes, the statistics of this org's
    partition, and the plan (with buffers) of the statement the function runs, as the function binds it."""
    for value in (world.org, connector, after):
        assert re.fullmatch(r"[\w.-]+", value), value          # the ids the test made: safe to write into the statement shown
    inner = (f"EXPLAIN (ANALYZE, BUFFERS, SETTINGS) SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = '{world.org}' AND n.coll = 'records' "
             f"AND n.doc->>'indexingStatus' = 'QUEUED' AND n.doc->>'connectorId' = '{connector}' AND n.id COLLATE ucs_basic > '{after}' COLLATE ucs_basic "
             "ORDER BY n.doc->>'indexingStatus', n.doc->>'connectorId', n.id COLLATE ucs_basic LIMIT 100")

    async def collect(tx: Any) -> list[str]:  # noqa: ANN401
        lines = [f"server {(await tx.fetch('SHOW server_version'))[0][0]}",
                 f"partitions of graph.nodes {(await tx.fetch('SELECT count(*) FROM pg_inherits WHERE inhparent = $1::regclass', 'graph.nodes'))[0][0]}"]
        stats = await tx.fetch("SELECT c.relname, c.reltuples, c.relpages, s.n_live_tup, s.last_analyze, s.last_autoanalyze FROM pg_class c "
                               "LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid WHERE c.oid = (SELECT tableoid FROM graph.nodes WHERE org_id = $1 LIMIT 1)", world.org)
        lines += [f"partition {dict(r)}" for r in stats]
        lines += [r[0] for r in await tx.fetch(inner)]
        return lines

    with for_org(world.org, job="test"):
        try:
            return "\n".join(await world.provider._q(collect, None))
        except Exception as exc:  # the report must not hide the failure it explains
            return f"(plan report failed: {type(exc).__name__}: {exc})"


@pytest.mark.pg_table_lock
async def test_a_page_costs_the_same_in_a_store_ten_times_as_large(world: World) -> None:  # noqa: F811
    """Db hits (Neo4j) or buffers read (PostgreSQL) of one page, with the waiting set fixed and the rest of the store grown tenfold. Main's page grew
    with the store (Neo4j: 1.9M hits per page at a million records)."""
    small, large = int(os.environ.get("WAITING_PAGES_SMALL", "20000")), int(os.environ.get("WAITING_PAGES_LARGE", "200000"))
    c = world.connector("c1")
    waiting = [record_doc(world.key(f"w{i:05d}"), world.org, c, QUEUED) for i in range(2000)]

    def filler(n: int, offset: int) -> list[dict[str, Any]]:
        return [record_doc(world.key(f"f{offset + i:07d}"), world.org if i % 2 else world.other_org, world.connector(f"c{i % 20}"), COMPLETED) for i in range(n)]

    async def cost() -> float:
        if world.store == "neo4j":
            from app.services.graph_db.neo4j import neo4j_provider as m

            hits, ops = await neo4j_profile(world, m.waiting_record_page_query(m._WAITING_PAGE_HINT), connector_id=c, status=QUEUED,
                                            after=world.key("w01000"), org_id=world.org, limit=100)
            assert waiting_page_plan_ok(ops), ops
            return float(hits)
        if world.store == "arango":
            import time

            start = time.perf_counter()
            for _ in range(20):
                await world.page(world.org, c, QUEUED, world.key("w01000"), 100)
            return (time.perf_counter() - start) / 20 * 1000          # ms: ArangoDB reports no db hits; the plan test pins the shape
        return float(await postgres_buffers(world, c, world.key("w01000")))      # warm, the least of three calls of one session: a cold read cannot widen the bound

    async def main_cost() -> float:
        """Negative control, Neo4j: main's page (the status and org filters, ORDER BY id, SKIP) in the plan it took on the live stack and at a million
        records in the baseline, a seek of the orgId index and a sort (the planner chooses by statistics: with a small waiting set it may take the status
        index instead, so the plan is forced here)."""
        hits, _ = await neo4j_profile(world, "MATCH (n:Record) USING INDEX n:Record(orgId) WHERE n.indexingStatus = $s AND n.orgId = $o ORDER BY n.id ASC SKIP $k LIMIT 100 RETURN n",
                                      s=QUEUED, o=world.org, k=1000)
        return float(hits)

    async with contextlib.AsyncExitStack() as stack:
        if world.store == "postgres":
            # The statistics of the table say it is nearly empty when the load starts, and nothing analyzes it after (as right after a bulk load, before the next
            # autovacuum): the plan of the page must not depend on them.
            await stack.enter_async_context(leaves_autovacuum_off(world))          # as the owner: the connectors login's ANALYZE is refused; autovacuum comes back on leaving
        await world.seed(waiting + filler(small, 0))
        before = await cost()
        old_before = await main_cost() if world.store == "neo4j" else 0.0
        await world.seed(filler(large - small, small))
        after = await cost()
        if world.store == "neo4j":
            old_after = await main_cost()
            assert old_after >= old_before * 3, f"main's page was expected to grow with the store ({old_before} -> {old_after})"
        print(f"\nwaiting-page cost on {world.store}: {before} at {small} records, {after} at {large}" + (f"; main's page {old_before} -> {old_after}" if world.store == "neo4j" else ""))
        if world.store == "arango":
            assert after <= max(before * 3, 15.0), (before, after)        # wall time, generous: only a store-sized cost would fail it
        elif world.store == "postgres":
            # An absolute bound per page, from the page size: one entry and one heap row per record of the page (a few buffers each, shared by the rows that fit
            # a block), the index's levels once and the function's own bookkeeping. At the small size the planner may take another plan for lack of statistics
            # (827 buffers were seen at 20,000 records): the ratio between the two sizes compares two plans, so only the large store, where the partial index is
            # the plan, is held to the bound, and the small one only has to be correct and bounded by the store's own size.
            report = await postgres_plan_report(world, c, world.key("w01000")) if after > 3 * PAGE_ROWS else ""
            assert after <= 3 * PAGE_ROWS, f"a page of {PAGE_ROWS} rows read {after} buffers at {large} records\n{report}"
        else:
            assert after <= before * 1.2 + 25, f"a page cost {before} at {small} records and {after} at {large}"


# ---- a page bigger than the vetted function's, and a connector id the function refuses --------------------------------------------------


class _SpyTx:
    def __init__(self, tx: Any, seen: list[str]) -> None:  # noqa: ANN401
        self._tx, self._seen = tx, seen

    async def fetch(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        self._seen.append(sql)
        return await self._tx.fetch(sql, *args)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._tx, name)


def record_postgres_statements(world: World, monkeypatch: pytest.MonkeyPatch) -> list[str]:  # noqa: F811 - the parameter is the fixture's value
    seen: list[str] = []
    if world.store == "postgres":
        real = world.provider._q

        async def q(fn: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            return await real(lambda tx: fn(_SpyTx(tx, seen)), *args, **kwargs)

        monkeypatch.setattr(world.provider, "_q", q)
    return seen


async def test_a_page_of_more_than_a_thousand_rows_is_whole_and_in_order(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """STALE_INDEXING_RECOVERY_PAGE_SIZE can be set past the vetted function's 1,000: the page is then several calls, not a different statement."""
    c = world.connector("c1")
    keys = [world.key(f"r{i:05d}") for i in range(2300)]
    await world.seed([record_doc(k, world.org, c, QUEUED) for k in keys])
    seen = record_postgres_statements(world, monkeypatch)
    page = await world.page(world.org, c, QUEUED, None, 1500)
    assert len(page) == 1500 and len({d["_key"] for d in page}) == 1500
    if world.store != "arango":
        assert [d["_key"] for d in page] == keys[:1500]
    rest = await world.page(world.org, c, QUEUED, page[-1]["_key"], 1500)
    assert sorted(d["_key"] for d in page + rest) == sorted(keys)
    if world.store == "postgres":
        assert seen and all("records_waiting_page" in sql for sql in seen), "the vetted function served every part of the page"
        assert len(seen) >= 3, seen


async def test_a_connector_id_the_vetted_function_refuses_is_read_by_the_plain_statement_with_the_same_rows(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    c = world.connector("c" * 230)         # the function takes an id of at most 200 characters
    other = world.connector("d" * 230)
    keys = [world.key(f"r{i:03d}") for i in range(37)]
    await world.seed([record_doc(k, world.org, c, QUEUED) for k in keys] + [record_doc(world.key("x"), world.org, other, QUEUED), record_doc(world.key("t"), world.other_org, c, QUEUED)])
    seen = record_postgres_statements(world, monkeypatch)
    got = await world.walk(world.org, c, QUEUED, 10)
    assert sorted(got) == sorted(keys) and len(got) == len(set(got))
    if world.store == "postgres":
        assert seen and all("get_waiting_record_page" in sql and "records_waiting_page" not in sql for sql in seen), seen
