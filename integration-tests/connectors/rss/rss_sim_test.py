# pyright: ignore-file

"""RSS connector against the RSS simulator. The cases are listed in RSS_SIM_ITS.md.

Every case compares the graph with ``/_sim/rss/expected`` for the same feeds and article limit; a record that left
a feed is kept by design, so after changes the comparison is the union of the snapshots synced.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any

import pytest
from app.config.constants.arangodb import ProgressStatus
from connectors.web.sim_world import (
    Sim,
    SimWorld,
    assert_same_ids,
    retry,
)
from helper.second_user import source_user_account
from pipeshub_client import PipeshubClientError  # type: ignore[import-not-found]

logger = logging.getLogger("rss-sim")

BASE = os.getenv("RSS_SIM_CONNECTOR_URL", "http://rss-sim").rstrip("/")
OFF = ProgressStatus.AUTO_INDEX_OFF.value
ARTICLE_ENDPOINT = "GET /articles/{feed_id}/{name}"


def feeds_of(sim: Sim, *kinds: str, formats: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """One feed of each kind (and format), in the order asked."""
    all_feeds = sim.get("/feeds", base=BASE)["feeds"]
    picked = [next(f for f in all_feeds if f["kind"] == k and f["format"] != "json") for k in kinds]
    picked += [next(f for f in all_feeds if f["kind"] == "ok" and f["format"] == fmt) for fmt in formats]
    return list({f["id"]: f for f in picked}.values())


def readable_feeds(sim: Sim) -> list[dict[str, Any]]:
    """Every feed a connector can be set up with: setup refuses one that cannot be read."""
    feeds = sim.get("/feeds", base=BASE)["feeds"]
    ok = {f["id"] for f in expected(sim, feeds)["feeds"] if f["readable"]}
    return [f for f in feeds if f["id"] in ok]


def settings(feeds: list[dict[str, Any]], max_articles: int = 50, full_content: bool = True) -> dict[str, Any]:
    return {"feed_urls": "\n".join(f["url"] for f in feeds), "max_articles_per_feed": max_articles,
            "fetch_full_content": full_content}


def expected(sim: Sim, feeds: list[dict[str, Any]], max_articles: int = 50) -> dict[str, Any]:
    return sim.get("/expected", base=BASE, max_articles=max_articles, feeds=",".join(str(f["id"]) for f in feeds))


def items(oracle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for f in oracle["feeds"] for r in f.get("records", [])}


async def assert_matches(
    world: SimWorld, cid: str, oracle: dict[str, Any], label: str, *, kept: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Records and feed groups are the oracle's (plus ``kept``, earlier snapshots), with current titles and links."""
    want = items(oracle)
    records = await world.records(cid)
    assert_same_ids(set(want) | set(kept or {}), records, label)
    wrong = [(k, w["title"], records[k]["recordName"], w["weburl"], records[k]["webUrl"])
             for k, w in want.items()
             if records[k]["recordName"] != w["title"] or records[k]["webUrl"] != w["weburl"]]
    assert not wrong, f"{label}: {len(wrong)} records with a wrong title or link: {wrong[:5]}"
    dates = [k for k, w in want.items()
             if w["created_ms"] is not None and records[k]["sourceCreatedAtTimestamp"] != w["created_ms"]]
    assert not dates, f"{label}: {len(dates)} records with a wrong published time: {dates[:5]}"
    groups = await world.groups(cid)
    readable = {f["url"]: f["name"] for f in oracle["feeds"] if f["readable"]}
    assert {u: groups.get(u) for u in readable} == readable, f"{label}: feed groups differ"
    return records


@pytest.mark.integration
@pytest.mark.rss_sim
@pytest.mark.asyncio(loop_scope="session")
class TestRssSim:
    async def test_rss_s01_every_feed_kind(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = readable_feeds(rss_sim)
        oracle = expected(rss_sim, feeds)
        logger.info("RSS-S01 oracle: %s", oracle["counts"])
        cid = await sim_world.create("RSS", settings(feeds))
        await assert_matches(sim_world, cid, oracle, "RSS-S01")

    async def test_rss_s02_setup_names_the_unreadable_feeds(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = rss_sim.get("/feeds", base=BASE)["feeds"]
        unreadable = [f["url"] for f in expected(rss_sim, feeds)["feeds"] if not f["readable"]]
        with pytest.raises(PipeshubClientError) as refused:
            await sim_world.create("RSS", settings(feeds))
        logger.info("RSS-S02: %d unreadable feeds; %s", len(unreadable), str(refused.value)[:300])
        assert unreadable[0] in str(refused.value), f"the refusal does not name {unreadable[0]}: {refused.value}"
        assert not await sim_world.records(sim_world.created[-1][1]), "a refused connector stored records"

    async def test_rss_f01_article_limit(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = feeds_of(rss_sim, "big", "page_fail", "page_loop", formats=("rss20", "atom"))
        first = expected(rss_sim, feeds, 5)
        cid = await sim_world.create("RSS", settings(feeds, 5, full_content=False))
        await assert_matches(sim_world, cid, first, "RSS-F01 limit 5")

        await sim_world.reconfigure(cid, sync=settings(feeds, 100, full_content=False))
        more = expected(rss_sim, feeds, 100)
        raised = await assert_matches(sim_world, cid, more, "RSS-F01 limit 100", kept=items(first))
        assert len(items(more)) > len(items(first))

        await sim_world.reconfigure(cid, sync=settings(feeds, 1, full_content=False))
        assert_same_ids(raised, await sim_world.records(cid), "RSS-F01 lowered to 1 keeps what was synced")

    async def test_rss_f02_full_content_off_reads_no_article(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = feeds_of(rss_sim, formats=("atom",))
        rss_sim.calls_reset()
        cid = await sim_world.create("RSS", settings(feeds, 5, full_content=True))
        fetched = rss_sim.call("GET", "/_sim/calls")["endpoints"].get(ARTICLE_ENDPOINT, {}).get("count", 0)
        assert fetched > 0, "full content on read no article page"
        await sim_world.reconfigure(cid, sync=settings(feeds, 5, full_content=False))
        rss_sim.calls_reset()
        await sim_world.sync(cid)
        calls = rss_sim.call("GET", "/_sim/calls")["endpoints"]
        # An entry with no text in the feed still falls back to its article page.
        off = calls.get(ARTICLE_ENDPOINT, {}).get("count", 0)
        logger.info("RSS-F02 article requests: on %d, off %d", fetched, off)
        assert off < fetched

    async def test_rss_f03_feed_removed_and_added(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = feeds_of(rss_sim, formats=("rss20", "atom", "rdf"))
        cid = await sim_world.create("RSS", settings(feeds[:2], 5))
        before = await assert_matches(sim_world, cid, expected(rss_sim, feeds[:2], 5), "RSS-F03 two feeds")

        swapped = [feeds[0], feeds[2]]
        await sim_world.reconfigure(cid, sync=settings(swapped, 5))
        after = await assert_matches(sim_world, cid, expected(rss_sim, swapped, 5), "RSS-F03 one swapped")
        assert feeds[1]["url"] not in await sim_world.groups(cid), "the removed feed's group is still there"
        await sim_world.assert_refused([before[k]["id"] for k in set(before) - set(after)], "RSS-F03 removed feed")

    async def test_rss_a01_team_everyone_opens_every_record(
        self, rss_sim: Sim, sim_world: SimWorld, pipeshub_client: Any
    ) -> None:
        feeds = feeds_of(rss_sim, "podcast", "redirect", formats=("rss20", "atom"))
        cid = await sim_world.create("RSS", settings(feeds, 3))
        records = await assert_matches(sim_world, cid, expected(rss_sim, feeds, 3), "RSS-A01")
        record_ids = [r["id"] for r in records.values()]
        await sim_world.assert_access(record_ids, allowed=sim_world.people, label="RSS-A01")
        email = f"websim-late-{uuid.uuid4().hex[:8]}@simcorp.example.com"
        late = retry(lambda: source_user_account(pipeshub_client, email, "RSS sim late joiner"))
        await sim_world.assert_access(record_ids, allowed=["late"], who={"late": late}, label="RSS-A01 late joiner")
        retry(lambda: pipeshub_client._request_json("DELETE", f"/api/v1/users/{late.user_id}"))
        statuses = await sim_world.statuses(record_ids[:5], {"gone": late})
        logger.info("RSS-A03 removed account: %s", sorted(set(statuses.values())))
        assert all(s in (401, 403, 404) for s in statuses.values()), f"a removed account still opens: {statuses}"

    async def test_rss_a02_personal_connector_is_the_creators_only(
        self, rss_sim: Sim, sim_world: SimWorld
    ) -> None:
        feeds = feeds_of(rss_sim, formats=("rss20", "atom"))
        creator = sim_world.people["p02"]
        cid = await sim_world.create("RSS", settings(feeds, 5), scope="personal", as_user=creator)
        records = await assert_matches(sim_world, cid, expected(rss_sim, feeds, 5), "RSS-A02")
        await sim_world.assert_access([r["id"] for r in records.values()], allowed=["p02"], label="RSS-A02")

    async def test_rss_i01_incremental_changes_keep_the_union(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = readable_feeds(rss_sim)
        cid = await sim_world.create("RSS", settings(feeds))
        first = expected(rss_sim, feeds)
        before = await assert_matches(sim_world, cid, first, "RSS-I01 first sync")

        await sim_world.sync(cid)
        unchanged = await sim_world.records(cid)
        moved = [k for k, r in before.items()
                 if (unchanged[k]["id"], unchanged[k]["externalRevisionId"], unchanged[k]["version"])
                 != (r["id"], r["externalRevisionId"], r["version"])]
        assert set(unchanged) == set(before) and not moved, f"RSS-I02 an unchanged resync rewrote {moved[:5]}"

        advanced = rss_sim.advance(batches=3)
        logger.info("RSS-I01 advanced: %s", {k: len(v) for k, v in advanced.items() if isinstance(v, list)})
        second = expected(rss_sim, feeds)
        await sim_world.sync(cid)
        after = await assert_matches(sim_world, cid, second, "RSS-I01 after changes", kept=items(first))
        assert all(after[k]["id"] == r["id"] for k, r in before.items()), "a record got a new id"

        edited_items = {e["item"] for e in advanced["item_edited"]}
        edited = [k for k, w in items(second).items() if w["itemId"] in edited_items and k in before]
        stale = [k for k in edited if after[k]["externalRevisionId"] == before[k]["externalRevisionId"]]
        added = set(items(second)) - set(items(first))
        logger.info("RSS-I01: %d added, %d edited, %d kept after leaving their feed", len(added), len(edited),
                    len(set(items(first)) - set(items(second))))
        assert added and edited and not stale, f"STALE: edited entries kept their old text {stale[:5]}"
        await sim_world.assert_access([after[k]["id"] for k in sorted(added)[:10]], allowed=sim_world.people,
                                      label="RSS-I01 new records")

    async def test_rss_r01_full_resync_keeps_ids(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = readable_feeds(rss_sim)
        cid = await sim_world.create("RSS", settings(feeds, 10))
        first = expected(rss_sim, feeds, 10)
        before = await sim_world.records(cid)
        rss_sim.advance(batches=2)
        await sim_world.sync(cid, full=True)
        after = await assert_matches(sim_world, cid, expected(rss_sim, feeds, 10), "RSS-R01", kept=items(first))
        assert all(after[k]["id"] == r["id"] for k, r in before.items()), "a record got a new id"

    async def test_rss_x01_outages_remove_nothing(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = feeds_of(rss_sim, formats=("rss20", "atom"))
        cid = await sim_world.create("RSS", settings(feeds, 5))
        before = await sim_world.records(cid)
        paths = ["^" + f["url"][len(BASE):].replace(".", r"\.") for f in feeds]
        for label, faults, outcome_ok in (
            ("one feed 503", [(paths[0], 503)], True),
            ("one feed 429", [(paths[1], 429)], True),
            ("every article 503", [(rf"^/articles/{f['id']}/", 503) for f in feeds], True),
            ("every feed 500", [(p, 500) for p in paths], False),
        ):
            for path, code in faults:
                rss_sim.fault(path, code)
            outcome = await sim_world.sync(cid)
            rss_sim.clear_faults()
            after = await sim_world.records(cid)
            logger.info("RSS-X01 %s: outcome %s, %d records", label, outcome, len(after))
            assert_same_ids(before, after, f"RSS-X01 {label}")
            changed = [k for k in before if after[k]["externalRevisionId"] != before[k]["externalRevisionId"]]
            assert not changed, f"RSS-X01 {label}: stored text replaced {changed[:5]}"
            assert (str(outcome).lower() == "succeeded") == outcome_ok, f"RSS-X01 {label}: outcome {outcome}"

    async def test_rss_n01_manual_indexing_and_on_demand(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = feeds_of(rss_sim, formats=("atom",))
        cid = await sim_world.create("RSS", settings(feeds, 4))
        records = await sim_world.records(cid)
        assert {r["indexingStatus"] for r in records.values()} == {OFF}, "manual indexing queued records"
        key, record = next(iter(sorted(records.items())))
        retry(lambda: sim_world.client.reindex_record(record["id"]))
        deadline = time.monotonic() + 120
        while (await sim_world.records(cid))[key]["indexingStatus"] == OFF:
            assert time.monotonic() < deadline, "indexing on demand never started"
            await asyncio.sleep(3)
        others = await sim_world.records(cid)
        assert all(r["indexingStatus"] == OFF for k, r in others.items() if k != key)

    async def test_rss_n02_automatic_indexing_queues_records(self, rss_sim: Sim, sim_world: SimWorld) -> None:
        feeds = feeds_of(rss_sim, formats=("atom",))
        filters = {"indexing": {"values": {
            "enable_manual_sync": {"operator": "is", "value": False, "type": "boolean"}}}}
        cid = await sim_world.create("RSS", settings(feeds, 3), filters=filters)
        statuses = {r["indexingStatus"] for r in (await sim_world.records(cid)).values()}
        assert statuses and OFF not in statuses, f"automatic indexing left records off: {statuses}"
