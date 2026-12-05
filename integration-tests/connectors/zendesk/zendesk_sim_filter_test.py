# pyright: ignore-file

"""
Zendesk on the simulator – sync filters and indexing settings
=============================================================

The connector offers a Groups filter (in or not in; "Unassigned" stands for tickets with no group), created and
modified date filters for tickets and articles, manual indexing, and an indexing switch per type (tickets,
attachments, Help Center articles). Each test checks that only what the filters let in exists, that every person
opens exactly what Zendesk shows them of it, and that changing a filter removes what it now leaves out and adds what
it now lets in (sim_world.py).

  TC-ZDSIM-FLT-001  Groups In [Support, Unassigned], then Not in [Support]: tickets of the other groups arrive,
                    Support's leave
  TC-ZDSIM-FLT-002  Created after a cutoff, then modified before it: tickets and articles on the wrong side of
                    the cutoff are not synced, and leave when the filter changes
  TC-ZDSIM-IDX-001  Manual indexing: every record is synced and waits; one indexed on demand starts, the rest wait
  TC-ZDSIM-IDX-002  Indexing switches: tickets and Help Center articles off, attachments on: the switched-off types
                    are synced and wait, files are queued
"""

import asyncio
import time

import pytest
import requests
from connectors.zendesk.sim_instances import desk, email
from connectors.zendesk.sim_world import _connector_indexing_models_configured  # noqa: F401 - fixture
from connectors.zendesk.sim_world import (
    NOT_INDEXED,
    UNASSIGNED,
    ZendeskWorld,
    date_filter,
    group_filter,
    succeeded,
)

INDEX_WAIT_SEC = 120
AUTO = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}


def dated_account(cutoff: int) -> dict:
    """The access desk with its tickets and articles made a few days before ``cutoff`` (epoch seconds), and one
    ticket and one article made after it; one old ticket is edited after it."""
    account = desk()
    old = cutoff - 3 * 86_400
    for item in account["tickets"] + account["articles"]:
        item["at"] = old
    account["tickets"].append({"key": "t_recent", "subject": "Recent ticket", "requester": "carl",
                               "group": "billing", "at": cutoff + 3_600})
    account["articles"].append({"key": "a_recent", "title": "Recent article", "section": "sec",
                                "at": cutoff + 3_600})
    for ticket in account["tickets"]:
        if ticket["key"] == "t_billing":
            ticket["updated"] = cutoff + 7_200
    return account


@pytest.mark.integration
@pytest.mark.zendesk_sim
@pytest.mark.asyncio(loop_scope="session")
class TestZendeskSimFilters:

    async def test_tc_zdsim_flt_001_group_filter(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        await w.start(desk(), enable=False)
        support = w.key("groups", "support")
        w.set_filters(group_filter([support, UNASSIGNED]))
        assert succeeded(await w.enable())
        await w.assert_matches_source("Groups In [Support, Unassigned]")
        assert succeeded(await w.change_filters(group_filter([support], "not_in")))
        await w.assert_matches_source("Groups Not in [Support]")

    async def test_tc_zdsim_flt_002_date_filters(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        cutoff = int(time.time()) - 2 * 86_400
        await w.start(dated_account(cutoff), enable=False)
        w.set_filters({"created": date_filter(after_ms=cutoff * 1000)})
        assert succeeded(await w.enable())
        await w.assert_matches_source("Created after the cutoff")
        assert succeeded(await w.change_filters({"modified": date_filter(before_ms=cutoff * 1000)}))
        await w.assert_matches_source("Modified before the cutoff")


@pytest.mark.integration
@pytest.mark.zendesk_sim
@pytest.mark.asyncio(loop_scope="session")
class TestZendeskSimIndexing:

    async def test_tc_zdsim_idx_001_manual_indexing(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        records = await w.records()
        assert records and {r["indexingStatus"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every record waits: {sorted({r['indexingStatus'] for r in records})}")
        one = await w.record_for(str(w.key("tickets", "t_support")))
        # As the admin of the account, who may open the ticket (the org admin is no Zendesk user).
        admin = w.people[email("admin")]
        resp = await asyncio.to_thread(requests.post, f"{admin.base_url}{w.client._reindex_record_path(one['id'])}",
                                       headers=admin.headers, timeout=admin.timeout)
        assert resp.status_code < 300, f"indexing the support ticket on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while (await w.record_for(one["externalRecordId"]))["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, "indexing the support ticket on demand never started"
            await asyncio.sleep(5)
        others = [r for r in await w.records() if r["id"] != one["id"]]
        assert {r["indexingStatus"] for r in others} == {NOT_INDEXED}, "indexing one record on demand indexed others"

    async def test_tc_zdsim_idx_002_indexing_switches(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        switches = {**AUTO, "tickets": {"operator": "is", "type": "boolean", "value": False},
                    "knowledge_base": {"operator": "is", "type": "boolean", "value": False},
                    "attachments": {"operator": "is", "type": "boolean", "value": True}}
        assert succeeded(await w.start(desk(), indexing=switches))
        await w.assert_matches_source("with tickets and articles switched off for indexing")
        records = await w.records()
        files = [r for r in records if "_attachment_" in r["externalRecordId"]]
        others = [r for r in records if "_attachment_" not in r["externalRecordId"]]
        assert files and others
        waiting = sorted(r["recordName"] for r in files if r["indexingStatus"] == NOT_INDEXED)
        assert not waiting, f"files were left unindexed though attachments are switched on: {waiting}"
        indexed = sorted(f"{r['recordName']}={r['indexingStatus']}" for r in others
                         if r["indexingStatus"] != NOT_INDEXED)
        assert not indexed, f"tickets or articles were queued for indexing though switched off: {indexed}"
