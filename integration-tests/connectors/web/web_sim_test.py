# pyright: ignore-file

"""Web connector against the web simulator. The cases are listed in WEB_SIM_ITS.md.

Every case compares the records in the graph with ``/_sim/web/expected`` for the same settings, and the access
cases have each person open each record.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

import pytest
from app.config.constants.arangodb import ProgressStatus
from connectors.web.sim_world import (
    MANUAL,
    Sim,
    SimWorld,
    assert_same_ids,
    retry,
)
from helper.second_user import source_user_account

logger = logging.getLogger("web-sim")

DOCS = "http://docs.websim.test"
SITE6 = "http://site6.websim.test/"
SECTION = SITE6 + "you-only-need-to-be/"
OFF = ProgressStatus.AUTO_INDEX_OFF.value
FAILED = ProgressStatus.FAILED.value

# connector setting -> the oracle's query parameter
ORACLE_NAMES = {
    "url": "start", "type": "type", "discovery": "discovery", "depth": "depth", "max_pages": "max_pages",
    "max_size_mb": "max_size_mb", "restrict_to_start_path": "restrict", "follow_external": "follow_external",
    "url_should_contain": "contains", "ignore_query_params": "ignore", "respect_robots_txt": "robots",
}


def settings(url: str, **extra: Any) -> dict[str, Any]:
    return {"url": url, "type": "recursive", "depth": 10, "max_pages": 1000, **extra}


def type_filter(operator: str, *types: str) -> dict[str, Any]:
    return {**MANUAL, "sync": {"values": {
        "file_extensions": {"operator": operator, "type": "multiselect", "value": list(types)}}}}


def expected(sim: Sim, sync: dict[str, Any], filters: dict[str, Any] | None = None) -> dict[str, Any]:
    params = {ORACLE_NAMES[k]: ",".join(v) if isinstance(v, list) else v for k, v in sync.items()}
    values = (filters or {}).get("sync", {}).get("values", {}).get("file_extensions")
    if values:
        params |= {"types": ",".join(values["value"]), "types_op": values["operator"]}
    return sim.get("/expected", **params)


def ids(oracle: dict[str, Any]) -> set[str]:
    return {r["externalId"] for r in oracle["records"] + oracle["folders"]}


async def assert_matches(world: SimWorld, cid: str, oracle: dict[str, Any], label: str) -> dict[str, Any]:
    records = await world.records(cid)
    assert_same_ids(ids(oracle), records, label)
    wrong = [r["externalId"] for r in oracle["records"]
             if (r["kind"] == "failed") != (records[r["externalId"]]["indexingStatus"] == FAILED)]
    assert not wrong, f"{label}: failed-page status differs for {wrong[:10]}"
    return records


# Each: the connector's settings and file-type filter. The oracle gets the same ones.
FILTER_CASES = {
    "WEB-D01-site6-sitemap-and-links": (settings(SITE6), None),
    "WEB-D02-mirror-robots-403": (settings("http://mirror.websim.test/"), None),
    "WEB-D03-site5-text-sitemap-slash-redirects": (settings("http://site5.websim.test/"), None),
    "WEB-D04-blog-redirected-robots-paged-listing": (settings("http://blog.websim.test/"), None),
    "WEB-E01-edge-catalogue": (
        settings(DOCS + "/edge/", depth=1, discovery="links", restrict_to_start_path=True), None),
    "WEB-E02-robots-ignored": (
        settings(DOCS + "/edge/", depth=1, discovery="links", respect_robots_txt=False), None),
    "WEB-E03-session-trap": (settings(DOCS + "/edge/cart", depth=4, discovery="links"), None),
    "WEB-F01-single-page": (settings(SECTION, type="single"), None),
    "WEB-F02-depth-1": (settings(SITE6, depth=1, discovery="links"), None),
    "WEB-F03-links-only": (settings(SITE6, discovery="links"), None),
    "WEB-F04-sitemap-only": (settings(SITE6, discovery="sitemap"), None),
    "WEB-F05-stay-in-section": (settings(SECTION, restrict_to_start_path=True), None),
    "WEB-F06-url-should-contain": (settings(SITE6, url_should_contain=["you-only-need"]), None),
    "WEB-F07-ignore-all-query-params": (
        settings(DOCS + "/edge/", depth=1, discovery="links", restrict_to_start_path=True,
                 ignore_query_params=["*"]), None),
    "WEB-F08-follow-external": (settings(DOCS + "/edge/", depth=1, discovery="links", follow_external=True), None),
    "WEB-F09-types-in-pdf-docx": (
        settings(DOCS + "/files/", restrict_to_start_path=True), type_filter("in", "html", "pdf", "docx")),
    "WEB-F10-types-not-in": (
        settings(DOCS + "/files/", restrict_to_start_path=True), type_filter("not_in", "pdf", "txt")),
    "WEB-F11-max-size-20mb": (settings(DOCS + "/files/", restrict_to_start_path=True, max_size_mb=20), None),
}


@pytest.mark.integration
@pytest.mark.web_sim
@pytest.mark.asyncio(loop_scope="session")
class TestWebSim:
    @pytest.mark.parametrize("case", FILTER_CASES)
    async def test_crawl_matches_oracle(self, case: str, web_sim: Sim, sim_world: SimWorld) -> None:
        sync, filters = FILTER_CASES[case]
        oracle = expected(web_sim, sync, filters)
        assert not oracle["capped"], f"{case}: the oracle is capped, so it does not pin the set"
        cid = await sim_world.create("Web", sync, filters=filters)
        await assert_matches(sim_world, cid, oracle, case)

    async def test_web_d05_unreadable_robots_crawls_nothing(self, web_sim: Sim, sim_world: SimWorld) -> None:
        sync = settings("http://site4.websim.test/")
        assert not ids(expected(web_sim, sync))
        cid = await sim_world.create("Web", sync)
        assert not await sim_world.records(cid), "a site whose robots.txt answers 500 must not be crawled"

    async def test_web_f12_max_pages(self, web_sim: Sim, sim_world: SimWorld) -> None:
        sync = settings(SITE6, max_pages=10)
        oracle = expected(web_sim, sync)
        cid = await sim_world.create("Web", sync)
        records = await sim_world.records(cid)
        candidates = {r["externalId"] for r in oracle["candidates"]}
        # Folder placeholders for the parents of kept pages do not count toward Max Pages.
        pages = {k for k, r in records.items() if not r["isInternal"]}
        logger.info("WEB-F12: %d records, %d of them pages", len(records), len(pages))
        assert len(pages) == 10, f"Max Pages 10 kept {len(pages)}"
        assert pages <= candidates, f"stored pages the site does not have: {sorted(pages - candidates)[:5]}"

    async def test_web_a01_team_everyone_opens_every_record(
        self, web_sim: Sim, sim_world: SimWorld, pipeshub_client: Any
    ) -> None:
        cid = await sim_world.create("Web", settings(SITE6))
        records = await assert_matches(sim_world, cid, expected(web_sim, settings(SITE6)), "WEB-A01")
        record_ids = [r["id"] for r in records.values()]
        await sim_world.assert_access(record_ids, allowed=sim_world.people, label="WEB-A01")
        # Someone who joins after the sync reads the same content.
        email = f"websim-late-{uuid.uuid4().hex[:8]}@simcorp.example.com"
        late = retry(lambda: source_user_account(pipeshub_client, email, "Web sim late joiner"))
        await sim_world.assert_access(record_ids, allowed=["late"], who={"late": late}, label="WEB-A01 late joiner")
        # And someone removed from the organisation opens nothing.
        retry(lambda: pipeshub_client._request_json("DELETE", f"/api/v1/users/{late.user_id}"))
        statuses = await sim_world.statuses(record_ids[:5], {"gone": late})
        logger.info("WEB-A03 removed account: %s", sorted(set(statuses.values())))
        assert all(s in (401, 403, 404) for s in statuses.values()), f"a removed account still opens: {statuses}"

    async def test_web_a02_personal_connector_is_the_creators_only(
        self, web_sim: Sim, sim_world: SimWorld
    ) -> None:
        creator = sim_world.people["p01"]
        cid = await sim_world.create("Web", settings(SITE6), scope="personal", as_user=creator)
        records = await assert_matches(sim_world, cid, expected(web_sim, settings(SITE6)), "WEB-A02")
        await sim_world.assert_access([r["id"] for r in records.values()], allowed=["p01"], label="WEB-A02")

    async def test_web_i01_incremental_add_edit_move_remove(self, web_sim: Sim, sim_world: SimWorld) -> None:
        sync = settings(SITE6)
        cid = await sim_world.create("Web", sync)
        before = await assert_matches(sim_world, cid, expected(web_sim, sync), "WEB-I01 first sync")

        web_sim.calls_reset()
        await sim_world.sync(cid)
        unchanged = await sim_world.records(cid)
        statuses = web_sim.statuses()
        logger.info("WEB-I02 unchanged resync: sim statuses %s", statuses)
        assert {k: (r["id"], r["externalRevisionId"], r["version"]) for k, r in unchanged.items()} == \
            {k: (r["id"], r["externalRevisionId"], r["version"]) for k, r in before.items()}
        assert statuses.get("304", 0) > 0, f"no conditional GET was answered 304: {statuses}"

        changes = web_sim.advance(count=600)
        logger.info("WEB-I01 advanced: %s", {k: len(v) for k, v in changes.items() if k != "epoch"})
        events = [c for c in web_sim.get("/changes")["changes"] if c["site"] == 6]
        oracle = expected(web_sim, sync)
        # A page that is gone, or no longer reached, goes on the second sync in a row that finds it so.
        await sim_world.sync(cid)
        await sim_world.sync(cid)
        await sim_world.sync(cid)
        after = await assert_matches(sim_world, cid, oracle, "WEB-I01 after changes")

        kept = set(before) & set(after)
        assert all(before[k]["id"] == after[k]["id"] for k in kept), "a kept page got a new record id"
        edited = {SITE6 + e["detail"]["path"].lstrip("/").rstrip("/") + "/"
                  for e in events if e["kind"] == "web:web_page_edited"} & kept
        stale = [k for k in edited if after[k]["externalRevisionId"] == before[k]["externalRevisionId"]]
        logger.info("WEB-I01: %d kept, %d edited, %d removed, %d added", len(kept), len(edited),
                    len(set(before) - set(after)), len(set(after) - set(before)))
        assert edited and not stale, f"STALE: edited pages kept their old text {stale[:10]}"
        assert set(before) - set(after), "nothing was removed, so removal was not exercised"
        await sim_world.assert_access([r["id"] for r in after.values()], allowed=sim_world.people, label="WEB-I01")
        await sim_world.assert_refused([before[k]["id"] for k in set(before) - set(after)], "WEB-I01 removed pages")

    async def test_web_r01_full_resync_keeps_ids(self, web_sim: Sim, sim_world: SimWorld) -> None:
        sync = settings(SITE6)
        cid = await sim_world.create("Web", sync)
        before = await sim_world.records(cid)
        web_sim.advance(count=600)
        await sim_world.sync(cid, full=True)
        after = await sim_world.records(cid)
        added = ids(expected(web_sim, sync)) - set(before)
        assert added and added <= set(after), f"pages added at the source are missing: {sorted(added - set(after))[:10]}"
        assert all(after[k]["id"] == r["id"] for k, r in before.items() if k in after)

    async def test_web_f13_narrowed_filters_remove_what_they_exclude(
        self, web_sim: Sim, sim_world: SimWorld
    ) -> None:
        sync = settings(DOCS + "/files/", restrict_to_start_path=True)
        cid = await sim_world.create("Web", sync)
        everything = await assert_matches(sim_world, cid, expected(web_sim, sync), "WEB-F13 unfiltered")

        narrowed = type_filter("not_in", "pdf")
        await sim_world.reconfigure(cid, filters=narrowed)
        await sim_world.sync(cid)
        kept = await assert_matches(sim_world, cid, expected(web_sim, sync, narrowed), "WEB-F13 without pdf")
        await sim_world.assert_refused([everything[k]["id"] for k in set(everything) - set(kept)],
                                       "WEB-F13 excluded files")

        await sim_world.reconfigure(cid, filters={**MANUAL, "sync": {"values": {}}})
        await assert_matches(sim_world, cid, expected(web_sim, sync), "WEB-F13 widened again")

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "Known bug: narrowing 'Only save pages whose URL contains' keeps stored pages the filter now leaves out. A "
        "page linked from a kept page is still queued, so it is marked visited and never pruned "
        "(web/connector.py _validate_attempt returns None for it; _was_reached then counts it as reached)."))
    async def test_web_f14_url_filter_change_removes_pages(self, web_sim: Sim, sim_world: SimWorld) -> None:
        cid = await sim_world.create("Web", settings(SITE6))
        everything = await sim_world.records(cid)
        sync = settings(SITE6, url_should_contain=["you-only-need"])
        await sim_world.reconfigure(cid, sync=sync)
        await sim_world.sync(cid)
        await sim_world.sync(cid)
        kept = await assert_matches(sim_world, cid, expected(web_sim, sync), "WEB-F14 narrowed by URL")
        gone = set(everything) - set(kept)
        assert gone, "the narrower filter removed nothing"
        await sim_world.assert_refused([everything[k]["id"] for k in gone], "WEB-F14 excluded pages")

    async def test_web_x01_outage_removes_nothing(self, web_sim: Sim, sim_world: SimWorld) -> None:
        sync = settings(SECTION, restrict_to_start_path=True)
        cid = await sim_world.create("Web", sync)
        before = await sim_world.records(cid)
        # Two syncs for the page: a gone page is removed on the second sync in a row, and an error must never count.
        # Each faulted sync takes minutes (the connector backs off and retries), so the start page gets one.
        for label, path, code, syncs in (("page 503", "^/you-only-need-to-be/this-can-also-do-manual", 503, 2),
                                         ("start page 500", "^/you-only-need-to-be/$", 500, 1)):
            web_sim.fault(path, code)
            for _ in range(syncs):
                await sim_world.sync(cid)
            web_sim.clear_faults()
            after = await sim_world.records(cid)
            assert_same_ids(before, after, f"WEB-X01 {label}")
            changed = [k for k in before if after[k]["externalRevisionId"] != before[k]["externalRevisionId"]]
            assert not changed, f"WEB-X01 {label}: content replaced by an error page {changed[:5]}"

    async def test_web_n01_manual_and_type_indexing(self, web_sim: Sim, sim_world: SimWorld) -> None:
        sync = settings(DOCS + "/files/", restrict_to_start_path=True)
        cid = await sim_world.create("Web", sync)
        records = await sim_world.records(cid)
        stored = [r for r in records.values() if r["indexingStatus"] != FAILED]
        pdf = next(r for r in stored if r["mimeType"] == "application/pdf")
        quiet = (OFF, ProgressStatus.EMPTY.value, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value)
        auto = [r["recordName"] for r in stored if r["indexingStatus"] not in quiet]
        logger.info("WEB-N01: %d records, statuses %s", len(records),
                    sorted({r["indexingStatus"] for r in records.values()}))
        assert not auto, f"manual indexing still queued {auto[:5]}"
        retry(lambda: sim_world.client.reindex_record(pdf["id"]))
        await _wait_status(sim_world, cid, pdf["externalRecordId"], lambda s: s != OFF)
        others = await sim_world.records(cid)
        assert others[next(k for k, r in records.items() if r["recordName"] != pdf["recordName"]
                           and r["indexingStatus"] == OFF)]["indexingStatus"] == OFF

    async def test_web_n02_index_filters_by_type(self, web_sim: Sim, sim_world: SimWorld) -> None:
        sync = settings(DOCS + "/files/", restrict_to_start_path=True)
        filters = {"indexing": {"values": {
            "enable_manual_sync": {"operator": "is", "value": False, "type": "boolean"},
            "webpages": {"operator": "is", "value": False, "type": "boolean"},
            "documents": {"operator": "is", "value": True, "type": "boolean"},
            "images": {"operator": "is", "value": False, "type": "boolean"}}}}
        cid = await sim_world.create("Web", sync, filters=filters)
        records = [r for r in (await assert_matches(sim_world, cid, expected(web_sim, sync), "WEB-N02")).values()
                   if r["indexingStatus"] != FAILED or r["mimeType"] != "text/html"]
        by_kind: dict[str, set[str]] = {}
        for r in records:
            kind = ("web" if r["mimeType"] == "text/html" else "image" if r["mimeType"].startswith("image/p")
                    or r["mimeType"].startswith("image/j") else "other")
            by_kind.setdefault(kind, set()).add(r["indexingStatus"])
        logger.info("WEB-N02 statuses by kind: %s", by_kind)
        assert by_kind["web"] == {OFF}, f"web pages indexed with Index Webpages off: {by_kind['web']}"
        assert by_kind.get("image", {OFF}) == {OFF}, f"images indexed with Index Images off: {by_kind['image']}"
        pdf = next(r for r in records if r["mimeType"] == "application/pdf")
        assert pdf["indexingStatus"] != OFF, "a PDF was not queued with Index Documents on"


async def _wait_status(world: SimWorld, cid: str, external_id: str, ok: Any, timeout: float = 120) -> str:
    deadline = time.monotonic() + timeout
    while True:
        status = (await world.records(cid))[external_id]["indexingStatus"]
        if ok(status):
            return status
        assert time.monotonic() < deadline, f"{external_id} stayed {status}"
        await asyncio.sleep(3)
