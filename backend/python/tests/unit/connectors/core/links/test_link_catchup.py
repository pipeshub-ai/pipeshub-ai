"""The link catch-up: windows a build without link writes leaves after the backfill, opened, walked and closed.

- A run start stamps itself, and carries the debt of a previous start that was not stamped into the same write.
- A marker with no recorded backfill start opens a window from 0, never none.
- A start written by a resume licence or a user-link pass keeps that debt for the run start that follows.
- The walk reads the connector's records written in the window, by write time, within the tick's page budget, and
  writes only rows whose stored keys do not match their stored address.
- The walk reads no page until the record change index is online.
- A window waits, unwalked, while a run without link writes may still be writing, and closes once it cannot be; a
  cursor saved under another run start is not resumed.
- A read that fails is never taken for an absent document, and an org step that fails is read again.
- In steady state the reconciler reads no connector and no page.
- A backfill that starts again records its start and drops an older key version's done mark.
"""

from __future__ import annotations

import copy
from collections import defaultdict
from typing import Any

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

    def app(self, **fields: Any) -> None:  # noqa: ANN401
        self.docs["apps"][CONN] = {"_key": CONN, "id": CONN, "orgId": ORG, "status": "IDLE", **fields}

    def backfilled(self, **fields: Any) -> None:  # noqa: ANN401
        key = marker_id(ORG)
        self.docs["linkStates"][key] = {"_key": key, "id": key, "orgId": ORG, "kind": "cursor", "linkKeysVersion": V,
                                        "backfillAfter": None, "linkKeysBackfilledAt": T_BACKFILL + 1,
                                        BACKFILL_STARTED_AT: T_BACKFILL, **fields}

    def record(self, i: int, at: int, *, keyed_at: str | None = None, connector: str = CONN) -> None:
        self.records[f"r{i:05d}"] = {"id": f"r{i:05d}", "connectorId": connector, "updatedAtTimestamp": at,
                                     "webUrl": _url(i), "recordType": RecordType.TICKET.value,
                                     "linkKeysDigest": _digest(keyed_at) if keyed_at else None}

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
