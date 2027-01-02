"""What every ``IngestRows`` store must do (``app/services/graph_db/ingest_rows.py``), one suite for all three.

A store's test file builds a ``Harness`` and runs every case, with none left out:

    @pytest.mark.parametrize("case", CASES, ids=case_id)
    async def test_ingest_rows(harness, case):
        await case(harness)

Run on a real database only. A store that waits for a lock and one that fails the second writer with a write
conflict both pass: ``in_tx`` retries what the provider calls a conflict, and what is asserted is what each writer
saw.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.custom_source.model import LedgerRow
from app.core.org_context import for_org
from app.services.graph_db.ingest_rows import (
    DetailsRow,
    ExplicitTransactionsRequired,
    RowKey,
    SessionRow,
    UploadRow,
)
from app.services.permissions.structure_generation import GENERATION_KEY

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.ingest_rows import IngestRows
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger("ingest-rows-contract")

APPS = CollectionNames.APPS.value
NOW = 1_800_000_000_000
HELD_S = 0.5        # long enough for a writer that does not wait to have finished


def case_id(case: Callable) -> str:
    return case.__name__


def _new_id() -> str:
    return str(uuid.uuid4())


class Harness:
    """One store on a real database. A store's tests pass their provider, their store and the collections a
    transaction of theirs writes (ArangoDB names them at ``begin``), and implement ``rows_examined``."""

    def __init__(self, provider: IGraphDBProvider, store: IngestRows, write_collections: list[str]) -> None:
        self.provider = provider
        self.store = store
        self.write_collections = [*write_collections, APPS]
        self.org = uuid.uuid4().hex[:24]
        self.other_org = uuid.uuid4().hex[:24]
        self.sources: list[tuple[str, str]] = []

    def scope(self, org: str) -> contextlib.AbstractContextManager:
        return for_org(org, job="ingest-rows-contract")

    async def begin(self) -> str:
        return await self.provider.begin_transaction(read=[], write=self.write_collections, explicit=True)

    async def commit(self, tx: str) -> None:
        await self.provider.commit_transaction(tx)

    async def rollback(self, tx: str) -> None:
        await self.provider.rollback_transaction(tx)

    async def rows_examined(self, org: str, call: Callable[[], Awaitable[object]]) -> int:
        """Run ``call`` and answer how many stored rows its statements read, from the store's own profile."""
        raise NotImplementedError("each store measures this from its query profile")

    async def source(self, org: str | None = None, **fields: object) -> str:
        org = org or self.org
        connector = f"crm-{uuid.uuid4().hex[:12]}"
        with self.scope(org):
            assert await self.provider.batch_upsert_nodes([{
                "id": connector, "orgId": org, "name": "CRM", "type": "Custom Source", "appGroup": "Custom Source",
                "scope": "team", "isActive": True, "createdAtTimestamp": NOW, "ingestMode": "push", **fields,
            }], collection=APPS)
        self.sources.append((org, connector))
        return connector

    async def app(self, org: str, connector: str) -> dict[str, Any]:
        with self.scope(org):
            return await self.provider.get_document(connector, APPS, raise_on_error=True)

    async def clean_up(self) -> None:
        for org, connector in self.sources:
            with self.scope(org):
                while await self.store.delete_source_page(org, connector, 500):
                    pass
                await self.provider.delete_nodes([connector], APPS)


async def in_tx(h: Harness, org: str, work: Callable[[str], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """``work`` in one transaction, run again while it loses to another writer."""
    with h.scope(org):
        for attempt in range(200):
            tx = await h.begin()
            try:
                out = await work(tx)
                await h.commit(tx)
                return out
            except Exception as e:
                await h.rollback(tx)
                lost = h.provider.is_write_conflict(e) or h.provider.is_transient_error(e)
                if not lost or attempt == 199:
                    raise
                await asyncio.sleep(0.05)
    raise AssertionError("unreachable: the last attempt raises")


def key(entity: str = "item", external_id: str | None = None) -> RowKey:
    return RowKey(_new_id(), entity, external_id or f"x-{uuid.uuid4().hex[:8]}")


async def put(h: Harness, connector: str, *keys: RowKey, org: str | None = None, **fields: object) -> list[LedgerRow]:
    """Claim the rows and save them with ``fields``; live unless said otherwise."""
    org = org or h.org
    fields.setdefault("state", "live")

    async def work(tx: str) -> list[LedgerRow]:
        claimed = await h.store.lock_rows(tx, org, connector, keys)
        rows = [dataclasses.replace(claimed[k.id], **fields) for k in keys]
        await h.store.save_rows(tx, org, rows)
        return rows

    return await in_tx(h, org, work)


async def read(h: Harness, connector: str, *keys: RowKey, org: str | None = None) -> dict[str, LedgerRow]:
    org = org or h.org
    return await in_tx(h, org, lambda tx: h.store.lock_rows(tx, org, connector, keys))


def upload(h: Harness, connector: str, owner: str, state: str = "waiting", at: int = NOW, **fields: object) -> UploadRow:
    return UploadRow(h.org, connector, _new_id(), owner, state, at, at, **fields)


async def _ids(h: Harness, connector: str, entity: str = "item", limit: int = 100, org: str | None = None) -> list[str]:
    org = org or h.org
    found: list[str] = []
    after = None
    with h.scope(org):
        while True:
            page = await h.store.page(org, connector, entity, after, limit)
            assert len(page.rows) <= limit
            found += [r.id for r in page.rows]
            after = page.next
            if after is None:
                return found


# --- claiming and saving -----------------------------------------------------------------------------------------


async def a_new_key_is_claimed_as_an_undefined_row(h: Harness) -> None:
    source = await h.source()
    k = key("container")
    got = await read(h, source, k)
    assert got == {k.id: LedgerRow(h.org, source, k.id, "container", k.external_id)}


async def every_field_of_a_row_comes_back_as_it_was_saved(h: Harness) -> None:
    source = await h.source()
    k = key()
    full = {
        "kind": "ticket", "state": "deleting", "version": 9_007_199_254_740_991, "access_version": 0, "delete_version": 3,
        "content_digest": "c", "body_digest": "b", "access_digest": "a", "list_digest": "l", "last_change_digest": "h",
        "grant_count": 7, "inherit_from": "container", "pending_inherit_from": "parent", "combine": "all",
        "pending_combine": "any", "pending_container": "Sp ace/é", "pending_parent": "p", "access_state": "unresolved",
        "list_job": "removing", "job_target": "empty", "schema_version": 2, "last_error": "too_deep", "round": 4,
        "session": "s", "swept_round": 3, "restore_id": "r", "access_clients": (("c1", 5), ("c2", 6)),
        "content_clients": (("c3", 7),), "delete_client_id": "c4", "last_request_id": "q", "expires_at": NOW,
        "updated_at": NOW + 1, "content_tag": "t", "problem": "gone", "problem_since": 8, "retry_at": NOW + 2,
        "adds_due": True, "old_text": True,
    }
    [saved] = await put(h, source, k, **full)
    assert (await read(h, source, k))[k.id] == saved
    # and every value can be taken back out again
    [cleared] = await put(h, source, k, **{f: LedgerRow.__dataclass_fields__[f].default for f in full})
    # except the round, which never goes back: a full sync takes a lower one as not sent
    assert (await read(h, source, k))[k.id] == dataclasses.replace(cleared, round=full["round"])


async def a_rolled_back_transaction_leaves_nothing(h: Harness) -> None:
    source = await h.source()
    k = key()

    class Stop(Exception):
        pass

    async def work(tx: str) -> None:
        rows = await h.store.lock_rows(tx, h.org, source, [k])
        await h.store.save_rows(tx, h.org, [dataclasses.replace(rows[k.id], state="live", version=1)])
        raise Stop

    with pytest.raises(Stop):
        await in_tx(h, h.org, work)
    assert await _ids(h, source) == []


async def two_first_writers_of_one_id_one_wins(h: Harness) -> None:
    source = await h.source()
    k = key()
    with h.scope(h.org):
        first = await h.begin()
        rows = await h.store.lock_rows(first, h.org, source, [k])

        async def second(tx: str) -> LedgerRow:
            return (await h.store.lock_rows(tx, h.org, source, [k]))[k.id]

        other = asyncio.create_task(in_tx(h, h.org, second))
        await asyncio.sleep(HELD_S)
        assert not other.done(), "the second writer did not wait for the first one's claim"
        await h.store.save_rows(first, h.org, [dataclasses.replace(rows[k.id], state="live", version=1)])
        await h.commit(first)
    seen = await asyncio.wait_for(other, 60)
    assert (seen.state, seen.version) == ("live", 1), "the second writer did not read what the first one wrote"
    assert await _ids(h, source) == [k.id]


async def two_updates_of_one_row_wait_for_each_other(h: Harness) -> None:
    source = await h.source()
    k = key()
    await put(h, source, k, version=1)

    async def bump(tx: str) -> None:
        row = (await h.store.lock_rows(tx, h.org, source, [k]))[k.id]
        await h.store.save_rows(tx, h.org, [dataclasses.replace(row, version=row.version + 1)])

    with h.scope(h.org):
        first = await h.begin()
        row = (await h.store.lock_rows(first, h.org, source, [k]))[k.id]
        other = asyncio.create_task(in_tx(h, h.org, bump))
        await asyncio.sleep(HELD_S)
        assert not other.done(), "the second update did not wait"
        await h.store.save_rows(first, h.org, [dataclasses.replace(row, version=row.version + 1)])
        await h.commit(first)
    await asyncio.wait_for(other, 60)
    assert (await read(h, source, k))[k.id].version == 3, "an update was lost"


async def writers_of_the_same_rows_in_opposite_orders_all_finish(h: Harness) -> None:
    source = await h.source()
    a, b = key(), key()
    await put(h, source, a, b, version=0)

    async def bump(keys: list[RowKey]) -> None:
        async def work(tx: str) -> None:
            rows = await h.store.lock_rows(tx, h.org, source, keys)
            await h.store.save_rows(tx, h.org, [dataclasses.replace(r, version=r.version + 1) for r in rows.values()])

        await in_tx(h, h.org, work)

    await asyncio.wait_for(asyncio.gather(*[bump([a, b] if i % 2 else [b, a]) for i in range(20)]), 120)
    assert [r.version for r in (await read(h, source, a, b)).values()] == [20, 20]


async def save_never_creates_and_never_crosses_orgs(h: Harness) -> None:
    source = await h.source()
    ghost = LedgerRow(h.org, source, _new_id(), "item", "ghost", state="live")
    with pytest.raises(LookupError):
        await in_tx(h, h.org, lambda tx: h.store.save_rows(tx, h.org, [ghost]))
    k = key()
    [row] = await put(h, source, k, version=1)
    with pytest.raises(ValueError):
        await in_tx(h, h.other_org, lambda tx: h.store.save_rows(tx, h.other_org, [row]))
    theirs = dataclasses.replace(row, org_id=h.other_org, version=9)
    with pytest.raises(LookupError):
        await in_tx(h, h.other_org, lambda tx: h.store.save_rows(tx, h.other_org, [theirs]))
    assert (await read(h, source, k))[k.id].version == 1
    assert await _ids(h, source) == [k.id]


async def marking_rows_unresolved_changes_those_two_fields_of_this_sources_rows_only(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    k, gone, theirs = key(), key(), key()
    [row] = await put(h, source, k, version=7, access_version=3, state="live")
    [other] = await put(h, sibling, theirs, state="live")

    async def mark(tx: str, org: str, connector: str) -> int:
        return await h.store.mark_unresolved(tx, org, connector, [k.id, gone.id, theirs.id], "parent_missing")

    assert await in_tx(h, h.other_org, lambda tx: mark(tx, h.other_org, source)) == 0
    assert (await read(h, source, k))[k.id] == row
    assert await in_tx(h, h.org, lambda tx: mark(tx, h.org, source)) == 1
    assert (await read(h, source, k))[k.id] == dataclasses.replace(
        row, access_state="unresolved", last_error="parent_missing"
    )
    assert (await read(h, sibling, theirs))[theirs.id] == other
    assert await _ids(h, source) == [k.id], "nothing is inserted"


async def a_row_with_something_still_to_send_does_not_expire(h: Harness) -> None:
    source = await h.source()
    done, owing = key(), key()
    await put(h, source, done, state="deleted", expires_at=1)
    await put(h, source, owing, state="deleted", expires_at=1, retry_at=5)
    with h.scope(h.org):
        assert [r.id for r in (await h.store.page_expired(h.org, NOW, None, 10)).rows] == [done.id]


# --- isolation ---------------------------------------------------------------------------------------------------


async def another_org_sees_and_changes_nothing_also_with_the_exact_ids(h: Harness) -> None:
    source = await h.source(ingestCredentials=["c1"])
    thing, parent = key(external_id="t"), key("container", "box")
    await put(h, source, parent)
    [t] = await put(h, source, thing, version=5, list_job="removing", retry_at=1, expires_at=1, container="box",
                    combine="all")
    up = upload(h, source, thing.id)
    session = SessionRow(h.org, source, _new_id(), "sync-1", "open", 1, NOW)

    async def seed(tx: str) -> None:
        await h.store.save_details(tx, h.org, [DetailsRow(h.org, source, thing.id, facts={"type": "x"})])
        await h.store.add_uploads(tx, h.org, [up])
        await h.store.save_session(tx, h.org, session)

    await in_tx(h, h.org, seed)
    org = h.other_org
    s = h.store

    async def probe(tx: str) -> None:
        assert await s.read_details(tx, org, source, [thing.id]) == {}
        assert await s.read_uploads(tx, org, source, [up.upload_id]) == {}
        assert await s.move_upload(tx, org, source, up.upload_id, "waiting", "removing") is False
        assert await s.lock_session(tx, org, source) is None
        assert await s.touch_source(tx, org, source, {"items": 1}) is None
        assert (await s.children(tx, org, source, [parent.id], None, 10)).rows == ()
        assert await s.count_below(tx, org, source, [parent.id], 10) == 0
        assert await s.depth_below(tx, org, source, [parent.id], 10) == 0
        assert await s.ancestors(tx, org, source, thing.id, 10) == []
        assert await s.read_rows(tx, org, source, [thing.id, parent.id]) == {}
        assert await s.source_uses_all(tx, org, source) is False
        assert await s.delete_rows(tx, org, source, [thing.id]) == 0
        assert await s.delete_uploads(tx, org, source, [up.upload_id]) == 0
        assert await s.delete_sessions(tx, org, [session.session_id], NOW) == 0
        for row in (await s.lock_rows(tx, org, source, [thing])).values():
            assert row == LedgerRow(org, source, thing.id, "item", thing.external_id), "another org's row was read"

    class Undo(Exception):
        pass

    async def probe_and_undo(tx: str) -> None:
        await probe(tx)
        raise Undo

    with pytest.raises(Undo):
        await in_tx(h, org, probe_and_undo)
    with h.scope(org):
        assert (await s.page(org, source, "item", None, 10)).rows == ()
        for what in ("deleting", "list_job", "move", "retry"):
            assert (await s.page_due(org, what, NOW, None, 100)).rows == ()
        assert (await s.page_expired(org, NOW, None, 100)).rows == ()
        assert (await s.page_expired_sessions(org, NOW, None, 100)).rows == ()
        assert await s.page_unfinished_uploads(org, NOW + 1, 100) == []
        assert await s.delete_source_page(org, source, 100) == 0

    assert (await read(h, source, thing))[thing.id] == t
    assert (await h.app(h.org, source)).get("ingestSeq") in (None, 0)

    async def still_there(tx: str) -> None:
        assert (await s.read_uploads(tx, h.org, source, [up.upload_id]))[up.upload_id] == up
        assert (await s.read_details(tx, h.org, source, [thing.id]))[thing.id].facts == {"type": "x"}
        assert await s.lock_session(tx, h.org, source) == session

    await in_tx(h, h.org, still_there)


async def another_source_of_the_org_sees_nothing(h: Harness) -> None:
    mine, sibling = await h.source(), await h.source()
    parent, child = key("container", "box"), key(external_id="c")
    await put(h, mine, parent)
    [c] = await put(h, mine, child, version=1, container="box", combine="all")
    # the sibling has its own container under the same external id: what is under mine is not under it
    theirs = key("container", "box")
    await put(h, sibling, theirs)
    assert await _ids(h, sibling) == []

    async def probe(tx: str) -> None:
        assert child.id not in await h.store.lock_rows(tx, h.org, sibling, [child])
        for above in (parent.id, theirs.id):
            assert (await h.store.children(tx, h.org, sibling, [above], None, 10)).rows == ()
            assert await h.store.count_below(tx, h.org, sibling, [above], 10) == 0
        assert await h.store.ancestors(tx, h.org, sibling, child.id, 10) == []
        assert await h.store.read_rows(tx, h.org, sibling, [child.id]) == {}
        assert await h.store.source_uses_all(tx, h.org, sibling) is False
        assert await h.store.delete_rows(tx, h.org, sibling, [child.id]) == 0

    await in_tx(h, h.org, probe)
    with h.scope(h.org):
        assert await h.store.delete_source_page(h.org, sibling, 100) == 1, "only the sibling's own row"
    assert (await read(h, mine, child))[child.id] == c


async def an_empty_org_or_source_is_refused(h: Harness) -> None:
    source = await h.source()
    s, k = h.store, key()
    for org, connector in (("", source), (h.org, "")):
        calls: list[Callable[[str], Awaitable[object]]] = [
            lambda tx, o=org, c=connector: s.lock_rows(tx, o, c, [k]),
            lambda tx, o=org, c=connector: s.touch_source(tx, o, c, {}),
            lambda tx, o=org, c=connector: s.page(o, c, "item", None, 10),
            lambda tx, o=org, c=connector: s.lock_session(tx, o, c),
            lambda tx, o=org, c=connector: s.children(tx, o, c, [k.id], None, 10),
            lambda tx, o=org, c=connector: s.count_below(tx, o, c, [k.id], 10),
            lambda tx, o=org, c=connector: s.ancestors(tx, o, c, k.id, 10),
            lambda tx, o=org, c=connector: s.delete_source_page(o, c, 10),
            lambda tx, o=org, c=connector: s.read_rows(tx, o, c, [k.id]),
            lambda tx, o=org, c=connector: s.delete_rows(tx, o, c, [k.id]),
            lambda tx, o=org, c=connector: s.depth_below(tx, o, c, [k.id], 10),
            lambda tx, o=org, c=connector: s.source_uses_all(tx, o, c),
            lambda tx, o=org, c=connector: s.read_details(tx, o, c, [k.id]),
            lambda tx, o=org, c=connector: s.read_uploads(tx, o, c, [k.id]),
            lambda tx, o=org, c=connector: s.delete_uploads(tx, o, c, [k.id]),
            lambda tx, o=org, c=connector: s.move_upload(tx, o, c, k.id, "waiting", "ready"),
            lambda tx, o=org, c=connector: s.page_due(o, "retry", NOW, None, 10, c),
            lambda tx, o=org, c=connector: s.open_deletes(tx, o, c, 10),
            lambda tx, o=org, c=connector: s.old_texts(tx, o, c, 10),
            lambda tx, o=org, c=connector: s.upload_totals(o, c),
        ]
        if not org:
            calls += [
                lambda tx: s.save_rows(tx, "", []),
                lambda tx: s.save_details(tx, "", []),
                lambda tx: s.page_due("", "retry", NOW, None, 10),
                lambda tx: s.page_expired_sessions("", NOW, None, 10),
                lambda tx: s.delete_sessions(tx, "", [k.id], NOW),
                lambda tx: s.page_expired("", NOW, None, 10),
                lambda tx: s.add_uploads(tx, "", []),
                lambda tx: s.page_unfinished_uploads("", NOW, 10),
                lambda tx: s.save_session(tx, "", SessionRow("", source, k.id, "s", "open", 1, NOW)),
            ]
        for call in calls:
            with pytest.raises(ValueError):
                await in_tx(h, h.org, call)


# --- the source's row --------------------------------------------------------------------------------------------


async def touch_raises_the_counter_and_answers_the_row_after_it(h: Harness) -> None:
    source = await h.source(
        ingestCredentials=["c1", "c2"], orgGrantsAllowed=True, restoreId="r1", resyncRequired=True,
        ingestTotals={"items": 5}, removalsLeft=10, ingestItemLimit=1000, ingestRound=4,
    )
    before = (await h.app(h.org, source)).get("ingestSeq") or 0
    deltas = {"items": 2, "containers": 1, "removing_lists": 1, "removals_left": -3, "round": 1}
    state = await in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, deltas))
    assert state.mode == "push"
    assert (state.org_grants, state.resync_required, state.restore_id) == (True, True, "r1")
    assert state.credentials == ("c1", "c2")
    assert (state.removing_lists, state.removals_left) == (1, 7)
    assert (state.item_limit, state.round) == (1000, 5)
    assert (state.totals["items"], state.totals["containers"]) == (7, 1)
    await in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, {}))
    assert (await h.app(h.org, source))["ingestSeq"] == before + 2
    with pytest.raises(ValueError):
        await in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, {"ingestSeq": 1}))


async def touch_of_a_source_that_is_gone_answers_none_and_creates_nothing(h: Harness) -> None:
    gone = f"crm-{uuid.uuid4().hex[:12]}"
    assert await in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, gone, {"items": 1})) is None
    assert await h.app(h.org, gone) is None


async def a_title_change_leaves_the_fast_filter_current(h: Harness) -> None:
    source = await h.source(**{GENERATION_KEY: 41})
    await in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, {}))
    app = await h.app(h.org, source)
    assert app[GENERATION_KEY] == 41, "the counter of a push is not the structure generation"
    assert app["ingestSeq"] == 1


async def _delete_mark(h: Harness, source: str, tx: str) -> None:
    assert await h.provider.update_node(source, APPS, {"status": "DELETING"}, transaction=tx)


async def a_delete_mark_waits_for_a_push_that_touched_first(h: Harness) -> None:
    source = await h.source()
    with h.scope(h.org):
        push = await h.begin()
        state = await h.store.touch_source(push, h.org, source, {})
        assert state.status != "DELETING"
        mark = asyncio.create_task(in_tx(h, h.org, lambda tx: _delete_mark(h, source, tx)))
        await asyncio.sleep(HELD_S)
        assert not mark.done(), "a delete mark committed while a push held the source"
        await h.commit(push)
    await asyncio.wait_for(mark, 60)
    assert (await h.app(h.org, source))["status"] == "DELETING"


async def a_push_that_touches_after_a_delete_mark_sees_it(h: Harness) -> None:
    source = await h.source()
    with h.scope(h.org):
        mark = await h.begin()
        await _delete_mark(h, source, mark)
        push = asyncio.create_task(in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, {})))
        await asyncio.sleep(HELD_S)
        assert not push.done(), "a push got past a delete mark that had not committed"
        await h.commit(mark)
    assert (await asyncio.wait_for(push, 60)).status == "DELETING"


async def without_explicit_transactions_nothing_is_written(h: Harness) -> None:
    source = await h.source()
    provider, real = h.provider, h.provider.opens_explicit_transaction
    with h.scope(h.org):
        tx = await h.begin()
        provider.opens_explicit_transaction = lambda *_a, **_k: False
        try:
            s, ident = h.store, _new_id()
            row = LedgerRow(h.org, source, ident, "item", "x")
            session = SessionRow(h.org, source, ident, "s", "open", 1, NOW)
            for call in (
                s.lock_rows(tx, h.org, source, [key()]), s.touch_source(tx, h.org, source, {}),
                s.save_rows(tx, h.org, [row]), s.delete_rows(tx, h.org, source, [ident]),
                s.save_details(tx, h.org, [DetailsRow(h.org, source, ident)]),
                s.add_uploads(tx, h.org, [upload(h, source, ident)]), s.move_upload(tx, h.org, source, ident, "waiting", "ready"),
                s.delete_uploads(tx, h.org, source, [ident]), s.lock_session(tx, h.org, source),
                s.save_session(tx, h.org, session), s.delete_sessions(tx, h.org, [ident], NOW),
            ):
                with pytest.raises(ExplicitTransactionsRequired):
                    await call
        finally:
            provider.opens_explicit_transaction = real
            await h.rollback(tx)
    assert await _ids(h, source) == []


# --- details, pages, due and expired rows -------------------------------------------------------------------------


async def details_are_inserted_then_replaced(h: Harness) -> None:
    source = await h.source()
    a, b = _new_id(), _new_id()
    first = DetailsRow(h.org, source, a, attributes={"n": 1, "s": ["é", None]}, facts={"people": [{"email": "a@b"}]})
    await in_tx(h, h.org, lambda tx: h.store.save_details(tx, h.org, [first]))
    assert await in_tx(h, h.org, lambda tx: h.store.read_details(tx, h.org, source, [a, b])) == {a: first}
    second = DetailsRow(h.org, source, a, facts={})
    await in_tx(h, h.org, lambda tx: h.store.save_details(tx, h.org, [second]))
    assert await in_tx(h, h.org, lambda tx: h.store.read_details(tx, h.org, source, [a])) == {a: second}


async def paging_while_rows_are_added_skips_and_repeats_nothing(h: Harness) -> None:
    source = await h.source()
    first = [key() for _ in range(25)]
    await put(h, source, *first)
    await put(h, source, key("container"))
    found: list[str] = []
    after = None
    for _ in range(100):
        with h.scope(h.org):
            page = await h.store.page(h.org, source, "item", after, 4)
        assert len(page.rows) <= 4
        found += [r.id for r in page.rows]
        await put(h, source, key(), key())
        after = page.next
        if after is None or len(found) > 80:
            break
    assert len(found) == len(set(found)), "a row came back twice"
    assert found == sorted(found)
    last = found[-1] if after is not None else None
    missed = [k.id for k in first if k.id not in found and (last is None or k.id <= last)]
    assert not missed, "a row that was there all along was skipped"


async def due_rows_are_the_unfinished_ones_and_no_finished_row_is_read(h: Harness) -> None:
    source = await h.source()
    await put(h, source, *[key() for _ in range(300)])
    deleting, listing, moving, under, later, sooner, not_yet = (key() for _ in range(7))
    await put(h, source, deleting, state="deleting", updated_at=1)
    await put(h, source, listing, list_job="removing", updated_at=2)
    await put(h, source, moving, pending_container="box", updated_at=3)
    await put(h, source, under, pending_parent="p", updated_at=4)
    await put(h, source, later, retry_at=20)
    await put(h, source, sooner, retry_at=10)
    await put(h, source, not_yet, retry_at=NOW + 1)
    wanted = {"deleting": [deleting.id], "list_job": [listing.id], "move": [moving.id, under.id],
              "retry": [sooner.id, later.id]}
    for what, ids in wanted.items():
        got: list[LedgerRow] = []

        async def ask(what: str = what, got: list = got) -> None:
            got.extend((await h.store.page_due(h.org, what, NOW, None, 100)).rows)

        with h.scope(h.org):
            examined = await h.rows_examined(h.org, ask)
            assert [r.id for r in got] == ids, what
            one_by_one, after = [], None
            for _ in range(10):
                page = await h.store.page_due(h.org, what, NOW, after, 1)
                one_by_one += [r.id for r in page.rows]
                after = page.next
                if after is None:
                    break
            assert one_by_one == ids, f"{what}: the cursor lost or repeated a row"
        assert examined < 50, f"page_due({what}) read {examined} rows among 300 finished ones"


async def expired_rows_come_oldest_first_in_pages(h: Harness) -> None:
    source = await h.source()
    keys = [key() for _ in range(5)]
    for k, at in zip(keys, (30, 10, 20, 10, NOW + 1), strict=True):
        await put(h, source, k, state="deleted", expires_at=at)
    await put(h, source, *[key() for _ in range(300)])
    found: list[str] = []
    after = None

    async def ask() -> None:
        await h.store.page_expired(h.org, NOW, None, 3)

    with h.scope(h.org):
        examined = await h.rows_examined(h.org, ask)
        assert 3 <= examined < 50, f"page_expired read {examined} rows for 3 among 300 that do not expire"
        for _ in range(10):
            page = await h.store.page_expired(h.org, NOW, after, 3)
            found += [r.id for r in page.rows]
            after = page.next
            if after is None:
                break
    assert found == [*sorted([keys[1].id, keys[3].id]), keys[2].id, keys[0].id]


# --- uploads and sessions ----------------------------------------------------------------------------------------


async def an_upload_moves_only_from_the_state_it_was_read_in(h: Harness) -> None:
    source = await h.source()
    row = upload(h, source, _new_id(), file_name="é.pdf", size=0, sha256="0" * 64, list_count=2, link_until=NOW)
    await in_tx(h, h.org, lambda tx: h.store.add_uploads(tx, h.org, [row]))

    def move(expect: str, to: str, **fields: object) -> Awaitable[bool]:
        return in_tx(h, h.org, lambda tx: h.store.move_upload(tx, h.org, source, row.upload_id, expect, to, **fields))

    async def stored() -> UploadRow:
        return (await in_tx(h, h.org, lambda tx: h.store.read_uploads(tx, h.org, source, [row.upload_id])))[row.upload_id]

    assert await stored() == row
    assert await move("waiting", "ready", document_id="d1", updated_at=NOW + 1) is True
    ready = dataclasses.replace(row, state="ready", document_id="d1", updated_at=NOW + 1)
    assert await stored() == ready
    assert await move("waiting", "removing", document_id="d2") is False
    assert await stored() == ready, "a lost move wrote something"
    assert await in_tx(h, h.org, lambda tx: h.store.move_upload(tx, h.org, source, _new_id(), "ready", "kept")) is False
    for bad in ({"org_id": h.other_org}, {"connector_id": "x"}, {"upload_id": "x"}, {"owner_id": "x"}, {"nothing": 1}):
        with pytest.raises(ValueError):
            await move("ready", "kept", **bad)
    won = await asyncio.gather(move("ready", "kept"), move("ready", "removing"))
    assert sorted(won) == [False, True]


async def unfinished_uploads_are_listed_without_reading_kept_ones(h: Harness) -> None:
    source = await h.source()
    kept = [upload(h, source, _new_id(), "kept", at=1) for _ in range(300)]
    due = [upload(h, source, _new_id(), state, at=at) for state, at in (("ready", 5), ("waiting", 3), ("removing", 4))]
    fresh = upload(h, source, _new_id(), at=NOW)
    await in_tx(h, h.org, lambda tx: h.store.add_uploads(tx, h.org, [*kept, *due, fresh]))
    got: list[UploadRow] = []

    async def ask() -> None:
        got.extend(await h.store.page_unfinished_uploads(h.org, NOW - 1, 100))

    with h.scope(h.org):
        examined = await h.rows_examined(h.org, ask)
    assert got == [due[1], due[2], due[0]]
    assert examined < 50, f"read {examined} rows among 300 kept ones"


async def the_open_session_is_the_one_locked(h: Harness) -> None:
    source = await h.source()

    def lock() -> Awaitable[SessionRow | None]:
        return in_tx(h, h.org, lambda tx: h.store.lock_session(tx, h.org, source))

    def save(row: SessionRow) -> Awaitable[None]:
        return in_tx(h, h.org, lambda tx: h.store.save_session(tx, h.org, row))

    assert await lock() is None
    row = SessionRow(h.org, source, _new_id(), "nightly", "open", 3, NOW, counts={"items": 4})
    await save(row)
    assert await lock() == row
    await save(dataclasses.replace(row, state="completed", hold_id="h", expires_at=NOW))
    assert await lock() is None


# --- what is under what ------------------------------------------------------------------------------------------


async def _tree(h: Harness, source: str) -> dict[str, LedgerRow]:
    """box > shelf; box holds a and b; b is also under the item a."""
    places = {"box": ("container", {}), "shelf": ("container", {"parent": "box"}), "other": ("container", {}),
              "a": ("item", {"container": "box"}), "b": ("item", {"container": "box", "parent": "a"})}
    rows = {}
    for name, (entity, place) in places.items():
        [rows[name]] = await put(h, source, key(entity, name), **place)
    return rows


async def _below(h: Harness, source: str, *ids: str) -> tuple[list[str], int]:
    async def work(tx: str) -> tuple[list[str], int]:
        found: list[str] = []
        after = None
        while True:
            page = await h.store.children(tx, h.org, source, ids, after, 2)
            assert len(page.rows) <= 2
            found += [r.external_id for r in page.rows]
            after = page.next
            if after is None:
                break
        return found, await h.store.count_below(tx, h.org, source, ids, 100)

    found, count = await in_tx(h, h.org, work)
    assert len(found) == len(set(found))
    return sorted(found), count


async def _above(h: Harness, source: str, row: LedgerRow, cap: int = 21) -> list[str]:
    rows = await in_tx(h, h.org, lambda tx: h.store.ancestors(tx, h.org, source, row.id, cap))
    return [r.external_id for r in rows]


async def _depth(h: Harness, source: str, row: LedgerRow, cap: int = 21) -> int:
    return await in_tx(h, h.org, lambda tx: h.store.depth_below(tx, h.org, source, [row.id], cap))


async def _again(h: Harness, source: str, row: LedgerRow, **fields: object) -> None:
    await put(h, source, RowKey(row.id, row.entity, row.external_id), **fields)


async def children_counts_and_ancestors_follow_the_rows(h: Harness) -> None:
    source = await h.source()
    t = await _tree(h, source)
    assert await _below(h, source, t["box"].id) == (["a", "b", "shelf"], 3)
    assert await _below(h, source, t["a"].id) == (["b"], 1)
    assert await _below(h, source, t["box"].id, t["a"].id) == (["a", "b", "shelf"], 2)
    assert await _above(h, source, t["b"]) == ["a"]
    assert await _above(h, source, t["shelf"]) == ["box"]
    assert await _above(h, source, t["box"]) == []
    assert await in_tx(h, h.org, lambda tx: h.store.count_below(tx, h.org, source, [t["box"].id], 2)) == 2
    assert [await _depth(h, source, t[n]) for n in ("box", "a", "b", "other")] == [1, 1, 0, 0]
    await _again(h, source, t["b"], state="deleting")
    assert await _below(h, source, t["a"].id) == (["b"], 1)
    await _again(h, source, t["b"], state="deleted")
    assert await _below(h, source, t["a"].id) == ([], 0)


async def children_counts_and_ancestors_follow_a_pending_move(h: Harness) -> None:
    source = await h.source()
    t = await _tree(h, source)
    # shelf moves under other, b under no parent into other; the rows still hold the old places
    await _again(h, source, t["shelf"], pending_parent="other")
    await _again(h, source, t["b"], pending_container="other")
    assert await _below(h, source, t["box"].id) == (["a"], 1)
    assert await _below(h, source, t["a"].id) == ([], 0)
    assert await _below(h, source, t["other"].id) == (["b", "shelf"], 2)
    assert await _above(h, source, t["shelf"]) == ["other"]
    assert await _above(h, source, t["b"]) == []


async def depth_counts_levels_and_stops_at_the_cap(h: Harness) -> None:
    source = await h.source()
    chain = [key("container", f"d{i}") for i in range(5)]
    top, *_ = await put(h, source, chain[0])
    for i in range(1, 5):
        await put(h, source, chain[i], parent=f"d{i - 1}")
    await put(h, source, key("container", "side"), parent="d0")
    assert await _depth(h, source, top) == 4
    assert await _depth(h, source, top, cap=2) == 2


async def ancestors_stop_at_the_cap_and_a_loop_shows(h: Harness) -> None:
    source = await h.source()
    rows = []
    for name, parent in (("c0", "c1"), ("c1", "c2"), ("c2", None)):
        rows += await put(h, source, key("container", name), parent=parent)
    assert await _above(h, source, rows[0]) == ["c1", "c2"]
    assert await _above(h, source, rows[0], cap=1) == ["c1"]
    await _again(h, source, rows[2], parent="c0")
    looped = await _above(h, source, rows[0], cap=7)
    assert len(looped) <= 7
    assert "c0" in looped


async def what_is_under_is_read_without_the_rest_of_the_source(h: Harness) -> None:
    source = await h.source()
    t = await _tree(h, source)
    await put(h, source, *[key() for _ in range(300)])
    box, b = t["box"].id, t["b"].id
    calls: dict[str, Callable[[str], Awaitable[object]]] = {
        "children": lambda tx: h.store.children(tx, h.org, source, [box], None, 10),
        "count_below": lambda tx: h.store.count_below(tx, h.org, source, [box], 100),
        "ancestors": lambda tx: h.store.ancestors(tx, h.org, source, b, 21),
        "page": lambda _tx: h.store.page(h.org, source, "container", None, 10),
    }
    for name, call in calls.items():
        with h.scope(h.org):
            tx = await h.begin()
            examined = await h.rows_examined(h.org, lambda c=call, t_=tx: c(t_))
            await h.rollback(tx)
        assert 1 <= examined < 50, f"{name} read {examined} rows for a few among 300"


async def the_profile_counts_the_rows_that_are_read(h: Harness) -> None:
    """Guards every ``rows_examined`` check: a harness that answered 0 would pass them all."""
    source = await h.source()
    await put(h, source, *[key() for _ in range(100)])

    async def ask() -> None:
        await h.store.page(h.org, source, "item", None, 100)

    with h.scope(h.org):
        assert await h.rows_examined(h.org, ask) >= 100


# --- reading without a lock, and what clean-up takes ---------------------------------------------------------------


async def a_plain_read_neither_locks_nor_creates(h: Harness) -> None:
    source = await h.source()
    k, missing = key(), key()
    [row] = await put(h, source, k, version=3)

    async def ask(tx: str) -> dict[str, LedgerRow]:
        return await h.store.read_rows(tx, h.org, source, [k.id, missing.id])

    with h.scope(h.org):
        holder = await h.begin()
        await h.store.lock_rows(holder, h.org, source, [k])
        assert await asyncio.wait_for(in_tx(h, h.org, ask), 10) == {k.id: row}
        await h.rollback(holder)
    assert await _ids(h, source) == [k.id]


async def uses_all_follows_the_live_rows(h: Harness) -> None:
    source = await h.source()
    k = key()

    async def uses() -> bool:
        return await in_tx(h, h.org, lambda tx: h.store.source_uses_all(tx, h.org, source))

    await put(h, source, key(), k)
    assert await uses() is False
    for fields, expected in (
        ({"combine": "all"}, True), ({"combine": "any"}, False), ({"combine": "any", "pending_combine": "all"}, True),
        ({"combine": "all", "state": "deleted"}, False), ({"combine": "all", "state": "swept"}, False),
        ({"combine": "all", "state": "deleting"}, True),
    ):
        await put(h, source, k, **{"pending_combine": None, **fields})
        assert await uses() is expected, fields


async def expired_rows_go_with_their_details(h: Harness) -> None:
    source = await h.source()
    gone, kept = key(), key()
    await put(h, source, gone, kept, state="deleted", expires_at=1)

    async def work(tx: str) -> int:
        await h.store.lock_rows(tx, h.org, source, [gone])
        await h.store.save_details(tx, h.org, [DetailsRow(h.org, source, i, facts={}) for i in (gone.id, kept.id)])
        return await h.store.delete_rows(tx, h.org, source, [gone.id, _new_id()])

    assert await in_tx(h, h.org, work) == 1
    assert await _ids(h, source) == [kept.id]
    assert list(await in_tx(h, h.org, lambda tx: h.store.read_details(tx, h.org, source, [gone.id, kept.id]))) == [kept.id]


async def only_removing_uploads_are_deleted(h: Harness) -> None:
    source = await h.source()
    ups = [upload(h, source, _new_id(), state) for state in ("waiting", "ready", "kept", "removing")]
    ids = [u.upload_id for u in ups]
    await in_tx(h, h.org, lambda tx: h.store.add_uploads(tx, h.org, ups))
    assert await in_tx(h, h.org, lambda tx: h.store.delete_uploads(tx, h.org, source, ids)) == 1
    assert set(await in_tx(h, h.org, lambda tx: h.store.read_uploads(tx, h.org, source, ids))) == set(ids[:3])


async def expired_sessions_are_listed_and_only_finished_ones_deleted(h: Harness) -> None:
    source = await h.source()

    def session(state: str, expires: int | None) -> SessionRow:
        return SessionRow(h.org, source, _new_id(), f"sync-{expires}-{state}", state, 1, NOW, expires_at=expires)

    rows = [session("completed", 20), session("open", 10), session("aborted", NOW + 1), session("completed", None)]
    for row in rows:
        await in_tx(h, h.org, lambda tx, r=row: h.store.save_session(tx, h.org, r))
    found: list[str] = []
    after = None
    with h.scope(h.org):
        for _ in range(10):
            page = await h.store.page_expired_sessions(h.org, NOW, after, 1)
            found += [r.session_id for r in page.rows]
            after = page.next
            if after is None:
                break
    assert found == [rows[1].session_id, rows[0].session_id]
    ids = [r.session_id for r in rows]
    assert await in_tx(h, h.org, lambda tx: h.store.delete_sessions(tx, h.org, ids, NOW)) == 1
    with h.scope(h.org):
        assert [r.session_id for r in (await h.store.page_expired_sessions(h.org, NOW + 2, None, 10)).rows] == \
            [rows[1].session_id, rows[2].session_id]


# --- writers that overlap, and ids that are taken ------------------------------------------------------------------


async def two_overlapping_touches_both_count(h: Harness) -> None:
    source = await h.source()
    deltas = {"items": 1, "removing_lists": 1, "removals_left": 2, "round": 1}
    with h.scope(h.org):
        first = await h.begin()
        await h.store.touch_source(first, h.org, source, deltas)
        other = asyncio.create_task(in_tx(h, h.org, lambda tx: h.store.touch_source(tx, h.org, source, deltas)))
        await asyncio.sleep(HELD_S)
        assert not other.done(), "the second touch did not wait"
        await h.commit(first)
    state = await asyncio.wait_for(other, 60)
    assert (state.totals["items"], state.removing_lists, state.removals_left, state.round) == (2, 2, 4, 2)


async def a_second_lock_of_the_open_session_waits(h: Harness) -> None:
    source = await h.source()
    row = SessionRow(h.org, source, _new_id(), "nightly", "open", 1, NOW)
    await in_tx(h, h.org, lambda tx: h.store.save_session(tx, h.org, row))

    def lock(tx: str) -> Awaitable[SessionRow | None]:
        return h.store.lock_session(tx, h.org, source)

    with h.scope(h.org):
        first = await h.begin()
        await lock(first)
        other = asyncio.create_task(in_tx(h, h.org, lock))
        await asyncio.sleep(HELD_S)
        assert not other.done(), "a second holder of the session did not wait"
        await h.store.save_session(first, h.org, dataclasses.replace(row, state="completed"))
        await h.commit(first)
    assert await asyncio.wait_for(other, 60) is None, "the second one read the session as it was before"


async def a_row_of_another_org_is_refused_by_every_save(h: Harness) -> None:
    source = await h.source()
    ident = _new_id()
    calls: tuple[Callable[[str], Awaitable[object]], ...] = (
        lambda tx: h.store.save_rows(tx, h.org, [LedgerRow(h.other_org, source, ident, "item", "x")]),
        lambda tx: h.store.save_details(tx, h.org, [DetailsRow(h.other_org, source, ident)]),
        lambda tx: h.store.add_uploads(tx, h.org, [dataclasses.replace(upload(h, source, ident), org_id=h.other_org)]),
        lambda tx: h.store.save_session(tx, h.org, SessionRow(h.other_org, source, ident, "s", "open", 1, NOW)),
    )
    for call in calls:
        with pytest.raises(ValueError):
            await in_tx(h, h.org, call)


async def writing_under_a_taken_id_changes_nothing_of_its_owner(h: Harness) -> None:
    mine, sibling, foreign = await h.source(), await h.source(), await h.source(h.other_org)
    k = key()
    [row] = await put(h, mine, k, version=1)
    details = DetailsRow(h.org, mine, k.id, facts={"v": "mine"})
    up = upload(h, mine, k.id)
    session = SessionRow(h.org, mine, _new_id(), "s", "open", 1, NOW)

    async def seed(tx: str) -> None:
        await h.store.save_details(tx, h.org, [details])
        await h.store.add_uploads(tx, h.org, [up])
        await h.store.save_session(tx, h.org, session)

    await in_tx(h, h.org, seed)
    for org, source in ((h.org, sibling), (h.other_org, foreign)):
        over = {"org_id": org, "connector_id": source}
        writes: tuple[Callable[[str], Awaitable[object]], ...] = (
            lambda tx, o=org, v=over: h.store.save_rows(tx, o, [dataclasses.replace(row, version=9, **v)]),
            lambda tx, o=org, v=over: h.store.save_details(tx, o, [dataclasses.replace(details, facts={"v": "x"}, **v)]),
            lambda tx, o=org, v=over: h.store.add_uploads(tx, o, [dataclasses.replace(up, file_name="x", **v)]),
            lambda tx, o=org, v=over: h.store.save_session(tx, o, dataclasses.replace(session, sync_id="x", **v)),
        )
        for write in writes:
            # Refused, or written as a row of the writer's own where ids are kept per org: either is fine, and each
            # store says it in its own way. What must hold is checked below.
            with contextlib.suppress(Exception):
                await in_tx(h, org, write)

    async def unchanged(tx: str) -> None:
        assert (await h.store.read_rows(tx, h.org, mine, [k.id]))[k.id] == row
        assert await h.store.read_details(tx, h.org, mine, [k.id]) == {k.id: details}
        assert await h.store.read_uploads(tx, h.org, mine, [up.upload_id]) == {up.upload_id: up}
        assert await h.store.lock_session(tx, h.org, mine) == session

    await in_tx(h, h.org, unchanged)


# --- a push against a delete, as a whole ---------------------------------------------------------------------------


async def _push(h: Harness, source: str, k: RowKey, tx: str) -> bool:
    """Claim, write, raise the counter, read the source's state: False, with the transaction rolled back, when it is
    being deleted."""
    rows = await h.store.lock_rows(tx, h.org, source, [k])
    await h.store.save_rows(tx, h.org, [dataclasses.replace(rows[k.id], state="live", container="box")])
    state = await h.store.touch_source(tx, h.org, source, {"items": 1})
    if state.status == "DELETING":
        raise _Refused
    return True


class _Refused(Exception):
    pass


async def _mark_if_idle(h: Harness, source: str, tx: str) -> None:
    """The delete's mark, a compare-and-set as the product writes it."""
    assert await h.provider.update_node_fields_if_match(
        source, APPS, {"status": "DELETING"}, {"status": None}, transaction=tx)


async def _listed(h: Harness, source: str, box: str) -> tuple[list[str], list[str]]:
    with h.scope(h.org):
        paged = [r.id for r in (await h.store.page(h.org, source, "item", None, 10)).rows]
    under = await in_tx(h, h.org, lambda tx: h.store.children(tx, h.org, source, [box], None, 10))
    return paged, [r.id for r in under.rows]


async def a_push_that_commits_before_the_mark_is_in_the_deletes_listing(h: Harness) -> None:
    source = await h.source()
    box, k = key("container", "box"), key()
    await put(h, source, box)
    with h.scope(h.org):
        push = await h.begin()
        await _push(h, source, k, push)
        mark = asyncio.create_task(in_tx(h, h.org, lambda tx: _mark_if_idle(h, source, tx)))
        await asyncio.sleep(HELD_S)
        assert not mark.done(), "a delete mark committed while a push held the source"
        await h.commit(push)
    await asyncio.wait_for(mark, 60)
    assert await _listed(h, source, box.id) == ([k.id], [k.id])


async def a_push_that_comes_after_the_mark_leaves_no_row(h: Harness) -> None:
    source = await h.source()
    box, k = key("container", "box"), key()
    await put(h, source, box)
    with h.scope(h.org):
        mark = await h.begin()
        await _mark_if_idle(h, source, mark)
        push = asyncio.create_task(in_tx(h, h.org, lambda tx: _push(h, source, k, tx)))
        await asyncio.sleep(HELD_S)
        assert not push.done(), "a push got past a delete mark that had not committed"
        await h.commit(mark)
    with pytest.raises(_Refused):
        await asyncio.wait_for(push, 60)
    assert await _listed(h, source, box.id) == ([], [])


# --- removing a source -------------------------------------------------------------------------------------------


async def a_source_is_removed_in_pages_from_all_four_tables(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    rows = [key() for _ in range(3)]
    await put(h, source, *rows)
    kept = key()
    await put(h, sibling, kept)
    up = upload(h, source, rows[0].id, "removing")
    their_up = upload(h, sibling, kept.id, "removing")
    their_session = SessionRow(h.org, sibling, _new_id(), "s", "open", 1, NOW)

    async def seed(tx: str) -> None:
        await h.store.save_details(tx, h.org, [DetailsRow(h.org, source, rows[0].id, facts={})])
        await h.store.add_uploads(tx, h.org, [up])
        await h.store.save_session(tx, h.org, SessionRow(h.org, source, _new_id(), "s", "open", 1, NOW))
        await h.store.save_details(tx, h.org, [DetailsRow(h.org, sibling, kept.id, facts={})])
        await h.store.add_uploads(tx, h.org, [their_up])
        await h.store.save_session(tx, h.org, their_session)

    await in_tx(h, h.org, seed)
    removed = []
    with h.scope(h.org):
        for _ in range(10):
            removed.append(await h.store.delete_source_page(h.org, source, 2))
            if not removed[-1]:
                break
    assert sum(removed) == 6
    assert max(removed) <= 2
    assert removed[-1] == 0
    assert await _ids(h, source) == []
    assert await _ids(h, sibling) == [kept.id]

    async def gone(tx: str) -> None:
        assert await h.store.read_details(tx, h.org, source, [rows[0].id]) == {}
        assert await h.store.read_uploads(tx, h.org, source, [up.upload_id]) == {}
        assert await h.store.lock_session(tx, h.org, source) is None
        assert list(await h.store.read_details(tx, h.org, sibling, [kept.id])) == [kept.id]
        assert list(await h.store.read_uploads(tx, h.org, sibling, [their_up.upload_id])) == [their_up.upload_id]
        assert await h.store.lock_session(tx, h.org, sibling) == their_session

    await in_tx(h, h.org, gone)


# --- a row that goes while another writer waits for it -------------------------------------------------------------


async def a_push_that_meets_the_removal_of_its_row_gets_a_fresh_one(h: Harness) -> None:
    source = await h.source()
    k = key()
    for _ in range(3):
        await put(h, source, k, state="deleted", version=4)
        with h.scope(h.org):
            first = await h.begin()
            await h.store.lock_rows(first, h.org, source, [k])

            async def push(tx: str) -> LedgerRow | None:
                return (await h.store.lock_rows(tx, h.org, source, [k])).get(k.id)

            other = asyncio.create_task(in_tx(h, h.org, push))
            await asyncio.sleep(HELD_S)
            assert not other.done(), "the push did not wait for the row"
            assert await h.store.delete_rows(first, h.org, source, [k.id]) == 1
            await h.commit(first)
        seen = await asyncio.wait_for(other, 60)
        assert seen == LedgerRow(h.org, source, k.id, k.entity, k.external_id)


# --- what clean-up takes, asked by somebody else -------------------------------------------------------------------


async def nothing_ready_to_go_is_taken_by_another_org_or_source(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    k = key()
    await put(h, source, k)
    up = upload(h, source, k.id, "removing")
    session = SessionRow(h.org, source, _new_id(), "s", "completed", 1, NOW, expires_at=1)
    details = DetailsRow(h.org, source, k.id, facts={"type": "x"})

    async def seed(tx: str) -> None:
        await h.store.add_uploads(tx, h.org, [up])
        await h.store.save_session(tx, h.org, session)
        await h.store.save_details(tx, h.org, [details])

    await in_tx(h, h.org, seed)

    async def other_org(tx: str) -> None:
        assert await h.store.delete_uploads(tx, h.other_org, source, [up.upload_id]) == 0
        assert await h.store.delete_sessions(tx, h.other_org, [session.session_id], NOW) == 0

    async def other_source(tx: str) -> None:
        assert await h.store.read_uploads(tx, h.org, sibling, [up.upload_id]) == {}
        assert await h.store.read_details(tx, h.org, sibling, [k.id]) == {}
        assert await h.store.move_upload(tx, h.org, sibling, up.upload_id, "removing", "kept") is False
        assert await h.store.delete_uploads(tx, h.org, sibling, [up.upload_id]) == 0

    async def still_there(tx: str) -> None:
        assert await h.store.read_uploads(tx, h.org, source, [up.upload_id]) == {up.upload_id: up}
        assert await h.store.read_details(tx, h.org, source, [k.id]) == {k.id: details}

    await in_tx(h, h.other_org, other_org)
    await in_tx(h, h.org, other_source)
    await in_tx(h, h.org, still_there)
    with h.scope(h.org):
        assert [r.session_id for r in (await h.store.page_expired_sessions(h.org, NOW, None, 10)).rows] == \
            [session.session_id]


async def due_rows_of_one_source_leave_out_the_others(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    mine, theirs = [key() for _ in range(3)], [key() for _ in range(3)]
    await put(h, source, *mine, state="deleting", updated_at=5)
    await put(h, sibling, *theirs, state="deleting", updated_at=5)
    with h.scope(h.org):
        found: list[str] = []
        after = None
        for _ in range(10):
            page = await h.store.page_due(h.org, "deleting", NOW, after, 2, source)
            assert len(page.rows) <= 2
            found += [r.id for r in page.rows]
            after = page.next
            if after is None:
                break
        everyone = (await h.store.page_due(h.org, "deleting", NOW, None, 100)).rows
    assert found == sorted(k.id for k in mine)
    assert {r.id for r in everyone} == {k.id for k in (*mine, *theirs)}


async def open_deletes_are_the_sources_own_and_read_in_the_transaction(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    mine = [key() for _ in range(3)]
    await put(h, source, *mine[:2], state="deleting", updated_at=5)
    await put(h, source, mine[2])
    await put(h, source, *[key() for _ in range(300)], state="deleted", updated_at=5)
    await put(h, sibling, key(), state="deleting", updated_at=5)

    async def found(tx: str, org: str = h.org, connector: str = source, limit: int = 10) -> set[str]:
        return {r.id for r in await h.store.open_deletes(tx, org, connector, limit)}

    async def work(tx: str) -> None:
        assert await found(tx) == {mine[0].id, mine[1].id}
        assert len(await h.store.open_deletes(tx, h.org, source, 1)) == 1
        row = (await h.store.lock_rows(tx, h.org, source, [mine[2]]))[mine[2].id]
        await h.store.save_rows(tx, h.org, [dataclasses.replace(row, state="deleting", updated_at=6)])
        assert await found(tx) == {k.id for k in mine}

    await in_tx(h, h.org, work)

    async def other_org(tx: str) -> None:
        assert await found(tx, h.other_org) == set()

    await in_tx(h, h.other_org, other_org)
    with h.scope(h.org):
        tx = await h.begin()
        examined = await h.rows_examined(h.org, lambda: h.store.open_deletes(tx, h.org, source, 10))
        await h.rollback(tx)
    assert 1 <= examined < 50, f"read {examined} rows for 3 open deletes among 300 finished ones"


async def old_texts_are_the_sources_own_and_no_other_row_is_read(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    mine = [key() for _ in range(3)]
    await put(h, source, *mine[:2], old_text=True)
    await put(h, source, mine[2])
    await put(h, source, *[key() for _ in range(300)])
    await put(h, sibling, key(), old_text=True)

    async def found(tx: str, org: str = h.org, connector: str = source, limit: int = 10) -> set[str]:
        return {r.id for r in await h.store.old_texts(tx, org, connector, limit)}

    async def work(tx: str) -> None:
        assert await found(tx) == {mine[0].id, mine[1].id}
        assert len(await found(tx, limit=1)) == 1
        rows = await h.store.lock_rows(tx, h.org, source, [mine[0], mine[2]])
        await h.store.save_rows(tx, h.org, [
            dataclasses.replace(rows[mine[0].id], old_text=False), dataclasses.replace(rows[mine[2].id], old_text=True),
        ])
        assert await found(tx) == {mine[1].id, mine[2].id}

    await in_tx(h, h.org, work)

    async def other_org(tx: str) -> None:
        assert await found(tx, h.other_org) == set()

    await in_tx(h, h.other_org, other_org)
    with h.scope(h.org):
        tx = await h.begin()
        examined = await h.rows_examined(h.org, lambda: h.store.old_texts(tx, h.org, source, 10))
        await h.rollback(tx)
    assert 1 <= examined < 50, f"read {examined} rows for 2 old texts among 300 other rows"


async def upload_totals_count_what_is_still_open(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    theirs = await h.source(h.other_org)
    mine = [
        upload(h, source, _new_id(), "waiting", size=5), upload(h, source, _new_id(), "ready", size=7),
        upload(h, source, _new_id(), "waiting"), upload(h, source, _new_id(), "removing", size=100),
        *[upload(h, source, _new_id(), "kept", size=100) for _ in range(300)],
    ]
    await in_tx(h, h.org, lambda tx: h.store.add_uploads(tx, h.org, [*mine, upload(h, sibling, _new_id(), size=11)]))
    other = UploadRow(h.other_org, theirs, _new_id(), _new_id(), "waiting", NOW, NOW, size=1000)
    await in_tx(h, h.other_org, lambda tx: h.store.add_uploads(tx, h.other_org, [other]))

    async def totals(connector: str | None, org: str = h.org) -> tuple[int, int]:
        with h.scope(org):
            return await h.store.upload_totals(org, connector)

    assert await totals(source) == (3, 12)
    assert await totals(None) == (4, 23)
    assert await totals(None, h.other_org) == (1, 1000)
    assert await totals(source, h.other_org) == (0, 0)
    # A move changes what is counted.
    ready, gone = mine[0].upload_id, mine[1].upload_id
    await in_tx(h, h.org, lambda tx: h.store.move_upload(tx, h.org, source, ready, "waiting", "ready", size=6))
    await in_tx(h, h.org, lambda tx: h.store.move_upload(tx, h.org, source, gone, "ready", "kept"))
    assert await totals(source) == (2, 6)
    with h.scope(h.org):
        for connector in (source, None):
            examined = await h.rows_examined(h.org, lambda c=connector: h.store.upload_totals(h.org, c))
            assert 1 <= examined < 50, f"read {examined} rows for a few open uploads beside 300 kept ones"


async def a_page_of_children_does_not_read_the_rest_of_them(h: Harness) -> None:
    source = await h.source()
    box = key("container", "wide")
    await put(h, source, box)
    await put(h, source, *[key() for _ in range(300)], container="wide")
    with h.scope(h.org):
        tx = await h.begin()
        examined = await h.rows_examined(h.org, lambda: h.store.children(tx, h.org, source, [box.id], None, 10))
        await h.rollback(tx)
    assert 1 <= examined < 100, f"a page of 10 read {examined} of 300 children"


CASES: tuple[Callable[[Harness], Awaitable[None]], ...] = (
    a_new_key_is_claimed_as_an_undefined_row,
    every_field_of_a_row_comes_back_as_it_was_saved,
    a_rolled_back_transaction_leaves_nothing,
    two_first_writers_of_one_id_one_wins,
    two_updates_of_one_row_wait_for_each_other,
    writers_of_the_same_rows_in_opposite_orders_all_finish,
    save_never_creates_and_never_crosses_orgs,
    another_org_sees_and_changes_nothing_also_with_the_exact_ids,
    another_source_of_the_org_sees_nothing,
    an_empty_org_or_source_is_refused,
    touch_raises_the_counter_and_answers_the_row_after_it,
    touch_of_a_source_that_is_gone_answers_none_and_creates_nothing,
    a_title_change_leaves_the_fast_filter_current,
    a_delete_mark_waits_for_a_push_that_touched_first,
    a_push_that_touches_after_a_delete_mark_sees_it,
    without_explicit_transactions_nothing_is_written,
    details_are_inserted_then_replaced,
    paging_while_rows_are_added_skips_and_repeats_nothing,
    due_rows_are_the_unfinished_ones_and_no_finished_row_is_read,
    expired_rows_come_oldest_first_in_pages,
    an_upload_moves_only_from_the_state_it_was_read_in,
    unfinished_uploads_are_listed_without_reading_kept_ones,
    the_open_session_is_the_one_locked,
    children_counts_and_ancestors_follow_the_rows,
    children_counts_and_ancestors_follow_a_pending_move,
    depth_counts_levels_and_stops_at_the_cap,
    ancestors_stop_at_the_cap_and_a_loop_shows,
    what_is_under_is_read_without_the_rest_of_the_source,
    the_profile_counts_the_rows_that_are_read,
    a_plain_read_neither_locks_nor_creates,
    uses_all_follows_the_live_rows,
    expired_rows_go_with_their_details,
    only_removing_uploads_are_deleted,
    expired_sessions_are_listed_and_only_finished_ones_deleted,
    two_overlapping_touches_both_count,
    a_second_lock_of_the_open_session_waits,
    a_row_of_another_org_is_refused_by_every_save,
    writing_under_a_taken_id_changes_nothing_of_its_owner,
    a_push_that_commits_before_the_mark_is_in_the_deletes_listing,
    a_push_that_comes_after_the_mark_leaves_no_row,
    a_source_is_removed_in_pages_from_all_four_tables,
    a_push_that_meets_the_removal_of_its_row_gets_a_fresh_one,
    nothing_ready_to_go_is_taken_by_another_org_or_source,
    due_rows_of_one_source_leave_out_the_others,
    open_deletes_are_the_sources_own_and_read_in_the_transaction,
    old_texts_are_the_sources_own_and_no_other_row_is_read,
    upload_totals_count_what_is_still_open,
    a_page_of_children_does_not_read_the_rest_of_them,
    marking_rows_unresolved_changes_those_two_fields_of_this_sources_rows_only,
    a_row_with_something_still_to_send_does_not_expire,
)
