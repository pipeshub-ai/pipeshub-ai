"""The link catch-up: windows a build without link writes leaves after the backfill, opened, walked and closed.

- A run start stamps itself, and carries the debt of a previous start that was not stamped into the same write.
- A marker with no recorded backfill start opens a window from 0, never none.
- A start written by a resume licence or a user-link pass keeps that debt for the run start that follows.
- The walk reads the connector's records written in the window, by write time, within the tick's page budget, and
  writes only rows whose stored keys do not match their stored address.
- The walk reads no page until the record change index is online.
- A window waits, unwalked, while a run without link writes may still be writing, and closes once it cannot be; a
  cursor saved under another run start, or without the walk's counts, is not resumed.
- A read that fails is never taken for an absent document, and an org step that fails is read again.
- A window owes the connector a full sync, in the compare-and-set that closes it, only when it was opened from a
  stamped start and the walk read a row with stored references; a close that is lost writes neither.
- In steady state the reconciler reads no connector and no page.
- A backfill that starts again records its start and drops an older key version's done mark.
"""

from __future__ import annotations

import copy
from collections import defaultdict
from typing import Any

import pytest

from app.connectors.core.base.data_processor import link_catchup, link_jobs
from app.connectors.core.base.data_processor.link_catchup import (
    BACKFILL_STARTED_AT,
    CATCH_UP_FROM,
    CLOCK_SKEW_MS,
    ORG_OWED_AT,
    RUN_FOR,
    RUN_VERSION,
    carried_stamp,
    marker_id,
    owed_from,
    run_start_fields,
)
from app.connectors.core.base.data_processor.link_jobs import LinkReconciler
from app.connectors.core.base.data_processor.record_refs import (
    LINK_KEYS_VERSION,
    keys_at,
    keys_digest,
)
from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import GraphWriteError
from app.models.entities import RecordType

ORG = "org-catchup"
CONN = "conn-1"
SITE = "https://acme.atlassian.net"
STARTED = "lastSyncStartedAtTimestamp"
T_BACKFILL = 1_000_000_000
NOW = 2_000_000_000
V = LINK_KEYS_VERSION


class _Quiet:
    def __getattr__(self, _name: str) -> Any:  # noqa: ANN401
        return lambda *a, **k: None


def _url(i: int) -> str:
    return f"{SITE}/browse/PA-{i}"


def _digest(url: str) -> str:
    return keys_digest(keys_at(ORG, url, RecordType.TICKET.value))


class _Store:
    """The provider calls the catch-up makes, on dicts: documents merge as the stores' upserts do."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, dict]] = defaultdict(dict)
        self.records: dict[str, dict] = {}
        self.app_reads = 0
        self.pages: list[tuple[Any, str]] = []
        self.attached: list[str] = []
        self.on_page = None
        self.index_online = True
        # Collections whose reads fail. As the providers do, a failed read answers None unless asked to raise.
        self.down: set[str] = set()
        self.fail_pages = 0
        self.refused: set[str] = set()

    def app(self, **fields: Any) -> None:  # noqa: ANN401
        self.docs["apps"][CONN] = {"_key": CONN, "id": CONN, "orgId": ORG, "status": "IDLE", **fields}

    def backfilled(self, **fields: Any) -> None:  # noqa: ANN401
        key = marker_id(ORG)
        self.docs["linkStates"][key] = {"_key": key, "id": key, "orgId": ORG, "kind": "cursor", "linkKeysVersion": V,
                                        "backfillAfter": None, "linkKeysBackfilledAt": T_BACKFILL + 1,
                                        BACKFILL_STARTED_AT: T_BACKFILL, **fields}

    def record(self, i: int, at: int, *, keyed_at: str | None = None, connector: str = CONN,
               refs_digest: str | None = None) -> None:
        self.records[f"r{i:05d}"] = {"id": f"r{i:05d}", "connectorId": connector, "updatedAtTimestamp": at,
                                     "webUrl": _url(i), "recordType": RecordType.TICKET.value,
                                     "linkKeysDigest": _digest(keyed_at) if keyed_at else None,
                                     "linkRefsDigest": refs_digest}

    def keyed(self, i: int) -> bool:
        row = self.records[f"r{i:05d}"]
        return row["linkKeysDigest"] == _digest(row["webUrl"])

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        if collection in self.down:
            if raise_on_error:
                raise ConnectionError
            return None
        doc = self.docs[collection].get(key)
        return copy.deepcopy(doc) if doc is not None else None

    async def batch_upsert_nodes(self, docs: list[dict], collection: str) -> bool:
        # As ArangoDB does on a document it refuses: False, nothing written, nothing raised.
        if any(doc["_key"] in self.refused for doc in docs):
            return False
        for doc in docs:
            self.docs[collection].setdefault(doc["_key"], {}).update(copy.deepcopy(doc))
        return True

    async def get_org_apps(self, org_id: str, **_kw: Any) -> list[dict]:  # noqa: ANN401
        self.app_reads += 1
        return [copy.deepcopy(a) for a in self.docs["apps"].values() if a.get("orgId") == org_id]

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict,
                                          transaction: str | None = None, *, unset: tuple = ()) -> bool:
        doc = self.docs[collection].get(key)
        if doc is None or any(doc.get(k) != v for k, v in expected.items()):
            return False
        doc.update(updates)
        for k in unset:
            doc.pop(k, None)
        return True

    async def ensure_record_change_index(self) -> None:
        return None

    async def record_change_index_online(self) -> bool:
        return self.index_online

    async def link_catchup_page(self, org_id: str, connector_id: str, since: Any, after_id: str,  # noqa: ANN401
                                limit: int) -> list[dict]:
        self.pages.append((since, after_id))
        if self.fail_pages:
            self.fail_pages -= 1
            raise ConnectionError
        if self.on_page is not None:
            self.on_page()
        rows = sorted((r for r in self.records.values() if r["connectorId"] == connector_id
                       and (r["updatedAtTimestamp"], r["id"]) > (since, after_id)),
                      key=lambda r: (r["updatedAtTimestamp"], r["id"]))
        return [copy.deepcopy(r) for r in rows[:limit]]

    async def link_backfill_page(self, org_id: str, after: str | None, limit: int) -> list[dict]:
        return []

    async def attach_link_keys(self, org_id: str, rows: list[dict], token: str, now: int) -> dict:
        for row in rows:
            stored = self.records[row["id"]]
            if "expect" in row and stored["linkKeysDigest"] != row["expect"]["digest"]:
                continue
            stored["linkKeysDigest"] = row["digest"]
            self.attached.append(row["id"])
        return {}

    async def replace_record_refs(self, org_id: str, rows: list[dict], token: str, now: int) -> list[str]:
        return []

    async def owed_link_holders(self, before_ms: int, limit: int) -> list:
        return []

    async def owed_link_keys(self, before_ms: int, limit: int) -> list:
        return []


def _reconciler(store: _Store) -> LinkReconciler:
    return LinkReconciler(store, _Quiet(), clock_ms=lambda: NOW, monotonic=lambda: 0.0)  # type: ignore[arg-type]


async def _tick(reconciler: LinkReconciler) -> dict[str, int]:
    async def orgs() -> list[str]:
        return [ORG]

    return await reconciler.tick(orgs)


# ---------------------------------------------------------------------------------------------------------------------
# Windows


def test_a_connector_owes_from_its_last_stamped_start_or_else_from_the_backfills_start() -> None:
    assert owed_from({}, T_BACKFILL) is None
    assert owed_from({STARTED: 50, RUN_FOR: 50, RUN_VERSION: V}, T_BACKFILL) is None
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    assert owed_from({STARTED: stamped + 9, RUN_FOR: stamped, RUN_VERSION: V}, T_BACKFILL) == stamped - CLOCK_SKEW_MS
    assert owed_from({STARTED: 70}, T_BACKFILL) == T_BACKFILL - CLOCK_SKEW_MS
    # A stamp of another key version is no stamp: the backfill of this version re-keyed what came before it.
    assert owed_from({STARTED: 70, RUN_FOR: 70, RUN_VERSION: V - 1}, T_BACKFILL) == T_BACKFILL - CLOCK_SKEW_MS
    # No backfill yet: it will read every record as it stands when it passes it.
    assert owed_from({STARTED: 70}, None) is None


async def test_a_run_start_stamps_itself_and_keeps_the_debt_of_an_unstamped_start() -> None:
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})

    start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]

    assert start.owes
    assert start.fields == {RUN_FOR: NOW, RUN_VERSION: V, CATCH_UP_FROM: stamped - CLOCK_SKEW_MS}

    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V, CATCH_UP_FROM: 7})
    assert (await run_start_fields(store, ORG, CONN, NOW, _Quiet())).fields[CATCH_UP_FROM] == 7  # type: ignore[arg-type]


async def test_a_run_start_after_a_stamped_start_owes_nothing() -> None:
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: 500, RUN_FOR: 500, RUN_VERSION: V})
    start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]
    assert start == link_catchup.RunStart({RUN_FOR: NOW, RUN_VERSION: V}, owes=False)


async def test_a_run_start_that_cannot_read_the_connector_stamps_nothing() -> None:
    """Stamping blind would erase the evidence that the previous start was not stamped."""
    store = _Store()

    async def down(key: str, collection: str, **_kw: Any) -> dict | None:  # noqa: ANN401
        raise ConnectionError

    store.get_document = down  # type: ignore[method-assign]
    start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]
    assert start == link_catchup.RunStart({}, owes=False)


async def test_a_run_start_whose_read_answers_none_on_failure_stamps_nothing() -> None:
    """A store read that fails answers None unless asked to raise: read as an absent app document or marker, the run
    start stamped over the previous start that was not stamped."""
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50})
    for collection in ("apps", "linkStates"):
        store.down = {collection}
        start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]
        assert start == link_catchup.RunStart({}, owes=False), collection


async def test_a_run_start_over_a_marker_with_no_backfill_start_opens_the_window_from_0() -> None:
    """A marker written before the backfill's start was recorded: the start is unknown, so the window reaches back to
    every record. Read as none, the start was stamped and the older build's writes were never walked."""
    store = _Store()
    store.backfilled()
    del store.docs["linkStates"][marker_id(ORG)][BACKFILL_STARTED_AT]
    store.app(**{STARTED: 70})

    start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]

    assert start.owes
    assert start.fields == {RUN_FOR: NOW, RUN_VERSION: V, CATCH_UP_FROM: 0}


def test_another_start_writer_keeps_the_debt_for_the_run_start() -> None:
    assert carried_stamp(None, NOW) == {RUN_FOR: NOW, RUN_VERSION: V}
    assert carried_stamp({STARTED: 5, RUN_FOR: 5, RUN_VERSION: V}, NOW) == {RUN_FOR: NOW, RUN_VERSION: V}
    assert carried_stamp({STARTED: 9, RUN_FOR: 5, RUN_VERSION: V}, NOW) == {}
    assert carried_stamp({STARTED: 9}, NOW) == {}


# ---------------------------------------------------------------------------------------------------------------------
# The walk


async def test_the_walk_keys_the_windows_records_within_the_ticks_budget_and_then_closes() -> None:
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50})
    before = T_BACKFILL - CLOCK_SKEW_MS - 1
    for i in range(3):
        store.record(i, before)
    count = 2 * link_catchup.CATCH_UP_PAGE + 7
    for i in range(10, 10 + count):
        store.record(i, T_BACKFILL + i // 3)
    store.record(5000, T_BACKFILL + 3, connector="conn-other")
    reconciler = _reconciler(store)

    await _tick(reconciler)
    budget = link_jobs.LINK_BACKFILL_PAGES_PER_TICK
    assert len(store.pages) <= budget
    for _ in range(4):
        await _tick(reconciler)

    assert all(store.keyed(i) for i in range(10, 10 + count))
    assert not any(store.keyed(i) for i in range(3)), "a record written before the window is not read"
    assert "r05000" not in store.attached
    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM not in app
    assert app[RUN_FOR] == app[STARTED] and app[RUN_VERSION] == V
    assert not store.docs["linkStates"][marker_id(ORG)].get(ORG_OWED_AT)

    # Steady state: no connector read, no page read.
    reads, pages = store.app_reads, len(store.pages)
    await _tick(reconciler)
    assert (store.app_reads, len(store.pages)) == (reads, pages)


async def test_the_walk_writes_only_rows_whose_keys_do_not_match_their_address() -> None:
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50})
    store.record(1, T_BACKFILL + 1, keyed_at=_url(1))
    store.record(2, T_BACKFILL + 2, keyed_at=_url(99))
    store.record(3, T_BACKFILL + 3)

    await _tick(_reconciler(store))

    assert sorted(store.attached) == ["r00002", "r00003"]


async def test_a_window_waits_unwalked_while_a_run_without_link_writes_runs() -> None:
    """A record's write time is set before its batch commits: the old run commits a record written earlier than one
    the walk has passed. Walked beside the run, the cursor resumes past it and the window closes over it."""
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50, "status": "SYNCING"})
    store.record(1, T_BACKFILL + 60)
    reconciler = _reconciler(store)

    await _tick(reconciler)
    assert store.pages == []
    assert CATCH_UP_FROM in store.docs["apps"][CONN]
    assert store.docs["linkStates"][marker_id(ORG)].get(ORG_OWED_AT)

    # The old run commits a record it wrote before record 1, then stops.
    store.record(2, T_BACKFILL + 55)
    store.docs["apps"][CONN]["status"] = "IDLE"
    await _tick(reconciler)

    assert store.keyed(1) and store.keyed(2)
    assert CATCH_UP_FROM not in store.docs["apps"][CONN]


async def test_a_cursor_saved_under_another_run_start_is_walked_again_from_the_windows_start() -> None:
    """A run without link writes that started and stopped between two ticks may have committed records behind the
    cursor the first tick saved."""
    store = _Store()
    store.backfilled()
    start = T_BACKFILL - CLOCK_SKEW_MS
    store.app(**{STARTED: T_BACKFILL + 90, CATCH_UP_FROM: start})
    key = link_catchup.cursor_id(CONN)
    store.docs["linkStates"][key] = {"_key": key, "id": key, "orgId": ORG, "kind": "catchup", "from": start,
                                     "runStart": T_BACKFILL + 50, "afterTs": T_BACKFILL + 80, "afterId": "r00009"}
    store.record(1, T_BACKFILL + 60)

    await _tick(_reconciler(store))

    assert store.pages[0] == (start, "")
    assert store.keyed(1)
    assert CATCH_UP_FROM not in store.docs["apps"][CONN]


async def test_the_walk_reads_no_page_while_the_change_index_is_not_online() -> None:
    """Without the ``(connectorId, updatedAtTimestamp)`` index a page is a scan of every record: the window waits, open
    and flagged, and is walked once the index is built."""
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50})
    store.record(1, T_BACKFILL + 60)
    store.index_online = False
    reconciler = _reconciler(store)

    await _tick(reconciler)
    await _tick(reconciler)

    assert store.pages == []
    assert CATCH_UP_FROM in store.docs["apps"][CONN]
    assert store.docs["linkStates"][marker_id(ORG)].get(ORG_OWED_AT)

    store.index_online = True
    await _tick(reconciler)
    assert store.keyed(1)
    assert CATCH_UP_FROM not in store.docs["apps"][CONN]


async def test_a_change_index_check_that_fails_reads_no_page() -> None:
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50})
    store.record(1, T_BACKFILL + 60)

    async def down() -> None:
        raise ConnectionError

    store.ensure_record_change_index = down  # type: ignore[method-assign]
    await _tick(_reconciler(store))

    assert store.pages == []
    assert CATCH_UP_FROM in store.docs["apps"][CONN]


async def test_a_window_is_not_closed_over_a_run_that_started_during_the_walk() -> None:
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50})
    store.record(1, T_BACKFILL + 60)

    def another_start() -> None:
        store.docs["apps"][CONN][STARTED] = T_BACKFILL + 80
        store.on_page = None

    store.on_page = another_start
    reconciler = _reconciler(store)
    await _tick(reconciler)

    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM in app and RUN_FOR not in app
    assert store.docs["linkStates"][marker_id(ORG)].get(ORG_OWED_AT)


async def test_a_window_a_run_start_opens_is_walked_by_a_reconciler_that_already_read_the_org() -> None:
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped, RUN_FOR: stamped, RUN_VERSION: V})
    reconciler = _reconciler(store)
    await _tick(reconciler)
    reads = store.app_reads

    # A build without link writes runs, then a link-aware run starts.
    store.docs["apps"][CONN][STARTED] = stamped + 10
    store.record(1, stamped + 20)
    start = await run_start_fields(store, ORG, CONN, stamped + 30, _Quiet())  # type: ignore[arg-type]
    store.docs["apps"][CONN].update({STARTED: stamped + 30, **start.fields})
    with for_org(ORG, job="link_backfill"):
        await link_catchup.flag_org_after_start(store, ORG, _Quiet())  # type: ignore[arg-type]

    await _tick(reconciler)

    assert store.app_reads == reads + 1
    assert store.keyed(1)
    assert CATCH_UP_FROM not in store.docs["apps"][CONN]


async def test_an_org_step_that_fails_is_read_again_on_the_next_tick() -> None:
    """The step clears the org's flag before it reads the org's connectors: a page that fails after that leaves no
    flag, and a reconciler that took the org as read waits for a run start or a restart to walk the window."""
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped, RUN_FOR: stamped, RUN_VERSION: V})
    reconciler = _reconciler(store)
    await _tick(reconciler)

    store.app(**{STARTED: stamped + 10, RUN_FOR: stamped, RUN_VERSION: V, CATCH_UP_FROM: stamped - CLOCK_SKEW_MS})
    store.record(1, stamped + 5)
    with for_org(ORG, job="link_backfill"):
        await link_catchup.flag_org_after_start(store, ORG, _Quiet())  # type: ignore[arg-type]
    store.fail_pages = 1
    await _tick(reconciler)
    assert not store.keyed(1)

    await _tick(reconciler)
    assert store.keyed(1)
    assert CATCH_UP_FROM not in store.docs["apps"][CONN]


# ---------------------------------------------------------------------------------------------------------------------
# The backfill marker


async def test_a_marker_read_that_fails_does_not_start_the_backfill_again() -> None:
    """Read as an absent marker, the walk starts again: it drops the done mark and moves the backfill's start past
    the records an older build wrote before it, which a window opened from that start then misses."""
    store = _Store()
    store.backfilled()
    before = copy.deepcopy(store.docs["linkStates"][marker_id(ORG)])
    store.down = {"linkStates"}

    await _tick(_reconciler(store))

    assert store.docs["linkStates"][marker_id(ORG)] == before


async def test_a_backfill_that_starts_again_records_its_start_and_drops_an_older_done_mark() -> None:
    store = _Store()
    key = marker_id(ORG)
    store.docs["linkStates"][key] = {"_key": key, "id": key, "orgId": ORG, "kind": "cursor",
                                     "linkKeysVersion": V - 1, "linkKeysBackfilledAt": 5, BACKFILL_STARTED_AT: 1}
    full = [{"id": f"{i:06d}", "recordType": RecordType.LINK.value} for i in range(link_jobs.LINK_BACKFILL_PAGE)]

    async def page(org_id: str, after: str | None, limit: int) -> list[dict]:
        return full if after is None else []

    store.link_backfill_page = page  # type: ignore[method-assign]
    reconciler = _reconciler(store)

    with for_org(ORG, job="link_backfill"):
        step = await reconciler.backfill_org(ORG, pages=1)

    marker = store.docs["linkStates"][key]
    assert not step.done
    assert marker[BACKFILL_STARTED_AT] == NOW
    assert marker["linkKeysBackfilledAt"] is None
    # The next call walks on from the cursor instead of taking the older version's mark for this one's.
    with for_org(ORG, job="link_backfill"):
        assert (await reconciler.backfill_org(ORG, pages=1)).pages == 1


async def test_a_backfill_walk_with_no_recorded_start_records_0() -> None:
    """A walk of this key version that began before starts were recorded: its start is unknown, never the time it
    is next read."""
    store = _Store()
    key = marker_id(ORG)
    store.docs["linkStates"][key] = {"_key": key, "id": key, "orgId": ORG, "kind": "cursor",
                                     "linkKeysVersion": V, "backfillAfter": "000100"}

    with for_org(ORG, job="link_backfill"):
        await _reconciler(store).backfill_org(ORG, pages=1)

    assert store.docs["linkStates"][key][BACKFILL_STARTED_AT] == 0


async def test_a_refused_backfill_marker_write_raises() -> None:
    """Taken as written, a refused marker lost the walk's start or its done mark while the walk moved on."""
    store = _Store()
    store.refused = {marker_id(ORG)}

    with for_org(ORG, job="link_backfill"), pytest.raises(GraphWriteError):
        await _reconciler(store).backfill_org(ORG, pages=1)


# ---------------------------------------------------------------------------------------------------------------------
# The references debt

PENDING_FULL_SYNC = "pendingFullSync"


def _history(store: _Store) -> object:
    return (store.docs["linkStates"].get(link_catchup.cursor_id(CONN)) or {}).get(link_catchup.STAMP_HISTORY)


async def test_a_window_with_no_stamp_history_closes_with_no_debt() -> None:
    """No link-aware run saved this connector before the window: no stored reference can be stale."""
    store = _Store()
    store.backfilled()
    store.app(**{STARTED: T_BACKFILL + 50})
    store.record(1, T_BACKFILL + 60, refs_digest="d1")

    await _tick(_reconciler(store))

    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM not in app and app[RUN_FOR] == app[STARTED]
    assert PENDING_FULL_SYNC not in app


async def test_a_window_with_history_and_no_row_with_references_closes_with_no_debt() -> None:
    """A connector that reads no links (Drive, SharePoint, Confluence) never pays for a full sync."""
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})
    store.record(1, stamped + 200)

    await _tick(_reconciler(store))

    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM not in app
    assert PENDING_FULL_SYNC not in app
    assert _history(store) is None


async def test_a_window_with_history_and_a_row_with_references_owes_a_full_sync_in_its_close() -> None:
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})
    store.record(1, stamped + 200)
    store.record(2, stamped + 300, refs_digest="d2")
    closes: list[dict] = []
    real = store.update_node_fields_if_match

    async def watch(key: str, collection: str, updates: dict, expected: dict, *a: Any, **k: Any) -> bool:  # noqa: ANN401
        done = await real(key, collection, updates, expected, *a, **k)
        if done and collection == "apps" and CATCH_UP_FROM in k.get("unset", ()):
            closes.append(dict(updates))
        return done

    store.update_node_fields_if_match = watch  # type: ignore[method-assign]
    await _tick(_reconciler(store))

    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM not in app
    assert app[PENDING_FULL_SYNC] is True
    assert closes and closes[0][PENDING_FULL_SYNC] is True, "the debt is written by the close itself"
    assert _history(store) is None


async def test_a_close_that_cannot_read_the_stamp_history_does_not_close() -> None:
    """The history read answers None on a failure unless asked to raise: read as no history, the window closed and
    dropped the full sync it owes."""
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})
    store.record(1, stamped + 200, refs_digest="d1")
    store.on_page = lambda: store.down.add("linkStates")
    reconciler = _reconciler(store)

    await _tick(reconciler)
    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM in app and PENDING_FULL_SYNC not in app

    store.on_page = None
    store.down = set()
    await _tick(reconciler)
    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM not in app
    assert app[PENDING_FULL_SYNC] is True


async def test_a_run_start_records_the_stamp_history_before_its_window() -> None:
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})

    start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]

    assert start.owes and CATCH_UP_FROM in start.fields
    assert _history(store) == stamped


async def test_a_run_start_that_cannot_record_the_history_stamps_nothing() -> None:
    """A window written without its history would close with no debt: the start stays unstamped instead, and the
    reconciler records the history when it opens the window."""
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})

    async def down(docs: list[dict], collection: str) -> bool:
        raise ConnectionError

    store.batch_upsert_nodes = down  # type: ignore[method-assign]
    start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]
    assert start == link_catchup.RunStart({}, owes=False)


async def test_a_run_start_whose_history_write_is_refused_stamps_nothing() -> None:
    """A refused write answers False and raises nothing: taken as written, the start stamped and wrote a window with
    no history, which then closed without the full sync it owes."""
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})
    store.refused = {link_catchup.cursor_id(CONN)}

    start = await run_start_fields(store, ORG, CONN, NOW, _Quiet())  # type: ignore[arg-type]

    assert start == link_catchup.RunStart({}, owes=False)


async def test_a_window_whose_history_write_is_refused_is_not_opened_and_then_owes_its_full_sync() -> None:
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})
    store.record(1, stamped + 200, refs_digest="d1")
    store.refused = {link_catchup.cursor_id(CONN)}
    reconciler = _reconciler(store)

    await _tick(reconciler)
    assert CATCH_UP_FROM not in store.docs["apps"][CONN]
    assert store.pages == []

    store.refused = set()
    await _tick(reconciler)
    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM not in app
    assert app[PENDING_FULL_SYNC] is True


async def test_a_refused_flag_write_raises() -> None:
    store = _Store()
    store.refused = {marker_id(ORG)}
    with pytest.raises(GraphWriteError):
        await link_catchup.flag_org(store, ORG, NOW)  # type: ignore[arg-type]


async def test_a_lost_close_writes_neither_the_close_nor_the_debt() -> None:
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V})
    store.record(1, stamped + 200, refs_digest="d1")

    def another_start() -> None:
        store.docs["apps"][CONN][STARTED] = stamped + 900
        store.on_page = None

    store.on_page = another_start
    await _tick(_reconciler(store))

    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM in app
    assert PENDING_FULL_SYNC not in app
    assert _history(store) == stamped, "the history waits for the close that writes the debt"


async def test_a_window_an_earlier_build_opened_without_its_history_still_owes_its_full_sync() -> None:
    """A window written by a build that recorded no stamp history: read as one with no history, the close dropped
    the full sync it owes and stamped the start, so the window never opened again."""
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V, CATCH_UP_FROM: stamped - CLOCK_SKEW_MS})
    store.record(1, stamped + 200, refs_digest="d1")

    await _tick(_reconciler(store))

    app = store.docs["apps"][CONN]
    assert CATCH_UP_FROM not in app
    assert app[PENDING_FULL_SYNC] is True
    assert _history(store) is None
    assert not store.docs["linkStates"][link_catchup.cursor_id(CONN)].get(link_catchup.HISTORY_KNOWN)


async def test_a_window_an_earlier_build_opened_mid_walk_still_owes_its_full_sync() -> None:
    """An earlier build saved its cursor with no counts. Resumed, the count began at 0 behind the only row with
    references, and the close stamped the start without the full sync, so the window never opened again."""
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    start = stamped - CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V, CATCH_UP_FROM: start})
    key = link_catchup.cursor_id(CONN)
    store.docs["linkStates"][key] = {"_key": key, "id": key, "orgId": ORG, "kind": "catchup", "from": start,
                                     "runStart": stamped + 100, "afterTs": stamped + 150, "afterId": "r00001"}
    store.record(1, stamped + 150, refs_digest="d1")
    store.record(2, stamped + 200)

    await _tick(_reconciler(store))

    app = store.docs["apps"][CONN]
    assert store.pages[0] == (start, ""), "the walk starts again from the window's start"
    assert CATCH_UP_FROM not in app
    assert app[PENDING_FULL_SYNC] is True


async def test_a_cursor_this_build_saved_mid_walk_resumes_with_its_counts() -> None:
    store = _Store()
    store.backfilled()
    stamped = T_BACKFILL + 5 * CLOCK_SKEW_MS
    start = stamped - CLOCK_SKEW_MS
    store.app(**{STARTED: stamped + 100, RUN_FOR: stamped, RUN_VERSION: V, CATCH_UP_FROM: start})
    key = link_catchup.cursor_id(CONN)
    store.docs["linkStates"][key] = {"_key": key, "id": key, "orgId": ORG, "kind": "catchup",
                                     link_catchup.HISTORY_KNOWN: True, link_catchup.STAMP_HISTORY: stamped,
                                     "from": start, "runStart": stamped + 100, "afterTs": stamped + 150,
                                     "afterId": "r00001", link_catchup.ROWS_READ: 1, link_catchup.REFS_ROWS: 1}
    store.record(1, stamped + 150, refs_digest="d1")
    store.record(2, stamped + 200)

    await _tick(_reconciler(store))

    app = store.docs["apps"][CONN]
    assert store.pages[0] == (stamped + 150, "r00001")
    assert CATCH_UP_FROM not in app
    assert app[PENDING_FULL_SYNC] is True


async def test_a_window_from_the_backfills_start_owes_nothing_after_a_link_aware_run_starts_in_it() -> None:
    """The references in that window were stored by the link-aware run itself: a stamp the app shows by the close is
    not a history of the window."""
    for opener in ("run_start", "reconciler"):
        store = _Store()
        store.backfilled()
        reconciler = _reconciler(store)
        if opener == "run_start":
            store.app(**{STARTED: T_BACKFILL + 50})
        else:
            store.app(**{STARTED: T_BACKFILL + 50, "status": "SYNCING"})
            await _tick(reconciler)
            assert CATCH_UP_FROM in store.docs["apps"][CONN] and store.pages == []
            store.docs["apps"][CONN]["status"] = "IDLE"
        start = await run_start_fields(store, ORG, CONN, T_BACKFILL + 100, _Quiet())  # type: ignore[arg-type]
        assert start.owes and CATCH_UP_FROM in start.fields
        store.docs["apps"][CONN].update({STARTED: T_BACKFILL + 100, **start.fields})
        store.record(1, T_BACKFILL + 150, refs_digest="d1")
        with for_org(ORG, job="link_backfill"):
            await link_catchup.flag_org_after_start(store, ORG, _Quiet())  # type: ignore[arg-type]

        await _tick(reconciler)

        app = store.docs["apps"][CONN]
        assert CATCH_UP_FROM not in app, opener
        assert PENDING_FULL_SYNC not in app, opener
        assert not store.docs["linkStates"][link_catchup.cursor_id(CONN)].get(link_catchup.HISTORY_KNOWN), opener
