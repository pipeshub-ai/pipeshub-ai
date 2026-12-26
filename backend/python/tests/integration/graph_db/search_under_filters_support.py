"""Search under people and dates on a real graph.

``RetrievalService.search_with_filters`` runs with the real graph store, the real access reads and the real read gate.
Only the vector index and the publications store are stand-ins, at their interfaces.

``Store`` is the protocol of ``title_store_support``: ``load``, ``org(o)``, ``scope(o)`` and ``provider``.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.modules.retrieval import search_trace
from app.modules.retrieval.allowed_scope import ScopeFlights
from app.modules.retrieval.retrieval_service import RetrievalService
from harness_core.knowledge.publications import Audience, Principal, Publication
from tests.support.ai_mode_config import resolver_ready
from tests.unit.modules.retrieval.people_oracle import token
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    LENA,
    MEI,
    ORG_A,
    PRIYA,
    Edge,
    World,
    build_spec_world,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.integration.graph_db.title_store_support import Store

LOG = logging.getLogger("search-under-filters-it")
_PDF = "application/pdf"

# Records added to the spec world. X1 is Priya's pdf that only Arjun may open; Q1 her pdf every member reads; M1 a
# record only Mei reads; O1 a page by Lena only Arjun reads.
X1, Q1, M1, O1 = "X1", "Q1", "M1", "O1"
AUTHOR_PRIYA = [{"roles": ["author"], "ids": [PRIYA]}]
AUTHOR_LENA = [{"roles": ["author"], "ids": [LENA]}]


def search_world() -> World:
    """The spec world (every record indexed and searchable) plus records only some readers may open."""
    world = build_spec_world()
    # The search lists a record only with a mime type, and a file only with its type node: as the connectors write them.
    for rec in world.records.values():
        if rec["recordType"] == "FILE":
            rec.update(extension="txt", mimeType="text/plain")
        else:
            rec["mimeType"] = "text/html"
    world.records.update({
        X1: {"id": X1, "org": ORG_A, "recordType": "FILE", "created": 3000, "updated": 3000, "extension": "pdf", "mimeType": _PDF},
        Q1: {"id": Q1, "org": ORG_A, "recordType": "FILE", "created": 3100, "updated": 3100, "extension": "pdf", "mimeType": _PDF},
        M1: {"id": M1, "org": ORG_A, "recordType": "FILE", "created": 3200, "updated": 3200, "extension": "pdf", "mimeType": _PDF},
        O1: {"id": O1, "org": ORG_A, "recordType": "WEBPAGE", "created": 3300, "updated": 3300},
    })
    world.edges += [
        Edge("records", X1, "users", PRIYA, "AUTHORED_BY"),
        Edge("records", Q1, "users", PRIYA, "AUTHORED_BY"),
        Edge("records", M1, "users", PRIYA, "AUTHORED_BY"),
        Edge("records", O1, "person", LENA, "AUTHORED_BY"),
    ]
    world.grants += [
        {"kind": "user", "user": ARJUN, "record": X1},
        {"kind": "org", "org": ORG_A, "record": Q1},
        {"kind": "user", "user": MEI, "record": M1},
        {"kind": "user", "user": ARJUN, "record": O1},
    ]
    return world


def vrid(record_id: str) -> str:
    return f"v-{record_id}"


# ---- stand-ins at their interfaces ------------------------------------------------------------------------------------


class Publications:
    """The publications store at the interface retrieval reads (``enabled``, ``principal``, ``published_map``,
    ``admitting``):
    ``published[user token] = [record id]``, each disclosed with mode ``full``."""

    def __init__(self, store: Store, world: World, published: dict[str, list[str]] | None = None, *, on: bool = False) -> None:
        self.store, self.world, self.published, self.on = store, world, published or {}, on

    async def enabled(self) -> bool:
        return self.on

    async def principal(self, user_id: str | None, org_id: str) -> Principal | None:
        return Principal(org_id=org_id, user_id=user_id) if user_id else None

    async def published_map(self, principal: Principal, filters: Any = None, time_range: Any = None) -> dict:  # noqa: ANN401
        if time_range:
            return {}
        out = {}
        for rid in self.published.get(principal.user_id, []):
            publication = Publication(
                id=f"pub-{rid}", org_id=principal.org_id, container_id=f"c-{rid}", audience=Audience(user_ids=frozenset({principal.user_id})),
                mode="full", created_by="owner", created_at_ms=1,
            )
            out[self.world.records[rid].get("vrid") or vrid(rid)] = (rid, publication)
        return out

    async def admitting(self, principal: Principal) -> tuple[Publication, ...]:
        return tuple(publication for _, publication in (await self.published_map(principal)).values())


class VectorIndex:
    """The vector index at its interface: every searchable record of the org holds one passage, and a search returns
    the passages its filter admits (by virtual record id when the filter names them, else every one, as a container
    filter leaves the access check to the hits)."""

    def __init__(self, world: World, store: Store) -> None:
        self.world, self.store = world, store
        self.supports_scope_filter = False
        # The records the index finds for the query (None: every indexed one).
        self.only: set[str] | None = None

    def get_capabilities(self) -> MagicMock:
        caps = MagicMock()
        caps.supports_sparse_vectors = False
        caps.supports_server_side_text_search = False
        return caps

    def get_service_name(self) -> str:
        return "fake"

    async def filter_collection(self, must: dict | None = None, should: Any = None, **_kw: Any) -> dict:  # noqa: ANN401
        return {"must": dict(must or {}), "should": should}

    def org_vrids(self, org_id: str) -> list[str]:
        orgs = {self.store.org(o): o for o in self.world.orgs}
        world_org = orgs.get(org_id)
        return sorted(
            rec.get("vrid") or vrid(r) for r, rec in self.world.records.items()
            # Indexed content: a COMPLETED copy, or one that keeps an earlier indexed copy (``hasIndexedCopy``). Keyed on
            # COMPLETED alone, a hidden COMPLETED copy supplied the vector of a vrid whose readable copy is only
            # ``indexedCopy``, and the deleted world lost it.
            if rec["org"] == world_org
            and ((rec.get("status") or "COMPLETED") == "COMPLETED" or rec.get("indexedCopy") is True)
            and (self.only is None or r in self.only)
        )

    async def search(self, queries: list[str], filter: dict, limit: int, org_id: str, *_a: Any, **_kw: Any) -> list[dict]:  # noqa: A002, ANN401
        must = (filter or {}).get("must") or {}
        named = must.get("virtualRecordId")
        vids = sorted(set(named) & set(self.org_vrids(org_id))) if named is not None else self.org_vrids(org_id)
        return [
            {"metadata": {"virtualRecordId": v, "orgId": org_id, "point_id": f"pt-{v}", "blockIndex": 0, "isBlockGroup": False},
             "score": 1.0 - n / 1000, "content": f"passage of {v}"}
            for n, v in enumerate(vids[: max(1, limit)])
        ]


def retrieval_for(store: Store, world: World, publications: Publications | None = None) -> RetrievalService:
    """A real ``RetrievalService`` on the store's graph, with the stand-in index and publications."""
    registry = MagicMock()
    registry.strategy_name = "single"
    registry.resolve_for_query = AsyncMock(return_value=["records"])
    config = MagicMock()
    config.get_config = AsyncMock(return_value={})
    resolver_ready(config)  # the search tool asks the AI-mode resolver; no AI models document saved is a cloud turn
    index = VectorIndex(world, store)
    retrieval = RetrievalService(LOG, config, registry, index, store.provider, MagicMock())
    retrieval.publications = publications or Publications(store, world)
    retrieval._execute_parallel_searches = index.search  # type: ignore[method-assign]
    retrieval._excluded_demo_apps = AsyncMock(return_value=frozenset())  # type: ignore[method-assign]
    return retrieval


# ---- the golden parity of search_with_filters --------------------------------------------------------------------------


@dataclass
class Case:
    name: str
    reader: str = MEI
    filter_groups: dict[str, Any] = field(default_factory=dict)
    caller: str | None = None
    published: dict[str, list[str]] | None = None
    publications_on: bool = False
    time_range: dict[str, int] | None = None
    scan_cap: int | None = None
    people_k: int | None = None
    # The org the search runs in: the reader's own, as the route binds it from the token.
    org: str = ORG_A


def parity_cases(store: Store) -> list[Case]:
    """Unfiltered, selection, publications (own and delegated), people, dates and too broad."""
    app = f"app-{store.org(ORG_A)}"
    return [
        Case("unfiltered"),
        Case("apps", filter_groups={"apps": [app]}),
        Case("selection_records", filter_groups={"records": [M1, P1_ID]}),
        Case("strict_empty", filter_groups={"apps": [], "strictScope": True}),
        Case("publications_own", published={token(MEI): [X1]}, publications_on=True),
        Case("publications_delegated", caller=ARJUN, published={token(ARJUN): [M1]}, publications_on=True),
        Case("publications_delegated_people", caller=ARJUN, published={token(ARJUN): [M1]}, publications_on=True,
             filter_groups={"people": AUTHOR_PRIYA}),
        Case("delegated_off", caller=ARJUN),
        Case("people", filter_groups={"people": AUTHOR_PRIYA}),
        Case("people_nobody", filter_groups={"people": [{"roles": ["author"], "ids": ["u-nobody"]}]}),
        Case("dates_only", time_range={"source_created_after_ms": 2400}),
        Case("too_broad", filter_groups={"people": AUTHOR_PRIYA}, scan_cap=1, people_k=1),
        Case("people_with_apps", filter_groups={"people": AUTHOR_PRIYA, "apps": [app]}),
    ]


P1_ID = "P1"


def _unmap(store: Store, world: World, value: Any) -> Any:  # noqa: ANN401
    """``value`` with the store's org ids read back as the world's."""
    text = json.dumps(value, sort_keys=True, default=str)
    for org in world.orgs:
        text = text.replace(store.org(org), org)
    return json.loads(text)


def summarize(response: dict[str, Any], path: str | None) -> dict[str, Any]:
    results = response.get("searchResults") or []
    return {
        "status": response.get("status"),
        "status_code": response.get("status_code"),
        "message": response.get("message"),
        "vrids": sorted({(r.get("metadata") or {}).get("virtualRecordId") for r in results if isinstance(r, dict)} - {None}),
        "records": sorted({(r.get("metadata") or {}).get("recordId") for r in results if isinstance(r, dict)} - {None}),
        "publications": sorted({(r.get("metadata") or {}).get("publicationId") for r in results if isinstance(r, dict)} - {None}),
        "map": sorted((response.get("virtual_to_record_map") or {}).keys()),
        "notices": response.get("accessNotices"),
        "incomplete": response.get("searchIncomplete"),
        "path": path,
    }


@contextlib.contextmanager
def _scan_cap(store: Store, cap: int | None) -> Iterator[None]:
    """The store's candidate scan cap, set to ``cap`` for one search."""
    if cap is None:
        yield
        return
    module = sys.modules[type(store.provider).__module__] if store.kind != "postgres" else sys.modules[
        "app.services.graph_db.postgres.entity_access"]
    saved = module.ENTITY_CANDIDATE_SCAN_CAP
    module.ENTITY_CANDIDATE_SCAN_CAP = cap
    try:
        yield
    finally:
        module.ENTITY_CANDIDATE_SCAN_CAP = saved


@contextlib.contextmanager
def _people_k(k: int | None) -> Iterator[None]:
    """The people filter's bound (``RECORD_FILTER_K``: past it the record-filter engine answers too broad), set to ``k``
    for one search."""
    if k is None:
        yield
        return
    saved = os.environ.get("RECORD_FILTER_K")
    os.environ["RECORD_FILTER_K"] = str(k)
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("RECORD_FILTER_K", None)
        else:
            os.environ["RECORD_FILTER_K"] = saved


async def run_case(store: Store, world: World, case: Case, *, shared: bool = False) -> dict[str, Any]:
    publications = Publications(store, world, case.published, on=case.publications_on)
    retrieval = retrieval_for(store, world, publications)
    groups = json.loads(json.dumps(case.filter_groups))
    with store.scope(case.org), _scan_cap(store, case.scan_cap), _people_k(case.people_k), search_trace.recording() as trace:
        response = await retrieval.search_with_filters(
            queries=["report"], user_id=token(case.reader), org_id=store.org(case.org), filter_groups=groups, limit=50,
            time_range=case.time_range, caller_user_id=token(case.caller) if case.caller else None,
            people_self_user_id=token(case.reader), **({"scope_flights": ScopeFlights()} if shared else {}),
        )
    path = trace.calls[0].path if trace.calls else None
    return _unmap(store, world, summarize(response, path))


GOLDEN = os.path.join(os.path.dirname(__file__), "goldens", "search_with_filters_parity.json")


async def check_search_with_filters_golden_parity(store: Store) -> None:
    """Every case answers as recorded on the tree before ``allowed_scope`` was factored out of the search."""
    world = search_world()
    await store.load(world)
    got = {case.name: await run_case(store, world, case) for case in parity_cases(store)}
    record_to = os.environ.get("SEARCH_PARITY_RECORD")
    if record_to:
        with open(record_to, "w", encoding="utf-8") as fh:
            json.dump({store.kind: got}, fh, indent=1, sort_keys=True)
        return
    with open(GOLDEN, encoding="utf-8") as fh:
        golden = json.load(fh)[store.kind]
    # the goldens must be able to fail: some cases list records and the filtered ones list fewer
    assert golden["unfiltered"]["vrids"] and golden["people"]["vrids"]
    assert set(golden["people"]["vrids"]) < set(golden["unfiltered"]["vrids"])
    # every case is compared before failing, so one run names every case that differs
    differ = [f"{store.kind} {name}: {summary} != {golden[name]}" for name, summary in got.items() if summary != golden[name]]
    assert not differ, "\n".join(differ)
    # The same answers with the scope taken from a tool call's shared flights (under people).
    for case in parity_cases(store):
        shared = await run_case(store, world, case, shared=True)
        assert shared == golden[case.name], f"{store.kind} {case.name} (shared scope): {shared} != {golden[case.name]}"


async def check_the_engine_runs_only_under_people(store: Store, monkeypatch: Any) -> None:  # noqa: ANN401
    """The record-filter engine sits on top of the permission model and changes nothing without a people filter: every
    parity case without ``people`` builds no engine (and so takes the pre-feature path its golden pins), and every case
    with ``people`` builds one (the count is not vacuous)."""
    from app.modules.retrieval import retrieval_service

    built: list[str] = []
    real = retrieval_service.Engine

    class CountingEngine(real):  # type: ignore[misc, valid-type]
        def __init__(self, *a: Any, **k: Any) -> None:  # noqa: ANN401
            built.append("engine")
            super().__init__(*a, **k)

    monkeypatch.setattr(retrieval_service, "Engine", CountingEngine)
    world = search_world()
    await store.load(world)
    runs: dict[str, int] = {}
    for case in parity_cases(store):
        before = len(built)
        await run_case(store, world, case)
        runs[case.name] = len(built) - before
    with_people = {c.name for c in parity_cases(store) if "people" in c.filter_groups}
    assert with_people, "no case with people: the check proves nothing"
    # A people filter naming no one resolves to no person, so it may answer before an engine is built.
    wrong = {n: c for n, c in runs.items()
             if (n not in with_people and c > 0) or (n in with_people and n != "people_nobody" and c == 0)}
    assert not wrong, f"{store.kind}: engine runs per case {runs} (people cases {sorted(with_people)})"


__all__ = [
    "AUTHOR_LENA", "AUTHOR_PRIYA", "M1", "O1", "Q1", "X1", "Case", "Publications", "VectorIndex",
    "check_search_with_filters_golden_parity", "check_the_engine_runs_only_under_people", "parity_cases", "retrieval_for", "run_case", "search_world", "vrid",
]
