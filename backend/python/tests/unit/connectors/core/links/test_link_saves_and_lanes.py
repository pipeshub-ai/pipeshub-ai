"""The save-side link facts and the reconciler's budgets, at the edges the interleaving worlds do not reach.

- A record saved twice in one transaction keeps the facts of its last save.
- A save that read the record before a newer save committed writes its own facts: the store compares the digests.
- An unchanged save owes no work and writes no link fact.
- A record turned into a placeholder leaves the keys it lived at.
- A holder whose first reference arrives without a change of address still resolves a bare key on its own site.
- A bare key is ambiguous only when two sites have it, not when one site stores two copies of the issue.
- A backfill write planned from a page read before a save never overwrites that save's facts.
- The key lane and the backfill keep to their per-tick page budgets across keys and orgs.
- The owed-work reads answer typed rows whose mark times feed the lag events on every store.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor import link_events, link_jobs
from app.connectors.core.base.data_processor.link_jobs import (
    LINK_BACKFILL_PAGE,
    LinkReconciler,
)
from app.connectors.core.base.data_processor.link_phase1 import (
    collecting_link_facts,
    prepare_record_links,
)
from app.connectors.core.base.data_processor.link_phase2 import ProbeResult
from app.connectors.core.base.data_processor.record_refs import (
    keys_digest,
    keys_of,
    references_of,
    refs_digest,
)
from app.models.entities import Record, RecordType
from app.services.graph_db.common.link_marks import OwedLinkHolder, OwedLinkKey
from tests.unit.connectors.core.links.link_world import (
    ORG,
    READ_COMMITTED,
    SNAPSHOT,
    Spec,
    World,
    run_world,
)

SITE = "https://acme.atlassian.net"
OTHER_SITE = "https://beta.atlassian.net"
THIRD_SITE = "https://gamma.atlassian.net"
WIKI = f"{SITE}/wiki/spaces/ENG/pages/4242/Release+plan"
WIKI_MOVED = f"{SITE}/wiki/spaces/ENG/pages/5151/Moved"
ISSUE_A = f"{SITE}/browse/PA-1"


def _page(rid: str = "page-b", url: str = WIKI, **kw: object) -> Spec:
    return Spec(rid, url, connector=Connectors.CONFLUENCE, record_type=RecordType.CONFLUENCE_PAGE, **kw)


def _stored(spec: Spec, keys_digest_: str | None, refs_digest_: str | None = None):  # noqa: ANN202
    existing = spec.record()
    existing.link_keys_digest = keys_digest_
    existing.link_refs_digest = refs_digest_
    return existing


# ---------------------------------------------------------------------------------------------------------------------
# Phase 1


def test_a_record_read_from_the_store_writes_back_no_link_digest() -> None:
    """A read-then-upsert caller (a MIME repair, say) must not put back the digests it read: a save that committed new
    link facts in between would keep its facts under the older digest, and a later save computing that digest again
    would skip the fact write."""
    row = {**_page().record().to_arango_base_record(), "linkKeysDigest": "keys-1", "linkRefsDigest": "refs-1"}
    read = Record.from_arango_base_record(row)
    assert (read.link_keys_digest, read.link_refs_digest) == ("keys-1", "refs-1")

    written = read.to_arango_base_record()

    assert "linkKeysDigest" not in written
    assert "linkRefsDigest" not in written


def test_an_unchanged_record_queues_its_rows_for_the_store_to_compare() -> None:
    """Phase 1 compares with nothing: the store compares each row's digest with the stored one under the record's
    lock. A save that puts the stored facts back in the same transaction replaces the queued rows with its own."""
    stored = _page(mentions=[ISSUE_A])
    stored_keys = keys_digest(keys_of(ORG, stored.record()))
    stored_refs = refs_digest(references_of(ORG, stored.record().related_external_records))
    existing = _stored(stored, stored_keys, stored_refs)
    with collecting_link_facts(ORG) as facts:
        prepare_record_links(_page(url=WIKI_MOVED, mentions=[]).record(), existing)
        assert facts.attach["page-b"]["digest"] != stored_keys
        assert facts.refs["page-b"]["digest"] != stored_refs
        prepare_record_links(stored.record(), existing)
        assert facts.attach["page-b"]["digest"] == stored_keys
        assert facts.refs["page-b"]["digest"] == stored_refs


def test_a_save_that_did_not_read_the_links_queues_no_reference_row() -> None:
    stored = _page(mentions=[ISSUE_A])
    with collecting_link_facts(ORG) as facts:
        prepare_record_links(_page(mentions=[ISSUE_A], reads_links=False).record(), _stored(stored, "k", "r"))
    assert set(facts.attach) == {"page-b"}
    assert facts.refs == {}


@pytest.mark.parametrize("mode", [READ_COMMITTED, SNAPSHOT])
async def test_a_save_from_a_stale_copy_keeps_the_address_it_wrote(mode: str) -> None:
    """The save read the record at its old address, a newer save moved it and committed, then this save commits the
    old address. The digest it read equals the one it computes; the store's, read under the lock, does not."""
    world = World(mode, [])
    await world.save(_page())
    stale = dict(world.double.record("page-b"))
    await world.save(_page(url=WIKI_MOVED))

    await world.save(_page(), read=stale)

    assert world.double.record("page-b")["linkKeysDigest"] == stale["linkKeysDigest"]
    await world.save(Spec("names-old", ISSUE_A, [WIKI]))
    await world.save(Spec("names-new", f"{SITE}/browse/PA-2", [WIKI_MOVED]))
    await world.reconcile()
    assert {(a, b) for a, b, _ in world.double.links()} == {("names-old", "page-b")}


@pytest.mark.parametrize("mode", [READ_COMMITTED, SNAPSHOT])
async def test_a_save_from_a_stale_copy_keeps_the_references_it_wrote(mode: str) -> None:
    world = World(mode, [])
    await world.save(_page())
    await world.save(_page("page-c", WIKI_MOVED))
    await world.save(Spec("issue-a", ISSUE_A, [WIKI]))
    stale = dict(world.double.record("issue-a"))
    await world.save(Spec("issue-a", ISSUE_A, [WIKI, WIKI_MOVED]))

    await world.save(Spec("issue-a", ISSUE_A, [WIKI]), read=stale)

    assert world.double.record("issue-a")["linkRefsDigest"] == stale["linkRefsDigest"]
    await world.reconcile()
    assert {(a, b) for a, b, _ in world.double.links()} == {("issue-a", "page-b")}


@pytest.mark.parametrize("mode", [READ_COMMITTED, SNAPSHOT])
async def test_an_unchanged_save_owes_no_work_and_writes_no_link_fact(mode: str) -> None:
    world = World(mode, [])
    await world.save(_page())
    await world.save(Spec("issue-a", ISSUE_A, [WIKI]))
    await world.reconcile()
    facts = ("states", "keys", "refers", "lives")
    before = {doc: len(h) for doc, h in world.double.history.items() if doc[0] in facts}

    await world.save(Spec("issue-a", ISSUE_A, [WIKI]))
    assert not world.last_owed
    await world.save(_page())
    assert not world.last_owed

    assert {doc: len(h) for doc, h in world.double.history.items() if doc[0] in facts} == before
    assert world.double.owed() == ([], [])


def test_a_record_turned_into_a_placeholder_leaves_its_keys_and_keeps_its_references() -> None:
    real = _page(mentions=[ISSUE_A])
    stored_keys = keys_digest(keys_of(ORG, real.record()))
    with collecting_link_facts(ORG) as facts:
        prepare_record_links(_page(mentions=[ISSUE_A], placeholder=True).record(), _stored(real, stored_keys, "refs"))
    assert facts.attach["page-b"]["keys"] == []
    assert facts.attach["page-b"]["digest"] != stored_keys
    assert facts.refs == {}


def test_a_placeholder_that_never_had_keys_owes_no_write() -> None:
    with collecting_link_facts(ORG) as facts:
        prepare_record_links(_page(placeholder=True).record(), None)
    assert not facts


def test_a_first_reference_without_a_change_of_address_also_writes_the_holder_origin() -> None:
    issue = Spec("issue-a", ISSUE_A, [])
    stored_keys = keys_digest(keys_of(ORG, issue.record()))
    with collecting_link_facts(ORG) as facts:
        prepare_record_links(Spec("issue-a", ISSUE_A, ["PB-2"]).record(), _stored(issue, stored_keys, None))
    assert facts.refs["issue-a"]["refs"]
    assert facts.attach["issue-a"]["origin"] == keys_of(ORG, issue.record()).origin
    assert facts.attach["issue-a"]["digest"] == stored_keys


@pytest.mark.parametrize("mode", [READ_COMMITTED, SNAPSHOT])
async def test_a_bare_key_named_after_the_first_save_resolves_on_the_holders_own_site(mode: str) -> None:
    """The issue is stored with keys and no link state. Its next save adds a bare key that two sites carry: the state
    that save creates must know the issue's site, or neither target is chosen."""

    async def setup(world: World) -> None:
        await world.save(Spec("issue-a", ISSUE_A, []))
        await world.save(Spec("pb-acme", f"{SITE}/browse/PB-2"))
        await world.save(Spec("pb-beta", f"{OTHER_SITE}/browse/PB-2"))

    def check(world: World) -> None:
        World.assert_all_present(world)
        assert ("issue-a", "pb-acme") in {(a, b) for a, b, _ in world.double.links()}, world.double.links()

    await run_world(mode, [], lambda w: {"issue": lambda: w.save(Spec("issue-a", ISSUE_A, ["PB-2"]))},
                    setup=setup, check=check)


@pytest.mark.parametrize("mode", [READ_COMMITTED, SNAPSHOT])
async def test_a_page_turned_into_a_placeholder_is_no_longer_a_link_target(mode: str) -> None:
    async def setup(world: World) -> None:
        await world.save(_page())
        await world.save(Spec("issue-a", ISSUE_A, [WIKI]))
        assert any(b == "page-b" for _, b, _ in world.double.links())

    await run_world(mode, [], lambda w: {"page": lambda: w.save(_page(placeholder=True))}, setup=setup)


@pytest.mark.parametrize("mode", [READ_COMMITTED, SNAPSHOT])
async def test_a_bare_key_one_site_holds_twice_joins_that_sites_first_copy(mode: str) -> None:
    """Two connectors store the same issue of one site; a holder on another site names its bare key. One site has the
    key, so the key is not ambiguous: the link goes to that site's copy with the lowest id, as an address does."""
    world = World(mode, [])
    await world.save(Spec("pb-acme-1", f"{SITE}/browse/PB-2"))
    await world.save(Spec("pb-acme-2", f"{SITE}/browse/PB-2"))
    await world.save(Spec("issue-c", f"{THIRD_SITE}/browse/PC-1", ["PB-2"]))
    await world.reconcile()
    world.assert_all_present()
    assert ("issue-c", "pb-acme-1") in {(a, b) for a, b, _ in world.double.links()}

    await world.save(Spec("pb-beta", f"{OTHER_SITE}/browse/PB-2"))
    await world.reconcile()
    world.assert_all_present()
    assert not any(a == "issue-c" for a, _, _ in world.double.links())


# ---------------------------------------------------------------------------------------------------------------------
# The backfill against a save that lands after its page was read


@pytest.mark.parametrize("mode", [READ_COMMITTED, SNAPSHOT])
async def test_a_backfill_page_read_before_a_save_does_not_overwrite_that_saves_keys(mode: str) -> None:
    world = World(mode, [])
    async with world.double.unit() as unit:
        # Stored before link keys existed: an address and no link digest.
        await world.double.upsert_record(unit, {"id": "page-b", "webUrl": WIKI, "recordType": RecordType.CONFLUENCE_PAGE.value,
                                                "isPlaceholder": False, "isDependentNode": False, "isDeleted": False})
    read_page = world.double.link_backfill_page

    async def page_then_a_save(org_id: str, after: str | None, limit: int) -> list[dict]:
        rows = await read_page(org_id, after, limit)
        await world.save(_page(url=WIKI_MOVED))
        return rows

    world.double.link_backfill_page = page_then_a_save  # type: ignore[method-assign]
    await world.backfill()
    assert world.double.record("page-b")["linkKeysDigest"] == keys_digest(keys_of(ORG, _page(url=WIKI_MOVED).record()))
    await world.reconcile()
    world.assert_all_present()


# ---------------------------------------------------------------------------------------------------------------------
# Per-tick budgets


class _Quiet:
    def __getattr__(self, _name: str) -> Any:  # noqa: ANN401
        return lambda *a, **k: None


class _Owed:
    def __init__(self, keys: int) -> None:
        self.keys = [OwedLinkKey(ORG, f"k{i}", "t", None, 1) for i in range(keys)]

    async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
        return []

    async def owed_link_keys(self, before_ms: int, limit: int) -> list[OwedLinkKey]:
        return self.keys[:limit]


async def test_the_key_lane_charges_every_page_a_probe_read_to_the_ticks_budget() -> None:
    reconciler = LinkReconciler(_Owed(3), _Quiet(), clock_ms=lambda: 10**6)  # type: ignore[arg-type]
    asked: list[tuple[str, int]] = []

    async def probe(org_id: str, key: str, *, max_pages: int, deadline: float | None, trigger: str) -> ProbeResult:
        asked.append((key, max_pages))
        return ProbeResult(finished=False, pages=max_pages)

    reconciler.runner.probe = probe  # type: ignore[method-assign]
    await reconciler.key_lane(grace_ms=0)
    assert asked == [("k0", link_jobs.LINK_KEY_PAGES_PER_TICK)]


async def test_the_key_lane_gives_the_next_key_what_the_last_left() -> None:
    reconciler = LinkReconciler(_Owed(3), _Quiet(), clock_ms=lambda: 10**6)  # type: ignore[arg-type]
    asked: list[tuple[str, int]] = []

    async def probe(org_id: str, key: str, *, max_pages: int, deadline: float | None, trigger: str) -> ProbeResult:
        asked.append((key, max_pages))
        return ProbeResult(finished=True, pages=10)

    reconciler.runner.probe = probe  # type: ignore[method-assign]
    await reconciler.key_lane(grace_ms=0)
    budget = link_jobs.LINK_KEY_PAGES_PER_TICK
    assert asked == [("k0", budget), ("k1", budget - 10), ("k2", budget - 20)]


class _Pages:
    """Orgs with more records than a tick reads: every page is full."""

    def __init__(self) -> None:
        self.read: list[str] = []

    async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
        return []

    async def owed_link_keys(self, before_ms: int, limit: int) -> list[OwedLinkKey]:
        return []

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        return None

    async def link_backfill_page(self, org_id: str, after: str | None, limit: int) -> list[dict]:
        self.read.append(org_id)
        start = int(after or 0)
        return [{"id": f"{start + i + 1:09d}", "recordType": RecordType.LINK.value} for i in range(limit)]

    async def batch_upsert_nodes(self, docs: list[dict], collection: str) -> bool:
        return True


async def test_the_backfill_reads_at_most_the_ticks_pages_across_all_orgs() -> None:
    store = _Pages()
    reconciler = LinkReconciler(store, _Quiet(), clock_ms=lambda: 1)  # type: ignore[arg-type]

    async def orgs() -> list[str]:
        return ["org-1", "org-2", "org-3"]

    await reconciler.tick(orgs)
    assert len(store.read) == link_jobs.LINK_BACKFILL_PAGES_PER_TICK
    assert set(store.read) == {"org-1"}
    assert LINK_BACKFILL_PAGE == len(await store.link_backfill_page("x", None, LINK_BACKFILL_PAGE))


async def test_the_backfill_starts_no_page_after_the_ticks_deadline() -> None:
    """A page that ends past the tick's time budget is the last: the next page waits for the next tick, which starts
    from the cursor that page committed."""
    store = _Pages()
    now = [0.0]
    read_page = store.link_backfill_page

    async def slow_page(org_id: str, after: str | None, limit: int) -> list[dict]:
        now[0] += link_jobs.LINK_RECONCILE_TICK_BUDGET_S + 1
        return await read_page(org_id, after, limit)

    store.link_backfill_page = slow_page  # type: ignore[method-assign]
    reconciler = LinkReconciler(store, _Quiet(), clock_ms=lambda: 1, monotonic=lambda: now[0])  # type: ignore[arg-type]

    async def orgs() -> list[str]:
        return ["org-1"]

    await reconciler.tick(orgs)
    assert store.read == ["org-1"]


async def test_an_org_with_a_long_backfill_does_not_hold_the_others_back() -> None:
    """Each tick starts at the org after the one the last tick stopped in, so an org that fills every tick's budget
    takes its turn with the others instead of before them."""
    store = _Pages()
    reconciler = LinkReconciler(store, _Quiet(), clock_ms=lambda: 1)  # type: ignore[arg-type]

    async def orgs() -> list[str]:
        return ["org-3", "org-1", "org-2"]

    for _ in range(4):
        await reconciler.tick(orgs)

    per_tick = link_jobs.LINK_BACKFILL_PAGES_PER_TICK
    assert store.read[::per_tick] == ["org-1", "org-2", "org-3", "org-1"]


# ---------------------------------------------------------------------------------------------------------------------
# Typed owed rows


def test_owed_rows_read_the_mark_time_a_store_answers_as_text() -> None:
    assert OwedLinkHolder.of("o", "h", "w", "1700000000000") == OwedLinkHolder("o", "h", "w", 1_700_000_000_000)
    assert OwedLinkKey.of("o", "k", None, None, None) == OwedLinkKey("o", "k", None, None, None)


async def test_the_holder_lane_reports_the_lag_of_owed_work(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(link_events, "emit", lambda name, **fields: seen.append((name, fields)))

    class Store:
        async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
            return [OwedLinkHolder(ORG, "h1", "w", 1_000)]

    reconciler = LinkReconciler(Store(), logging.getLogger("link-lanes-test"), clock_ms=lambda: 61_000)  # type: ignore[arg-type]

    async def materialise(org_id: str, holders: dict, *, trigger: str) -> dict:
        return {}

    reconciler.runner.materialise = materialise  # type: ignore[method-assign]
    await reconciler.holder_lane(grace_ms=0)
    assert [n for n, _ in seen if n == link_events.RECONCILE_LAG] == [link_events.RECONCILE_LAG]
