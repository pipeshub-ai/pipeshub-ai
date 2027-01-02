"""The earlier text of an item whose new text still waits to be indexed is read only by who could read it before.

A write that replaces an item's text leaves the earlier copy readable until the new one is indexed, and marks the item's
ledger row (``old_text``). Whatever then changes who reads it takes that copy out of reading in its own transaction: a
change of the item's own access or place that item's, any other one those of the whole source. Who gains or loses by the
change is not asked: groups, inheritance and later grants make that answer unreliable.

``hide`` runs under the source's lock, so no push can mark an item between it and the commit. The mark stays on until
``drain`` or a later write of the item takes it off; one that says nothing any more costs a read and nothing else.
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    holds_replaced_text,
)
from app.services.graph_db.ingest_rows import RowKey

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from app.connectors.core.base.data_store.graph_data_store import (
        GraphDataStore,
        GraphTransactionStore,
    )

_RECORDS = CollectionNames.RECORDS.value
#: Items hidden in one transaction. A source with more waiting is drained before.
PAGE = 200


class TooManyOldTexts(RuntimeError):
    """More items wait than one transaction hides: ``drain`` the source and run the transaction again."""


async def hide_items(tx: GraphTransactionStore, org_id: str, connector_id: str, ids: Collection[str]) -> None:
    """Take the earlier text of those of the source's items that still wait out of reading. The caller holds the source."""
    if not ids:
        return
    # Locked before it is read: a run that ends meanwhile has written its result, or finds this one.
    await tx.lock_nodes(_RECORDS, ids)
    found = await tx.get_nodes_by_field_in(_RECORDS, "_key", sorted(ids), None, raise_on_error=True)
    await tx.batch_update_nodes([
        {"_key": r["_key"], "id": r["_key"], HAS_INDEXED_COPY: False}
        for r in sorted(({**r, "_key": r.get("_key") or r["id"]} for r in found or []), key=lambda r: r["_key"])
        if (r.get("orgId"), r.get("connectorId")) == (org_id, connector_id)
        and r.get(HAS_INDEXED_COPY) and holds_replaced_text(r)
    ], _RECORDS)


async def hide(tx: GraphTransactionStore, org_id: str, connector_id: str) -> None:
    """``hide_items`` for every waiting item of the source, read now. The caller holds the source."""
    rows = await tx.get_ingest_old_texts(org_id, connector_id, PAGE + 1)
    if len(rows) > PAGE:
        raise TooManyOldTexts
    await hide_items(tx, org_id, connector_id, [r.id for r in rows])


async def drain(
    store: GraphDataStore, org_id: str, connector_id: str, *,
    until: float | None = None, begins: Callable[[], None] | None = None,
) -> None:
    """Hide what waits and take the marks off, a page in each transaction, until less than a page is left. Access may
    change only afterwards, in a transaction that calls ``hide`` itself: a push may mark more in between.
    ``until`` (``time.monotonic``) stops it early; what is done by then stays done. With it a page that another write
    refuses is not tried again here: the caller counts its tries, and ``begins`` is called before each page."""

    async def page(tx: GraphTransactionStore) -> int:
        seen = await tx.get_ingest_old_texts(org_id, connector_id, PAGE)
        if not seen:
            return 0
        # In the order every writer locks in: the rows, then the source.
        locked = await tx.lock_ingest_rows(org_id, connector_id, [RowKey(r.id, r.entity, r.external_id) for r in seen])
        await tx.touch_ingest_source(org_id, connector_id, {})
        # One deleted meanwhile came back empty.
        if gone := [r.id for r in locked.values() if r.state == "undefined" and r.version is None and r.expires_at is None and r.session is None]:
            await tx.delete_ingest_rows(org_id, connector_id, gone)
        marked = [r for r in locked.values() if r.old_text]
        await hide_items(tx, org_id, connector_id, [r.id for r in marked])
        await tx.save_ingest_rows(org_id, [replace(r, old_text=False) for r in marked])
        return len(seen)

    if until is None:
        while await store.execute_in_transaction(page, explicit=True) == PAGE:
            pass
        return
    while time.monotonic() < until:
        if begins is not None:
            begins()
        async with store.transaction(explicit=True) as tx:
            seen = await page(tx)
        if seen < PAGE:
            return
