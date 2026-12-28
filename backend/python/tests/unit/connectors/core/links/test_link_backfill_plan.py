"""The link backfill plans a page of stored rows off the event loop, with no model per row.

A page is 500 rows. Built through ``Record.model_construct`` a row cost about 7 ms (pydantic inspects every default
factory's signature on each call), and the whole page ran on the connectors event loop: 5-43 s stalls on a real org.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections import defaultdict
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.base.data_processor import link_jobs, record_refs
from app.connectors.core.base.data_processor.link_jobs import (
    LinkReconciler,
    plan_backfill_page,
)
from app.connectors.core.base.data_processor.record_refs import (
    SYNC_PART,
    keys_at,
    keys_digest,
    keys_of,
    references_of,
    refs_digest,
)
from app.connectors.core.interfaces.connector.addresses import AddressRegistry
from app.core import org_context
from app.models.entities import Record, RecordType, RelatedExternalRecord

if TYPE_CHECKING:
    from collections.abc import Callable

ORG = "org-backfill"
SITE = "https://acme.atlassian.net"
URLS = [
    f"{SITE}/browse/PA-1",
    f"{SITE}/wiki/spaces/ENG/pages/4242/Release+plan",
    f"{SITE}/wiki/x/AoAlIg",
    "https://github.com/acme/widgets/pull/12",
    "https://acme.slack.com/archives/C0123ABCD/p1700000000000100",
    "https://example.com/docs/a?b=1#frag",
    "not a url",
]


def _rows() -> list[dict]:
    rows: list[dict] = []
    for i, url in enumerate(URLS):
        rows.append({"id": f"r{i:03d}", "webUrl": url, "recordType": RecordType.TICKET.value})
    rows += [
        {"id": "r100", "webUrl": URLS[0], "recordType": RecordType.TICKET.value, "isPlaceholder": True},
        {"id": "r101", "webUrl": URLS[1], "recordType": RecordType.CONFLUENCE_PAGE.value, "isDependentNode": True},
        {"id": "r102", "webUrl": None, "recordType": RecordType.FILE.value},
        # The store gives each LINK row all its holder's children's addresses while the holder has no references.
        {"id": "r103", "webUrl": URLS[3], "recordType": RecordType.LINK.value, "holderId": "h1",
         "holderUrls": [URLS[3], URLS[0]]},
        {"id": "r104", "webUrl": URLS[0], "recordType": RecordType.LINK.value, "holderId": "h1",
         "holderUrls": [URLS[3], URLS[0]]},
        {"id": "r105", "webUrl": URLS[5], "recordType": RecordType.LINK.value, "holderId": "h2",
         "holderRefsDigest": "already-referenced", "holderUrls": []},
        {"id": "r106", "webUrl": URLS[4], "recordType": RecordType.LINK.value, "holderId": "h3",
         "holderUrls": [URLS[4]]},
    ]
    # A row whose stored digest is current owes nothing.
    current = keys_digest(keys_at(ORG, URLS[1], RecordType.CONFLUENCE_PAGE.value))
    rows.append({"id": "r107", "webUrl": URLS[1], "recordType": RecordType.CONFLUENCE_PAGE.value,
                 "linkKeysDigest": current})
    return rows


def _plan_through_records(org_id: str, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """The page's writes as the backfill computed them through ``Record`` and ``RelatedExternalRecord`` models."""
    attach, refs = [], []
    holders: dict[str, list[str]] = defaultdict(list)
    holder_digest: dict[str, str | None] = {}
    for row in rows:
        if row.get("recordType") == RecordType.LINK.value:
            if row.get("holderId") and row.get("webUrl"):
                holders[str(row["holderId"])].append(str(row["webUrl"]))
                holder_digest[str(row["holderId"])] = row.get("holderRefsDigest")
            continue
        record = Record.model_construct(
            id=str(row["id"]), org_id=org_id, weburl=row.get("webUrl"), record_type=row.get("recordType"),
            is_dependent_node=bool(row.get("isDependentNode")), is_placeholder=bool(row.get("isPlaceholder")),
        )
        keys = keys_of(org_id, record)
        digest = keys_digest(keys)
        if digest != row.get("linkKeysDigest"):
            attach.append({"id": record.id, "keys": [k.as_row() for k in keys.keys], "dependent": keys.dependent,
                           "origin": keys.origin, "digest": digest, "expect": {"digest": row.get("linkKeysDigest")}})
    for holder_id, urls in holders.items():
        if holder_digest.get(holder_id) is not None:
            continue
        found = references_of(org_id, [
            RelatedExternalRecord(external_record_id=u, record_type=RecordType.WEBPAGE, weburl=u) for u in urls
        ], count_generic=False)
        refs.append({"id": holder_id, "part": SYNC_PART, "refs": [r.as_row() for r in found], "ensureState": True,
                     "digest": refs_digest(found), "expect": {"digest": None}})
    return attach, refs


class _Store:
    """The two link writes a backfill page makes, recorded."""

    def __init__(self) -> None:
        self.writes: list[tuple[str, list[dict]]] = []

    async def replace_record_refs(self, org_id: str, rows: list[dict], token: str, now: int) -> list[str]:
        self.writes.append(("refs", rows))
        return []

    async def attach_link_keys(self, org_id: str, rows: list[dict], token: str, now: int) -> dict:
        self.writes.append(("attach", rows))
        return {}


class _QuietLogger:
    def __getattr__(self, _name: str) -> Callable[..., None]:
        return lambda *a, **k: None


def _reconciler(store: _Store) -> LinkReconciler:
    @contextlib.asynccontextmanager
    async def unit():  # noqa: ANN202
        yield store

    return LinkReconciler(store, _QuietLogger(), clock_ms=lambda: 1, transaction=unit)  # type: ignore[arg-type]


def test_plan_matches_the_rows_built_through_record_models() -> None:
    rows = _rows()
    attach, refs = _plan_through_records(ORG, rows)
    plan = plan_backfill_page(ORG, rows)
    assert plan.attach == attach
    assert plan.refs == refs
    assert {r["id"] for r in plan.refs} == {"h1", "h3"}
    assert "r107" not in {r["id"] for r in plan.attach}


def test_a_holder_whose_children_span_pages_gets_all_their_references_on_the_first() -> None:
    """The children of one holder fall on different pages of the org's records (paged by id, not by holder). Its
    references are written once, so the first page that names it must carry every child's address."""
    both = [URLS[0], URLS[3]]
    first = plan_backfill_page(ORG, [
        {"id": "a1", "webUrl": URLS[0], "recordType": RecordType.LINK.value, "holderId": "msg", "holderUrls": both},
    ])
    found = record_refs.address_references(ORG, both, RecordRelations.LINKED_TO.value, count_generic=False)
    assert [r["refs"] for r in first.refs] == [[r.as_row() for r in found]]
    assert len(found) == 2
    # The next page: the holder now has its references, and its other child plans nothing.
    second = plan_backfill_page(ORG, [
        {"id": "z9", "webUrl": URLS[3], "recordType": RecordType.LINK.value, "holderId": "msg",
         "holderRefsDigest": first.refs[0]["digest"], "holderUrls": []},
    ])
    assert second.refs == []


def test_every_backfill_write_names_the_digest_it_was_planned_from() -> None:
    """A save between the page read and the write wins: the store skips a row whose digest moved."""
    plan = plan_backfill_page(ORG, _rows())
    assert plan.attach and all("expect" in row for row in plan.attach)
    assert {row["id"]: row["expect"] for row in plan.attach}["r000"] == {"digest": None}
    assert plan.refs and all(row["expect"] == {"digest": None} for row in plan.refs)


def test_address_references_match_references_of_for_addresses() -> None:
    urls = URLS * 6  # past MAX_LINKED_URLS: both stop at the same address
    related = [RelatedExternalRecord(external_record_id=u, record_type=RecordType.WEBPAGE, weburl=u) for u in urls]
    assert record_refs.address_references(ORG, urls, RecordRelations.LINKED_TO.value, count_generic=False) == \
        references_of(ORG, related, count_generic=False)


@pytest.mark.asyncio
async def test_a_page_builds_no_record_model_and_no_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = {"model_construct": 0, "registry": 0}
    real_construct = Record.model_construct.__func__
    real_init = AddressRegistry.__init__

    def counting_construct(cls, *a, **k):  # noqa: ANN202
        counts["model_construct"] += 1
        return real_construct(cls, *a, **k)

    def counting_init(self, *a, **k) -> None:
        counts["registry"] += 1
        real_init(self, *a, **k)

    monkeypatch.setattr(Record, "model_construct", classmethod(counting_construct))
    monkeypatch.setattr(AddressRegistry, "__init__", counting_init)
    rows = [{**row, "id": f"{row['id']}-{n}"} for n in range(30) for row in _rows()]
    store = _Store()
    with org_context.for_org(ORG, job="test"):
        await _reconciler(store)._backfill_page(ORG, rows)
    assert counts == {"model_construct": 0, "registry": 0}
    assert [kind for kind, _ in store.writes] == ["refs", "attach"]


@pytest.mark.asyncio
async def test_plan_runs_off_the_loop_thread_with_the_org_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    real_plan = link_jobs.plan_backfill_page

    def spy(org_id: str, rows: list[dict]):  # noqa: ANN202
        seen["thread"] = threading.get_ident()
        seen["org"] = org_context.bound_org_id()
        return real_plan(org_id, rows)

    monkeypatch.setattr(link_jobs, "plan_backfill_page", spy)
    with org_context.for_org(ORG, job="test"):
        await _reconciler(_Store())._backfill_page(ORG, _rows())
    assert seen["thread"] != threading.get_ident()
    assert seen["org"] == ORG


@pytest.mark.asyncio
async def test_the_loop_keeps_running_while_a_page_is_planned(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fake parse spins: it holds the interpreter lock as real parsing does (a sleep would release it and pass
    # with the work on the loop). The ticker beside it must keep waking; the bounds are loose for a loaded host.
    spin_s = 0.02
    real_read = record_refs.read_address

    def spinning_read(url: str, *, generic_only: bool = False):  # noqa: ANN202
        end = time.perf_counter() + spin_s
        while time.perf_counter() < end:
            pass
        return real_read(url, generic_only=generic_only)

    monkeypatch.setattr(record_refs, "read_address", spinning_read)
    rows = [{"id": f"r{i:03d}", "webUrl": URLS[1], "recordType": RecordType.CONFLUENCE_PAGE.value} for i in range(30)]
    gaps: list[float] = []
    done = asyncio.Event()

    async def ticker() -> None:
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    tick = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    started = time.perf_counter()
    with org_context.for_org(ORG, job="test"):
        await _reconciler(_Store())._backfill_page(ORG, rows)
    took = time.perf_counter() - started
    done.set()
    await tick
    assert took >= 30 * spin_s, took
    assert max(gaps) < took / 2, (max(gaps), took)


@pytest.mark.asyncio
async def test_keys_agree_from_threads_and_the_loop_at_once() -> None:
    rows = _rows()

    def all_keys() -> list:
        return [keys_at(ORG, r.get("webUrl"), r.get("recordType"), dependent=bool(r.get("isDependentNode")),
                        placeholder=bool(r.get("isPlaceholder"))) for r in rows for _ in range(20)]

    want = all_keys()
    from_threads = asyncio.gather(*(asyncio.to_thread(all_keys) for _ in range(6)))
    await asyncio.sleep(0)  # the threads start before the loop computes its own
    on_loop = all_keys()
    assert on_loop == want
    assert all(got == want for got in await from_threads)
    record = Record.model_construct(id="x", org_id=ORG, weburl=URLS[1], record_type=RecordType.CONFLUENCE_PAGE.value,
                                    is_dependent_node=False, is_placeholder=False)
    assert keys_of(ORG, record) == keys_at(ORG, URLS[1], RecordType.CONFLUENCE_PAGE.value)


def test_a_keyed_row_whose_address_moved_is_rekeyed_against_its_stored_digest() -> None:
    """A record an older build moved keeps the keys of its old address; the plan recomputes them from the stored
    address and conditions the write on the digest it read, so a save that rekeyed the record meanwhile wins."""
    old, new = URLS[1], f"{SITE}/wiki/spaces/ENG/pages/5151/Moved"
    stale = keys_digest(keys_at(ORG, old, RecordType.CONFLUENCE_PAGE.value))
    keys = keys_at(ORG, new, RecordType.CONFLUENCE_PAGE.value)

    plan = plan_backfill_page(ORG, [{"id": "r200", "webUrl": new, "recordType": RecordType.CONFLUENCE_PAGE.value,
                                     "linkKeysDigest": stale}])

    assert plan.refs == []
    assert plan.attach == [{"id": "r200", "keys": [k.as_row() for k in keys.keys], "dependent": False,
                            "origin": keys.origin, "digest": keys_digest(keys), "expect": {"digest": stale}}]
    assert keys_digest(keys) != stale
