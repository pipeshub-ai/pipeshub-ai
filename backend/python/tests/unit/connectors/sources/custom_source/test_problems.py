"""The list of a source's problems: rows that carry one, joined with the records whose indexing failed."""

from __future__ import annotations

import base64
import random

import pytest

from app.connectors.sources.custom_source import problems
from app.connectors.sources.custom_source.model import LedgerRow
from app.services.graph_db.ingest_rows import Page

ORG, SOURCE = "org-1", "src-1"


def row(row_id: str, entity: str = "item", **more: object) -> LedgerRow:
    fields = {"org_id": ORG, "connector_id": SOURCE, "state": "live", **more}
    return LedgerRow(id=row_id, entity=entity, external_id=f"x-{row_id}", **fields)


@pytest.fixture(autouse=True)
def waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ready(stores: Stores, org_id: str, connector_id: str, after: str | None, limit: int) -> list[str]:
        assert (org_id, connector_id) == (ORG, SOURCE)
        return sorted(i for i in stores.ready if i > (after or ""))[:limit]

    monkeypatch.setattr(problems, "_ready", ready)


class Stores:
    """The ledger and the records of one organization and source; anything else is a wrong question."""

    def __init__(self, *rows: LedgerRow, failed: tuple[str, ...] = ()) -> None:
        self.rows = {r.id: r for r in rows}
        self.failed = set(failed)
        self.ready: set[str] = set()
        self.documents: dict[str, list[dict]] = {}
        self.open = 0

    async def page_problems(self, org_id: str, connector_id: str, after: str | None, limit: int) -> Page:
        assert (org_id, connector_id) == (ORG, SOURCE)
        found = sorted(
            (r for r in self.rows.values()
             if r.id > (after or "") and r.state != "deleted" and (r.problem or r.access_state == "unresolved")),
            key=lambda r: r.id,
        )
        return Page(tuple(found[:limit]), found[limit - 1].id if len(found) > limit else None)

    async def get_documents_paginated(self, collection: str, *, limit: int, filters: dict, sort_field: str,
                                      after_key: str | None, raise_on_error: bool, return_fields: list[str]) -> list[dict]:
        assert collection == "records" and sort_field == "_key" and raise_on_error
        status = filters["indexingStatus"]
        assert filters == {"orgId": ORG, "connectorId": SOURCE, "indexingStatus": status}
        keys = sorted(k for k in self.failed if k > (after_key or "")) if status == "FAILED" else []
        return [{"_key": k, "recordName": "Payroll 2026", "indexingStatus": status, "reason": "no text in the file"}
                for k in keys[:limit]]

    async def get_nodes_by_filters(self, collection: str, filters: dict, *_: object, **__: object) -> list[dict]:
        """As the stores answer: the documents that match every filter; none unless a test put some in."""
        return [dict(d) for d in self.documents.get(collection, []) if all(d.get(k) == v for k, v in filters.items())]

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list, *_: object, **__: object) -> list[dict]:
        return [dict(d) for d in self.documents.get(collection, []) if d.get(field) in values]

    async def read_rows(self, _tx: str, org_id: str, connector_id: str, ids: list[str]) -> dict[str, LedgerRow]:
        assert (org_id, connector_id) == (ORG, SOURCE)
        return {i: self.rows[i] for i in ids if i in self.rows}

    async def begin_transaction(self, **_: object) -> str:
        self.open += 1
        return "tx"

    async def rollback_transaction(self, _tx: str) -> None:
        self.open -= 1


async def ask(stores: Stores, cursor: str | None = None, limit: int = 100) -> dict:
    answer = await problems.page(stores, stores, ORG, SOURCE, cursor, str(limit))
    assert stores.open == 0
    return answer


async def walk(stores: Stores, limit: int) -> list[str]:
    found, cursor = [], None
    while True:
        answer = await ask(stores, cursor, limit)
        assert len(answer["problems"]) <= limit
        assert answer["hasMore"] is (answer["nextCursor"] is not None)
        found += [p["id"] for p in answer["problems"]]
        cursor = answer["nextCursor"]
        if cursor is None:
            return found


async def test_rows_and_failed_records_make_one_list_in_id_order() -> None:
    stores = Stores(
        row("a", problem="resend_needed", problem_since=1000),
        row("b", updated_at=2000),
        row("c", "container", access_state="unresolved", last_error="email_pending"),
        row("d", problem="hash_mismatch"),
        row("e"),
        failed=("b", "d"),
    )

    answer = await ask(stores)

    assert [(p["entity"], p["id"], p["code"]) for p in answer["problems"]] == [
        ("item", "x-a", "resend_needed"),
        ("item", "x-b", "indexing_failed"),
        ("container", "x-c", "unresolved"),
        ("item", "x-d", "hash_mismatch"),  # a row that says what is wrong wins
    ]
    assert answer["problems"][0] == {
        "entity": "item", "id": "x-a", "code": "resend_needed",
        "message": "Send this entry again, with its whole access.", "at": "1970-01-01T00:00:01Z",
    }
    assert answer["problems"][1]["at"] == "1970-01-01T00:00:02Z"


async def test_an_answer_holds_ids_and_reasons_and_nothing_else_of_the_record() -> None:
    answer = await ask(Stores(row("a"), failed=("a",)))

    assert set(answer["problems"][0]) == {"entity", "id", "code", "message", "at"}
    assert answer["problems"][0]["message"] == "no text in the file"  # as /status gives it
    assert "Payroll" not in str(answer)


@pytest.mark.parametrize("stored", [None, row("a", state="deleted"), row("a", org_id="org-2"),
                                    row("a", connector_id="src-2"), row("a", state="undefined")],
                         ids=["no row", "deleted", "other org", "other source", "not defined"])
async def test_a_failed_record_without_a_live_row_of_this_source_is_not_listed(stored) -> None:
    stores = Stores(*([stored] if stored else []), failed=("a",))

    assert (await ask(stores))["problems"] == []


@pytest.mark.parametrize("seed", range(30))
async def test_paging_skips_and_repeats_nothing_while_entries_change(seed: int) -> None:
    rng = random.Random(seed)
    ids = [f"{i:03d}" for i in range(60)]
    stores = Stores(*(row(i, problem=rng.choice(["resend_needed", None])) for i in ids))
    stores.failed = set(rng.sample(ids, 25))
    stay = {i for i in ids if stores.rows[i].problem or i in stores.failed}
    limit = rng.randint(1, 7)
    seen: list[str] = []
    cursor = None
    while True:
        answer = await ask(stores, cursor, limit)
        seen += [p["id"] for p in answer["problems"]]
        cursor = answer["nextCursor"]
        if cursor is None:
            break
        gone = rng.choice(ids)
        stores.rows.pop(gone, None)
        stores.failed.discard(gone)
        stay.discard(gone)
        added = f"{rng.randrange(60):03d}+"
        stores.rows[added] = row(added, problem="resend_needed")

    assert len(seen) == len(set(seen))
    assert {f"x-{i}" for i in stay} <= set(seen)


def encoded(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode()


BAD_CURSORS = {
    "junk": "nonsense",
    "not a pair": encoded("null"),
    "other source": encoded('["src-2", "a"]'),
    "deeply nested": encoded("[" * 3000),
    "half a character": encoded(f'["{SOURCE}", "\\ud800"]'),
    "a nul": encoded(f'["{SOURCE}", "\\u0000"]'),
    "too long": encoded(f'["{SOURCE}", "{"a" * 5000}"]'),
}


@pytest.mark.parametrize("cursor", BAD_CURSORS.values(), ids=BAD_CURSORS)
async def test_a_cursor_that_is_not_of_this_source_is_refused(cursor: str) -> None:
    with pytest.raises(problems.BadQuery):
        await ask(Stores(), cursor)


@pytest.mark.parametrize("limit", ["", "0", "101", "-1", "1.5", "\u0661", "9" * 5000], ids=lambda v: v[:8] or "empty")
async def test_a_limit_outside_1_to_100_is_refused(limit: str) -> None:
    with pytest.raises(problems.BadQuery):
        await problems.page(Stores(), Stores(), ORG, SOURCE, None, limit)


async def test_what_waits_to_be_sent_again_names_only_the_entry_and_comes_first() -> None:
    stores = Stores(
        row("a", updated_at=2_000), row("b", problem="parent_not_defined", problem_since=1_000, updated_at=3_000),
        row("c", state="deleted"), row("d"), failed=("a",),
    )
    stores.ready = {"a", "b", "c"}

    answer = await ask(stores)

    assert [(p["id"], p["code"], p["at"]) for p in answer["problems"]] == [
        ("x-a", "resend_needed", "1970-01-01T00:00:02Z"), ("x-b", "resend_needed", "1970-01-01T00:00:03Z"),
    ]
    assert {frozenset(p) for p in answer["problems"]} == {frozenset({"entity", "id", "code", "message", "at"})}


async def test_waiting_entries_are_paged_with_the_other_problems() -> None:
    stores = Stores(*(row(f"{n:02}", **({"problem": "unresolved"} if n % 3 == 0 else {})) for n in range(20)))
    stores.ready = {f"{n:02}" for n in range(20) if n % 2 == 0}

    assert await walk(stores, 3) == [f"x-{n:02}" for n in range(20) if n % 2 == 0 or n % 3 == 0]
