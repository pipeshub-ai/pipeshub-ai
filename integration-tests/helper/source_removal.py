"""What a sync leaves behind when it removes an item, and when that goes too.

An item a sync no longer finds at the source goes to the trash: its record stays in the graph, marked, with its
edges, vectors and stored content, and nobody can find or open it. The purge takes it out of every store later
(``SOFT_DELETE_PURGE_MIN_AGE_SECONDS``: 240 s on the integration stack, 14 days by default). So "the item was
removed" is two checks, made at two times:

* after the sync, ``assert_in_trash`` and ``assert_hidden``: the record is marked, and the person who had the item
  neither finds nor opens it. ``assert_reachable`` asks the same before the removal: without it, someone who never
  had the item passes for someone who lost it.
* later, ``wait_purged``: all four stores are empty of it. That wait is minutes long, so a suite makes it once, last,
  for something it removed early, and not in each test.

The group of a removed container is kept, marked, while a record in the trash still belongs to it: ``group_removed``.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, DeleteSource
from helper.connector_visibility import search_connector_as, search_connector_as_admin, search_verdict
from helper.cross_store import assert_fully_deleted
from helper.graph_provider_utils import async_poll_until
from helper.record_access import access_matches, record_access_status, record_access_status_as_admin

if TYPE_CHECKING:
    from helper.blob_store import BlobStoreProbe
    from helper.cross_store import RecordFootprint
    from helper.graph_provider import GraphProviderProtocol
    from helper.mongo_store import MongoStoreProbe
    from helper.second_user import SecondUser
    from helper.vector_store import VectorStoreProbe
    from pipeshub_client import PipeshubClient

# How long the purge may take to remove a record once it is in the trash. Unset (0) where the stack keeps its trash
# for days, as an install does: nothing there can wait for the purge.
PURGE_TIMEOUT_SEC = int(os.getenv("PIPESHUB_IT_TRASH_PURGE_TIMEOUT_SEC", "0"))
needs_fast_purge = pytest.mark.skipif(PURGE_TIMEOUT_SEC <= 0, reason=(
    "the stack's purge runs every hour on records 14 days in the trash; set "
    "PIPESHUB_IT_TRASH_PURGE_TIMEOUT_SEC on a stack started with the SOFT_DELETE_PURGE_* overrides"
))

REACH_TIMEOUT_SEC = 180
_POLL_INTERVAL_SEC = 5


async def stored_record(graph: GraphProviderProtocol, record_id: str) -> dict[str, Any] | None:
    """The record's node, in the trash or not. A failed read raises, so it never passes for "gone"."""
    return await graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)


def assert_trashed(record: dict[str, Any] | None, what: str) -> None:
    """``record``, as ``stored_record`` read it, is in the trash because the source no longer has it."""
    assert record is not None, f"{what}: the record is gone from the graph, not in the trash: deleted outright, or purged"
    assert record.get("isDeleted") is True, f"{what}: the record is live, not in the trash"
    assert record.get("deleteSource") == DeleteSource.CONNECTOR.value, (
        f"{what}: the trash says {record.get('deleteSource')!r} deleted it, not the connector, "
        "so it would not come back when the source has it again"
    )
    trashed_at = record.get("deletedAtTimestamp")
    assert isinstance(trashed_at, (int, float)) and trashed_at > 0, (
        f"{what}: in the trash without a time ({trashed_at!r}), so the purge never takes it"
    )


async def assert_in_trash(graph: GraphProviderProtocol, record_id: str, what: str) -> None:
    """A sync moved this record to the trash. Ask soon after the sync: the purge removes the record minutes later."""
    assert_trashed(await stored_record(graph, record_id), what)


async def assert_reachable(
    client: PipeshubClient, connector_id: str, *, record_id: str, virtual_record_id: str, query: str,
    what: str, as_user: SecondUser | None = None, timeout: int = REACH_TIMEOUT_SEC,
) -> None:
    """This person finds the record with ``query``, the item's own text, and can open it."""
    await _wait_for_reach(client, connector_id, record_id, virtual_record_id, query, what, as_user, timeout,
                          expect=True)


async def assert_hidden(
    client: PipeshubClient, connector_id: str, *, record_id: str, virtual_record_id: str, query: str,
    what: str, as_user: SecondUser | None = None, timeout: int = REACH_TIMEOUT_SEC,
) -> None:
    """The person who had the item (``None``: the admin the suite runs as) neither finds nor opens it any more.

    An error answers neither question, so search or the API being down never passes for "hidden".
    """
    await _wait_for_reach(client, connector_id, record_id, virtual_record_id, query, what, as_user, timeout,
                          expect=False)


async def _wait_for_reach(
    client: PipeshubClient, connector_id: str, record_id: str, virtual_record_id: str, query: str,
    what: str, as_user: SecondUser | None, timeout: int, *, expect: bool,
) -> None:
    seen: dict[str, Any] = {}

    def _ask() -> bool:
        if as_user is None:
            resp = search_connector_as_admin(client, connector_id, query)
            seen["opened"] = record_access_status_as_admin(client, record_id)
        else:
            resp = search_connector_as(as_user, connector_id, query)
            seen["opened"] = record_access_status(as_user, record_id)
        try:
            body = resp.json()
        except ValueError:
            body = None
        seen["searched"] = resp.status_code
        seen["found"] = search_verdict(resp.status_code, body, virtual_record_id)
        return seen["found"] is expect and access_matches(seen["opened"], expect_access=expect)

    async def _settled() -> bool:
        return await asyncio.to_thread(_ask)

    who = as_user.email if as_user is not None else "the admin"
    claim = f"{who} {'finds and opens' if expect else 'neither finds nor opens'} record {record_id}"
    try:
        await async_poll_until(_settled, timeout=timeout, interval=_POLL_INTERVAL_SEC, description=claim)
    except TimeoutError as exc:
        hit = {True: "a hit", False: "a miss", None: "no usable answer"}[seen.get("found")]
        raise AssertionError(
            f"{what}: after {timeout}s it is still not true that {claim} "
            f"(search: HTTP {seen.get('searched')}, {hit}; opening it: HTTP {seen.get('opened')})"
        ) from exc


async def group_removed(graph: GraphProviderProtocol, connector_id: str, external_group_id: str) -> bool:
    """Whether a container gone at the source is removed: no record group, or one kept only for its trash.

    A group goes at once when it holds no record. Otherwise it stays, marked ``isDeletedAtSource`` and hidden,
    until the purge has taken the last record in the trash that belongs to it.
    """
    group = await graph.get_record_group_by_external_id(connector_id, external_group_id)
    return group is None or group.is_deleted_at_source


async def wait_purged(
    footprint: RecordFootprint,
    graph: GraphProviderProtocol,
    vector: VectorStoreProbe,
    blob: BlobStoreProbe,
    mongo: MongoStoreProbe,
    *,
    storage_vendor: str = "local",
    timeout: int = PURGE_TIMEOUT_SEC,
) -> None:
    """The purge has taken a removed item out of all four stores. For tests marked ``needs_fast_purge``."""
    await assert_fully_deleted(
        footprint, graph, vector, blob, mongo, storage_vendor=storage_vendor, timeout=timeout,
    )
