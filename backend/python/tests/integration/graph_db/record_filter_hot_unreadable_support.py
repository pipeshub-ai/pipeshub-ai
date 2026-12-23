"""A person with more records the reader cannot read than the people scan cap (10 050 by default), beside a namesake
the reader does read: the people filter answers exactly as in the world without the unreadable records.

The search runs through ``search_with_filters`` (the record-filter engine is the only path under people) and the engine
under each driver. No read may load the person's records before the access check: the store's entity candidate scan
(``get_entity_candidate_records``), which did that, must not run at all. The only difference allowed between the full
and the deleted world is the engine's deadline, and never for an unknown person id.
"""
from __future__ import annotations

import json
import os
from typing import Any

from app.exceptions.fastapi_responses import Status
from tests.integration.graph_db import record_filter_review_support as review
from tests.integration.graph_db.search_under_filters_support import Case, run_case
from tests.unit.modules.retrieval.people_world import Edge, World, _rec, _user

ORG, OTHER = review.ORG, review.OTHER
READER, HOLDER = review.READER, review.HOLDER
PRIYA, NAMESAKE = "u-hot-priya", "p-hot-priya"
UNKNOWN = "u-hot-nobody"
HOT = int(os.environ.get("HOT_UNREADABLE_N") or 10_050)
READABLE_OWN = 5


def gen(hot: int = HOT) -> World:
    """Priya: ``hot`` records only HOLDER reads and READABLE_OWN the org reads. Her namesake (a person node with her
    name and another address): three the org reads, two only HOLDER reads. Each record has its own virtual record id."""
    w = World(orgs=[ORG, OTHER])
    w.users = {READER: _user(READER, ORG, "reader@hot.test"), HOLDER: _user(HOLDER, ORG, "holder@hot.test"),
               PRIYA: _user(PRIYA, ORG, "priya@hot.test")}
    w.person_nodes = {NAMESAKE: _user(NAMESAKE, ORG, "priya@elsewhere.test")}

    def add(rid: str, author: str, coll: str, readable: bool) -> None:
        rec = _rec(rid, ORG, "FILE", 2000, 3000)
        rec["vrid"] = f"v-{rid}"
        w.records[rid] = rec
        w.grants.append({"kind": "org", "org": ORG, "record": rid} if readable else {"kind": "user", "user": HOLDER, "record": rid})
        w.edges.append(Edge("records", rid, coll, author, "AUTHORED_BY"))

    for i in range(hot):
        add(f"rh-{i:05d}", PRIYA, "users", False)
    for i in range(READABLE_OWN):
        add(f"rp-{i}", PRIYA, "users", True)
    for i in range(3):
        add(f"rn-{i}", NAMESAKE, "person", True)
    for i in range(2):
        add(f"rnx-{i}", NAMESAKE, "person", False)
    return w


def readable(w: World) -> set[str]:
    return {g["record"] for g in w.grants if g.get("kind") == "org" and g.get("record")}


QUERIES: list[dict[str, Any]] = [
    {"name": "priya", "people": [{"roles": ["author"], "ids": [PRIYA]}]},
    {"name": "priya_email", "people": [{"roles": ["author"], "emails": ["priya@hot.test"]}]},
    {"name": "namesake", "people": [{"roles": ["author"], "ids": [NAMESAKE]}]},
    {"name": "priya_or_namesake", "people": [{"roles": ["author"], "ids": [PRIYA, NAMESAKE]}]},
    {"name": "unknown_id", "people": [{"roles": ["author"], "ids": [UNKNOWN]}]},
]


async def _run_world(store: Any, w: World, monkeypatch: Any, scans: list[Any]) -> dict[str, Any]:  # noqa: ANN401
    await store.load(w)
    provider = store.provider
    original = provider.get_entity_candidate_records

    async def counted(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        scans.append(a[:1])
        return await original(*a, **k)

    monkeypatch.setattr(provider, "get_entity_candidate_records", counted)
    out: dict[str, Any] = {}
    try:
        for q in QUERIES:
            r: dict[str, Any] = {f"engine_{d}": await review.engine_run(store, q, d, monkeypatch) for d in review.DRIVERS}
            monkeypatch.delenv("RECORD_FILTER_DRIVER", raising=False)
            s = await run_case(store, w, Case(q["name"], reader=READER, filter_groups={"people": q["people"]}, org=ORG))
            s.pop("path", None)
            r["search"] = s
            out[q["name"]] = r
    finally:
        monkeypatch.setattr(provider, "get_entity_candidate_records", original)
        await store.clear(w)
    return out


def _timed_out(answer: dict[str, Any]) -> bool:
    return answer.get("outcome") == "timeout" or answer.get("status") == Status.SEARCH_TIMED_OUT.value


async def probe_store(store: Any, monkeypatch: Any, hot: int = HOT) -> tuple[list[str], dict[str, Any]]:  # noqa: ANN401
    """(problems, the full world's answers). A problem: any answer of the full world that differs from the deleted
    world's (a deadline on the full world is allowed, except for the unknown id), an engine answer that is not the
    reader's own matches, or a run of the entity candidate scan."""
    review.install(monkeypatch)
    w = gen(hot)
    keep = readable(w)
    scans: list[Any] = []
    full = await _run_world(store, w, monkeypatch, scans)
    dele = await _run_world(store, review.deleted(w, keep), monkeypatch, scans)
    problems: list[str] = []
    if scans:
        problems.append(f"the entity candidate scan ran {len(scans)} times")
    want = {
        "priya": {f"v-rp-{i}" for i in range(READABLE_OWN)},
        "priya_email": {f"v-rp-{i}" for i in range(READABLE_OWN)},
        "namesake": {f"v-rn-{i}" for i in range(3)},
        "priya_or_namesake": {f"v-rp-{i}" for i in range(READABLE_OWN)} | {f"v-rn-{i}" for i in range(3)},
        "unknown_id": set(),
    }
    for q in QUERIES:
        name = q["name"]
        for key in (*(f"engine_{d}" for d in review.DRIVERS), "search"):
            f, d = full[name][key], dele[name][key]
            if f == d:
                continue
            if _timed_out(f) and name != "unknown_id":
                continue
            problems.append(f"{name} {key} FULL-vs-DELETED: full={json.dumps(f)[:400]} deleted={json.dumps(d)[:400]}")
        for drv in review.DRIVERS:
            got = full[name][f"engine_{drv}"]
            if _timed_out(got) and name != "unknown_id":
                continue
            if got.get("outcome") != "ok" or set(got.get("m", {})) != want[name]:
                problems.append(f"{name} engine_{drv} MODEL: got={json.dumps(got)[:400]} want={sorted(want[name])}")
        got_vrids = set(full[name]["search"].get("vrids") or ())
        if _timed_out(full[name]["search"]) and (got_vrids or full[name]["search"].get("records")):
            problems.append(f"{name} search TIMED-OUT-WITH-ANSWERS: {json.dumps(full[name]['search'])[:400]}")
        if not _timed_out(full[name]["search"]) and not got_vrids <= want[name]:
            problems.append(f"{name} search LEAK: {sorted(got_vrids - want[name])[:6]}")
    return problems, full


__all__ = ["HOT", "probe_store"]
