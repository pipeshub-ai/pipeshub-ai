"""The sweep of records stranded on inactive connectors reads the connectors first and walks only an inactive one's rows, by key.

It used to page every QUEUED and IN_PROGRESS record of the org by offset, to find the few on inactive connectors: with no inactive connector it still read
the whole backlog once per page. Real-store cost: tests/integration/graph_db/test_inactive_sweep_cost_real_backends.py.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.indexing_main import _sweep_queued_records_for_inactive_connectors

RECORDS = CollectionNames.RECORDS.value


class Store:
    """The records and apps of one org, with the read signatures of the providers (a caller that pages by offset fails here)."""

    def __init__(self, records: list[dict], active: dict[str, bool]) -> None:
        self.records = {r["_key"]: dict(r) for r in records}
        self.active = active
        self.record_reads: list[dict] = []        # the generic page (IN_PROGRESS)
        self.waiting_reads: list[dict] = []       # the waiting-record page (QUEUED)
        graph = AsyncMock()
        graph.get_documents_paginated = AsyncMock(side_effect=self._paged)
        graph.get_waiting_record_page = AsyncMock(side_effect=self._waiting)
        graph.get_org_apps = AsyncMock(return_value=[{"_key": c} for c in active])
        graph.get_document = AsyncMock(side_effect=lambda key, collection, **_: {"isActive": active[key]} if key in active else None)
        graph.update_node = AsyncMock(side_effect=self._update)
        self.graph = graph

    async def _paged(self, collection, skip=0, limit=50, filters=None, sort_field=None, transaction=None, *, raise_on_error=False, after_key=None, return_fields=None) -> list[dict]:
        if collection != RECORDS:
            return []        # the apps listing (by org id): the connectors the test declared are all returned by get_org_apps
        self.record_reads.append({"skip": skip, "limit": limit, "filters": dict(filters or {}), "after_key": after_key, "sort_field": sort_field})
        assert not skip, "an offset page rereads every row before it"
        rows = [r for r in self.records.values() if all(r.get(k) == v for k, v in (filters or {}).items()) and (not after_key or r["_key"] > after_key)]
        return sorted(rows, key=lambda r: r["_key"])[:limit]

    async def _waiting(self, org_id, connector_id, status, after_key, limit, count_foreign=True) -> list[dict]:
        self.waiting_reads.append({"org_id": org_id, "connector_id": connector_id, "status": status, "after_key": after_key, "limit": limit})
        rows = [r for r in self.records.values() if r["connectorId"] == connector_id and r["indexingStatus"] == status and r["orgId"] == org_id and (not after_key or r["_key"] > after_key)]
        return sorted(rows, key=lambda r: r["_key"])[:limit]

    async def _update(self, key, collection, fields) -> None:
        self.records[key].update(fields)


def rec(key: str, connector: str, status: str = "QUEUED", **extra) -> dict:
    return {"_key": key, "connectorId": connector, "indexingStatus": status, "orgId": "org-1", "origin": "CONNECTOR", **extra}


async def sweep(store: Store, page_size: int = 100, **kwargs) -> int:
    return await _sweep_queued_records_for_inactive_connectors(graph_provider=store.graph, logger=MagicMock(), page_size=page_size, org_id="org-1", **kwargs)


async def test_with_no_inactive_connector_no_record_is_read() -> None:
    store = Store([rec(f"q{i}", "live") for i in range(500)] + [rec(f"p{i}", "live", "IN_PROGRESS") for i in range(50)], {"live": True})
    assert await sweep(store) == 0
    assert store.record_reads == [] and store.waiting_reads == [], "the connectors are read first, and a live one's backlog is nobody's to sweep"


async def test_with_no_connector_at_all_no_record_is_read() -> None:
    store = Store([rec("q1", "orphan")], {})
    assert await sweep(store) == 0
    assert store.record_reads == [] and store.waiting_reads == []


async def test_only_the_inactive_connectors_rows_are_walked_and_by_key() -> None:
    store = Store([rec(f"d{i:04d}", "dead") for i in range(250)] + [rec(f"l{i:04d}", "live") for i in range(300)], {"dead": False, "live": True})
    assert await sweep(store, page_size=100) == 250
    assert {r["indexingStatus"] for k, r in store.records.items() if k.startswith("d")} == {ProgressStatus.AUTO_INDEX_OFF.value}
    assert {r["indexingStatus"] for k, r in store.records.items() if k.startswith("l")} == {"QUEUED"}
    # Three pages (100, 100, 50 of the rows that are still there: the moved rows left the status) and each after the last key of the one before.
    assert [(r["connector_id"], r["status"], r["after_key"]) for r in store.waiting_reads if r["status"] == "QUEUED"] == [("dead", "QUEUED", None), ("dead", "QUEUED", "d0099"), ("dead", "QUEUED", "d0199")]
    assert {r["org_id"] for r in store.waiting_reads} == {"org-1"} and {r["connector_id"] for r in store.waiting_reads} == {"dead"}


async def test_rows_that_leave_the_status_while_the_walk_runs_shift_nothing() -> None:
    # Every row of the page is moved before the next page is read: an offset of the page size would skip the next page's rows.
    store = Store([rec(f"d{i:04d}", "dead") for i in range(1000)], {"dead": False})
    assert await sweep(store, page_size=100) == 1000
    assert all(r["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value for r in store.records.values())


async def test_in_progress_rows_started_within_the_lease_are_left_and_the_walk_goes_past_them() -> None:
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    now = get_epoch_timestamp_in_ms()
    rows = [rec(f"a{i}", "dead", "IN_PROGRESS", processingStartedAt=now) for i in range(150)] + [rec(f"b{i}", "dead", "IN_PROGRESS", processingStartedAt=1) for i in range(5)]
    store = Store(rows, {"dead": False})
    assert await sweep(store, page_size=100) == 5, "a recent row stays where it is and the rows after it are still reached"
    assert {k for k, r in store.records.items() if r["indexingStatus"] == "IN_PROGRESS"} == {f"a{i}" for i in range(150)}
    assert len(store.record_reads) == 2 and store.record_reads[0]["after_key"] == "" and store.record_reads[1]["after_key"], "two pages, the second after the last key of the first"
    assert all(not r["skip"] for r in store.record_reads)


async def test_a_connector_of_no_organisation_is_swept_for_the_org_whose_rows_it_holds() -> None:
    store = Store([rec("q1", "legacy")], {"legacy": False})
    store.graph.get_org_apps = AsyncMock(return_value=[])        # linked to no org, and its document names none
    assert await sweep(store) == 0
    assert await sweep(store, unowned_connectors=["legacy"]) == 1


async def test_a_page_that_cannot_be_read_is_not_an_empty_page_and_the_other_connectors_are_still_walked() -> None:
    store = Store([rec("q1", "dead1"), rec("q2", "dead2")], {"dead1": False, "dead2": False})
    real = store._paged

    async def flaky(collection, **kw) -> list[dict]:
        if kw["filters"].get("connectorId") == "dead1":
            raise RuntimeError("boom")
        return await real(collection, **kw)

    async def flaky_waiting(org_id, connector_id, *args, **kw) -> list[dict]:
        if connector_id == "dead1":
            raise RuntimeError("boom")
        return await store._waiting(org_id, connector_id, *args, **kw)

    store.graph.get_waiting_record_page = AsyncMock(side_effect=flaky_waiting)
    assert await sweep(store) == 1
    assert store.records["q1"]["indexingStatus"] == "QUEUED" and store.records["q2"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value


async def test_a_connector_listing_that_fails_fails_the_pass() -> None:
    store = Store([rec("q1", "dead")], {"dead": False})
    store.graph.get_org_apps = AsyncMock(side_effect=RuntimeError("graph is restarting"))
    with pytest.raises(RuntimeError):
        await sweep(store)


async def test_records_of_a_connector_with_no_app_document_are_not_visited() -> None:
    """The narrowing the sweep states: only the org's listed connectors are walked, so rows left by a connector delete that failed part-way wait for
    a sweep of their own (the gone-connector net), not this one."""
    store = Store([rec("q1", "gone")], {})
    assert await sweep(store) == 0
    assert store.record_reads == [] and store.waiting_reads == []
    assert store.records["q1"]["indexingStatus"] == "QUEUED"
