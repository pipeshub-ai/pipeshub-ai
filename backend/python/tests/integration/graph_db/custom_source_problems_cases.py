"""The list of a source's problems, on whichever store the caller's harness holds."""
from __future__ import annotations

import base64
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import (
    SEARCHABLE_OR_PENDING_STATUSES,
    UNSEARCHABLE_STATUSES,
)
from app.connectors.sources.custom_source import graph_writes, problems
from tests.integration.graph_db.ingest_rows_contract import NOW, key, put

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.integration.graph_db.ingest_rows_contract import Harness, RowKey

RECORDS = "records"


async def _records(
    h: Harness, org: str, source: str, status: str, *keys: RowKey, reason: str | None = "secret words",
) -> None:
    with h.scope(org):
        assert await h.provider.batch_upsert_nodes([{
            "id": k.id, "orgId": org, "connectorId": source, "recordName": "Payroll 2026", "reason": reason,
            "externalRecordId": k.external_id, "recordType": "FILE", "origin": "CONNECTOR", "indexingStatus": status,
            "createdAtTimestamp": NOW,
        } for k in keys], collection=RECORDS)


async def _page(h: Harness, org: str, source: str, cursor: str | None, limit: int) -> dict:
    with h.scope(org):
        return await problems.page(h.provider, h.store, org, source, cursor, str(limit))


async def _walk(h: Harness, org: str, source: str, limit: int) -> dict[str, str]:
    found: list[tuple[str, str]] = []
    cursor = None
    while True:
        answer = await _page(h, org, source, cursor, limit)
        assert "Payroll" not in str(answer)
        found += [(p["id"], p["code"]) for p in answer["problems"]]
        cursor = answer["nextCursor"]
        if cursor is None:
            assert len(found) == len({i for i, _ in found}), "listed twice"
            return dict(found)


async def rows_and_failed_records_of_one_source_of_one_org_make_one_list(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    rejected, group = key(), key("group")
    unindexed = [key() for _ in range(5)]
    both, fine, no_row, theirs, stray = key(), key(), key(), key(), key()
    await put(h, source, rejected, group, problem="resend_needed", problem_since=1000)
    await put(h, source, both, problem="hash_mismatch")
    await put(h, source, *unindexed, fine)
    await put(h, sibling, theirs)
    await put(h, source, stray, org=h.other_org)
    failed = [*unindexed, both, no_row]
    try:
        await _records(h, h.org, source, "FAILED", *failed)
        await _records(h, h.org, source, "COMPLETED", fine)
        await _records(h, h.org, sibling, "FAILED", theirs)
        await _records(h, h.other_org, source, "FAILED", stray)
        expected = {
            rejected.external_id: "resend_needed", group.external_id: "resend_needed",
            both.external_id: "hash_mismatch", **{k.external_id: "indexing_failed" for k in unindexed},
        }

        for limit in (1, 3, 100):
            assert await _walk(h, h.org, source, limit) == expected, limit
        assert await _walk(h, h.org, sibling, 2) == {theirs.external_id: "indexing_failed"}
        assert await _walk(h, h.other_org, source, 2) == {stray.external_id: "indexing_failed"}
        assert await _walk(h, h.other_org, sibling, 2) == {}
    finally:
        for org, keys in ((h.org, [*failed, fine, theirs]), (h.other_org, [stray])):
            with h.scope(org):
                await h.provider.delete_nodes([k.id for k in keys], RECORDS)
        with h.scope(h.other_org):
            while await h.store.delete_source_page(h.other_org, source, 100):
                pass


async def every_state_that_cannot_be_found_is_listed_with_its_reason(h: Harness) -> None:
    """One list across the states, paged in id order whatever the state, and only this source's of this organisation."""
    source, sibling = await h.source(), await h.source()
    listed = sorted((key() for _ in range(3 * len(UNSEARCHABLE_STATUSES))), key=lambda k: k.id)
    quiet = [key() for _ in SEARCHABLE_OR_PENDING_STATUSES]
    stray, theirs = key(), key()
    await put(h, source, *listed, *quiet)
    await put(h, sibling, theirs)
    await put(h, source, stray, org=h.other_org)
    of = {k: UNSEARCHABLE_STATUSES[n % len(UNSEARCHABLE_STATUSES)] for n, k in enumerate(listed)}
    try:
        for k, status in of.items():
            await _records(h, h.org, source, status, k, reason=None if k == listed[0] else f"because {k.external_id}")
        for k, status in zip(quiet, SEARCHABLE_OR_PENDING_STATUSES, strict=True):
            await _records(h, h.org, source, status, k)
        await _records(h, h.org, sibling, "EMPTY", theirs)
        await _records(h, h.other_org, source, "PASSWORD_PROTECTED", stray)

        for limit in (1, 4, 100):
            found, cursor = [], None
            while True:
                answer = await _page(h, h.org, source, cursor, limit)
                assert len(answer["problems"]) <= limit
                found += answer["problems"]
                cursor = answer["nextCursor"]
                if cursor is None:
                    break
            assert [p["id"] for p in found] == [k.external_id for k in listed], limit
            assert {p["code"] for p in found} == {"indexing_failed"}
            for p, k in zip(found, listed, strict=True):
                assert p["message"] == problems.indexing_reason(
                    {"indexingStatus": of[k], "reason": None if k == listed[0] else f"because {k.external_id}"})
        assert await _walk(h, h.other_org, source, 2) == {stray.external_id: "indexing_failed"}
        assert await _walk(h, h.other_org, sibling, 2) == {}
    finally:
        for org, keys in ((h.org, [*listed, *quiet, theirs]), (h.other_org, [stray])):
            with h.scope(org):
                await h.provider.delete_nodes([k.id for k in keys], RECORDS)
        with h.scope(h.other_org):
            while await h.store.delete_source_page(h.other_org, source, 100):
                pass


async def paging_skips_nothing_while_entries_change(h: Harness) -> None:
    source = await h.source()
    keys = sorted((key() for _ in range(9)), key=lambda k: k.id)
    by_row, by_record = keys[::2], keys[1::2]
    await put(h, source, *by_row, problem="resend_needed")
    await put(h, source, *by_record)
    try:
        await _records(h, h.org, source, "FAILED", *by_record)
        first = await _page(h, h.org, source, None, 3)
        seen = [p["id"] for p in first["problems"]]

        # One already listed is mended, and one not yet reached too.
        await put(h, source, by_row[0], problem=None)
        await _records(h, h.org, source, "COMPLETED", by_record[-1])
        cursor = first["nextCursor"]
        while cursor is not None:
            answer = await _page(h, h.org, source, cursor, 3)
            seen += [p["id"] for p in answer["problems"]]
            cursor = answer["nextCursor"]

        assert seen == [k.external_id for k in keys if k != by_record[-1]]
    finally:
        with h.scope(h.org):
            await h.provider.delete_nodes([k.id for k in by_record], RECORDS)


async def the_two_reads_take_only_the_source_s_own_of_this_org(h: Harness) -> None:
    source, sibling = await h.source(), await h.source()
    mine, theirs, stray = key(), key(), key()
    await put(h, source, mine)
    await put(h, sibling, theirs)
    await put(h, source, stray, org=h.other_org)
    every = [mine.id, theirs.id, stray.id]
    try:
        await _records(h, h.org, source, "FAILED", mine)
        await _records(h, h.org, sibling, "FAILED", theirs)
        await _records(h, h.other_org, source, "FAILED", stray)

        for org, connector, own in ((h.org, source, mine), (h.org, sibling, theirs), (h.other_org, source, stray)):
            with h.scope(org):
                assert list(await graph_writes.unsearchable_records(h.provider, org, connector, None, 10)) == [own.id]
                assert list(await graph_writes.rows_by_id(h.provider, h.store, org, connector, every)) == [own.id]
        with h.scope(h.other_org):
            assert await graph_writes.unsearchable_records(h.provider, h.other_org, sibling, None, 10) == {}
    finally:
        for org, keys in ((h.org, [mine, theirs]), (h.other_org, [stray])):
            with h.scope(org):
                await h.provider.delete_nodes([k.id for k in keys], RECORDS)
        with h.scope(h.other_org):
            while await h.store.delete_source_page(h.other_org, source, 100):
                pass


async def a_cursor_or_limit_the_store_cannot_take_is_refused(h: Harness) -> None:
    source = await h.source()

    def cursor(after: str) -> str:
        return base64.urlsafe_b64encode(f'["{source}", "{after}"]'.encode()).decode()

    for bad in (cursor("\\ud800"), cursor("\\u0000"), base64.urlsafe_b64encode(b"[" * 700).decode(), "x" * 5000):
        with pytest.raises(problems.BadQuery):
            await _page(h, h.org, source, bad, 3)
    with h.scope(h.org), pytest.raises(problems.BadQuery):
        await problems.page(h.provider, h.store, h.org, source, None, "9" * 5000)


async def a_page_can_be_empty_with_more_after_it(h: Harness) -> None:
    source = await h.source()
    keys = sorted((key() for _ in range(5)), key=lambda k: k.id)
    await put(h, source, keys[-1])
    try:
        # Failed records that have no row are not listed, but the walk goes past them.
        await _records(h, h.org, source, "FAILED", *keys)
        first = await _page(h, h.org, source, None, 2)

        assert first["problems"] == [] and first["hasMore"]
        assert await _walk(h, h.org, source, 2) == {keys[-1].external_id: "indexing_failed"}
    finally:
        with h.scope(h.org):
            await h.provider.delete_nodes([k.id for k in keys], RECORDS)


CASES = [
    a_cursor_or_limit_the_store_cannot_take_is_refused, a_page_can_be_empty_with_more_after_it,
    rows_and_failed_records_of_one_source_of_one_org_make_one_list, paging_skips_nothing_while_entries_change,
    every_state_that_cannot_be_found_is_listed_with_its_reason,
    the_two_reads_take_only_the_source_s_own_of_this_org,
]


BIG_SOURCE = 100_000


async def a_page_of_a_big_source_reads_its_problems_only(
    h: Harness, fill: Callable[[str, str, int], Awaitable[None]],
    cost: Callable[[str, Callable[[], Awaitable[object]]], Awaitable[int]], *, bound: int,
) -> None:
    """``fill(org, source, n)`` stores ``n`` indexed records; ``cost(org, call)`` is what the store read for ``call``."""
    source = await h.source()
    keys = sorted((key() for _ in range(200)), key=lambda k: k.id)
    await fill(h.org, source, BIG_SOURCE - len(keys))
    await put(h, source, *keys)
    pages: list[dict] = []

    async def page(cursor: str | None = None) -> None:
        pages.append(await _page(h, h.org, source, cursor, 100))

    try:
        await _records(h, h.org, source, "COMPLETED", *keys)
        none = await cost(h.org, page)
        await _records(h, h.org, source, "FAILED", *keys)
        first = await cost(h.org, page)
        later = await cost(h.org, lambda: page(pages[-1]["nextCursor"]))

        assert [len(p["problems"]) for p in pages] == [0, 100, 100]
        assert [p["id"] for p in pages[1]["problems"] + pages[2]["problems"]] == [k.external_id for k in keys]
        assert max(none, first, later) <= bound, (none, first, later)
    finally:
        with h.scope(h.org):
            await h.provider.delete_nodes([k.id for k in keys], RECORDS)
