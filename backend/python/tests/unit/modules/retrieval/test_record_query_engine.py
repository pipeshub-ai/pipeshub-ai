"""The record query engine over a fake provider: permissions, exact totals,
caps and paging. The providers' own queries are tested against real
backends in ``tests/integration/graph_db``."""

from __future__ import annotations

import datetime as dt
import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.retrieval import entity_permissions
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
)
from app.modules.retrieval.person_identity import MAX_PERSON_NODES
from app.modules.retrieval.record_query import engine, paging, policy
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.services.graph_db.common.record_query_fragments import PARENTS_PER_ROW
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from app.utils import clock

MAR_1 = day_start_ms("2026-03-01")


async def run_record_query(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
    """The engine for a request whose policy has people and companies, as most tests ask; the taxonomy ones say so."""
    kw.setdefault("people_and_companies", True)
    return await engine.run_record_query(*args, **kw)


def _row(i: int, *, assignee: str, status: str = "OPEN", amount: float | None = None) -> dict[str, Any]:
    return {
        "_key": f"r{i:03d}", "recordName": f"Ticket {i}", "recordType": "TICKET", "connectorName": "ZENDESK",
        "connectorId": "zd", "recordGroupId": "queue", "createdAt": MAR_1 + i, "updatedAt": MAR_1 + i,
        "ticket": {"status": status, "sourceStatus": status.title(), "priority": "HIGH", "resolvedAt": None},
        "deal": {"amount": amount, "isClosed": True, "isWon": True} if amount is not None else None,
        "people": [{"role": "ASSIGNED_TO", "id": assignee, "collection": "users", "name": assignee.title()}],
        "organizations": [{"id": "orrin", "name": "Orrin Biotech"}], "links": [],
    }


class FakeProvider:
    """Applies the person and source parts of a pushdown, newest first: one
    scan returns the candidates' keys, rows are read by id."""

    def __init__(
        self, rows: list[dict[str, Any]], *, fail: bool = False, nodes: list[dict[str, Any]] | None = None,
    ) -> None:
        self.rows = rows
        self.fail = fail
        self.calls: list[dict[str, Any]] = []
        self.row_reads: list[list[str]] = []
        self.scans = 0
        # Person nodes: {"id", "name", "email", "orgId"}.
        self.nodes = nodes or []
        self.person_lookups: list[tuple[str, list[str]]] = []

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        self.person_lookups.append((org_id, list(ids)))
        mine = [n for n in self.nodes if n["orgId"] == org_id]
        emails = {n["email"].lower() for n in mine if n["id"] in ids and n.get("email")}
        found = [n for n in mine if n["id"] in ids or (n.get("email") or "").lower() in emails]
        return [{"id": n["id"], "collection": n.get("collection", "users"), "name": n.get("name"), "email": n.get("email")}
                for n in found][:limit]

    def _matching(self, kw: dict[str, Any]) -> list[dict[str, Any]]:
        self.scans += 1
        pushed = kw["pushdown"]
        rows = sorted((r for r in self.rows if r["connectorId"] in kw["connector_ids"]),
                      key=lambda r: (-r["updatedAt"], r["_key"]))
        for people in pushed.get("people", []):
            rows = [r for r in rows if any(p["role"] in people["edges"] and p["id"] in people["ids"]
                                           for p in r["people"])]
        return rows

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        self.calls.append(kw)
        if self.fail:
            raise RuntimeError("graph down")
        rows = self._matching(kw)
        capped = len(rows) >= kw["scan_cap"]
        rows = rows[: kw["scan_cap"]]
        if "offset" in kw:  # the windowed contract this engine replaced; kept to prove the old engine's faults
            window = [dict(r) for r in rows[kw["offset"]: kw["offset"] + kw["window"]]]
            return SimpleNamespace(rows=window, window_size=len(window), capped=capped)
        return RecordCandidates([CandidateKey(r["_key"], r["updatedAt"]) for r in rows], capped=capped)

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, pushdown: Any = None, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        record_ids = list(admitted.ids)
        self.row_reads.append(list(record_ids))
        by_id = {r["_key"]: r for r in self.rows}
        at_most = ((pushdown or {}).get("facts") or {}).get("parents_at_most", PARENTS_PER_ROW)
        return [{**by_id[i], **({"parentIds": by_id[i]["parentIds"][:at_most]} if "parentIds" in by_id[i] else {})}
                for i in reversed(record_ids) if i in by_id]


CONTEXT = EntityAccessContext(
    org_id="org", user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({"zd"}),
    record_group_ids=frozenset(), app_names={"zd": "Zendesk"},
)


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Record keys the access check admits; everything else is unreadable."""
    allowed: set[str] = set()

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return allowed


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


async def test_a_record_the_user_cannot_read_is_in_no_total_group_sum_or_row(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi" if i % 2 else "ama", amount=1000.0) for i in range(10)]
    readable.update(r["_key"] for r in rows[:6])
    result = await run_record_query(
        FakeProvider(rows), CONTEXT, q(aggregate={"op": "sum", "field": "amount"},
                                       group_by={"person_role": "assignee"}, limit=50),
    )
    assert result.total == 6 and result.value == 6000.0
    assert sum(g.count for g in result.groups) == 6
    assert {r["record_id"] for r in result.rows} == {r["_key"] for r in rows[:6]}


async def test_a_sum_says_how_many_matching_records_do_not_carry_its_field(readable: set[str]) -> None:
    rows = [_row(1, assignee="ravi", amount=100.0), _row(2, assignee="ravi")]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(aggregate={"op": "sum", "field": "amount"}))
    assert (result.total, result.value, result.value_missing) == (2, 100.0, 1)
    every = await run_record_query(FakeProvider(rows[:1]), CONTEXT, q(aggregate={"op": "sum", "field": "amount"}))
    assert (every.value, every.value_missing) == (100.0, 0)


async def test_a_total_over_many_windows_is_exact_from_one_scan(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(1234)]
    readable.update(r["_key"] for r in rows)
    provider = FakeProvider(rows)
    result = await run_record_query(provider, CONTEXT, q(where=[{"person": {"role": "assignee", "ids": ["ravi"]}}]),
                                    window=100)
    assert (result.total, result.approximate) == (1234, False)
    # The candidates are scanned once, however many windows are read: a scan
    # per window costs the cap squared over the window.
    assert provider.scans == 1
    assert provider.calls[0]["pushdown"]["people"] == [{"edges": ["ASSIGNED_TO"], "ids": ["ravi"]}]


async def test_a_scan_stopped_by_its_cap_says_the_total_is_approximate(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(300)]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(), scan_cap=200, window=100)
    assert (result.total, result.approximate) == (200, True)


async def test_a_provider_failure_is_an_error_not_an_empty_answer(readable: set[str]) -> None:
    with pytest.raises(EntityAccessError):
        await run_record_query(FakeProvider([], fail=True), CONTEXT, q())


async def test_rows_page_with_a_cursor_and_unknowns_are_counted(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(5)]
    rows[4]["ticket"]["status"] = None
    readable.update(r["_key"] for r in rows)
    query = {"where": [{"field": "status", "in": ["open"]}], "limit": 3}
    first = await run_record_query(FakeProvider(rows), CONTEXT, q(**query))
    assert (first.total, first.unknown, first.lacking, len(first.rows), first.offset) == (4, {}, {"status": 1}, 3, 0)
    assert first.next_cursor
    rest = await run_record_query(FakeProvider(rows), CONTEXT, q(**query, cursor=first.next_cursor))
    assert (len(rest.rows), rest.offset, rest.next_cursor) == (1, 3, None)


async def test_a_record_added_between_pages_neither_repeats_nor_shifts_a_row(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(6)]
    readable.update(r["_key"] for r in rows)
    provider = FakeProvider(rows)
    first = await run_record_query(provider, CONTEXT, q(limit=3))
    newer = _row(99, assignee="ravi")
    provider.rows.append(newer)
    readable.add(newer["_key"])
    rest = await run_record_query(provider, CONTEXT, q(limit=3, cursor=first.next_cursor))
    first_ids = [r["record_id"] for r in first.rows]
    rest_ids = [r["record_id"] for r in rest.rows]
    assert first_ids == ["r005", "r004", "r003"]
    assert rest_ids == ["r002", "r001", "r000"]


@pytest.mark.parametrize("cursor", ["3", "abc", "W10", "WyJuZXdlc3QiLDEsMl0", "x" * 600,
                                    paging.encode_cursor("newest", (1.5, "r1")),
                                    paging.encode_cursor("amount asc", (0, float("nan"), 1, "r1"))])
def test_a_cursor_the_tool_did_not_print_is_refused(cursor: str) -> None:
    with pytest.raises(ValueError, match="cursor"):
        q(cursor=cursor)


def test_a_cursor_holding_a_number_too_large_for_a_float_is_still_a_cursor_reply() -> None:
    """The validator turns only ValueError into the invalid-query reply; a float conversion would raise OverflowError."""
    huge = paging.encode_cursor("amount asc", (0, 10**320, 0, "r1"))
    assert len(huge) <= 512
    assert paging.decode_cursor("amount asc", huge)[1] == 10**320
    newest = paging.encode_cursor("newest", (10**320, "r1"))
    assert paging.decode_cursor("newest", newest) == (10**320, "r1")


async def test_a_forged_cursor_shows_only_records_the_user_can_read(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(6)]
    readable.update(r["_key"] for r in rows[::2])
    forged = paging.encode_cursor(paging.NEWEST, (-(MAR_1 + 4), "r004"))
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(cursor=forged))
    assert [r["record_id"] for r in result.rows] == ["r002", "r000"]
    assert result.total == 3


async def test_rows_are_read_only_for_records_the_access_check_admitted(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(6)]
    readable.update(r["_key"] for r in rows[:2])
    provider = FakeProvider(rows)
    await run_record_query(provider, CONTEXT, q())
    assert sorted(i for read in provider.row_reads for i in read) == ["r000", "r001"]


async def test_describe_lists_the_top_values_among_matches(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi", status="OPEN" if i < 3 else "PENDING") for i in range(5)]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(describe=["status"], limit=0))
    assert [(g.key, g.count) for g in result.described["status"]] == [("OPEN", 3), ("PENDING", 2)]
    assert result.rows == []


async def test_a_record_group_the_user_cannot_reach_lists_only_app_level_connectors(readable: set[str]) -> None:
    provider = FakeProvider([])
    await run_record_query(provider, CONTEXT, q(where=[{"entity": {"type": "record_group", "id": "secret"}}]))
    assert provider.calls == []  # no app-level connector: nothing to list


def test_a_row_reads_as_names_and_leaves_empty_values_out() -> None:
    view = engine.row_view(_row(1, assignee="ravi"))
    assert view["people"] == {"assignee": ["Ravi"]} and view["organizations"] == ["Orrin Biotech"]
    assert view["status"] == "Open" and "amount" not in view and view["created"] == "2026-03-01"
    assert entity_permissions.RECORD_GROUP_ENTITY_TYPE == "record_group"


def test_a_row_never_carries_a_url_so_a_hidden_link_cannot_show() -> None:
    row = _row(1, assignee="ravi")
    row["webUrl"] = "https://secret.example/hidden"
    row["hideWeburl"] = True
    assert "url" not in engine.row_view(row) and "secret" not in str(engine.row_view(row))


RAVI_NODES = [
    {"id": "ravi", "name": "Ravi Kumar", "email": "ravi@x.io", "orgId": "org"},
    {"id": "ravi-zd", "name": "", "email": "RAVI@x.io", "orgId": "org"},
    {"id": "ravi-other-org", "name": "Ravi Kumar", "email": "ravi@x.io", "orgId": "elsewhere"},
]


async def test_a_person_is_every_node_of_their_email(readable: set[str]) -> None:
    rows = [_row(1, assignee="ravi"), _row(2, assignee="ravi-zd"), _row(3, assignee="ravi-other-org"),
            _row(4, assignee="ama")]
    readable.update(r["_key"] for r in rows)
    provider = FakeProvider(rows, nodes=RAVI_NODES)
    result = await run_record_query(provider, CONTEXT, q(where=[{"person": {"role": "assignee", "ids": ["ravi"]}}]))
    assert {r["record_id"] for r in result.rows} == {"r001", "r002"}
    assert provider.calls[0]["pushdown"]["people"][0]["ids"] == ["ravi", "ravi-zd"]
    assert provider.person_lookups == [("org", ["ravi"])]


async def test_a_person_nested_in_any_of_is_resolved_too(readable: set[str]) -> None:
    rows = [_row(1, assignee="ravi"), _row(2, assignee="ravi-zd"), _row(3, assignee="ama")]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows, nodes=RAVI_NODES), CONTEXT, q(where=[{"any_of": [
        {"person": {"ids": ["ravi-zd"]}}, {"field": "status", "in": ["CLOSED"]}]}]))
    assert {r["record_id"] for r in result.rows} == {"r001", "r002"}


async def test_a_person_named_as_an_entity_is_every_node_of_their_email(readable: set[str]) -> None:
    rows = [_row(1, assignee="ravi"), _row(2, assignee="ravi-zd"), _row(3, assignee="ama")]
    readable.update(r["_key"] for r in rows)
    provider = FakeProvider(rows, nodes=RAVI_NODES)
    result = await run_record_query(provider, CONTEXT, q(where=[{"entity": {"type": "person", "id": "ravi"}}]))
    assert {r["record_id"] for r in result.rows} == {"r001", "r002"}
    assert provider.calls[0]["pushdown"]["people"][0]["ids"] == ["ravi", "ravi-zd"]


async def test_a_query_whose_people_reach_the_node_limit_is_refused_not_counted_short(readable: set[str]) -> None:
    nodes = [{"id": f"u{i:03d}", "name": f"P{i}", "email": f"p{i}@x.io", "orgId": "org"} for i in range(MAX_PERSON_NODES)]
    rows = [_row(1, assignee="u000")]
    readable.update(r["_key"] for r in rows)
    with pytest.raises(engine.QueryNotRunnable, match="too many people"):
        await run_record_query(FakeProvider(rows, nodes=nodes), CONTEXT,
                               q(where=[{"person": {"ids": [n["id"] for n in nodes]}}]))


async def test_an_id_of_another_org_names_no_one_here(readable: set[str]) -> None:
    rows = [_row(1, assignee="ravi"), _row(2, assignee="ravi-other-org")]
    readable.update(r["_key"] for r in rows)
    provider = FakeProvider(rows, nodes=RAVI_NODES)
    result = await run_record_query(provider, CONTEXT, q(where=[{"person": {"ids": ["ravi-other-org"]}}]))
    # Not widened to the org's Ravi; the foreign node itself the provider never matches.
    assert provider.calls[0]["pushdown"]["people"][0]["ids"] == ["ravi-other-org"]
    assert result.total == 1


async def test_me_is_the_person_asking(readable: set[str]) -> None:
    rows = [_row(1, assignee="u"), _row(2, assignee="u-zd"), _row(3, assignee="ama")]
    readable.update(r["_key"] for r in rows)
    nodes = [{"id": "u", "name": "Me", "email": "me@x.io", "orgId": "org"},
             {"id": "u-zd", "name": "", "email": "me@x.io", "orgId": "org"}]
    result = await run_record_query(FakeProvider(rows, nodes=nodes), CONTEXT,
                                    q(where=[{"person": {"role": "assignee", "ids": ["Me"]}}]))
    assert {r["record_id"] for r in result.rows} == {"r001", "r002"}


async def test_people_group_by_person_with_a_readable_label(readable: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIDE_EMAIL", raising=False)
    rows = [_row(1, assignee="ravi"), _row(2, assignee="ravi-zd"), _row(3, assignee="ama")]
    rows[0]["people"][0]["email"] = "ravi@x.io"
    rows[1]["people"][0].update(email="RAVI@x.io", name=None)
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(group_by={"by_person": True}))
    assert [(g.key, g.label, g.count) for g in result.groups] == [
        ("ravi", "Ravi (ravi@x.io)", 2), ("ama", "Ama", 1),
    ]


async def test_a_person_lookup_failure_is_an_error_not_an_empty_answer(readable: set[str]) -> None:
    provider = FakeProvider([])

    async def down(*_: Any, **__: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        raise RuntimeError("graph down")

    provider.get_person_nodes = down  # type: ignore[method-assign]
    with pytest.raises(EntityAccessError):
        await run_record_query(provider, CONTEXT, q(where=[{"person": {"ids": ["ravi"]}}]))


async def test_sort_by_a_number_field_puts_records_without_it_last_either_way(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi", amount=a) for i, a in enumerate([500.0, None, 2000.0, 1000.0, None])]
    readable.update(r["_key"] for r in rows)
    desc = await run_record_query(FakeProvider(rows), CONTEXT, q(sort="amount desc"))
    asc = await run_record_query(FakeProvider(rows), CONTEXT, q(sort="Amount  ASC"))
    oldest = await run_record_query(FakeProvider(rows), CONTEXT, q(sort="oldest"))
    assert [r["record_id"] for r in desc.rows] == ["r002", "r003", "r000", "r004", "r001"]
    assert [r["record_id"] for r in asc.rows] == ["r000", "r003", "r002", "r004", "r001"]
    assert [r["record_id"] for r in oldest.rows] == ["r000", "r001", "r002", "r003", "r004"]


async def test_a_sorted_query_pages_by_its_own_cursor(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi", amount=float(i % 3)) for i in range(7)]
    readable.update(r["_key"] for r in rows)
    seen: list[str] = []
    cursor = None
    while True:
        page = await run_record_query(FakeProvider(rows), CONTEXT, q(sort="amount desc", limit=2, cursor=cursor))
        seen += [r["record_id"] for r in page.rows]
        if not page.next_cursor:
            break
        cursor = page.next_cursor
    everything = await run_record_query(FakeProvider(rows), CONTEXT, q(sort="amount desc", limit=50))
    assert seen == [r["record_id"] for r in everything.rows] and len(set(seen)) == 7
    with pytest.raises(ValueError, match="cursor"):
        q(sort="newest", cursor=cursor)


@pytest.mark.parametrize("sort", ["status asc", "amount up", "colour desc", "amount desc created asc", "person desc"])
def test_a_sort_on_anything_but_one_date_or_number_field_is_refused(sort: str) -> None:
    with pytest.raises(ValueError, match="sort is newest, oldest"):
        q(sort=sort)


async def test_records_waiting_for_classification_are_handed_back_bounded(readable: set[str]) -> None:
    rows = []
    for i in range(120):
        row = _row(i, assignee="ravi")
        row.update(extractionStatus="NOT_STARTED" if i % 2 else "COMPLETED", entities=[], indexingStatus="COMPLETED",
                   virtualRecordId=f"v{i}", contentRev="rev", mimeType="text/plain")
        rows.append(row)
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(where=[{"entity": {"type": "topic", "id": "t"}}]))
    assert (result.total, result.unknown) == (0, {"classification": 60})
    assert len(result.not_classified) == engine.MAX_TO_CLASSIFY
    assert {d["extractionStatus"] for d in result.not_classified} == {"NOT_STARTED"}
    assert set(result.not_classified[0]) == {"_key", "virtualRecordId", "contentRev", "connectorId", "connectorName",
                                             "mimeType", "indexingStatus", "extractionStatus"}
    shown = await run_record_query(FakeProvider(rows), CONTEXT, q(limit=5))
    assert [d["_key"] for d in shown.not_classified] == [r["record_id"] for r in shown.rows
                                                          if int(r["record_id"][1:]) % 2]


class _RowLeavesAfterFirstScan(FakeProvider):
    """A record deleted between the first scan and the rescan."""

    def __init__(self, rows: list[dict[str, Any]], leaves: str) -> None:
        super().__init__(rows)
        self.leaves = leaves

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        if self.scans == 1:
            self.rows = [r for r in self.rows if r["_key"] != self.leaves]
        return await super().get_record_query_candidates(org_id, **kw)


async def test_an_admitted_record_that_leaves_before_the_rescan_still_marks_the_unchecked_rest(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(4)]  # newest first: r003, r002, r001, r000
    readable.update({"r003", "r001", "r000"})
    result = await run_record_query(_RowLeavesAfterFirstScan(rows, "r003"), CONTEXT, q(), scan_cap=2, window=1)
    # The rescan admitted r001 and stopped at the cap before r000 was checked: the total is a lower bound.
    assert [r["record_id"] for r in result.rows] == ["r001"]
    assert (result.approximate, result.stopped) == (True, "limit")


_TWO_APPS = EntityAccessContext(
    org_id="org", user_key="u", app_level_app_ids=frozenset({"drive"}), record_level_app_ids=frozenset({"zd"}),
    record_group_ids=frozenset({"queue"}), app_names={"zd": "Zendesk", "drive": "Drive"},
)


async def test_a_container_list_keeps_the_connectors_of_the_groups_the_user_reaches(readable: set[str]) -> None:
    provider = FakeProvider([])
    await run_record_query(provider, _TWO_APPS, q(where=[{"field": "container", "in": ["queue", "secret"]}]))
    assert sorted(provider.calls[0]["connector_ids"]) == ["drive", "zd"]


async def test_every_container_condition_must_hold_so_an_unreached_one_narrows_to_app_level(readable: set[str]) -> None:
    provider = FakeProvider([])
    await run_record_query(provider, _TWO_APPS, q(where=[
        {"field": "container", "in": ["queue"]}, {"entity": {"type": "record_group", "id": "secret"}},
    ]))
    assert provider.calls[0]["connector_ids"] == ["drive"]


class _LoadedRows(FakeProvider):
    """Each row read costs ``step`` seconds on ``now``: a loaded host, where a page stops at its deadline."""

    def __init__(self, rows: list[dict[str, Any]], now: list[float], step: float) -> None:
        super().__init__(rows)
        self.now, self.step = now, step

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.now[0] += self.step
        return await super().get_record_query_rows(org_id, admitted=admitted, **kw)


def _c19_world(readable: set[str]) -> tuple[list[dict[str, Any]], set[str]]:
    """C19's shape: 159 matches spread over 1908 candidates, some of which the user cannot read."""
    rows = [_row(i, assignee="ravi", status="OPEN" if i % 12 == 0 else "CLOSED") for i in range(1908)]
    readable.update(r["_key"] for i, r in enumerate(rows) if i % 12 == 0 or i % 5)
    return rows, {r["_key"] for i, r in enumerate(rows) if i % 12 == 0}


@pytest.mark.parametrize("sort", ["newest", "oldest"])
async def test_a_continuation_stopped_by_its_deadline_keeps_a_cursor_until_every_match_is_listed(
    readable: set[str], sort: str,
) -> None:
    rows, matches = _c19_world(readable)
    query = {"where": [{"field": "status", "in": ["open"]}], "limit": 50, "sort": sort}
    now = [0.0]
    with clock.use_monotonic(lambda: now[0]):
        first = await run_record_query(FakeProvider(rows), CONTEXT, q(**query), window=100, deadline_seconds=20)
        assert (first.total, first.approximate, len(first.rows)) == (159, False, 50)
        seen = [r["record_id"] for r in first.rows]
        cursor, calls = first.next_cursor, 0
        while cursor and calls < 60:
            calls += 1
            # Three windows fit in a deadline: the page stops long before the scan reaches its last candidate.
            page = await run_record_query(_LoadedRows(rows, now, 8.0), CONTEXT, q(**query, cursor=cursor),
                                          window=100, deadline_seconds=20)
            seen += [r["record_id"] for r in page.rows]
            if page.next_cursor:
                # A cursor names only a record the user can open, never one the access check refused.
                assert paging.decode_cursor(sort, page.next_cursor)[-1] in readable
            else:
                assert not getattr(page, "page_stopped", False)
            cursor = page.next_cursor
    assert len(seen) == len(set(seen))
    assert set(seen) == matches


async def test_a_page_stopped_with_no_place_to_resume_says_so_rather_than_ending(readable: set[str]) -> None:
    rows, _ = _c19_world(readable)
    now = [0.0]
    with clock.use_monotonic(lambda: now[0]):
        page = await run_record_query(_LoadedRows(rows, now, 30.0), CONTEXT,
                                      q(where=[{"field": "status", "in": ["open"]}], sort="amount desc"),
                                      window=100, deadline_seconds=20)
    # A field sort orders rows only once read, so a stopped scan has no place a cursor could resume from safely.
    assert (page.next_cursor, page.page_stopped, page.approximate) == (None, True, True)


async def test_a_full_field_sorted_page_from_a_stopped_scan_keeps_no_cursor(readable: set[str]) -> None:
    rows, _ = _c19_world(readable)
    now = [0.0]
    with clock.use_monotonic(lambda: now[0]):
        page = await run_record_query(_LoadedRows(rows, now, 30.0), CONTEXT,
                                      q(where=[{"field": "status", "in": ["open"]}], sort="amount desc", limit=3),
                                      window=100, deadline_seconds=20)
    # The page is full, but of the scan's prefix: a record never read may sort before its last row.
    assert len(page.rows) == 3
    assert (page.next_cursor, page.page_stopped, page.approximate) == (None, True, True)


async def test_the_last_page_of_a_whole_scan_neither_stops_nor_keeps_a_cursor(readable: set[str]) -> None:
    rows, matches = _c19_world(readable)
    query = {"where": [{"field": "status", "in": ["open"]}], "limit": 50}
    seen: list[str] = []
    cursor = None
    for _ in range(4):
        page = await run_record_query(FakeProvider(rows), CONTEXT, q(**query, cursor=cursor), window=100)
        assert (page.total, page.approximate, page.page_stopped) == (159, False, False)
        seen += [r["record_id"] for r in page.rows]
        cursor = page.next_cursor
    assert cursor is None and set(seen) == matches and len(seen) == 159


# ---------------------------------------------------------------- the latest months, and how many groups are not shown


def _month(n: int) -> str:
    """The month ``n`` months after January 2023."""
    return f"{2023 + n // 12}-{n % 12 + 1:02d}"


def _created(i: int, at: int | None, **ticket: Any) -> dict[str, Any]:  # noqa: ANN401
    row = {**_row(i, assignee="ravi"), "createdAt": at, "extractionStatus": "COMPLETED"}
    row["ticket"].update(ticket)
    return row


def _in_months(counts: dict[str, int]) -> list[dict[str, Any]]:
    """``counts`` records created in each month, the months in no order."""
    months = [m for m, n in counts.items() for _ in range(n)]
    random.Random(7).shuffle(months)
    return [_created(i, day_start_ms(f"{m}-11")) for i, m in enumerate(months)]


def _latest(**kw: object) -> RecordQuery:
    query = q(**{"group_by": {"month": "created"}, "top": 20, "limit": 0, **kw})
    query.keep_latest_months()
    return query


def _counts(result: Any) -> list[tuple[str, int]]:  # noqa: ANN401
    return [(g.key, g.count) for g in result.groups]


# 30 months, the ten oldest the busiest.
_BUSY_EARLY = {_month(n): 3 if n < 10 else 1 for n in range(30)}


async def test_the_latest_months_come_in_order_and_older_records_are_counted_apart(readable: set[str]) -> None:
    rows = _in_months(_BUSY_EARLY)
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, _latest())
    assert _counts(result) == [(_month(n), 1) for n in range(10, 30)]
    assert (result.other.count, result.other_groups, result.other_groups_at_least) == (30, 10, False)
    assert sum(g.count for g in result.groups) + result.other.count == result.total == 50


async def test_without_the_option_months_still_rank_by_count(readable: set[str]) -> None:
    rows = _in_months(_BUSY_EARLY)
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(group_by={"month": "created"}, top=20, limit=0))
    assert _counts(result) == [(_month(n), 3) for n in range(10)] + [(_month(n), 1) for n in range(10, 20)]
    assert result.other is None and result.other_groups == 10


async def test_a_month_or_group_of_records_the_user_cannot_read_is_told_nowhere(readable: set[str]) -> None:
    seen = _in_months({_month(n): 1 for n in range(5, 27)})
    readable.update(r["_key"] for r in seen)
    hidden = [_created(100 + n, day_start_ms(f"{_month(n)}-11")) for n in (0, 1, 5, 20, 28, 29)]
    alone = await run_record_query(FakeProvider(seen), CONTEXT, _latest())
    beside = await run_record_query(FakeProvider(seen + hidden), CONTEXT, _latest())
    assert _counts(beside) == [(_month(n), 1) for n in range(7, 27)]
    assert (beside.other.count, beside.other_groups, beside.total) == (2, 2, 22)
    assert beside.model_dump() == alone.model_dump()


async def test_the_older_months_carry_the_aggregate_too(readable: set[str]) -> None:
    rows = [_created(n, day_start_ms(f"{_month(n)}-11"), storyPoints=n) for n in range(22)]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, _latest(aggregate={"op": "sum", "field": "points"}))
    assert (result.other.count, result.other.value) == (2, 1.0)
    assert result.groups[0].value == 2.0


async def test_a_month_is_a_utc_month_whatever_the_zone_of_the_record_or_the_asker(readable: set[str]) -> None:
    west, east = dt.timezone(dt.timedelta(hours=-8)), dt.timezone(dt.timedelta(hours=14))
    moments = [dt.datetime(2026, 1, 31, 20, tzinfo=west), dt.datetime(2026, 3, 1, 3, tzinfo=east)]
    rows = [_created(i, int(m.timestamp() * 1000)) for i, m in enumerate(moments)]
    readable.update(r["_key"] for r in rows)
    for zone in (west, east):
        result = await run_record_query(FakeProvider(rows), CONTEXT, _latest(), anchor=TimeAnchor(MAR_1, zone))
        assert _counts(result) == [("2026-02", 2)]


async def test_records_without_a_date_are_neither_in_a_month_nor_older(readable: set[str]) -> None:
    dated = [_created(n, MAR_1, resolvedAt=day_start_ms(f"{_month(n)}-11")) for n in range(21)]
    rows = [*dated, *(_created(n, MAR_1) for n in range(21, 25))]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, _latest(group_by={"month": "resolved"}))
    assert _counts(result) == [(_month(n), 1) for n in range(1, 21)]
    assert (result.other.count, result.other_groups) == (1, 1)
    assert [(g.label, g.count) for g in result.unassigned] == [("(no resolved)", 4)]


async def test_one_month_only_leaves_nothing_older(readable: set[str]) -> None:
    rows = _in_months({"2026-02": 4})
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, _latest())
    assert _counts(result) == [("2026-02", 4)]
    assert (result.other, result.other_groups, result.other_groups_at_least) == (None, 0, False)


async def test_a_date_no_calendar_shows_is_no_month_and_an_early_year_is_the_oldest(readable: set[str]) -> None:
    # Microseconds stored for milliseconds; a year typed as 0201.
    first_day = int(dt.datetime(201, 5, 3, tzinfo=dt.UTC).timestamp() * 1000)
    rows = [_created(0, MAR_1 * 1000), _created(1, first_day), _created(2, MAR_1)]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, _latest())
    assert _counts(result) == [("0201-05", 1), ("2026-03", 1)]
    assert [(g.label, g.count) for g in result.unassigned] == [("(no created)", 1)]


async def test_the_option_holds_when_the_engine_resolves_a_person(readable: set[str]) -> None:
    rows = _in_months(_BUSY_EARLY)
    readable.update(r["_key"] for r in rows)
    query = _latest(where=[{"person": {"role": "assignee", "ids": ["ravi"]}}])
    result = await run_record_query(FakeProvider(rows), CONTEXT, query)
    assert _counts(result) == [(_month(n), 1) for n in range(10, 30)]


@pytest.mark.parametrize("seed", range(40))
async def test_the_latest_months_agree_with_a_plain_count(readable: set[str], seed: int) -> None:
    rng = random.Random(seed)
    rows = [_created(i, day_start_ms(f"{_month(rng.randrange(40))}-{rng.randint(1, 28):02d}") if rng.random() < 0.9 else None)
            for i in range(rng.randint(0, 90))]
    readable.update(r["_key"] for r in rows if rng.random() < 0.8)
    top = rng.randint(1, 20)
    result = await run_record_query(FakeProvider(rows), CONTEXT, _latest(top=top))
    held: dict[str, int] = {}
    for row in rows:
        if row["_key"] in readable and row["createdAt"] is not None:
            at = dt.datetime.fromtimestamp(row["createdAt"] / 1000, tz=dt.UTC)
            held[f"{at.year}-{at.month:02d}"] = held.get(f"{at.year}-{at.month:02d}", 0) + 1
    months = sorted(held)
    older = months[:-top]
    assert _counts(result) == [(m, held[m]) for m in months[-top:]]
    assert (result.other.count if result.other else 0) == sum(held[m] for m in older)
    assert result.other_groups == len(older)


def _of_26(group_by: dict[str, Any]) -> list[dict[str, Any]]:
    """26 records, each in a group of its own."""
    rows = []
    for i in range(26):
        row = _created(i, day_start_ms(f"{_month(i)}-11"), sourceStatus=f"Status {i}", labels=[f"label {i}"])
        row["people"][0].update(id=f"person{i}", name=f"Person {i}")
        row["organizations"] = [{"id": f"org{i}", "name": f"Org {i}"}]
        if group_by.get("field") == "parent":
            row["parentIds"] = [f"parent{i}"]
        rows.append(row)
    return rows


GROUPINGS = [{"field": "source_status"}, {"field": "labels"}, {"field": "parent"}, {"person_role": "assignee"},
             {"organization": True}, {"month": "created"}]


@pytest.mark.parametrize("group_by", GROUPINGS, ids=str)
async def test_every_grouping_says_how_many_groups_are_not_shown(readable: set[str], group_by: dict[str, Any]) -> None:
    rows = _of_26(group_by)
    readable.update([r["_key"] for r in rows], [f"parent{i}" for i in range(26)])
    query = q(group_by=group_by, top=20, limit=0)
    result = await run_record_query(FakeProvider(rows), CONTEXT, query)
    assert (len(result.groups), result.other_groups, result.other_groups_at_least) == (20, 6, False)
    # Past the cap on the keys held, one more is known to exist and how many more is not.
    capped = await run_record_query(FakeProvider(rows), CONTEXT, query, group_key_cap=23)
    assert (len(capped.groups), capped.other_groups, capped.other_groups_at_least) == (20, 4, True)
    assert capped.groups_capped


async def test_groups_of_a_count_that_stopped_are_a_lower_bound(readable: set[str]) -> None:
    rows = _of_26({})
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(group_by={"field": "source_status"}, top=20, limit=0),
                                    scan_cap=22, window=5)
    assert (result.approximate, result.other_groups, result.other_groups_at_least) == (True, 2, True)


@pytest.mark.parametrize("group_by", [{"field": "source_status"}, None], ids=str)
async def test_a_count_that_stopped_before_any_record_does_not_say_there_is_no_other_group(
    readable: set[str], group_by: dict[str, Any] | None,
) -> None:
    rows = _of_26({})
    query = q(top=20, limit=0, **({"group_by": group_by} if group_by else {}))
    stopped = await run_record_query(FakeProvider(rows), CONTEXT, query, scan_cap=2, candidate_ceiling=2)
    assert (stopped.stopped_before_any, stopped.approximate, stopped.other_groups) == (True, False, 0)
    assert stopped.other_groups_at_least is (group_by is not None)
    whole = await run_record_query(FakeProvider(rows), CONTEXT, query)
    assert (whole.stopped_before_any, whole.other_groups_at_least) == (False, False)


async def test_the_latest_months_of_a_count_that_stopped_are_those_found_not_those_there_are(readable: set[str]) -> None:
    # One record a month; the scan reads the last updated first, and here the newest months were updated longest ago.
    rows = [{**_created(n, day_start_ms(f"{_month(n)}-11")), "updatedAt": MAR_1 - n} for n in range(30)]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, _latest(top=5), scan_cap=10, window=5)
    assert _counts(result) == [(_month(n), 1) for n in range(5, 10)]
    # The months from the eleventh on are in no group and not in the other one: the count says it stopped.
    assert (result.total, result.other.count, result.other_groups) == (10, 5, 5)
    assert (result.approximate, result.stopped, result.other_groups_at_least) == (True, "limit", True)


async def test_latest_months_that_are_not_the_latest_there_are_always_come_with_a_stopped_count(readable: set[str]) -> None:
    stops = set()
    for seed in range(400):
        rng = random.Random(seed)
        rows = [{**_created(i, day_start_ms(f"{_month(rng.randrange(40))}-11")), "updatedAt": MAR_1 - rng.randrange(60)}
                for i in range(rng.randint(0, 60))]
        readable.clear()
        readable.update(r["_key"] for r in rows if rng.random() < 0.7)
        result = await run_record_query(
            FakeProvider(rows), CONTEXT, _latest(top=rng.randint(1, 20)), window=rng.randint(1, 20),
            scan_cap=rng.choice([5, 20, 2000]), candidate_ceiling=rng.choice([None, 10]),
            deadline_seconds=rng.choice([0, 20]),
        )
        whole = await run_record_query(FakeProvider(rows), CONTEXT, _latest(top=result.resolved_query.top))
        stops.add((result.stopped, result.stopped_before_any))
        if result.stopped_before_any:
            assert (result.groups, result.other) == ([], None), seed
        elif not result.approximate:
            assert (result.groups, result.other, result.other_groups) == (whole.groups, whole.other, whole.other_groups), seed
    assert stops >= {("limit", False), ("incomplete", False), (None, True), (None, False)}


@pytest.mark.parametrize("unseen", [4, 5, 6, 99, 100, 2_500])
async def test_a_parent_the_user_can_open_is_found_behind_any_number_they_cannot(readable: set[str], unseen: int) -> None:
    """A store gives a few parents a row, and which ones it does not say. Of a record with more, the first could all be ones
    the user cannot open: it then read as one without a parent, which told of them as well."""
    rows = _of_26({"field": "parent"})[:20]
    hidden = [f"hidden{n}" for n in range(unseen)]
    rows[3]["parentIds"] = [*hidden, "parent3"]
    readable.update([r["_key"] for r in rows], [f"parent{i}" for i in range(20)])
    provider = FakeProvider(rows)
    no_parent = q(where=[{"field": "parent", "missing": True}], limit=50)
    assert (await run_record_query(provider, CONTEXT, no_parent)).total == 0
    result = await run_record_query(provider, CONTEXT, q(group_by={"field": "parent"}, top=20, limit=0))
    assert {g.key: g.count for g in result.groups} == {f"parent{i}": 1 for i in range(20)} and not result.unassigned
    readable.remove("parent3")
    result = await run_record_query(provider, CONTEXT, no_parent)
    assert [r["record_id"] for r in result.rows] == [rows[3]["_key"]] and not result.approximate


async def test_the_window_in_hand_is_finished_when_the_time_is_over(readable: set[str]) -> None:
    """As the scan's own first window: its parents take one access check more. Without it a grouping by parent that began late would count nothing at all."""
    rows = _of_26({"field": "parent"})[:20]
    readable.update([r["_key"] for r in rows], [f"parent{i}" for i in range(20)])
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(group_by={"field": "parent"}, top=20, limit=0), deadline_seconds=0.0)
    assert (result.total, len(result.groups), result.approximate) == (20, 20, False)


async def test_only_a_record_with_more_parents_than_a_row_carries_is_read_again(readable: set[str]) -> None:
    rows = _of_26({"field": "parent"})
    rows[3]["parentIds"] = [f"hidden{n}" for n in range(PARENTS_PER_ROW)]
    rows[4]["parentIds"] = [f"hidden{n}" for n in range(PARENTS_PER_ROW - 1)]
    readable.update(r["_key"] for r in rows)
    provider = FakeProvider(rows)
    assert (await run_record_query(provider, CONTEXT, q(where=[{"field": "parent", "missing": True}]))).total == 26
    assert [len(read) for read in provider.row_reads] == [26, 1] and provider.row_reads[1] == [rows[3]["_key"]]


async def test_a_record_whose_parents_time_did_not_allow_to_read_is_no_record_without_one(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _of_26({"field": "parent"})
    rows[3]["parentIds"] = [*(f"hidden{n}" for n in range(PARENTS_PER_ROW)), "parent3"]
    rows[4]["parentIds"] = []
    readable.update([r["_key"] for r in rows], [f"parent{i}" for i in range(26)])
    query = q(where=[{"field": "parent", "missing": True}], limit=50)
    result = await run_record_query(FakeProvider(rows), CONTEXT, query, deadline_seconds=0.0)
    assert ([r["record_id"] for r in result.rows], result.total, result.approximate) == ([rows[4]["_key"]], 1, True)
    assert not result.checked_all


NOT_CLASSIFIED = {"extractionStatus": "NOT_STARTED"}


@pytest.mark.parametrize(("group_by", "last", "at_least"), [
    pytest.param({"organization": True}, {"organizations": [], **NOT_CLASSIFIED}, True, id="not classified yet"),
    pytest.param({"organization": True}, NOT_CLASSIFIED, True, id="not classified yet, one organisation known"),
    pytest.param({"organization": True}, {"organizations": [], "extractionStatus": "FAILED"}, True, id="classification failed"),
    pytest.param({"organization": True}, {"organizations": []}, False, id="classified, no organisation"),
    pytest.param({"field": "source_status"}, NOT_CLASSIFIED, False, id="a field classification does not write"),
    pytest.param({"field": "labels"}, {"ticket": {"labels": None}}, True, id="stored before labels were"),
    pytest.param({"field": "labels"}, {"ticket": {"labels": []}}, False, id="no labels"),
    pytest.param({"field": "labels"}, {"recordType": "FILE", "ticket": None}, False, id="a file, whose labels we do not keep"),
    pytest.param({"field": "source_status"}, {"ticket": None}, True, id="the ticket is not written yet"),
    pytest.param({"field": "source_status"}, {"ticket": {"sourceStatus": None}}, False, id="no status"),
    pytest.param({"month": "resolved"}, {"ticket": None}, True, id="the ticket is not written yet, by month"),
    pytest.param({"field": "state_category"}, {"ticket": {"status": "UNKNOWN"}}, True, id="a status of no category"),
    pytest.param({"field": "parent"}, {"parentIds": ["hidden"]}, False, id="a parent the user cannot open"),
    pytest.param({"person_role": "assignee"}, {"people": []}, True, id="nobody in the role, which the source may not write"),
    pytest.param({"by_person": True}, {"people": []}, True, id="nobody in any role"),
])
async def test_a_record_that_may_be_in_a_group_not_known_makes_the_number_a_lower_bound(
    readable: set[str], group_by: dict[str, Any], last: dict[str, Any], at_least: bool,
) -> None:
    rows = _of_26(group_by)
    rows[-1].update(last)
    readable.update([r["_key"] for r in rows], [f"parent{i}" for i in range(26)])
    query = q(group_by=group_by, top=20, limit=0)
    assert (await run_record_query(FakeProvider(rows), CONTEXT, query)).other_groups_at_least is at_least
    # A record the user cannot open says nothing, whatever is not known of it.
    readable.remove(rows[-1]["_key"])
    assert (await run_record_query(FakeProvider(rows), CONTEXT, query)).other_groups_at_least is False


@pytest.mark.parametrize("group_by", [{"person_role": "assignee"}, {"by_person": True}, {"organization": True}], ids=str)
async def test_a_grouping_by_people_a_request_may_not_see_never_says_there_is_no_other_group(
    readable: set[str], group_by: dict[str, Any],
) -> None:
    rows = _of_26(group_by)
    readable.update(r["_key"] for r in rows)
    result = await engine.run_record_query(FakeProvider(rows), CONTEXT, q(group_by=group_by, limit=0), people_and_companies=False)
    assert (result.total, result.groups, result.other_groups, result.other_groups_at_least) == (26, [], 0, True)


async def test_a_record_the_conditions_cannot_judge_may_be_in_one_more_group(readable: set[str]) -> None:
    rows = _of_26({})
    rows[0]["ticket"] = None
    readable.update(r["_key"] for r in rows)
    query = _latest(where=[{"not": {"field": "source_status", "in": ["Closed"]}}])
    result = await run_record_query(FakeProvider(rows), CONTEXT, query)
    assert (result.unknown, result.total, result.other_groups, result.other_groups_at_least) == ({"source_status": 1}, 25, 5, True)
    readable.remove(rows[0]["_key"])
    result = await run_record_query(FakeProvider(rows), CONTEXT, query)
    assert (result.total, result.other_groups, result.other_groups_at_least) == (25, 5, False)


async def test_a_month_has_the_same_key_with_and_without_the_option(readable: set[str]) -> None:
    first_day = int(dt.datetime(201, 5, 3, tzinfo=dt.UTC).timestamp() * 1000)
    rows = [_created(0, first_day), _created(1, MAR_1)]
    readable.update(r["_key"] for r in rows)
    plain = await run_record_query(FakeProvider(rows), CONTEXT, q(group_by={"month": "created"}, limit=0))
    assert _counts(plain) == _counts(await run_record_query(FakeProvider(rows), CONTEXT, _latest())) == [("0201-05", 1), ("2026-03", 1)]


@pytest.mark.parametrize("group_by", [None, {"field": "source_status"}])
async def test_a_grouping_changed_after_the_option_was_set_is_read_without_it(
    readable: set[str], group_by: dict[str, Any] | None,
) -> None:
    rows = _of_26({})
    readable.update(r["_key"] for r in rows)
    query = _latest()
    query.group_by = q(group_by=group_by).group_by
    result = await run_record_query(FakeProvider(rows), CONTEXT, query)
    plain = await run_record_query(FakeProvider(rows), CONTEXT, q(group_by=group_by, top=20, limit=0))
    assert query.latest_months is False and result.other is None
    assert result.model_dump() == plain.model_dump()


async def test_a_query_without_a_grouping_speaks_of_no_groups(readable: set[str]) -> None:
    rows = _of_26({})
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(limit=0), scan_cap=22, window=5)
    assert (result.approximate, result.other_groups, result.other_groups_at_least) == (True, 0, False)


async def test_a_zero_over_an_id_that_names_no_one_says_so(readable: set[str]) -> None:
    rows = [_row(1, assignee="ama")]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows, nodes=RAVI_NODES), CONTEXT,
                                    q(where=[{"person": {"role": "assignee", "ids": ["gone-1"]}}]))
    assert result.total == 0
    assert result.notes == [policy.PERSON_NOT_MEMBER_ZERO.format(person_id="gone-1")]


async def test_the_note_over_an_outsider_speaks_of_the_query_not_of_every_record(readable: set[str]) -> None:
    # A readable record names the outsider, but the other condition leaves nothing: the note must not say that no
    # record names them.
    rows = [_row(1, assignee="ext-1")]
    readable.update(r["_key"] for r in rows)
    nodes = [*RAVI_NODES, {"id": "ext-1", "name": "Outside", "email": "", "orgId": "org", "collection": "people"}]
    result = await run_record_query(FakeProvider(rows, nodes=nodes), CONTEXT, q(where=[
        {"person": {"role": "assignee", "ids": ["ext-1"]}}, {"field": "priority", "in": ["LOW"]}]))
    assert result.total == 0
    assert result.notes == [policy.PERSON_NOT_MEMBER_ZERO.format(person_id="ext-1")]
    assert "this query matched nothing" in result.notes[0] and "No record you can open names" not in result.notes[0]


async def test_an_outsider_id_and_an_id_that_names_no_one_read_the_same(readable: set[str]) -> None:
    # A person only records name and an id the org never held give the same line, so the answer tells no one which
    # ids exist.
    rows = [_row(1, assignee="ama")]
    readable.update(r["_key"] for r in rows)
    nodes = [*RAVI_NODES, {"id": "ext-1", "name": "Outside", "email": "", "orgId": "org", "collection": "people"}]

    async def notes_for(person_id: str) -> list[str]:
        result = await run_record_query(FakeProvider(rows, nodes=nodes), CONTEXT,
                                        q(where=[{"person": {"ids": [person_id]}}]))
        assert result.total == 0
        return [n.replace(person_id, "<id>") for n in result.notes]

    assert await notes_for("ext-1") == await notes_for("never-held")
    assert await notes_for("ext-1")


async def test_the_note_speaks_of_the_id_and_not_of_whose_address_it_has(readable: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    # A member has the outsider's address too. No record the asker can open says so, and the note must not either.
    rows = [_row(1, assignee="ext-1")]
    readable.update(r["_key"] for r in rows)
    outside = {"id": "ext-1", "name": "Outside", "email": "two@x.io", "orgId": "org", "collection": "person"}
    member = {"id": "m-1", "name": "Member", "email": "two@x.io", "orgId": "org", "collection": "users"}
    monkeypatch.setattr(engine, "readable_people", AsyncMock(return_value=([True], True)))

    async def notes_with(nodes: list[dict[str, Any]], **who: Any) -> list[str]:  # noqa: ANN401
        result = await run_record_query(FakeProvider(rows, nodes=nodes), CONTEXT, q(where=[{"person": {"ids": ["ext-1"], **who}}, {"field": "priority", "in": ["LOW"]}]))
        assert result.total == 0
        return result.notes

    assert await notes_with([outside]) == await notes_with([outside, member]) == [policy.PERSON_NOT_MEMBER_ZERO.format(person_id="ext-1")]
    # Whether a record names them is asked in what is left of the time of the question.
    assert engine.readable_people.await_args.kwargs["deadline_seconds"] == engine._OUTSIDERS_SECONDS
    await run_record_query(FakeProvider(rows, nodes=[outside, member]), CONTEXT, q(where=[{"person": {"ids": ["ext-1"]}}]), deadline_seconds=0.5)
    assert engine.readable_people.await_args.kwargs["deadline_seconds"] == 0.5
    # Somebody asked for by name was looked up just now: no id came from an earlier answer, and none is looked for on records again.
    engine.readable_people.reset_mock()
    assert await notes_with([outside, member], name="Outside") == []
    engine.readable_people.assert_not_awaited()
    # That there was too little time to find out is told with the ids, for the caller to say what it says of an id nobody has.
    engine.readable_people.return_value = ([False], False)
    with pytest.raises(engine.IdsUndecided) as undecided:
        await notes_with([outside, member])
    assert undecided.value.ids == ["ext-1"] and isinstance(undecided.value, EntityAccessError)


def test_a_row_lists_its_roles_in_one_order_however_the_store_reads_them() -> None:
    row, author = _row(1, assignee="ama"), {"role": "AUTHORED_BY", "id": "zed", "collection": "users", "name": "Zed"}
    shown = [list(engine.row_view({**row, "people": people})["people"].items()) for people in ([*row["people"], author], [author, *row["people"]])]
    assert shown[0] == shown[1] == [("assignee", ["Ama"]), ("author", ["Zed"])]


async def test_a_zero_over_a_member_or_me_has_no_person_note(readable: set[str]) -> None:
    rows = [_row(1, assignee="ama")]
    readable.update(r["_key"] for r in rows)
    nodes = [*RAVI_NODES, {"id": "u", "name": "Me", "email": "me@x.io", "orgId": "org"}]
    for ids in (["ravi"], ["me"]):
        result = await run_record_query(FakeProvider(rows, nodes=nodes), CONTEXT, q(where=[{"person": {"ids": ids}}]))
        assert result.total == 0
        assert not any("search_entities" in n for n in result.notes)


async def test_an_answer_that_counts_records_has_no_person_note(readable: set[str]) -> None:
    rows = [_row(1, assignee="ama"), _row(2, assignee="gone-1")]
    readable.update(r["_key"] for r in rows)
    result = await run_record_query(FakeProvider(rows, nodes=RAVI_NODES), CONTEXT, q(where=[{"any_of": [
        {"person": {"ids": ["gone-1"]}}, {"person": {"ids": ["ama"]}}]}]))
    assert result.total >= 1
    assert not any("search_entities" in n for n in result.notes)


async def test_only_records_the_user_can_open_are_told_as_without_a_value_or_not_judged(readable: set[str]) -> None:
    rows = [_created(i, MAR_1, labels=["x"], components=None, fixVersions=None) for i in range(6)]
    for row in rows[2:]:
        row.update(recordType="FILE", ticket=None)
    readable.update(r["_key"] for r in (rows[0], rows[2], rows[3]))
    by_label = await run_record_query(FakeProvider(rows), CONTEXT, q(group_by={"field": "labels"}, limit=0))
    assert (by_label.total, _counts(by_label)) == (3, [("x", 1)])
    assert [(g.label, g.count) for g in by_label.unassigned] == [("(no labels kept)", 2)]
    unsure = [{"any_of": [{"field": "component", "in": ["c"]}, {"field": "release", "in": ["1"]}]}]
    result = await run_record_query(FakeProvider(rows), CONTEXT, q(where=unsure, limit=0))
    assert (result.unknown, result.unjudged) == ({"component": 1, "release": 1}, 1)
    assert result.never_carried == {"component": 2, "release": 2}
