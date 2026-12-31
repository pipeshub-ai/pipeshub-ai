"""The code blocks of purged records, on a real store (CG24): the purge removes them, and ``delete_orphan_blocks`` (the
``orphanCodeBlocks`` janitor) removes what a purge left. Run by ``test_purge_blocks_real_backends.py`` (Neo4j, ArangoDB)
and ``postgres/test_purge_blocks.py``.

Every case makes its own orgs, so cases share a store. Calls run bound to the org, as the purge and the janitor run them.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org

RECORDS, BLOCKS = CollectionNames.RECORDS.value, CollectionNames.BLOCKS.value
NOW = int(time.time() * 1000)
OLD = NOW - 3 * 86_400_000
FLOOR = NOW - 3600_000
JOB = "cg24-it"


def _org() -> str:
    return uuid.uuid4().hex[:24]  # an org id is 24 hex digits


async def _mk_org(g: Any, org: str) -> None:  # noqa: ANN401
    with for_org(org, job=JOB):
        await g.batch_upsert_nodes([{"_key": org, "name": "cg24", "accountType": "enterprise", "isActive": True,
                                     "createdAtTimestamp": NOW, "updatedAtTimestamp": NOW}], CollectionNames.ORGS.value)


def rec(rid: str, org: str, **kw: object) -> dict:
    return {"_key": rid, "orgId": org, "recordName": rid, "recordType": "CODE_FILE", "connectorId": "c1", "origin": "CONNECTOR",
            "externalRecordId": rid, "isDeleted": False, "createdAtTimestamp": OLD, "updatedAtTimestamp": OLD, **kw}


def trashed(rid: str, org: str, at: int = OLD) -> dict:
    return rec(rid, org, isDeleted=True, deletedAtTimestamp=at)


def blk(rid: str | None, org: str, i: int, ts: int = OLD) -> dict:
    d = {"_key": f"{rid or 'norec'}-{i}", "orgId": org, "recordGroupId": "g1", "connectorId": "c1", "name": f"f{i}",
         "qualifiedName": f"function:f{i:05d}", "kind": "function", "createdAtTimestamp": ts, "updatedAtTimestamp": ts}
    if rid:
        d["recordId"] = rid
    return d


def link(a: str, b: str, org: str, rt: str = "CALLS") -> dict:
    return {"_from": f"blocks/{a}", "_to": f"blocks/{b}", "relationshipType": rt, "constraintName": f"t:{a}:{b}", "orgId": org,
            "recordGroupId": "g1", "createdAtTimestamp": OLD, "updatedAtTimestamp": OLD}


async def blocks_of(g: Any, backend: str, org: str, rid: str | None) -> int:  # noqa: ANN401
    if backend == "neo4j":
        q = "MATCH (b:Block {orgId: $o}) WHERE " + ("b.recordId = $r" if rid else "b.recordId IS NULL") + " RETURN count(b) AS n"
        return int((await g.client.execute_query(q, parameters={"o": org, "r": rid}))[0]["n"])
    if backend == "arango":
        return (await g.http_client.execute_aql(
            "RETURN LENGTH(FOR b IN blocks FILTER b.orgId == @o AND b.recordId == @r RETURN 1)", bind_vars={"o": org, "r": rid}))[0]
    cond = "doc->>'recordId' = $2" if rid else "doc->>'recordId' IS NULL AND $2::text IS NULL"
    with for_org(org, job=JOB):
        return int(await g._q(lambda tx: tx.fetchval(
            f"SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND coll = 'blocks' AND {cond}", org, rid), None))


async def edges_on(g: Any, backend: str, org: str, key: str) -> int:  # noqa: ANN401
    """Edges on one block, either direction."""
    if backend == "neo4j":
        return int((await g.client.execute_query("MATCH (:Block {id: $k})-[e]-() RETURN count(e) AS n", parameters={"k": key}))[0]["n"])
    if backend == "arango":
        return (await g.http_client.execute_aql(
            "RETURN LENGTH(FOR e IN recordLinks FILTER e._from == @k OR e._to == @k RETURN 1)", bind_vars={"k": f"blocks/{key}"}))[0]
    with for_org(org, job=JOB):
        return int(await g._q(lambda tx: tx.fetchval(
            """SELECT count(*) FROM graph.edges WHERE org_id = $1 AND ((from_coll = 'blocks' AND from_id = $2)
               OR (to_coll = 'blocks' AND to_id = $2))""", org, key), None))


async def dangling(g: Any, backend: str, org: str) -> int:  # noqa: ANN401
    """Edges of the org with a block end that no longer exists. Neo4j cannot hold one (DETACH DELETE)."""
    if backend == "neo4j":
        return 0
    if backend == "arango":
        n = 0
        for c in await g._get_all_edge_collections():
            n += (await g.http_client.execute_aql(
                """RETURN LENGTH(FOR e IN @@c FILTER e.orgId == @o FILTER (STARTS_WITH(e._from, 'blocks/') AND DOCUMENT(e._from) == null)
                   OR (STARTS_WITH(e._to, 'blocks/') AND DOCUMENT(e._to) == null) RETURN 1)""", bind_vars={"@c": c, "o": org}))[0]
        return n
    with for_org(org, job=JOB):
        return int(await g._q(lambda tx: tx.fetchval("""SELECT count(*) FROM graph.edges e WHERE e.org_id = $1 AND (
            (e.from_coll = 'blocks' AND NOT EXISTS (SELECT 1 FROM graph.nodes b WHERE b.org_id = $1 AND b.coll = 'blocks' AND b.id = e.from_id))
            OR (e.to_coll = 'blocks' AND NOT EXISTS (SELECT 1 FROM graph.nodes b WHERE b.org_id = $1 AND b.coll = 'blocks' AND b.id = e.to_id)))""",
            org), None))


async def sweep(g: Any, org: str, *, dry_run: bool, limit: int) -> tuple[list[str], int, int]:  # noqa: ANN401
    """The whole org, page by page: (record ids of orphan blocks, blocks deleted or counted, pages)."""
    after, records, blocks, pages = None, set(), 0, 0
    with for_org(org, job=JOB):
        while True:
            page = await g.delete_orphan_blocks(org, after=after, limit=limit, older_than_ms=FLOOR, dry_run=dry_run)
            assert page["examined"] <= limit
            records |= set(page["records"])
            blocks += page["deleted"]
            pages += 1
            after = page["next"]
            if after is None:
                return sorted(records), blocks, pages
            assert pages < 10_000


async def purge_removes_the_blocks(g: Any, backend: str) -> None:  # noqa: ANN401
    """The purge removes every block of the records it purged, across the delete's batches, and the edges on them; a record
    kept (not due) keeps its blocks, and a live record's block loses only the edge into a purged one."""
    org = _org()
    await _mk_org(g, org)
    t = uuid.uuid4().hex[:8]
    small, big, kept, live = f"small-{t}", f"big-{t}", f"kept-{t}", f"live-{t}"
    n_big = 2501  # past five Neo4j batches (500) and two ArangoDB batches (1000), not a multiple of either
    with for_org(org, job=JOB):
        await g.batch_upsert_nodes([trashed(small, org), trashed(big, org), trashed(kept, org, at=NOW), rec(live, org)], RECORDS)
        await g.batch_upsert_nodes([blk(big, org, i) for i in range(n_big)], BLOCKS)
        await g.batch_upsert_nodes([blk(r, org, i) for r in (small, kept, live) for i in range(3)], BLOCKS)
        await g.batch_upsert_node_relations(
            [link(f"{big}-{i}", f"{big}-{i + 1}", org) for i in range(n_big - 1)]
            + [link(f"{small}-0", f"{small}-1", org, "CONTAINS"), link(f"{live}-0", f"{small}-2", org),
               link(f"{live}-1", f"{live}-2", org), link(f"{kept}-0", f"{kept}-1", org)])
        result = await g.purge_trashed_records([small, big, kept], org, NOW - 86_400_000)
    assert sorted(row["id"] for row in result["purged"]) == sorted([small, big]) and result["kept"] == [kept]
    assert await blocks_of(g, backend, org, small) == 0
    assert await blocks_of(g, backend, org, big) == 0
    assert await blocks_of(g, backend, org, kept) == 3 and await edges_on(g, backend, org, f"{kept}-0") == 1
    assert await blocks_of(g, backend, org, live) == 3
    assert await edges_on(g, backend, org, f"{live}-0") == 0 and await edges_on(g, backend, org, f"{live}-1") == 1
    assert await dangling(g, backend, org) == 0
    orphans, n, _ = await sweep(g, org, dry_run=True, limit=1000)
    assert (orphans, n) == ([], 0)


async def a_record_recreated_under_its_id_keeps_its_blocks(g: Any, backend: str) -> None:  # noqa: ANN401
    """R1: a KB push key is a uuid5, so the same file pushed and indexed again between the purge statement and its block
    delete has the purged record's id. Its new blocks stay."""
    org = _org()
    await _mk_org(g, org)
    rid = f"push-{uuid.uuid4().hex[:8]}"
    with for_org(org, job=JOB):
        await g.batch_upsert_nodes([trashed(rid, org)], RECORDS)
        await g.batch_upsert_nodes([blk(rid, org, i) for i in range(3)], BLOCKS)
        delete = g.delete_blocks_for_records

        async def recreated_first(ids: list[str], **kw: object) -> int:
            await g.batch_upsert_nodes([rec(rid, org)], RECORDS)
            await g.batch_upsert_nodes([blk(rid, org, i, ts=NOW) for i in range(3)], BLOCKS)
            return await delete(ids, **kw)
        g.delete_blocks_for_records = recreated_first
        try:
            result = await g.purge_trashed_records([rid], org, NOW - 86_400_000)
        finally:
            del g.delete_blocks_for_records
    assert [row["id"] for row in result["purged"]] == [rid]
    assert await blocks_of(g, backend, org, rid) == 3


async def a_conflicting_edge_write_keeps_the_blocks_whole(g: Any, *, janitor: bool = False) -> None:  # noqa: ANN401
    """R2 (ArangoDB): outside a transaction an edge REMOVE would skip an edge another transaction holds while its block still
    goes. The purge's block delete raises instead (logged, left to the janitor), and no edge dangles. ``janitor``: the same
    through ``delete_orphan_blocks``, which raises and removes the blocks on its next pass."""
    org = _org()
    await _mk_org(g, org)
    t = uuid.uuid4().hex[:8]
    rid, live = f"cf-{t}", f"cflive-{t}"
    with for_org(org, job=JOB):
        await g.batch_upsert_nodes([rec(live, org)], RECORDS)
        await g.batch_upsert_nodes([blk(rid, org, i) for i in range(2)] + [blk(live, org, 0)], BLOCKS)
        await g.batch_upsert_node_relations([link(f"{live}-0", f"{rid}-0", org)])
        tx = await g.begin_transaction(read=[], write=[CollectionNames.RECORD_LINKS.value])
        try:
            await g.http_client.execute_aql(
                "FOR e IN recordLinks FILTER e._to == @t UPDATE e WITH {touched: true} IN recordLinks",
                bind_vars={"t": f"blocks/{rid}-0"}, txn_id=tx)
            raised = None
            try:
                await asyncio.wait_for(
                    g.delete_orphan_blocks(org, after=None, limit=1000, older_than_ms=FLOOR, dry_run=False) if janitor
                    else g.delete_blocks_for_records([rid], only_if_record_gone=True, raise_edge_errors=True), 60)
            except Exception as exc:
                raised = exc
            if not janitor:
                await asyncio.wait_for(g._purge_blocks_of([rid], None), 60)      # the purge's path: logged, not raised
        finally:
            await g.commit_transaction(tx)
    assert raised is not None
    assert await dangling(g, "arango", org) == 0
    assert await blocks_of(g, "arango", org, rid) == 2      # whole, for the next pass
    if janitor:
        assert (await sweep(g, org, dry_run=False, limit=1000))[1] == 2
    with for_org(org, job=JOB):
        await g._purge_blocks_of([rid], None)
    assert await blocks_of(g, "arango", org, rid) == 0 and await dangling(g, "arango", org) == 0


async def a_conflicting_block_write_keeps_the_blocks_whole(g: Any, *, janitor: bool = False) -> None:  # noqa: ANN401
    """ArangoDB: with ``raise_edge_errors`` (the purge and the janitor) a block REMOVE that hits a conflict raises and rolls the
    batch back, instead of skipping the block after its edges went (an unnamed one no janitor page would reach again)."""
    org = _org()
    await _mk_org(g, org)
    t = uuid.uuid4().hex[:8]
    rid, live = f"cb-{t}", f"cblive-{t}"
    with for_org(org, job=JOB):
        await g.batch_upsert_nodes([rec(live, org)], RECORDS)
        await g.batch_upsert_nodes([blk(rid, org, i) for i in range(2)] + [blk(live, org, 0)], BLOCKS)
        await g.batch_upsert_node_relations([link(f"{live}-0", f"{rid}-0", org)])
        tx = await g.begin_transaction(read=[], write=[CollectionNames.BLOCKS.value])
        try:
            await g.http_client.execute_aql("UPDATE @k WITH {touched: true} IN blocks", bind_vars={"k": f"{rid}-0"}, txn_id=tx)
            raised = None
            try:
                await asyncio.wait_for(
                    g.delete_orphan_blocks(org, after=None, limit=1000, older_than_ms=FLOOR, dry_run=False) if janitor
                    else g.delete_blocks_for_records([rid], only_if_record_gone=True, raise_edge_errors=True), 60)
            except Exception as exc:
                raised = exc
        finally:
            await g.commit_transaction(tx)
    assert raised is not None
    assert await blocks_of(g, "arango", org, rid) == 2 and await edges_on(g, "arango", org, f"{rid}-0") == 1
    with for_org(org, job=JOB):
        await g._purge_blocks_of([rid], None)
    assert await blocks_of(g, "arango", org, rid) == 0 and await dangling(g, "arango", org) == 0


async def a_skipped_block_removal_is_not_counted(g: Any) -> None:  # noqa: ANN401
    """ArangoDB: outside a transaction a block REMOVE skips a block another transaction holds (``ignoreErrors``); the count
    the purge and the janitor report leaves it out, and it stays for the next pass."""
    org = _org()
    await _mk_org(g, org)
    rid = f"sk-{uuid.uuid4().hex[:8]}"
    with for_org(org, job=JOB):
        await g.batch_upsert_nodes([blk(rid, org, i) for i in range(2)], BLOCKS)
        tx = await g.begin_transaction(read=[], write=[CollectionNames.BLOCKS.value])
        try:
            await g.http_client.execute_aql("UPDATE @k WITH {touched: true} IN blocks", bind_vars={"k": f"{rid}-0"}, txn_id=tx)
            removed = await asyncio.wait_for(g.delete_blocks_for_records([rid], only_if_record_gone=True), 60)
        finally:
            await g.commit_transaction(tx)
    assert removed == 1
    assert await blocks_of(g, "arango", org, rid) == 1


def _records_read_down(g: Any, backend: str) -> tuple[object, str, object]:  # noqa: ANN401
    """Patch the janitor's records read to fail; returns (owner, attribute, original) for the undo."""
    if backend == "neo4j":
        owner, name, marker = g.client, "execute_query", "MATCH (r:Record {id: rid})"
    elif backend == "arango":
        owner, name, marker = g.http_client, "execute_aql", "FILTER r._key IN @ids"
    else:
        owner, name, marker = g, "_q", None
    orig = getattr(owner, name)
    if marker is not None:
        async def flaky(q: str, *a: object, **k: object) -> object:
            if marker in q:
                raise ConnectionError("records read down")
            return await orig(q, *a, **k)
    else:
        class _Tx:
            def __init__(self, tx: object) -> None:
                self._tx = tx

            def __getattr__(self, attr: str) -> object:
                fn = getattr(self._tx, attr)

                async def call(q: str, *a: object, **k: object) -> object:
                    if "orphan_blocks_records" in q:
                        raise ConnectionError("records read down")
                    return await fn(q, *a, **k)
                return call

        async def flaky(fn: Any, *a: object, **k: object) -> object:  # noqa: ANN401
            return await orig(lambda tx: fn(_Tx(tx)), *a, **k)
    setattr(owner, name, flaky)
    return owner, name, orig


async def the_janitor_removes_only_orphans(g: Any, backend: str) -> None:  # noqa: ANN401
    """``delete_orphan_blocks``: dry-run counts and deletes nothing; enabled deletes only blocks no record has, last written
    before the floor; live, trashed and young blocks stay, as do another org's; pages of 1 and 2 blocks cross every window
    edge; a failed records read deletes nothing."""
    t = uuid.uuid4().hex[:8]
    a, b = _org(), _org()
    for o in (a, b):
        await _mk_org(g, o)
    r = {k: f"{k}-{t}" for k in ("live", "trash", "gone", "gone2", "young", "xorg", "goneB")}
    with for_org(a, job=JOB):
        await g.batch_upsert_nodes([rec(r["live"], a), trashed(r["trash"], a)], RECORDS)
        bl = [blk(r[k], a, i) for k in ("live", "trash", "gone", "xorg") for i in range(3)]
        bl += [blk(r["gone2"], a, i) for i in range(2)] + [blk(r["young"], a, i, ts=NOW) for i in range(2)]
        bl += [blk(None, a, 0)] if backend != "arango" else []      # ArangoDB's blocks schema requires a recordId
        await g.batch_upsert_nodes(bl, BLOCKS)
        await g.batch_upsert_node_relations([
            link(f"{r['live']}-0", f"{r['gone']}-0", a), link(f"{r['gone']}-0", f"{r['gone']}-1", a, "CONTAINS"),
            link(f"{r['gone']}-2", f"{r['live']}-1", a), link(f"{r['live']}-0", f"{r['live']}-1", a)])
    with for_org(b, job=JOB):
        await g.batch_upsert_nodes([rec(r["xorg"], b)], RECORDS)
        await g.batch_upsert_nodes([blk(r["goneB"], b, i) for i in range(2)], BLOCKS)
    # PostgreSQL reads records in the org's partition only: a block whose record is in another org counts as an orphan there.
    # The data model never makes one (a block's orgId is its record's).
    xorg_orphan = backend == "postgres"
    expect = sorted([r["gone"], r["gone2"], r["young"]] + ([r["xorg"]] if xorg_orphan else []))
    deletable = 5 + (3 if xorg_orphan else 0)
    before = {k: await blocks_of(g, backend, a, v) for k, v in r.items() if k != "goneB"}
    for limit in (1, 2, 1000):
        orphans, n, pages = await sweep(g, a, dry_run=True, limit=limit)
        assert orphans == expect, (limit, orphans)
        assert n == deletable, (limit, n)
        assert pages >= 16 // limit      # at least 16 blocks of the org have a recordId and a qualifiedName
    assert {k: await blocks_of(g, backend, a, v) for k, v in r.items() if k != "goneB"} == before
    # A failed records read raises and deletes nothing.
    owner, name, orig = _records_read_down(g, backend)
    try:
        failed = None
        try:
            await sweep(g, a, dry_run=False, limit=2)
        except ConnectionError as exc:
            failed = exc
    finally:
        setattr(owner, name, orig)
    assert failed is not None
    assert {k: await blocks_of(g, backend, a, v) for k, v in r.items() if k != "goneB"} == before
    _, n, _ = await sweep(g, a, dry_run=False, limit=2)
    assert n == deletable
    after = {k: await blocks_of(g, backend, a, v) for k, v in r.items() if k != "goneB"}
    assert after["live"] == 3 and after["trash"] == 3 and after["young"] == 2
    assert after["gone"] == 0 and after["gone2"] == 0
    assert after["xorg"] == (0 if xorg_orphan else 3)
    if backend != "arango":
        assert await blocks_of(g, backend, a, None) == 1      # no recordId: never proved an orphan
    assert await blocks_of(g, backend, b, r["goneB"]) == 2
    assert await edges_on(g, backend, a, f"{r['live']}-0") == 1 and await edges_on(g, backend, a, f"{r['live']}-1") == 1
    assert await dangling(g, backend, a) == 0
    assert (await sweep(g, a, dry_run=False, limit=1000))[1] == 0


async def the_janitor_delete_rechecks_the_record(g: Any, backend: str) -> None:  # noqa: ANN401
    """A records read that missed a record (a stale replica) deletes nothing live: the deleting statement checks again."""
    org = _org()
    await _mk_org(g, org)
    rid = f"stale-{uuid.uuid4().hex[:8]}"
    with for_org(org, job=JOB):
        await g.batch_upsert_nodes([trashed(rid, org)], RECORDS)
        await g.batch_upsert_nodes([blk(rid, org, i) for i in range(3)], BLOCKS)
    owner, name, marker = (g.client, "execute_query", "MATCH (r:Record {id: rid})") if backend == "neo4j" else (
        (g.http_client, "execute_aql", "FILTER r._key IN @ids") if backend == "arango" else (g, "_q", None))
    orig = getattr(owner, name)
    if marker is not None:
        async def stale(q: str, *a: object, **k: object) -> object:
            return [] if marker in q else await orig(q, *a, **k)
    else:
        async def stale(fn: Any, *a: object, **k: object) -> object:  # noqa: ANN401
            class _Tx:
                def __init__(self, tx: object) -> None:
                    self._tx = tx

                def __getattr__(self, attr: str) -> object:
                    real = getattr(self._tx, attr)

                    async def call(q: str, *qa: object, **qk: object) -> object:
                        return [] if "orphan_blocks_records" in q else await real(q, *qa, **qk)
                    return call
            return await orig(lambda tx: fn(_Tx(tx)), *a, **k)
    setattr(owner, name, stale)
    try:
        orphans, n, _ = await sweep(g, org, dry_run=False, limit=1000)
    finally:
        setattr(owner, name, orig)
    assert orphans == [rid] and n == 0
    assert await blocks_of(g, backend, org, rid) == 3
