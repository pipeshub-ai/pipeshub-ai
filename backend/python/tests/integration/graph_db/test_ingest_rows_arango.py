"""``ArangoIngestRows`` on a real ArangoDB: the race a push runs against a delete mark, what the server does with two
writers (which the store is built on), and the shared suite ``ingest_rows_contract.py``.

Runs in backend-matrix's ArangoDB job. Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import random
from typing import TYPE_CHECKING, Any

import pytest

from app.services.graph_db.arango.ingest_rows import (
    COLLECTIONS,
    INDEXES,
    LEDGER,
    ArangoIngestRows,
)
from app.services.graph_db.ingest_rows import (
    DetailsRow,
    ExplicitTransactionsRequired,
    RowKey,
    SessionRow,
)
from tests.integration.graph_db.ingest_rows_contract import (
    APPS,
    CASES,
    NOW,
    Harness,
    _listed,
    _mark_if_idle,
    _push,
    _Refused,
    case_id,
    in_tx,
    key,
    put,
    read,
    upload,
)
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(300)]

logger = logging.getLogger("ingest-rows-arango-it")

DATABASE = "ingest_rows_it"


class ArangoHarness(Harness):
    async def rows_examined(self, org: str, call: Callable[[], Awaitable[object]]) -> int:
        client = self.provider.http_client
        real, sent = client.execute_aql, []

        async def spy(query: str, bind_vars: dict | None = None, **kwargs: Any) -> list:  # noqa: ANN401
            sent.append((query, bind_vars))
            return await real(query, bind_vars, **kwargs)

        client.execute_aql = spy
        try:
            await call()
        finally:
            client.execute_aql = real
        assert sent, "no statement was seen"
        session, examined = await client._get_session(), 0
        for query, bind_vars in sent:
            url = f"{client.base_url}/_db/{client.database}/_api/cursor"
            async with session.post(url, json={"query": query, "bindVars": bind_vars, "options": {"profile": True}}) as resp:
                stats = (await resp.json())["extra"]["stats"]
            examined += stats["scannedIndex"] + stats["scannedFull"]
        return examined


@pytest.fixture
async def harness() -> AsyncIterator[ArangoHarness]:
    try:
        provider = await connect_arango(logger, DATABASE)
    except Exception as exc:
        backend_unavailable("arango", exc)
    store = ArangoIngestRows(provider)
    await store.ensure_schema()
    h = ArangoHarness(provider, store, list(COLLECTIONS))
    yield h
    await h.clean_up()
    await provider.disconnect()


@pytest.mark.parametrize("case", CASES, ids=case_id)
async def test_ingest_rows(harness: ArangoHarness, case: Callable[[Harness], Awaitable[None]]) -> None:
    await case(harness)


# --- the race ----------------------------------------------------------------------------------------------------


async def test_arango_push_meets_delete_mark(harness: ArangoHarness) -> None:
    """A push and a delete at once, 1,000 times: the push is refused and leaves nothing, or it committed first and the
    delete's own listing has its row. The push, the mark and the listing are the shared suite's."""
    h = harness
    refused = listed = rerun = marks_rerun = 0
    for _ in range(1000):
        source = await h.source()
        box, k = key("container", "box"), key()
        await put(h, source, box)
        pushes = marks = 0

        async def pushed(delay: float, source: str = source, k: RowKey = k) -> bool:
            async def work(tx: str) -> bool:
                nonlocal pushes
                pushes += 1
                return await _push(h, source, k, tx)

            await asyncio.sleep(delay)
            try:
                return await in_tx(h, h.org, work)
            except _Refused:
                return False

        async def deleted(delay: float, source: str = source, box: RowKey = box) -> tuple[list[str], list[str]]:
            async def work(tx: str) -> None:
                nonlocal marks
                marks += 1
                await _mark_if_idle(h, source, tx)

            await asyncio.sleep(delay)
            await in_tx(h, h.org, work)
            return await _listed(h, source, box.id)

        committed, found = await asyncio.gather(pushed(random.uniform(0, 0.012)), deleted(random.uniform(0, 0.012)))
        rerun += pushes > 1
        marks_rerun += marks > 1
        if committed:
            assert found == ([k.id], [k.id]), "a push committed that the delete did not list"
            listed += 1
        else:
            assert found == ([], []), "a refused push left something"
            refused += 1
    logger.warning("push against delete mark: listed=%d refused=%d pushes_rerun=%d marks_rerun=%d",
                   listed, refused, rerun, marks_rerun)
    assert refused > 50, "the two hardly ever met, so this proved nothing"
    assert listed > 50, "the two hardly ever met, so this proved nothing"
    assert rerun > 0, "no push ever lost to the mark, so this proved nothing"


async def _marked_and_listed(h: Harness, source: str, attempts: list[int]) -> set[str]:
    """A delete whose mark is run again while it loses, then the listing of what it has to remove."""

    async def mark(tx: str) -> None:
        attempts.append(1)
        await _mark_if_idle(h, source, tx)

    await in_tx(h, h.org, mark)
    with h.scope(h.org):
        return {r.id for r in (await h.store.page(h.org, source, "item", None, 10)).rows}


async def test_a_push_that_only_reads_the_source_commits_past_a_delete_mark(harness: ArangoHarness) -> None:
    """Why ``touch_source`` writes: ArangoDB checks what a transaction wrote, not what it read."""
    h = harness
    source, k = await h.source(), key()
    client = h.provider.http_client
    with h.scope(h.org):
        tx = await h.begin()
        rows = await h.store.lock_rows(tx, h.org, source, [k])
        read_it = await client.execute_aql(f"RETURN DOCUMENT('{APPS}', @k).status", {"k": source}, txn_id=tx)
        assert read_it == [None]
        assert await _marked_and_listed(h, source, []) == set()
        await h.store.save_rows(tx, h.org, [dataclasses.replace(rows[k.id], state="live")])
        await h.commit(tx)      # no conflict: the row is now under a source whose delete did not see it
        assert [r.id for r in (await h.store.page(h.org, source, "item", None, 10)).rows] == [k.id]


async def test_a_delete_mark_gets_through_a_stream_of_pushes(harness: ArangoHarness) -> None:
    """A mark loses at once to a push that holds the source, so it has to be run again; four pushers, as one source allows."""
    h = harness
    source = await h.source()
    marks: list[int] = []
    pushed = 0

    async def pusher() -> None:
        nonlocal pushed
        while True:
            state = await in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, {}))
            if state.status == "DELETING":
                return
            pushed += 1

    pushers = [asyncio.create_task(pusher()) for _ in range(4)]
    await asyncio.sleep(0.2)
    await asyncio.wait_for(_marked_and_listed(h, source, marks), 60)
    await asyncio.wait_for(asyncio.gather(*pushers), 60)
    logger.warning("delete mark against 4 pushers: mark_attempts=%d pushes=%d", len(marks), pushed)


# --- what the server does ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("committed", [False, True], ids=["while-the-first-holds-it", "after-the-first-committed"])
async def test_the_second_first_writer_of_an_id_gets_a_write_conflict(harness: ArangoHarness, committed: bool) -> None:
    """Never a unique-constraint error, which no caller would run again."""
    h = harness
    source, k = await h.source(), key()
    with h.scope(h.org):
        first, second = await h.begin(), await h.begin()
        await h.store.lock_rows(first, h.org, source, [k])
        if committed:
            await h.commit(first)
        with pytest.raises(Exception, match="1200") as lost:
            await h.store.lock_rows(second, h.org, source, [k])
        assert h.provider.is_write_conflict(lost.value)
        await h.rollback(second)
        if not committed:
            await h.rollback(first)


async def test_a_claim_of_an_unchanged_row_still_stops_an_older_transaction(harness: ArangoHarness) -> None:
    h = harness
    source, k = await h.source(), key()
    await put(h, source, k)
    with h.scope(h.org):
        older = await h.begin()
        await read(h, source, k)      # claims the row, changes nothing, commits
        with pytest.raises(Exception, match="1200"):
            await h.store.lock_rows(older, h.org, source, [k])
        await h.rollback(older)


async def test_concurrent_pushes_of_one_source_all_finish(harness: ArangoHarness) -> None:
    """Each takes the source's row, so all but one of those open at once run again."""
    h = harness
    source = await h.source()
    attempts = [0] * 16

    async def push(i: int) -> None:
        async def work(tx: str) -> None:
            attempts[i] += 1
            await put_in(tx, i)

        await in_tx(h, h.org, work)

    async def put_in(tx: str, i: int) -> None:
        k = key(external_id=f"n{i}")
        rows = await h.store.lock_rows(tx, h.org, source, [k])
        await h.store.save_rows(tx, h.org, [dataclasses.replace(rows[k.id], state="live")])
        await h.store.touch_source(tx, h.org, source, {"items": 1})

    await asyncio.gather(*[push(i) for i in range(16)])
    logger.warning("16 pushes of one source: attempts=%s", sorted(attempts))
    assert (await h.app(h.org, source))["ingestTotals"]["items"] == 16


# --- what this store adds to the shared suite --------------------------------------------------------------------


async def test_an_id_another_org_holds_is_left_out_and_untouched(harness: ArangoHarness) -> None:
    """A document's key is the row's id, so the other org meets the same document and must get nothing from it."""
    h = harness
    mine, k = await h.source(), key()
    [row] = await put(h, mine, k, version=1)
    org = h.other_org
    assert await read(h, mine, k, org=org) == {}
    with pytest.raises(LookupError):
        await put(h, mine, k, org=org, version=9)
    await in_tx(h, h.org, lambda tx: h.store.save_details(tx, h.org, [DetailsRow(h.org, mine, k.id, facts={"a": 1})]))
    with pytest.raises(LookupError):
        await in_tx(h, org, lambda tx: h.store.save_details(tx, org, [DetailsRow(org, mine, k.id, facts={})]))
    assert (await read(h, mine, k))[k.id] == row
    assert (await in_tx(h, h.org, lambda tx: h.store.read_details(tx, h.org, mine, [k.id])))[k.id].facts == {"a": 1}


async def test_details_and_sessions_of_another_source_are_not_replaced(harness: ArangoHarness) -> None:
    h = harness
    mine, sibling = await h.source(), await h.source()
    row = DetailsRow(h.org, mine, key().id, facts={"type": "x"})
    session = SessionRow(h.org, mine, key().id, "s", "open", 1, NOW)

    async def seed(tx: str) -> None:
        await h.store.save_details(tx, h.org, [row])
        await h.store.save_session(tx, h.org, session)

    await in_tx(h, h.org, seed)
    for save in (
        lambda tx: h.store.save_details(tx, h.org, [dataclasses.replace(row, connector_id=sibling, facts={})]),
        lambda tx: h.store.save_session(tx, h.org, dataclasses.replace(session, connector_id=sibling)),
    ):
        with pytest.raises(LookupError):
            await in_tx(h, h.org, save)
    assert await in_tx(h, h.org, lambda tx: h.store.read_details(tx, h.org, mine, [row.id])) == {row.id: row}
    assert await in_tx(h, h.org, lambda tx: h.store.lock_session(tx, h.org, mine)) == session


async def test_without_a_transaction_nothing_is_written(harness: ArangoHarness) -> None:
    h = harness
    source = await h.source()
    with h.scope(h.org), pytest.raises(ExplicitTransactionsRequired):
        await h.store.lock_rows("", h.org, source, [key()])
    with h.scope(h.org):
        examined = await h.provider.http_client.execute_aql(
            f"FOR d IN {LEDGER} FILTER d.connectorId == @c RETURN 1", {"c": source})
    assert examined == []


async def test_the_providers_own_start_is_enough_for_a_push() -> None:
    """From an empty database, by ``connect`` and ``ensure_schema`` as the connector service does at every start, never
    the store's own: a push writes, and every index a listing forces is there."""
    database = "ingest_rows_start_it"
    try:
        provider = await connect_arango(logger, database)
    except Exception as exc:
        backend_unavailable("arango", exc)
    client = provider.http_client
    try:
        assert await provider.ensure_schema() is True      # a restart
        for collection, fields, sparse, name in INDEXES:
            built = {i.get("name"): i for i in await client.get_indexes(collection)}
            assert name in built, f"{name} is missing on {collection}"
            assert (tuple(built[name]["fields"]), built[name]["sparse"]) == (fields, sparse), name
        h = ArangoHarness(provider, ArangoIngestRows(provider), list(COLLECTIONS))
        source = await h.source()
        [row] = await put(h, source, key(), state="deleting", updated_at=NOW)
        assert await in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, {"items": 1}))
        with h.scope(h.org):
            assert (await h.store.page_due(h.org, "deleting", NOW, None, 10)).rows == (row,)
    finally:
        session = await client._get_session()
        async with session.delete(f"{client.base_url}/_api/database/{database}") as response:
            assert response.status == 200
        await provider.disconnect()


async def test_finding_rows_by_id_reads_those_ids_only(harness: ArangoHarness) -> None:
    """By document key: a push must not read the source, or the org, to find the few rows it names."""
    h = harness
    source = await h.source()
    keys = [key() for _ in range(200)]
    rows = await put(h, source, *keys, state="live")
    ids = [r.id for r in rows]
    few = ids[:5] + ids[:1]      # an id named twice is found, and deleted, once
    uploads = [upload(h, source, f"u{i}", state="removing") for i in range(200)]
    sessions = [SessionRow(h.org, source, key().id, "s", "completed", 1, NOW, expires_at=NOW - 1) for _ in range(200)]

    async def seed(tx: str) -> None:
        await h.store.save_details(tx, h.org, [DetailsRow(h.org, source, i) for i in ids])
        await h.store.add_uploads(tx, h.org, uploads)
        for session in sessions:
            await h.store.save_session(tx, h.org, session)

    await in_tx(h, h.org, seed)
    upload_ids = [u.upload_id for u in uploads[:5]] + [uploads[0].upload_id]
    session_ids = [s.session_id for s in sessions[:5]] + [sessions[0].session_id]
    for name, work, found in (
        ("read_rows", lambda tx: h.store.read_rows(tx, h.org, source, few), 5),
        ("read_details", lambda tx: h.store.read_details(tx, h.org, source, few), 5),
        ("read_uploads", lambda tx: h.store.read_uploads(tx, h.org, source, upload_ids), 5),
        ("delete_uploads", lambda tx: h.store.delete_uploads(tx, h.org, source, upload_ids), 5),
        ("delete_sessions", lambda tx: h.store.delete_sessions(tx, h.org, session_ids, NOW), 5),
        ("delete_rows", lambda tx: h.store.delete_rows(tx, h.org, source, few), 5),
    ):
        answers: list = []

        async def ask(work: Callable = work, answers: list = answers) -> None:
            answers.append(await in_tx(h, h.org, work))

        examined = await h.rows_examined(h.org, ask)
        answer = answers[0]
        assert (answer if isinstance(answer, int) else len(answer)) == found, name
        assert examined <= 2 * len(few), f"{name} examined {examined} documents for 5 ids"
    assert len(await in_tx(h, h.org, lambda tx: h.store.read_rows(tx, h.org, source, ids[:10]))) == 5


async def test_a_walk_starts_and_climbs_only_in_its_own_source(harness: ArangoHarness) -> None:
    """Two sources of one org with the same external ids: a walk asked with a row of the other source, or from a row
    of its own, meets none of the other's rows."""
    h = harness
    mine, sibling = await h.source(), await h.source()
    trees = {}
    for source in (mine, sibling):
        box, parent, child = key("container", "box"), key(external_id="p"), key(external_id="c")
        await put(h, source, box, state="live")
        await put(h, source, parent, state="live", container="box")
        await put(h, source, child, state="live", parent="p")
        trees[source] = box.id, parent.id, child.id
    box_id, parent_id, child_id = trees[sibling]

    async def ask(tx: str, org: str, source: str) -> tuple:
        return (
            (await h.store.children(tx, org, source, [box_id], None, 10)).rows,
            await h.store.count_below(tx, org, source, [box_id], 10),
            await h.store.ancestors(tx, org, source, child_id, 10),
        )

    # another org's rows under the same source id and external ids: the row asked from is ours, so none is reached
    stray_parent, stray_child = key(external_id="p"), key(external_id="c2")
    await put(h, sibling, stray_parent, org=h.other_org, state="live", container="box")
    await put(h, sibling, stray_child, org=h.other_org, state="live", parent="p")
    for org, source in ((h.org, mine), (h.other_org, sibling)):
        assert await in_tx(h, org, lambda tx, o=org, s=source: ask(tx, o, s)) == ((), 0, [])
    own = await in_tx(h, h.org, lambda tx: h.store.ancestors(tx, h.org, mine, trees[mine][2], 10))
    assert [r.id for r in own] == [trees[mine][1]]


async def test_upload_totals_count_what_is_on_its_way_from_the_index_alone(harness: ArangoHarness) -> None:
    """Neither kept nor removing, of one source or the org; a move takes an upload in or out of the sum."""
    h = harness
    mine, sibling, foreign = await h.source(), await h.source(), await h.source(h.other_org)
    waiting = upload(h, mine, "a", size=5)
    moved = upload(h, mine, "b", "ready", size=7)
    rows = [waiting, moved, upload(h, mine, "c"), upload(h, mine, "d", "kept", size=100),
            upload(h, mine, "e", "removing", size=100), upload(h, sibling, "f", size=11)]
    await in_tx(h, h.org, lambda tx: h.store.add_uploads(tx, h.org, rows))
    await in_tx(h, h.other_org, lambda tx: h.store.add_uploads(
        tx, h.other_org, [dataclasses.replace(upload(h, foreign, "g", size=13), org_id=h.other_org)]))

    async def totals(source: str | None) -> tuple[int, int]:
        with h.scope(h.org):
            return await h.store.upload_totals(h.org, source)

    assert (await totals(mine), await totals(None), await totals(foreign)) == ((3, 12), (4, 23), (0, 0))
    await in_tx(h, h.org, lambda tx: h.store.move_upload(tx, h.org, mine, waiting.upload_id, "waiting", "ready", size=6))
    assert await totals(mine) == (3, 13)
    await in_tx(h, h.org, lambda tx: h.store.move_upload(tx, h.org, mine, moved.upload_id, "ready", "kept"))
    assert await totals(mine) == (2, 6)
    with h.scope(h.org):
        client = h.provider.http_client
        real, plans = client.execute_aql, []

        async def spy(query: str, bind_vars: dict | None = None, **kwargs: Any) -> list:  # noqa: ANN401
            plans.append((query, bind_vars))
            return await real(query, bind_vars, **kwargs)

        client.execute_aql = spy
        try:
            await h.store.upload_totals(h.org, None)
        finally:
            client.execute_aql = real
    session = await client._get_session()
    url = f"{client.base_url}/_db/{client.database}/_api/explain"
    async with session.post(url, json={"query": plans[0][0], "bindVars": plans[0][1]}) as response:
        nodes = (await response.json())["plan"]["nodes"]
    [index] = [n for n in nodes if n["type"] == "IndexNode"]
    assert index["indexCoversProjections"] is True, index
