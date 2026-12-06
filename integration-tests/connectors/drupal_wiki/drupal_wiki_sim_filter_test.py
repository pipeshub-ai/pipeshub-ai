# pyright: ignore-file

"""
Drupal Wiki on the simulator – sync filters and indexing settings
=================================================================

Every sync filter the Drupal Wiki connector offers (Spaces In and Not in, Attachment types In and Not in) and a change
of each: only what the filters keep has readable records, and the people who may read it still open exactly that
(sim_world.py). A filter change is made as the UI makes it: the connector is turned off, its filters saved, and
turned on again. The connector has no date filter.

  TC-DWSIM-FLT-001  Spaces In [Platform, Payments]; changed to Not in [Platform, Payments]: the newly excluded spaces'
                    records are readable by nobody, the newly included ones arrive
  TC-DWSIM-FLT-002  Attachment types In [png]; changed to Not in [png, pdf]: pages always sync, attachments as the
                    filter says
  TC-DWSIM-IDX-001  Manual indexing: records are synced but not indexed until one is indexed on demand
  TC-DWSIM-IDX-002  Indexing switched off for pages, then for attachments: every record synced, indexed or not as its
                    switch says
"""

from __future__ import annotations

import asyncio
import time

import pytest
import requests

from connectors.drupal_wiki.sim_world import (
    NOT_INDEXED,
    DrupalWikiWorld,
    extension,
    extension_filter,
    succeeded,
    switch_off,
)

INDEX_WAIT_SEC = 180
CHOSEN = ("Platform", "Payments")


def space_ids(w: DrupalWikiWorld, *names: str) -> set[int]:
    return {int(s) for s, sp in w.x["spaces"].items() if sp["name"] in names}


@pytest.mark.integration
@pytest.mark.drupal_wiki_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDrupalWikiSimFilters:

    async def test_tc_dwsim_flt_001_space_filter(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        chosen = space_ids(w, *CHOSEN)
        assert len(chosen) == 2
        w.include = chosen
        w.set_filters()
        assert succeeded(await w.enable())
        await w.assert_matches_source("Spaces In [Platform, Payments]")
        assert succeeded(await w.change_filters(exclude=chosen))
        await w.assert_matches_source("Spaces Not in [Platform, Payments]")

    async def test_tc_dwsim_flt_002_attachment_type_filter(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        w.include = space_ids(w, "Wide hierarchy", "Deep hierarchy")
        w.attachment_in = lambda att: extension(att["fileName"]) == "png"
        w.set_filters(extension_filter(["png"]))
        assert succeeded(await w.enable())
        await w.assert_matches_source("Attachment types In [png]")
        kinds = {extension(a["fileName"]) for a in w.x["attachments"].values()}
        assert "png" in kinds and len(kinds) > 1, f"the wiki's attachments do not exercise the filter: {kinds}"
        w.attachment_in = lambda att: extension(att["fileName"]) not in ("png", "pdf")
        assert succeeded(await w.change_filters(include=w.include, sync_filters=extension_filter(["png", "pdf"], "not_in")))
        await w.assert_matches_source("Attachment types Not in [png, pdf]")


@pytest.mark.integration
@pytest.mark.drupal_wiki_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDrupalWikiSimIndexing:

    async def test_tc_dwsim_idx_001_manual_indexing(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        w.include = space_ids(w, "Payments")
        w.set_filters(manual_indexing=True)
        assert succeeded(await w.enable())
        records = await w.records()
        assert records and {r["indexingStatus"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every record waits: {sorted({str(r['indexingStatus']) for r in records})}")
        one = next(r for r in records if r["externalRecordId"].startswith("page:"))
        reader = next(p.user for p in w.people.values() if p.email in w._readers_of(next(iter(w.include))))
        resp = await asyncio.to_thread(requests.post, f"{reader.base_url}{w.client._reindex_record_path(one['id'])}",
                                       headers=reader.headers, timeout=reader.timeout)
        assert resp.status_code < 300, f"indexing a page on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while (await w.record_of(one["externalRecordId"]))["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, "indexing a page on demand never started"
            await asyncio.sleep(5)
        others = [r for r in await w.records() if r["id"] != one["id"]]
        assert {r["indexingStatus"] for r in others} == {NOT_INDEXED}, "indexing one record on demand indexed others"
        await w.assert_matches_source("with manual indexing")

    @pytest.mark.parametrize("off", ["pages", "attachments"])
    async def test_tc_dwsim_idx_002_indexing_filters(self, drupal_wiki_world: DrupalWikiWorld, off: str) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        w.include = space_ids(w, "Payments", "Security")
        w.set_filters(manual_indexing=False, indexing=switch_off(off))
        assert succeeded(await w.enable())
        records = await w.records()
        prefix = "page:" if off == "pages" else "attachment:"
        wrong = [(r["recordName"], r["indexingStatus"]) for r in records
                 if (r["indexingStatus"] == NOT_INDEXED) != r["externalRecordId"].startswith(prefix)]
        assert not wrong, f"with indexing off for {off}, these records are (not) indexed against their switch: {wrong[:20]}"
        assert any(r["externalRecordId"].startswith(prefix) for r in records), f"no {off} record was synced"
        await w.assert_matches_source(f"with indexing off for {off}")
