"""Checks the record rows tests share: ask the engine as a viewer, page through, and compare with the oracle or a twin."""

from __future__ import annotations

import datetime
import time
from collections import Counter
from typing import Any

from app.modules.record_rows.engine import RowsRequest, compute_rows
from app.modules.record_rows.ext import NO_ROWS_EXT
from tests.support.record_rows_world import RowsGraph, answer_view, expected


async def ask(graph: RowsGraph, user: str, body: dict[str, Any], *, ext: Any = None, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
    ext = ext or NO_ROWS_EXT
    req = RowsRequest.parse(body, ext)
    return await compute_rows(graph, ext, req, org_id=graph.ns.org, user_id=graph.ns.id(user),
                              config_service=None, deadline=time.monotonic() + 60, **kw)


async def all_pages(graph: RowsGraph, user: str, body: dict[str, Any], *, ext: Any = None) -> list[dict[str, Any]]:  # noqa: ANN401
    pages = [await ask(graph, user, body, ext=ext)]
    while pages[-1]["nextCursor"]:
        assert len(pages) < 1_000
        pages.append(await ask(graph, user, {**body, "cursor": pages[-1]["nextCursor"]}, ext=ext))
    return pages


def bodies(graph: RowsGraph) -> list[dict[str, Any]]:
    apps = sorted(graph.apps)
    return [
        {"columns": ["recordName", "connector", "updatedAt", "mimeType"], "groupBy": ["connector", "month(updatedAt)"], "limit": 7},
        {"filters": {"apps": apps[:1]}, "groupBy": ["mimeType"], "sort": {"column": "recordName", "order": "asc"}, "limit": 5},
        {"filters": {"mimeTypes": ["application/pdf", "text/plain"], "updatedAfterMs": 1_764_547_200_000 + 30 * 86_400_000},
         "groupBy": ["connector"], "limit": 200},
    ]


def oracle_docs(graph: RowsGraph, user: str, body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The oracle's documents for ``body``: its cited copy per document, then the body's own filters on that copy."""
    return oracle_docs_in(graph.graph, graph.ns.id(user), graph.ns.org, body)


def oracle_docs_in(graph: dict[str, Any], user_key: str, org_id: str, body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``oracle_docs`` over a compiled graph (as a store holds it)."""
    filters = body.get("filters") or {}
    # unscoped reads every app of the org: a record in no app of the org (an upload filed nowhere) is never a row. Nor is a record of an
    # asked app the world does not hold (the ArangoDB schema refuses an app whose access limit it does not know, ``layers.arango_graph``)
    apps = {n["id"]: n["props"].get("orgId") for n in graph["nodes"] if n["kind"] == "App"}
    asked = filters.get("apps")
    scope = frozenset(a for a in asked if a in apps) if asked else frozenset(a for a, org in apps.items() if org == org_id)
    docs = expected(graph, user_key, org_id, scope=scope)
    mimes, after = filters.get("mimeTypes"), filters.get("updatedAfterMs")
    return {v: d for v, d in docs.items()
            if (mimes is None or d.get("mimeType") in mimes) and (after is None or d["sourceLastModifiedTimestamp"] >= after)}


DEFAULT_COLUMNS = ("recordName", "webUrl", "connector", "updatedAt")


def expected_rows(graph: dict[str, Any], docs: dict[str, dict[str, Any]], body: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows ``body`` must answer over ``docs``, every page joined, written from the contract rather than the engine:
    the asked columns plus ``recordId``, in the asked order (no value last, record id ascending on ties)."""
    apps = {n["id"]: n["props"].get("name") for n in graph["nodes"] if n["kind"] == "App"}
    types = {n["id"]: n["props"].get("type") for n in graph["nodes"] if n["kind"] == "App"}

    def value(d: dict[str, Any], column: str) -> Any:  # noqa: ANN401
        if column == "connector":
            return {"id": d["connectorId"], "name": apps.get(d["connectorId"])} if d.get("connectorId") else None
        if column == "webUrl":  # the source's link only when the record's app is of the source the record names, and that source keeps links
            keeps = d["connectorName"] == types.get(d.get("connectorId")) == "DRIVE"
            return d["webUrl"] if keeps else f"/record/{d['_key']}"
        if column == "updatedAt":
            return d.get("sourceLastModifiedTimestamp") or d.get("updatedAtTimestamp")
        if column == "createdAt":
            return d.get("sourceCreatedAtTimestamp") or d.get("createdAtTimestamp")
        return d.get(column)

    sort = body.get("sort", {"column": "updatedAt", "order": "desc"})
    ranked = sorted((d for d in docs.values() if value(d, sort["column"]) is not None), key=lambda d: d["_key"])
    ranked.sort(key=lambda d: value(d, sort["column"]), reverse=sort.get("order", "desc") == "desc")  # stable: ids stay ascending
    ranked += sorted((d for d in docs.values() if value(d, sort["column"]) is None), key=lambda d: d["_key"])
    columns = [c for c in body.get("columns", DEFAULT_COLUMNS) if c != "recordId"]
    return [{"recordId": d["_key"], **{c: value(d, c) for c in columns}} for d in ranked]


def group_counts(docs: dict[str, dict[str, Any]], group_by: list[str]) -> Counter:
    def value(d: dict[str, Any], g: str) -> Any:  # noqa: ANN401
        if g == "connector":
            return d.get("connectorId")
        if g == "month(updatedAt)":
            return datetime.datetime.fromtimestamp(d["sourceLastModifiedTimestamp"] / 1000, tz=datetime.UTC).strftime("%Y-%m")
        return d.get(g)
    return Counter(tuple(value(d, g) for g in group_by) for d in docs.values())


async def assert_matches_oracle(graph: RowsGraph, user: str, body: dict[str, Any], ext: Any = None) -> int:  # noqa: ANN401
    """Every page of ``body`` for ``user`` against the oracle: the same documents, each the oracle's cited copy, the
    total and group counts over them, nothing on later pages but rows, never a stub or a record not indexed. Returns
    how many documents the oracle expects."""
    want = oracle_docs(graph, user, body)
    pages = await all_pages(graph, user, body, ext=ext)
    rows = [r for p in pages for r in p["rows"]]
    got = {graph.records[r["recordId"]]["virtualRecordId"]: r["recordId"] for r in rows}
    assert len(got) == len(rows), f"{user}: a document listed twice"
    over, under = set(got) - set(want), set(want) - set(got)
    assert not over and not under, f"{user} {body}: over-admits {sorted(over)}, under-admits {sorted(under)}"
    assert got == {v: d["_key"] for v, d in want.items()}, f"{user}: not the oracle's cited copy"
    assert pages[0]["total"] == len(want), f"{user}: total {pages[0]['total']} != {len(want)}"
    assert rows == expected_rows(graph.graph, want, body), f"{user} {body}: row values or order"
    group_by = body.get("groupBy") or []
    assert {tuple(g["key"][k] for k in group_by): g["count"] for g in pages[0]["groups"]} == dict(group_counts(want, group_by))
    assert all("total" not in p and "groups" not in p for p in pages[1:]), "later pages carry no total or groups"
    for r in rows:
        rec = graph.records[r["recordId"]]
        assert not rec.get("isPlaceholder") and (rec.get("indexingStatus") == "COMPLETED" or rec.get("hasIndexedCopy"))
    return len(want)


async def assert_twin_answers_equal(base: RowsGraph, twin: RowsGraph, user: str, bodies: list[dict[str, Any]]) -> None:
    for body in bodies:
        want = [answer_view(p) for p in await all_pages(base, user, body)]
        got = [answer_view(p) for p in await all_pages(twin, user, body)]
        assert got == want, f"{user} {body}: the answer moved with records the viewer cannot open"
