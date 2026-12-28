"""Links between records of different connectors, on a real store: the same edges whatever order and overlap the saves
commit in. Shared by the Neo4j and ArangoDB legs (``test_link_order_real_backends.py``) and the PostgreSQL leg
(``postgres/test_link_order_pg.py``); each leg hands in a provider and an org.

Phase 1 runs the production code (``prepare_record_links`` and ``flush_link_facts``) inside a transaction of the
store; phase 2 is ``LinkRunner``. Transactions are opened by hand where a case needs two of them open at once.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import logging
import random
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    OriginTypes,
    RecordRelations,
)
from app.connectors.core.base.data_processor import link_catchup, link_events
from app.connectors.core.base.data_processor.link_jobs import LinkReconciler
from app.connectors.core.base.data_processor.link_phase1 import (
    collecting_link_facts,
    flush_link_facts,
    prepare_record_links,
)
from app.connectors.core.base.data_processor.link_phase2 import (
    LinkRunner,
    LinkWork,
    collecting_link_work,
)
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    is_retryable,
    read_collections,
    write_collections,
)
from app.core.org_context import for_org
from app.models.entities import (
    FileRecord,
    LinkPublicStatus,
    LinkRecord,
    Record,
    RecordType,
    RelatedExternalRecord,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger("link-order-it")

SITE = "https://acme.atlassian.net"
WIKI = f"{SITE}/wiki/spaces/ENG/pages/4242/Release+plan"
WIKI_PASTED = f"{SITE}/wiki/spaces/ENG/pages/4242/Old+title?focusedCommentId=1"
LINKED_TO = RecordRelations.LINKED_TO.value
# Concurrent worlds whose phase-2 steps must overlap a save at least this often for the run to count.
MIN_OVERLAPS = 20
CONCURRENT_WORLDS = 200
# Worlds in flight at once: each save holds a connection while its transaction is open.
WORLDS_AT_ONCE = 8
SAVE_ATTEMPTS = 8
# How long a second open save is given before it is taken to wait on the first one's lock.
WAIT_FOR_A_LOCK_S = 2.0


# ``LinkStore.write`` reads the stored copy itself unless one is handed in.
_READ = object()


@dataclass
class _Saver:
    """What the save path's retry reads a failure against: the data store it writes through."""

    data_store_provider: GraphDataStore


@dataclass
class _Tx:
    """The transaction store's link writes, bound to one open transaction (or none: each statement commits)."""

    graph: Any
    txn: str | None

    async def replace_record_refs(self, org_id: str, rows: list[dict], token: str, now: int) -> list[str]:
        return await self.graph.replace_record_refs(org_id, rows, token, now, transaction=self.txn)

    async def attach_link_keys(self, org_id: str, rows: list[dict], token: str, now: int) -> dict:
        return await self.graph.attach_link_keys(org_id, rows, token, now, transaction=self.txn)


@dataclass
class LinkStore:
    """One org's world on a store. ``edges`` reads the address-matched ``LINKED_TO`` edges among record ids;
    ``purge`` removes what the world wrote. Both are the leg's: reading edges back is not a provider method."""

    graph: IGraphDBProvider
    org_id: str
    edges: Callable[[str, list[str]], Awaitable[list[tuple[str, str]]]]
    purge: Callable[[str, list[str]], Awaitable[None]]
    # The identities of a record's key and reference edges, each changed by any write of the edge (org, record id).
    key_edges: Callable[[str, str], Awaitable[list]] | None = None
    run: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    connector_id: str = field(default_factory=lambda: f"conn-{uuid.uuid4().hex[:8]}")
    made: list[str] = field(default_factory=list)
    apps: list[str] = field(default_factory=list)
    events: list[tuple[str, dict]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # A clock that stands still: on a loaded test box the time cap would leave work for the lanes, which the
        # cases that need it run themselves.
        self.runner = LinkRunner(self.graph, logger, clock=lambda: 0.0)

    def rid(self, name: str) -> str:
        return f"{name}-{self.run}"

    def _record(self, name: str, url: str, *, mentions: list[str] | None, **extra: object) -> Record:
        record = FileRecord(
            id=self.rid(name), org_id=self.org_id, record_name=name, record_type=RecordType.FILE,
            external_record_id=f"ext-{self.rid(name)}", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.GOOGLE_DRIVE, connector_id=self.connector_id, mime_type="text/html",
            weburl=url, is_file=True, **extra,
        )
        # A mention that is not an address is a bare issue key.
        record.related_external_records = None if mentions is None else [
            RelatedExternalRecord(external_record_id=u, record_type=RecordType.WEBPAGE, relation_type=LINKED_TO,
                                  weburl=u) if u.startswith("http") else
            RelatedExternalRecord(external_record_id=u, record_type=RecordType.TICKET, relation_type=LINKED_TO,
                                  issue_key=u)
            for u in mentions
        ]
        return record

    async def stored(self, name: str) -> dict | None:
        return await self.graph.get_document(self.rid(name), CollectionNames.RECORDS.value)

    async def stored_copy(self, name: str) -> Record | None:
        """The stored copy a save reads before its write: kept, it is what a save that read before a newer one
        committed compares with."""
        return await self._existing(name)

    async def _existing(self, name: str) -> Record | None:
        doc = await self.stored(name)
        if doc is None:
            return None
        return Record.model_construct(link_keys_digest=doc.get("linkKeysDigest"),
                                      link_refs_digest=doc.get("linkRefsDigest"))

    async def write(self, name: str, url: str, mentions: list[str] | None = None, *, txn: str | None,
                    existing: Record | None | object = _READ, **extra: object) -> LinkWork:
        """Phase 1 of one save inside ``txn``: the record, then its link facts. Returns the work it owes. ``existing``
        is the stored copy the save compares with (default: read now)."""
        record = self._record(name, url, mentions=mentions, **extra)
        if existing is _READ:
            existing = await self._existing(name)
        with collecting_link_facts(self.org_id) as facts:
            prepare_record_links(record, existing)
            await self.graph.batch_upsert_records([record], transaction=txn)
            self.made.append(record.id)
            return await flush_link_facts(facts, _Tx(self.graph, txn))

    async def save(self, name: str, url: str, mentions: list[str] | None = None, *, phase2: bool = True,
                   explicit: bool = True, existing: Record | None | object = _READ, **extra: object) -> LinkWork:
        """One save, run again on a deadlock or write conflict as the connector's save path does."""
        for attempt in range(SAVE_ATTEMPTS):
            txn = await self.graph.begin_transaction(read=read_collections, write=write_collections, explicit=explicit)
            try:
                work = await self.write(name, url, mentions, txn=txn, existing=existing, **extra)
                await self.graph.commit_transaction(txn)
                break
            except Exception as exc:
                with contextlib.suppress(Exception):
                    await self.graph.rollback_transaction(txn)
                if attempt + 1 == SAVE_ATTEMPTS or not self.transient(exc):
                    raise
                await asyncio.sleep(random.random() / 10)
        if phase2:
            await self.runner.run(work, trigger="save")
        return work

    def transient(self, exc: Exception) -> bool:
        return is_retryable(_Saver(GraphDataStore(logger, self.graph)), exc)

    async def begin(self) -> str:
        return await self.graph.begin_transaction(read=read_collections, write=write_collections, explicit=True)

    async def links(self) -> set[tuple[str, str]]:
        """The address-matched ``LINKED_TO`` edges between this world's records, by name."""
        names = {self.rid(n): n for n in self._names()}
        rows = await self.address_edges(list(names))
        return {(names[f], names[t]) for f, t in rows if f in names and t in names}

    def _names(self) -> list[str]:
        return [rid.rsplit("-", 1)[0] for rid in dict.fromkeys(self.made)]

    async def address_edges(self, ids: list[str]) -> list[tuple[str, str]]:
        return await self.edges(self.org_id, ids)

    async def owed(self) -> tuple[list[str], list[str]]:
        """Holders still owed a materialise and keys still holding a token, among this org's. Read as the reconciler
        reads them: across orgs, from a context with no org bound."""
        holders = await _unbound(self.graph.owed_link_holders(10**15, 10_000))
        keys = await _unbound(self.graph.owed_link_keys(10**15, 10_000))
        return ([h.id for h in holders if h.org_id == self.org_id],
                [k.key for k in keys if k.org_id == self.org_id])

    async def stored_before_links(self, name: str, url: str) -> None:
        """A record as a build without link writes stored it: no keys, no digests."""
        record = self._record(name, url, mentions=None)
        await self.graph.batch_upsert_records([record])
        self.made.append(record.id)

    async def link_child(self, holder: str, name: str, url: str) -> None:
        """A ``LINK`` record under ``holder``, as a connector stores a link it found in the holder's content."""
        child = LinkRecord(
            id=self.rid(name), org_id=self.org_id, record_name=name, record_type=RecordType.LINK,
            external_record_id=f"ext-{self.rid(name)}", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.GOOGLE_DRIVE, connector_id=self.connector_id, mime_type="text/markdown",
            weburl=url, url=url, is_public=LinkPublicStatus.UNKNOWN, is_dependent_node=True,
        )
        await self.graph.batch_upsert_records([child])
        self.made.append(child.id)
        now = get_epoch_timestamp_in_ms()
        records = CollectionNames.RECORDS.value
        await self.graph.batch_create_edges([{
            "from_id": self.rid(holder), "from_collection": records, "to_id": child.id, "to_collection": records,
            "relationshipType": "PARENT_CHILD", "createdAtTimestamp": now, "updatedAtTimestamp": now,
        }], collection=CollectionNames.NODE_RELATIONS.value)

    async def trash(self, names: list[str]) -> str:
        """Soft-deletes ``names`` and their live children in one batch; returns the batch id."""
        batch = uuid.uuid4().hex
        result = await self.graph.soft_delete_records([self.rid(n) for n in names], self.connector_id,
                                                      delete_source=DeleteSource.CONNECTOR.value, batch_id=batch)
        assert result["successfully_deleted"] == len(names), result
        return batch

    async def backfill(self, reconciler: LinkReconciler | None = None) -> None:
        """The org's link backfill run to its end, as the reconciler's tick runs it: by a reconciler that has just
        started, unless one is handed in."""
        reconciler = reconciler or LinkReconciler(self.graph, logger, clock_ms=get_epoch_timestamp_in_ms)

        async def run() -> None:
            with for_org(self.org_id, job="link_backfill"):
                while not (await reconciler.backfill_org(self.org_id, pages=8)).done:
                    pass

        await _unbound(run())

    async def connector_app(self) -> None:
        """This world's connector as its app document, listed under the org as the connector registry lists it."""
        now = get_epoch_timestamp_in_ms()
        if await self.graph.get_document(self.org_id, CollectionNames.ORGS.value) is None:
            await self.graph.batch_upsert_nodes([{"id": self.org_id, "accountType": "enterprise", "isActive": True,
                                                  "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                                CollectionNames.ORGS.value)
        assert await self.graph.batch_upsert_nodes([{
            "id": self.connector_id, "orgId": self.org_id, "name": "Drive", "type": "Drive", "appGroup": "Google Workspace",
            "scope": "team", "isActive": True, "status": "IDLE", "createdAtTimestamp": now, "updatedAtTimestamp": now,
        }], CollectionNames.APPS.value)
        await self.graph.batch_create_edges([{
            "from_id": self.org_id, "from_collection": CollectionNames.ORGS.value, "to_id": self.connector_id,
            "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": now,
        }], collection=CollectionNames.ORG_APP_RELATION.value)
        self.apps.append(self.connector_id)

    async def run_started_without_link_writes(self) -> int:
        """A sync run's start as a build without link writes records it: the start time and status, no stamp."""
        at = get_epoch_timestamp_in_ms()
        assert await self.graph.batch_upsert_nodes([{"id": self.connector_id, "lastSyncStartedAtTimestamp": at,
                                                     "status": "IDLE", "updatedAtTimestamp": at}],
                                                   CollectionNames.APPS.value)
        return at

    async def run_started_with_link_writes(self) -> bool:
        """A sync run's start as this build records it (``run_sync_task``): the stamp, and the window the previous start
        owes, in the start's own write, then the org's flag. Returns whether it opened a window."""
        at = get_epoch_timestamp_in_ms()
        start = await link_catchup.run_start_fields(self.graph, self.org_id, self.connector_id, at, logger)
        assert await self.graph.batch_upsert_nodes([{"id": self.connector_id, "lastSyncStartedAtTimestamp": at,
                                                     "status": "IDLE", "updatedAtTimestamp": at, **start.fields}],
                                                   CollectionNames.APPS.value)
        if start.owes:
            await link_catchup.flag_org_after_start(self.graph, self.org_id, logger)
        return start.owes

    async def window(self) -> tuple[object, object, object]:
        """The connector's open catch-up window (None when closed), its last stamped start and its last start."""
        app = await self.graph.get_document(self.connector_id, CollectionNames.APPS.value) or {}
        return (app.get(link_catchup.CATCH_UP_FROM), link_catchup.stamped_for(app),
                app.get("lastSyncStartedAtTimestamp"))

    async def full_sync_owed(self) -> bool:
        """Whether the connector's app document owes it a full sync."""
        app = await self.graph.get_document(self.connector_id, CollectionNames.APPS.value) or {}
        return bool(app.get("pendingFullSync"))

    async def stored_by_older_build(self, name: str, url: str) -> None:
        """A save as a build without link writes makes it: the record upserted at ``url``, its write time moved, and
        no link row."""
        record = self._record(name, url, mentions=None)
        record.updated_at = get_epoch_timestamp_in_ms() + 1
        await self.graph.batch_upsert_records([record])
        self.made.append(record.id)

    async def reconcile(self) -> None:
        reconciler = LinkReconciler(self.graph, logger, clock_ms=get_epoch_timestamp_in_ms)
        while True:
            holders, keys = await self.owed()
            if not holders and not keys:
                return
            await _unbound(reconciler.run_dirty_lanes_once(grace_ms=0))

    async def remove(self) -> None:
        with contextlib.suppress(Exception):
            await self.purge(self.org_id, list(dict.fromkeys(self.made)))
        with contextlib.suppress(Exception):
            if self.apps:
                await self.graph.delete_nodes_and_edges(self.apps, CollectionNames.APPS.value)


async def _unbound(coro: Awaitable[Any]) -> Any:  # noqa: ANN401
    """``coro`` in a context of its own with no org bound, as a background job starts."""
    return await asyncio.create_task(coro, context=contextvars.Context())


def capture_events() -> tuple[list[tuple[str, dict]], Callable[[], None]]:
    seen: list[tuple[str, dict]] = []
    remove = link_events.add_listener(lambda name, fields: seen.append((name, dict(fields))))
    return seen, remove


# -- cases ---------------------------------------------------------------------------------------------------------
async def case_both_orders_join(store: LinkStore, *, explicit: bool = True) -> None:
    await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED], explicit=explicit)
    await store.save("page-1", WIKI, explicit=explicit)
    await store.save("page-2", f"{SITE}/wiki/spaces/ENG/pages/77/Other", explicit=explicit)
    await store.save("issue-2", f"{SITE}/browse/PA-2", [f"{SITE}/wiki/spaces/ENG/pages/77/x"], explicit=explicit)
    assert await store.links() == {("issue-1", "page-1"), ("issue-2", "page-2")}
    assert await store.owed() == ([], [])


async def _overlapping(store: LinkStore, first: Callable[[str], Awaitable[LinkWork]],
                       second: Callable[[str], Awaitable[LinkWork]]) -> None:
    """``first`` written and still open while ``second`` is written in a transaction of its own; the phase 2 of the
    one that commits first starts while the other is still open. A store that makes the second wait on the first's
    key (a lock) or refuse it (a write conflict, then written again) decides the order; a phase 2 that waits on the
    other's lock runs on while that one commits, as two saves of two tasks do."""
    t_first = await store.begin()
    first_work = await first(t_first)
    t_second = await store.begin()
    pending = asyncio.ensure_future(second(t_second))
    await asyncio.wait([pending], timeout=WAIT_FOR_A_LOCK_S)
    if pending.done() and pending.exception() is None:
        await store.graph.commit_transaction(t_second)
        early = asyncio.ensure_future(store.runner.run(pending.result(), trigger="save"))
        await asyncio.wait([early], timeout=WAIT_FOR_A_LOCK_S)
        await store.graph.commit_transaction(t_first)
        await early
        await store.runner.run(first_work, trigger="save")
        return
    if pending.done():
        with contextlib.suppress(Exception):
            await store.graph.rollback_transaction(t_second)
    await store.graph.commit_transaction(t_first)
    early = asyncio.ensure_future(store.runner.run(first_work, trigger="save"))
    if pending.done():
        t_second = await store.begin()
        pending = asyncio.ensure_future(second(t_second))
    await asyncio.wait([early], timeout=WAIT_FOR_A_LOCK_S)
    for attempt in range(SAVE_ATTEMPTS):
        try:
            second_work = await pending
            await store.graph.commit_transaction(t_second)
            break
        except Exception as exc:
            # A store that refuses a write meeting the early phase 2's (a write conflict) gets it again, as a save does.
            with contextlib.suppress(Exception):
                await store.graph.rollback_transaction(t_second)
            if attempt + 1 == SAVE_ATTEMPTS or not store.transient(exc):
                raise
            t_second = await store.begin()
            pending = asyncio.ensure_future(second(t_second))
    await early
    await store.runner.run(second_work, trigger="save")


async def case_forced_worst_case(store: LinkStore) -> None:
    """Both saves open at once; the phase 2 of the one that commits first runs before the other commits."""
    await _overlapping(
        store,
        lambda txn: store.write("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED], txn=txn),
        lambda txn: store.write("page-1", WIKI, txn=txn),
    )
    assert await store.links() == {("issue-1", "page-1")}

    url = f"{SITE}/wiki/spaces/ENG/pages/88/Spec"
    await _overlapping(
        store,
        lambda txn: store.write("page-2", url, txn=txn),
        lambda txn: store.write("issue-2", f"{SITE}/browse/PA-2", [url], txn=txn),
    )
    assert await store.links() == {("issue-1", "page-1"), ("issue-2", "page-2")}
    assert await store.owed() == ([], [])


async def case_soft_delete_hands_over_and_restore_rejoins(store: LinkStore) -> None:
    await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED])
    await store.save("page-1", WIKI)
    await store.save("copy", WIKI, is_dependent_node=True)
    assert await store.links() == {("issue-1", "page-1")}

    # The store's own trash and restore writers move the page's key edges and give its keys a token in their statement.
    batch = uuid.uuid4().hex
    with collecting_link_work() as trashed:
        await store.graph.soft_delete_records([store.rid("page-1")], store.connector_id, delete_source=DeleteSource.CONNECTOR.value,
                                              batch_id=batch)
    assert trashed.keys, "a soft delete gives a token to every key the record lived at"
    await store.runner.run(trashed, trigger="delete")
    assert await store.links() == {("issue-1", "copy")}

    with collecting_link_work() as restored:
        assert await store.graph.restore_records([{"id": store.rid("page-1")}], batch,
                                                 connector_id=store.connector_id) == [store.rid("page-1")]
    assert restored.keys
    await store.runner.run(restored, trigger="restore")
    assert await store.links() == {("issue-1", "page-1")}
    assert await store.owed() == ([], [])


async def case_a_connector_delete_hands_over_to_the_next_target(store: LinkStore) -> None:
    """The delete of a connector removes its records in steps of its own, each with the keys the records live at: what a record
    of another connector links by such a key goes to the next record there."""
    going = replace(store, connector_id=f"{store.connector_id}-going")
    now = get_epoch_timestamp_in_ms()
    await store.graph.batch_upsert_nodes([
        {"id": c, "orgId": store.org_id, "name": c, "type": "DRIVE", "appGroup": "Google Workspace", "scope": "team", "isActive": True,
         "createdAtTimestamp": now, "updatedAtTimestamp": now} for c in (store.connector_id, going.connector_id)
    ], CollectionNames.APPS.value)
    try:
        await going.save("page-1", WIKI)
        await store.save("copy", WIKI, is_dependent_node=True)
        await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED])
        await going.save("issue-2", f"{SITE}/browse/PA-2", [WIKI_PASTED])
        assert await store.links() == {("issue-1", "page-1"), ("issue-2", "page-1")}
        assert await store.owed() == ([], [])

        result = await store.graph.delete_connector_instance(going.connector_id, store.org_id)
        assert result["success"] is True, result
        holders, keys = await store.owed()
        assert keys, "the delete gives a token to every key its records lived at"
        assert holders == [] and await store.graph.get_document(store.rid("issue-2"), CollectionNames.LINK_STATES.value) is None
        assert await store.links() == set()
        await store.reconcile()
        assert await store.links() == {("issue-1", "copy")}
    finally:
        await store.graph.delete_nodes_and_edges([store.connector_id, going.connector_id], CollectionNames.APPS.value)


async def case_crash_is_repaired_by_the_lanes(store: LinkStore) -> None:
    seen, stop = capture_events()
    try:
        await store.save("page-1", WIKI, phase2=False)
        await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED], phase2=False)
        assert await store.links() == set()
        holders, keys = await store.owed()
        assert holders and keys
        await store.reconcile()
    finally:
        stop()
    assert await store.links() == {("issue-1", "page-1")}
    assert await store.owed() == ([], [])
    items = [f for n, f in seen if n == link_events.RECONCILE_ITEM]
    assert any(f.get("outcome") == "repaired" for f in items), items


async def case_state_removal_races_a_save_that_recreates_it(store: LinkStore) -> None:
    """A materialise that removes a holder's state (no reference left) and a save that adds a reference back."""
    await store.save("page-1", WIKI)
    await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED])
    work = await store.save("issue-1", f"{SITE}/browse/PA-1", [], phase2=False)
    # The materialise holds the state's lock in an open transaction; the save waits for it, then must still leave
    # its reference with a state object that owes work.
    t_mat = await store.begin()
    removed = await store.graph.materialise_links(store.org_id, dict(_holders(work)), transaction=t_mat)
    assert removed["removed"] == 1 and removed["cleared"] == 1, removed
    # The save is started while the materialise is open and given time to reach its first write that meets it. Where
    # that is differs by store (Neo4j's record upsert waits on the holder node the materialise wrote; PostgreSQL's
    # reference write waits on the state row), so the case waits on the save's progress, not on one call.
    t_save = await store.begin()
    pending = asyncio.ensure_future(
        store.write("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED], txn=t_save))
    await asyncio.wait([pending], timeout=WAIT_FOR_A_LOCK_S)
    if pending.done() and pending.exception() is None:
        # A store that let the save through: the materialise commits last, the worse order for the save.
        await store.graph.commit_transaction(t_save)
        await store.graph.commit_transaction(t_mat)
        added = pending.result()
    else:
        # Still waiting on the materialise's lock, or refused as a write conflict: either way the save lands after it.
        await store.graph.commit_transaction(t_mat)
        try:
            added = await asyncio.wait_for(pending, 60)
            await store.graph.commit_transaction(t_save)
        except Exception as exc:
            with contextlib.suppress(Exception):
                await store.graph.rollback_transaction(t_save)
            if not store.transient(exc):
                raise
            added = await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED], phase2=False)
    assert added.holders, work
    await store.runner.run(added, trigger="save")
    assert await store.links() == {("issue-1", "page-1")}
    assert await store.owed() == ([], [])


async def case_probe_finish_keeps_a_token_set_while_it_waited(store: LinkStore) -> None:
    """A probe that read its key with no token finishes while a soft delete holds the key with a new one. The finish
    must leave that token for the lanes: cleared, the link to the trashed page outlives it if the delete's own phase 2
    never runs."""
    await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED])
    await store.save("page-1", WIKI)
    assert await store.links() == {("issue-1", "page-1")}

    t_del = await store.begin()
    token = uuid.uuid4().hex
    keys = await store.graph.set_link_eligibility(store.org_id, [store.rid("page-1")], token, live=False,
                                                  now_ms=get_epoch_timestamp_in_ms(), transaction=t_del)
    assert keys
    finish = asyncio.ensure_future(store.graph.finish_key_probe(store.org_id, keys[0], None, None))
    await asyncio.wait([finish], timeout=WAIT_FOR_A_LOCK_S)
    await store.graph.commit_transaction(t_del)
    # A store that refuses the finish as a write conflict leaves the token too.
    with contextlib.suppress(Exception):
        await finish
    states = await store.graph.link_key_states(store.org_id, keys)
    assert states[keys[0]]["token"] == token, states

    await store.reconcile()
    assert await store.links() == set()
    assert await store.owed() == ([], [])


def _holders(work: LinkWork) -> dict[str, str | None]:
    return {hid: token for (_org, hid), token in work.holders.items()}


async def case_probe_materialise_writes_no_record_field(store: LinkStore) -> None:
    await store.save("issue-1", f"{SITE}/browse/PA-1", [WIKI_PASTED])
    before = await store.stored("issue-1")
    await store.save("page-1", WIKI)
    assert await store.links() == {("issue-1", "page-1")}
    assert await store.stored("issue-1") == before


def _tiny(page_id: int) -> str:
    """Confluence's short link of a page id."""
    raw = base64.b64encode(page_id.to_bytes(8, "little")).decode()
    return raw.rstrip("=").rstrip("A").replace("/", "-").replace("+", "_")


async def case_every_form_of_a_page_address_joins(store: LinkStore) -> None:
    """Holders paste a page's address with its title, without it, with an old title, as its editor, its short link
    and ``viewpage.action``: each is joined to the page stored under its address with its title, saved before or
    after them. A page stored without its title is found by a link with one."""
    page_id = 5_312_771
    stored = f"{SITE}/wiki/spaces/ENG/pages/{page_id}/Release+plan"
    forms = {
        "slug": stored,
        "bare": f"{SITE}/wiki/spaces/ENG/pages/{page_id}",
        "old-slug": f"{SITE}/wiki/spaces/ENG/pages/{page_id}/Draft",
        "edit": f"{SITE}/wiki/spaces/ENG/pages/edit-v2/{page_id}",
        "tiny": f"{SITE}/wiki/x/{_tiny(page_id)}",
        "view": f"{SITE}/wiki/pages/viewpage.action?pageId={page_id}",
    }
    for n, (name, url) in enumerate(forms.items()):
        if n == 3:
            await store.save("page", stored)
        await store.save(f"t-{name}", f"{SITE}/browse/PF-{n + 1}", [url])
    assert await store.links() == {(f"t-{name}", "page") for name in forms}

    bare_id = 5_312_772
    await store.save("bare-page", f"{SITE}/wiki/spaces/ENG/pages/{bare_id}")
    await store.save("t-titled", f"{SITE}/browse/PF-9", [f"{SITE}/wiki/spaces/ENG/pages/{bare_id}/With+title"])
    assert ("t-titled", "bare-page") in await store.links()
    await store.reconcile()
    assert await store.owed() == ([], [])


async def case_short_links_of_a_root_or_custom_context_join(store: LinkStore) -> None:
    """A Data Center site served at the root, or under a context path of its own, writes a page's short link at
    ``<site><context>/x/TINY``: a ticket pasting it joins the page, saved before or after it. A ``/x/`` address on
    another site joins nothing."""
    root, custom = "https://wiki.corp.example", "https://h.example/docs"
    await store.save("t-root", f"{SITE}/browse/PG-1", [f"{root}/x/{_tiny(12345)}"])
    await store.save("root-page", f"{root}/spaces/OPS/pages/12345")
    await store.save("custom-page", f"{custom}/spaces/OPS/pages/12345")
    await store.save("t-custom", f"{SITE}/browse/PG-2", [f"{custom}/x/{_tiny(12345)}"])
    await store.save("t-other", f"{SITE}/browse/PG-3", ["https://example.com/x/status"])
    await store.reconcile()
    assert await store.links() == {("t-root", "root-page"), ("t-custom", "custom-page")}
    assert await store.owed() == ([], [])


async def case_a_stale_copy_keeps_the_newer_link_digest(store: LinkStore) -> None:
    """A writer that read a record, then upserts it after a newer save committed new link facts (a MIME repair, say),
    leaves the stored digests alone: an upsert that omits a field keeps it, on every store."""
    a, b = f"{SITE}/wiki/spaces/ENG/pages/61/A", f"{SITE}/wiki/spaces/ENG/pages/62/B"
    await store.save("page", f"{SITE}/browse/PS-1", [a])
    first = await store.stored("page")
    # The copy a reader holds: the record as stored, its digests loaded as ``from_arango_base_record`` loads them,
    # never passed through the link write path. The upsert needs the record's concrete type.
    stale = store._record("page", f"{SITE}/browse/PS-1", mentions=None)
    stale.link_keys_digest, stale.link_refs_digest = first["linkKeysDigest"], first["linkRefsDigest"]
    await store.save("page", f"{SITE}/browse/PS-1", [a, b])
    second = (await store.stored("page"))["linkRefsDigest"]
    assert second and second != first["linkRefsDigest"]

    stale.mime_type = "text/plain"
    await store.graph.batch_upsert_records([stale])

    stored = await store.stored("page")
    assert stored["mimeType"] == "text/plain"
    assert stored["linkRefsDigest"] == second
    assert stored["linkKeysDigest"] == first["linkKeysDigest"]


async def case_a_save_from_a_stale_copy_keeps_its_own_address(store: LinkStore) -> None:
    """A save that read the record before a newer save moved it, and commits after that save: the record keeps the
    address this save wrote, and lives at that address's keys. The sequential form is the race exactly: the stale
    copy is read before the newer save commits, and the write comes after it."""
    old, new = f"{SITE}/wiki/spaces/ENG/pages/71/Old", f"{SITE}/wiki/spaces/ENG/pages/72/New"
    await store.save("page", old)
    stale = await store.stored_copy("page")
    old_digest = stale.link_keys_digest
    await store.save("page", new)
    assert (await store.stored("page"))["linkKeysDigest"] != old_digest

    await store.save("page", old, existing=stale)

    stored = await store.stored("page")
    assert stored["webUrl"] == old
    assert stored["linkKeysDigest"] == old_digest
    await store.save("names-old", f"{SITE}/browse/PO-1", [old])
    await store.save("names-new", f"{SITE}/browse/PO-2", [new])
    await store.reconcile()
    assert await store.links() == {("names-old", "page")}
    assert await store.owed() == ([], [])


async def case_a_save_from_a_stale_copy_keeps_its_own_references(store: LinkStore) -> None:
    """The references twin: a save that read [a], committed after a save of [a, b], leaves [a] and no link to b."""
    a, b = f"{SITE}/wiki/spaces/ENG/pages/81/A", f"{SITE}/wiki/spaces/ENG/pages/82/B"
    await store.save("target-a", a)
    await store.save("target-b", b)
    await store.save("holder", f"{SITE}/browse/PR-1", [a])
    stale = await store.stored_copy("holder")
    first = stale.link_refs_digest
    await store.save("holder", f"{SITE}/browse/PR-1", [a, b])
    assert await store.links() == {("holder", "target-a"), ("holder", "target-b")}

    await store.save("holder", f"{SITE}/browse/PR-1", [a], existing=stale)

    assert (await store.stored("holder"))["linkRefsDigest"] == first
    await store.reconcile()
    assert await store.links() == {("holder", "target-a")}
    assert await store.owed() == ([], [])


async def case_an_unchanged_save_owes_and_rewrites_nothing(store: LinkStore) -> None:
    """The store skips a row whose stored digest equals the row's: a re-save of an unchanged record returns no owed
    work and leaves the keys' tokens, the holder's work mark and its key and reference edges as they were."""
    a = f"{SITE}/wiki/spaces/ENG/pages/91/A"
    await store.save("target", a)
    await store.save("holder", f"{SITE}/browse/PU-1", [a])
    await store.reconcile()
    assert await store.links() == {("holder", "target")}
    assert await store.owed() == ([], [])
    before = {name: await store.key_edges(store.org_id, store.rid(name)) for name in ("holder", "target")}
    assert all(before.values()), before

    work = await store.save("holder", f"{SITE}/browse/PU-1", [a], phase2=False)
    work.merge(await store.save("target", a, phase2=False))

    assert not work, work
    assert await store.owed() == ([], [])
    assert {name: await store.key_edges(store.org_id, store.rid(name)) for name in before} == before
    assert await store.links() == {("holder", "target")}


async def case_a_bare_key_one_site_holds_twice_joins_its_first_copy(store: LinkStore) -> None:
    """Two connectors store the same issue of one site; a ticket on another site names its bare key. One site has the
    key, so it joins that site's copy with the lowest id. Once a second site has the key too, it joins nothing."""
    await store.save("copy-1", f"{SITE}/browse/PB-7")
    await store.save("copy-2", f"{SITE}/browse/PB-7")
    await store.save("holder", "https://gamma.atlassian.net/browse/PC-1", ["PB-7"])
    await store.reconcile()
    assert await store.links() == {("holder", "copy-1")}

    await store.save("other-site", "https://beta.atlassian.net/browse/PB-7")
    await store.reconcile()
    assert await store.links() == set()
    assert await store.owed() == ([], [])


async def _backfill_world(store: LinkStore) -> tuple[str, str]:
    """Targets at A and B, and a holder stored before links with ``LINK`` children at A and B."""
    a, b = f"{SITE}/wiki/spaces/ENG/pages/101/A", f"{SITE}/wiki/spaces/ENG/pages/102/B"
    await store.save("target-a", a)
    await store.save("target-b", b)
    await store.stored_before_links("holder", f"{SITE}/browse/PK-1")
    await store.link_child("holder", "link-a", a)
    await store.link_child("holder", "link-b", b)
    return a, b


async def case_the_backfill_skips_a_link_child_trashed_on_its_own(store: LinkStore) -> None:
    """A live holder's link someone trashed is not a reference: the backfill links the holder to A only."""
    await _backfill_world(store)
    await store.trash(["link-b"])

    await store.backfill()
    await store.reconcile()

    assert await store.links() == {("holder", "target-a")}
    assert await store.owed() == ([], [])


async def case_a_holder_trashed_with_its_children_keeps_both_links_after_restore(store: LinkStore) -> None:
    """A holder trashed in one batch with its children still gets its references from the backfill, so restoring
    the batch after the backfill has passed brings both links back."""
    await _backfill_world(store)
    batch = await store.trash(["holder"])

    await store.backfill()
    await store.reconcile()
    restored = await store.graph.restore_records(
        [{"id": store.rid(n)} for n in ("holder", "link-a", "link-b")], batch, connector_id=store.connector_id)
    assert sorted(restored) == sorted(store.rid(n) for n in ("holder", "link-a", "link-b")), restored
    await store.reconcile()

    assert await store.links() == {("holder", "target-a"), ("holder", "target-b")}
    assert await store.owed() == ([], [])


async def case_a_trashed_holder_gets_no_reference_from_a_child_trashed_in_another_batch(store: LinkStore) -> None:
    """A child trashed on its own before its holder keeps its own batch: restoring the holder's batch does not
    bring it back, so the backfill gives the holder no reference to it."""
    await _backfill_world(store)
    await store.trash(["link-b"])
    batch = await store.trash(["holder"])

    await store.backfill()
    await store.reconcile()
    restored = await store.graph.restore_records(
        [{"id": store.rid(n)} for n in ("holder", "link-a")], batch, connector_id=store.connector_id)
    assert sorted(restored) == sorted(store.rid(n) for n in ("holder", "link-a")), restored
    await store.reconcile()

    assert await store.links() == {("holder", "target-a")}
    assert await store.owed() == ([], [])


# A build without link writes after the backfill (a rollback, or an old pod in a rolling upgrade)


async def case_a_record_an_older_build_moved_is_keyed_at_its_new_address(store: LinkStore) -> None:
    """The org is backfilled and a page lives at X0's keys. A build without link writes starts a run (no stamp) and
    saves the page at X1: the stored row moves, its keys do not. Once the reconciler has run, the page lives at X1:
    a reference to X1 links to it and one to X0 no longer does."""
    x0, x1 = f"{SITE}/wiki/spaces/ENG/pages/111/Old", f"{SITE}/wiki/spaces/ENG/pages/112/New"
    await store.connector_app()
    await store.save("page", x0)
    await store.backfill()

    await store.run_started_without_link_writes()
    await store.stored_by_older_build("page", x1)
    await store.save("names-old", f"{SITE}/browse/PM-1", [x0])
    await store.save("names-new", f"{SITE}/browse/PM-2", [x1])
    await store.backfill()
    await store.reconcile()

    assert (await store.stored("page"))["webUrl"] == x1
    assert await store.links() == {("names-new", "page")}
    assert await store.owed() == ([], [])
    window, stamped, started = await store.window()
    assert window is None and stamped == started


async def case_a_run_start_after_an_older_builds_run_walks_from_the_last_stamped_start(store: LinkStore) -> None:
    """Runs of this build stamp their starts and open no window. A run of a build without link writes moves a page;
    the next run of this build finds that start unstamped, opens the window from the last stamped start in its own
    start write and flags the org, and a reconciler that had already read the org walks it."""
    x0, x1 = f"{SITE}/wiki/spaces/ENG/pages/131/Old", f"{SITE}/wiki/spaces/ENG/pages/132/New"
    await store.connector_app()
    assert not await store.run_started_with_link_writes()
    await store.save("page", x0)
    reconciler = LinkReconciler(store.graph, logger, clock_ms=get_epoch_timestamp_in_ms)
    await store.backfill(reconciler)
    assert not await store.run_started_with_link_writes()
    await store.backfill(reconciler)
    window, stamped, started = await store.window()
    assert window is None and stamped == started

    await store.run_started_without_link_writes()
    await store.stored_by_older_build("page", x1)
    assert await store.run_started_with_link_writes()
    assert (await store.window())[0] is not None
    await store.save("names-old", f"{SITE}/browse/PW-1", [x0])
    await store.save("names-new", f"{SITE}/browse/PW-2", [x1])
    await store.backfill(reconciler)
    await store.reconcile()

    assert await store.links() == {("names-new", "page")}
    assert await store.owed() == ([], [])
    window, stamped, started = await store.window()
    assert window is None and stamped == started


async def case_a_holder_an_older_build_resaved_owes_its_connector_a_full_sync(store: LinkStore) -> None:
    """The references twin. A link-aware run saved a holder naming [a]; a build without link writes then saved it
    from content that names [b] and wrote no reference row, which a stored row cannot show. The catch-up closes the
    window with the connector owing a full sync, and that sync's link-aware save leaves the holder linked to b only."""
    a, b = f"{SITE}/wiki/spaces/ENG/pages/121/A", f"{SITE}/wiki/spaces/ENG/pages/122/B"
    holder = f"{SITE}/browse/PH-1"
    await store.connector_app()
    assert not await store.run_started_with_link_writes()
    await store.save("target-a", a)
    await store.save("target-b", b)
    await store.save("holder", holder, [a])
    await store.backfill()
    await store.reconcile()
    assert await store.links() == {("holder", "target-a")}
    assert not await store.full_sync_owed()

    await store.run_started_without_link_writes()
    await store.stored_by_older_build("holder", holder)
    await store.backfill()
    await store.reconcile()

    window, stamped, started = await store.window()
    assert window is None and stamped == started
    assert await store.full_sync_owed()

    await store.save("holder", holder, [b])
    await store.reconcile()
    assert await store.links() == {("holder", "target-b")}
    assert await store.owed() == ([], [])


async def case_concurrent_worlds(make_store: Callable[[], Awaitable[LinkStore]]) -> None:
    """Many small worlds at once, each with its saves in a random order and overlap: every link comes out."""
    rng = random.Random(uuid.uuid4().int)
    seed = rng.random()
    overlaps = 0
    active = 0

    async def world(i: int) -> tuple[LinkStore, set[tuple[str, str]]]:
        nonlocal overlaps, active
        store = await make_store()
        url = f"{SITE}/wiki/spaces/ENG/pages/{1000 + i}/P"
        steps = [
            lambda: store.save("issue", f"{SITE}/browse/PA-{i}", [url]),
            lambda: store.save("page", url),
            lambda: store.save("other", f"{SITE}/browse/PB-{i}", [url]),
        ]
        rng.shuffle(steps)

        async def step(run: Callable[[], Awaitable[Any]]) -> None:
            nonlocal overlaps, active
            await asyncio.sleep(rng.random() / 50)
            active += 1
            if active > 1:
                overlaps += 1
            try:
                await run()
            finally:
                active -= 1

        await asyncio.gather(*(step(s) for s in steps))
        return store, {("issue", "page"), ("other", "page")}

    gate = asyncio.Semaphore(WORLDS_AT_ONCE)

    async def gated(i: int) -> tuple[LinkStore, set[tuple[str, str]]]:
        async with gate:
            return await world(i)

    results = await asyncio.gather(*(gated(i) for i in range(CONCURRENT_WORLDS)))
    assert overlaps >= MIN_OVERLAPS, (overlaps, seed)
    for store, wanted in results:
        await store.reconcile()
        assert await store.links() == wanted, (store.run, seed)
