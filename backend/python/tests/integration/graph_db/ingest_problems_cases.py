"""``IngestRows.page_problems`` on whichever store the caller's harness holds."""
from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.ingest_rows_contract import (
    NOW,
    Harness,
    in_tx,
    key,
    put,
    upload,
)

if TYPE_CHECKING:
    from collections.abc import Callable

PAGE = 3
CLEAN = 300


async def walk(h: Harness, org: str, source: str, limit: int = PAGE) -> list[str]:
    found: list[str] = []
    after = None
    with h.scope(org):
        while True:
            page = await h.store.page_problems(org, source, after, limit)
            assert len(page.rows) <= limit
            assert all((r.org_id, r.connector_id) == (org, source) for r in page.rows)
            found += [r.id for r in page.rows]
            after = page.next
            if after is None:
                return found


async def problems_are_listed_by_source_in_id_order(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    rejected = [key(), key("container"), key("group")]
    unresolved = [key(), key()]
    unindexed, waiting, gone = key(), key(), key()
    await put(h, source, *rejected, problem="kind_conflict", problem_since=1)
    await put(h, source, *unresolved, access_state="unresolved", last_error="email_pending")
    await put(h, source, unindexed, problem="indexing_failed")
    await put(h, source, waiting, state="undefined", problem="resend_needed")
    await put(h, source, gone, state="deleted", problem="kind_conflict", access_state="unresolved")
    await put(h, source, *[key() for _ in range(CLEAN)])
    listed = sorted(k.id for k in (*rejected, *unresolved, unindexed, waiting))

    # The other source of the org, and the other org's rows under this very source id.
    theirs, stray = key(), key()
    await put(h, sibling, theirs, problem="kind_conflict")
    await put(h, source, stray, org=h.other_org, problem="kind_conflict")
    try:
        assert await walk(h, h.org, source) == listed
        assert await walk(h, h.org, source, limit=100) == listed
        assert await walk(h, h.org, sibling) == [theirs.id]
        assert await walk(h, h.other_org, source) == [stray.id]
        assert await walk(h, h.other_org, sibling) == []

        with h.scope(h.org):
            examined = await h.rows_examined(h.org, lambda: h.store.page_problems(h.org, source, listed[0], PAGE))
        assert examined <= 2 * (PAGE + 1), "the rows without a problem are not read"
    finally:
        with h.scope(h.other_org):
            while await h.store.delete_source_page(h.other_org, source, 100):
                pass


async def a_problem_that_is_gone_or_new_moves_the_row(h: Harness) -> None:
    source = await h.source()
    fixed, marked, deleted = key(), key(), key()
    await put(h, source, fixed, problem="kind_conflict")
    await put(h, source, marked)
    await put(h, source, deleted, state="deleted")
    await put(h, source, fixed, problem=None)
    assert await walk(h, h.org, source) == []

    await in_tx(h, h.org, lambda tx: h.store.mark_unresolved(
        tx, h.org, source, [marked.id, deleted.id], "email_pending"))
    assert await walk(h, h.org, source) == [marked.id]

    await put(h, source, marked, access_state="ok")
    assert await walk(h, h.org, source) == []


async def an_empty_org_or_source_lists_nothing(h: Harness) -> None:
    with h.scope(h.org):
        for org, source in (("", "s"), (h.org, "")):
            with pytest.raises(ValueError):
                await h.store.page_problems(org, source, None, PAGE)


async def uploads_of_a_source_are_listed_in_every_state_for_its_org_only(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    mine = [upload(h, source, "row", state) for state in ("waiting", "ready", "kept", "removing")]
    theirs = upload(h, sibling, "row")
    stray = dataclasses.replace(upload(h, source, "row"), org_id=h.other_org)
    await in_tx(h, h.org, lambda tx: h.store.add_uploads(tx, h.org, [*mine, theirs]))
    await in_tx(h, h.other_org, lambda tx: h.store.add_uploads(tx, h.other_org, [stray]))
    listed = sorted(u.upload_id for u in mine)

    async def pages(org: str, connector: str) -> list[str]:
        found: list[str] = []
        after = None
        while True:
            page = await in_tx(h, org, lambda tx, after=after: h.store.source_uploads(tx, org, connector, after, PAGE))
            if not page:
                return found
            assert all((u.org_id, u.connector_id) == (org, connector) for u in page)
            found += [u.upload_id for u in page]
            after = page[-1].upload_id

    try:
        assert await pages(h.org, source) == listed
        assert await pages(h.org, sibling) == [theirs.upload_id]
        assert await pages(h.other_org, source) == [stray.upload_id]
        assert await pages(h.other_org, sibling) == []
    finally:
        with h.scope(h.other_org):
            while await h.store.delete_source_page(h.other_org, source, 100):
                pass


async def rows_of_one_moment_are_paged_without_reading_the_rest(h: Harness) -> None:
    source = await h.source()
    keys = [key() for _ in range(CLEAN)]
    await put(h, source, *keys, state="deleting", list_job="removing", pending_container="box",
              updated_at=NOW, retry_at=NOW)
    ran_out = [key() for _ in range(CLEAN)]
    await put(h, source, *ran_out, updated_at=NOW, expires_at=NOW)
    every, expired = (sorted(k.id for k in of) for of in (keys, ran_out))
    store = h.store

    def due(what: str, connector: str | None) -> Callable:
        return lambda after: store.page_due(h.org, what, NOW, after, PAGE, connector)

    listings = {f"{what} {connector}": due(what, connector)
                for what in ("deleting", "list_job", "move", "retry") for connector in (None, source)}
    listings["expired"] = lambda after: store.page_expired(h.org, NOW, after, PAGE)
    for name, listing in listings.items():
        with h.scope(h.org):
            first = await listing(None)
            examined = await h.rows_examined(h.org, lambda listing=listing, first=first: listing(first.next))
            assert examined <= 2 * (PAGE + 1), f"{name}: {examined} rows read for a page of {PAGE}"
            found, after = [r.id for r in first.rows], first.next
            while after is not None:
                page = await listing(after)
                found += [r.id for r in page.rows]
                after = page.next
        assert found == (expired if name == "expired" else every), name


CASES = (
    problems_are_listed_by_source_in_id_order,
    a_problem_that_is_gone_or_new_moves_the_row,
    an_empty_org_or_source_lists_nothing,
    uploads_of_a_source_are_listed_in_every_state_for_its_org_only,
    rows_of_one_moment_are_paged_without_reading_the_rest,
)
