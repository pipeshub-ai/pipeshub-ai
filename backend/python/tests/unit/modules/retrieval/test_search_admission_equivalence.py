"""``SearchAdmission``: what one search admits, apart from relevance, checked against a reference model of the
rules over generated worlds, hits and non-hits.

Each world holds records (copies share a virtual record id) in apps a person may or may not reach, with taxonomy
terms, dates, record groups, an indexing status, placeholders and grants for two people: the principal and, for a
search on a caller's behalf, the caller. A request draws the narrowing a search can carry: apps, a department, a
time range, a selection scope, the caller's virtual record ids, an entity filter, apps the person left out,
publications, and a delegated caller. The graph's two primitives are faked from the world (the enumerated scope
and the one access check, the latter run by the real ``check_access`` over rows); the vector store returns every
point its filter allows, so relevance never decides.

Three things must hold in every world:
1. the search's hits are exactly the reference model's admitted ids among what the store returned;
2. ``admit`` over every id of the world (hits and non-hits) equals the reference model;
3. for any id, a search narrowed to it alone returns it exactly when ``admit`` admits it.
A broken model (one that forgets the time range) must disagree on the same worlds.

Seeds: 0..149 fixed, plus 40 fresh ones per run (printed on failure; set ``ADMISSION_SEED`` to replay one).
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import random
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.modules.retrieval.retrieved_review import ReviewAdmission
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from harness_core.knowledge.publications import ScopeInputs, effective_scope
from tests.support.settle import settle

ORG = "o1"
APPS = ("a1", "a2", "a3")
DEPTS = ("hr", "eng")
GROUPS = ("g1", "g2")
VRIDS = tuple(f"v{i}" for i in range(7))
FIXED = list(range(150))
# Fresh per run, the same in every xdist worker of the run (each collects the same ids).
_RUN = os.environ.get("PYTEST_XDIST_TESTRUNUID") or str(random.SystemRandom().random())
FRESH = [random.Random(f"{_RUN}:{i}").randrange(10**6, 10**9) for i in range(40)]
SEEDS = [int(os.environ["ADMISSION_SEED"])] if os.environ.get("ADMISSION_SEED") else FIXED + FRESH


@dataclass(frozen=True)
class Rec:
    rid: str
    vrid: str
    app: str
    dept: str
    ts: int
    indexed: bool
    placeholder: bool
    groups: frozenset[str]
    readers: frozenset[str]


@dataclass
class Req:
    apps: list[str] | None = None
    dept: str | None = None
    time_range: dict[str, int] | None = None
    group: str | None = None
    caller_vrids: list[str] | None = None
    entity_vrids: list[str] | None = None
    excluded: frozenset[str] = frozenset()
    publications: bool = False
    delegated: bool = False
    containers: bool = False
    #: The vector store returns points outside its own filter, as a store can.
    leaky: bool = False


@dataclass
class World:
    records: list[Rec]
    user_apps: dict[str, frozenset[str]]
    published: dict[str, dict[str, tuple[str, Any]]] = field(default_factory=dict)  # audience -> vrid -> (rid, pub)


def _world(seed: int) -> tuple[World, Req]:
    rng = random.Random(seed)
    records = [
        Rec(
            rid=f"r{n:02d}", vrid=rng.choice(VRIDS), app=rng.choice(APPS), dept=rng.choice(DEPTS),
            ts=rng.randint(0, 100), indexed=rng.random() < 0.8, placeholder=rng.random() < 0.1,
            groups=frozenset(rng.sample(GROUPS, rng.randint(0, 2))),
            readers=frozenset(p for p in ("u", "c") if rng.random() < 0.7),
        )
        for n in range(rng.randint(3, 14))
    ]
    world = World(records, {p: frozenset(rng.sample(APPS, rng.randint(1, 3))) for p in ("u", "c")})
    req = Req(containers=rng.random() < 0.3)
    if rng.random() < 0.4:
        req.apps = rng.sample(APPS, rng.randint(1, 2))
    if rng.random() < 0.3:
        req.caller_vrids = rng.sample(VRIDS, rng.randint(1, 4))
    if rng.random() < 0.2:
        req.entity_vrids = rng.sample(VRIDS, rng.randint(1, 5))
    if not req.containers:
        if rng.random() < 0.3:
            req.dept = rng.choice(DEPTS)
        if rng.random() < 0.3:
            lo = rng.randint(0, 60)
            hi = lo + rng.randint(10, 40)
            # The graph's own keys, and either bound alone as well as both.
            bounds = rng.choice(((AFTER, BEFORE), (AFTER,), (BEFORE,)))
            req.time_range = {key: lo if key == AFTER else hi for key in bounds}
        if rng.random() < 0.3:
            req.group = rng.choice(GROUPS)
        if rng.random() < 0.2:
            req.excluded = frozenset(rng.sample(APPS, 1))
        req.publications = rng.random() < 0.4
        req.delegated = req.publications and rng.random() < 0.5
        if req.publications:
            for audience in ("u", "c"):
                pool = [r for r in records if not r.placeholder]
                picks = rng.sample(pool, min(len(pool), rng.randint(0, 3)))
                world.published[audience] = {
                    r.vrid: (r.rid, SimpleNamespace(id=f"p-{audience}", mode="answer_only")) for r in picks
                }
    elif rng.random() < 0.3:
        # A selection scope bounds the container path's access check too.
        req.group = rng.choice(GROUPS)
    return world, req


def _filters(req: Req) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if req.apps is not None:
        out["apps"] = list(req.apps)
    if req.dept is not None:
        out["departments"] = [req.dept]
    return out


AFTER, BEFORE = "source_created_after_ms", "source_created_before_ms"


def _within(time_range: dict[str, int], ts: int) -> bool:
    """Each bound applied on its own, inclusive, as the graph applies them."""
    return time_range.get(AFTER, ts) <= ts <= time_range.get(BEFORE, ts)


def _enumerate(world: World, who: str, filters: dict[str, Any], time_range: Any, excluded: frozenset[str]) -> dict[str, str]:  # noqa: ANN401
    """The graph's enumerated scope: records in the person's apps and the request's filters (no grant check)."""
    out: dict[str, str] = {}
    for r in sorted(world.records, key=lambda r: r.rid):
        if r.placeholder or r.app not in world.user_apps[who] or r.app in excluded:
            continue
        if filters.get("apps") is not None and r.app not in filters["apps"]:
            continue
        if filters.get("departments") and r.dept not in filters["departments"]:
            continue
        if time_range and not _within(time_range, r.ts):
            continue
        out.setdefault(r.vrid, r.rid)
    return out


def _rows(world: World, who: str, node_ids: list[str], vrids: list[str]) -> list[dict[str, Any]]:
    return [
        {"id": r.rid, "vrid": r.vrid, "connectorId": r.app, "groupIds": sorted(r.groups),
         "indexingStatus": "COMPLETED" if r.indexed else "QUEUED",
         **({"isPlaceholder": True} if r.placeholder else {})}
        for r in world.records
        if who in r.readers and (r.rid in node_ids or r.vrid in vrids)
    ]


class _Group:
    def __init__(self, group: str, apps: Any = None) -> None:  # noqa: ANN401
        self.group = group
        # A resolved selection names the apps it touches within what the request asked for.
        self.connector_ids = frozenset(apps if apps is not None else APPS)

    def admits(self, row: dict[str, Any]) -> bool:
        return self.group in (row.get("groupIds") or [])

    def should_clauses(self, *_: Any, **__: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"recordGroupIds": [self.group]}


def reference(world: World, req: Req, *, time_ok: bool = True) -> set[str]:
    """The rules, written apart from the search."""
    tr = req.time_range if time_ok else None
    scopes = [_Group(req.group)] if req.group else []
    narrowing: set[str] | None = None
    for ids in (req.caller_vrids, req.entity_vrids):
        if ids is not None:
            narrowing = set(ids) if narrowing is None else narrowing & set(ids)
    requested = list(dict.fromkeys(req.apps)) if req.apps is not None else None

    def readable_copy(who: str, vrid: str) -> str | None:
        copies = sorted(
            r.rid for r in world.records
            if r.vrid == vrid and who in r.readers and not r.placeholder and r.indexed
            and (requested is None or r.app in requested) and all(s.group in r.groups for s in scopes)
        )
        return copies[0] if copies else None

    def readable(who: str, rid: str) -> bool:
        return any(r.rid == rid and who in r.readers for r in world.records)

    def in_scopes(rid: str) -> bool:
        return all(any(r.rid == rid and s.group in r.groups for r in world.records) for s in scopes)

    if req.containers:
        return {v for v in VRIDS if (narrowing is None or v in narrowing) and readable_copy("u", v)}
    filters = _filters(req)
    own = _enumerate(world, "u", filters, tr, req.excluded)
    published: dict[str, tuple[str, Any]] = {}
    caller_own: dict[str, str] | None = None
    if req.publications:
        audience = "c" if req.delegated else "u"
        if not (filters.get("departments") or tr):
            published = {
                v: pr for v, pr in world.published.get(audience, {}).items()
                if requested is None or next(r.app for r in world.records if r.rid == pr[0]) in requested
            }
        if req.delegated:
            caller_own = _enumerate(world, "c", filters, tr, req.excluded)
    # A reader searching as themselves: their own access is searched alone, and what is published to them beside what
    # that search admitted (``search_with_filters``). A record they cannot read is then shown by its publication.
    apart = {} if caller_own is None else published
    scope = effective_scope(ScopeInputs(principal_own=own, published=apart, caller_own=caller_own))
    out: set[str] = set()
    for v, entry in scope.items():
        if narrowing is not None and v not in narrowing:
            continue
        if entry.publication is not None:
            if in_scopes(entry.value):
                out.add(v)
            continue
        rid = entry.value
        if scopes:
            cited = readable_copy("u", v)
        else:
            cited = rid if (readable("u", rid) and not any(r.rid == rid and r.placeholder for r in world.records)) else readable_copy("u", v)
        if cited is None:
            continue
        if req.delegated and not (readable("c", cited) or readable_copy_any(world, "c", v)):
            continue
        out.add(v)
    if caller_own is None:
        out |= {v for v, (rid, _pub) in published.items() if (narrowing is None or v in narrowing) and in_scopes(rid)}
    return out


def readable_copy_any(world: World, who: str, vrid: str) -> bool:
    return any(r.vrid == vrid and who in r.readers and not r.placeholder and r.indexed for r in world.records)


@pytest.fixture(autouse=True)
def _clear_user_cache():  # noqa: ANN202
    mod._user_cache.clear()
    yield
    mod._user_cache.clear()


@pytest.fixture
def service(logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store):  # noqa: ANN201
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"), patch(
        "app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})
    ):
        registry = MagicMock()
        registry.strategy_name = "single"
        yield mod.RetrievalService(
            logger=logger, config_service=mock_config_service, collection_registry=registry,
            vector_db_service=mock_vector_db_service, graph_provider=mock_graph_provider, blob_store=mock_blob_store,
        )


def _install(service: Any, world: World, req: Req, seen: list[Any]) -> None:  # noqa: ANN401
    graph, vector = service.graph_provider, service.vector_db_service
    service._review_hits = []
    checker = Neo4jProvider.__new__(Neo4jProvider)
    checker.logger = MagicMock()

    async def check_access(user_key: str, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        async def rows(_u: str, _o: str, node_ids: list[str], vrids: list[str], *, access: Any, transaction: Any) -> list:  # noqa: ANN401
            return _rows(world, user_key, node_ids, vrids) if org_id == ORG else []
        checker._kh_v3_accessible_rows = rows
        return await Neo4jProvider.check_access(checker, user_key, org_id, **kw)

    async def enumerate_(user_id: str, org_id: str, filters: Any = None, time_range: Any = None, **kw: Any) -> dict:  # noqa: ANN401
        return _enumerate(world, user_id, filters or {}, time_range, kw.get("exclude_app_ids") or frozenset())

    graph.check_access = AsyncMock(side_effect=check_access)
    graph.get_accessible_virtual_record_ids = AsyncMock(side_effect=enumerate_)
    # No world here gates a connector, so the notice reads none.
    graph.get_knowledge_hub_access_v3 = AsyncMock(return_value={"gated_app_ids": []})
    graph.get_user_by_user_id = AsyncMock(side_effect=lambda user_id, **_: {"_key": user_id, "id": user_id})
    # The search reads its records with ``raise_on_error=True``: a failed read is an outage, not records gone.
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, org_id, *, raise_on_error=False: [
        {"_key": rid, "virtualRecordId": next(r.vrid for r in world.records if r.rid == rid), "origin": "CONNECTOR",
         "recordName": rid, "mimeType": "text/plain", "connectorName": "C", "webUrl": "http://x/" + rid}
        for rid in ids
    ])
    if req.containers:
        async def containers(user_id: str, org_id: str, filters: Any, time_range: Any) -> AccessibleContainers:  # noqa: ANN401
            # The scope the request was read with, echoed as the graph does (a selection widens it to its apps).
            requested = mod.requested_scope_ids(filters)
            return AccessibleContainers(
                app_ids=frozenset(requested or APPS), scope_connector_ids=frozenset(requested) if requested is not None else None,
            )

        graph.get_accessible_containers = AsyncMock(side_effect=containers)
    vector.filter_collection = AsyncMock(side_effect=lambda **kw: kw)

    async def search(queries: Any, filter: Any, limit: Any, org_id: Any, user_id: Any, **_: Any) -> list:  # noqa: A002, ANN401
        allowed = set(VRIDS) if req.leaky else set((filter or {}).get("must", {}).get("virtualRecordId") or VRIDS)
        return [{"score": 0.9, "content": "c", "citationType": "vectordb|document",
                 "metadata": {"virtualRecordId": v, "orgId": ORG, "point_id": f"p-{v}"}} for v in VRIDS if v in allowed]

    service._execute_parallel_searches = AsyncMock(side_effect=search)
    service._excluded_demo_apps = AsyncMock(return_value=req.excluded)
    service._notice_apps = AsyncMock(return_value=[])
    if req.group:
        service._resolve_selection = AsyncMock(return_value=(_Group(req.group, req.apps), [_Group(req.group)]))
    if req.entity_vrids is not None:
        service._entity_filter_virtual_ids = AsyncMock(return_value=(list(req.entity_vrids), None))
    pubs = MagicMock()
    pubs.enabled = AsyncMock(return_value=req.publications)
    pubs.principal = AsyncMock(side_effect=lambda user, org: SimpleNamespace(user_id=user))
    pubs.published_map = AsyncMock(side_effect=lambda principal, filters, time_range: {} if (
        (filters or {}).get("departments") or time_range) else {
        v: pr for v, pr in world.published.get(principal.user_id, {}).items()
        if (filters or {}).get("apps") is None
        or next(r.app for r in world.records if r.rid == pr[0]) in filters["apps"]
    })
    # Every publication in the world is live: the search reads that again before it shows a published hit.
    pubs.admitting = AsyncMock(side_effect=lambda principal: list({
        pub.id: pub for _rid, pub in world.published.get(principal.user_id, {}).values()
    }.values()))
    service.publications = pubs

    async def review(admission: Any, hits: Any, call_id: str, deadline: float) -> None:  # noqa: ANN401
        seen.append(admission)
        service._review_hits.append([h["metadata"]["virtualRecordId"] for h in hits])

    async def by_place(_graph: Any, _org: str, scopes: Any, rids: Any) -> set[str]:  # noqa: ANN401
        return {
            rid for rid in rids for r in world.records
            if r.rid == rid and all(s.admits({"id": rid, "connectorId": r.app, "groupIds": sorted(r.groups)}) for s in scopes)
        }

    places = patch("app.harness.knowledge.scope_overlay.within_scopes_by_place", by_place)
    places.start()
    service._patches = [places]
    # A container world models the container path, which runs only when the deployment turns it on; every other world runs the
    # record-scoped path, the default.
    container_path = patch.object(mod, "SEARCH_CONTAINER_FILTER", req.containers)
    container_path.start()
    service._patches.append(container_path)
    from app import edition_services

    if hasattr(edition_services, "review_search"):
        reviewing = patch.object(edition_services, "review_search", review)
        reviewing.start()
        service._patches.append(reviewing)
        budget = patch.object(edition_services, "review_search_budget", lambda admission: REVIEW_SECONDS)
        budget.start()
        service._patches.append(budget)


async def _search(service: Any, req: Req, vrids: list[str] | None = None, sink: list[Any] | None = None) -> set[str]:  # noqa: ANN401
    groups = _filters(req)
    if req.group:
        groups["recordGroups"] = [req.group]
    if req.entity_vrids is not None:
        groups["entityFilters"] = {"ids": ["e1"]}
    narrowing = vrids if vrids is not None else req.caller_vrids
    result = await service.search_with_filters(
        queries=["q"], user_id="u", org_id=ORG, filter_groups=groups or None, limit=20,
        virtual_record_ids_from_tool=list(narrowing) if narrowing is not None else None,
        time_range=req.time_range, caller_user_id="c" if req.delegated else None,
        **({"admission_sink": sink} if sink is not None else {}),
    )
    return {r["metadata"]["virtualRecordId"] for r in result.get("searchResults", [])}


@pytest.fixture(autouse=True)
def _no_diversity(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
    monkeypatch.setattr(mod, "active_source_diversity", lambda **_: None)
    monkeypatch.setattr(mod, "narrow_access_fallback_enabled", lambda: False)
    yield


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_the_search_admits_what_the_reference_model_admits(service: Any, seed: int) -> None:  # noqa: ANN401
    world, req = _world(seed)
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        hits = await _search(service, req)
        assert hits == expected, f"seed={seed} req={req}"
    finally:
        for patcher in service._patches:
            patcher.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_admit_answers_for_hits_and_non_hits(service: Any, seed: int) -> None:  # noqa: ANN401
    world, req = _world(seed)
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        await _search(service, req)
        if not expected:
            return  # nothing was admitted, so the search ended before the hits were known
        # Each search offers its admission once, when its hits are known. A reader something is published to gets a
        # second search, over what their own found and the published records together; a review asks the union.
        assert len(seen) in (1, 2), "each search offers the review its admission once, when the hits are known"
        admission = ReviewAdmission(seen, {})
        assert set((await admission.admit(VRIDS)).records) == expected, f"seed={seed} req={req}"
        pinned = ReviewAdmission([dataclasses.replace(a, cache_pin=frozenset({VRIDS[0]})) for a in seen], {})
        assert set((await pinned.admit(VRIDS)).records) == expected, "a cache pin never narrows what is admitted"
        for v in VRIDS:
            assert (v in (await admission.admit([v])).records) == (v in expected), f"seed={seed} v={v}"
    finally:
        for patcher in service._patches:
            patcher.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", FIXED[:60])
async def test_a_search_narrowed_to_one_id_returns_it_exactly_when_admitted(service: Any, seed: int) -> None:  # noqa: ANN401
    world, req = _world(seed)
    req.caller_vrids = None
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        for v in VRIDS:
            assert (v in await _search(service, req, [v])) == (v in expected), f"seed={seed} v={v}"
    finally:
        for patcher in service._patches:
            patcher.stop()


def test_a_model_without_the_time_range_disagrees() -> None:
    """Negative control: the comparison above can fail."""
    assert any(reference(w, r) != reference(w, r, time_ok=False) for w, r in map(_world, FIXED))


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", FIXED[:40])
async def test_a_caller_that_reviews_gets_the_searchs_admission_and_the_hits_do_not_change(service: Any, seed: int) -> None:  # noqa: ANN401
    world, req = _world(seed)
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        plain = await _search(service, req)
        sink: list[Any] = []
        groups = _filters(req)
        if req.group:
            groups["recordGroups"] = [req.group]
        if req.entity_vrids is not None:
            groups["entityFilters"] = {"ids": ["e1"]}
        result = await service.search_with_filters(
            queries=["q"], user_id="u", org_id=ORG, filter_groups=groups or None, limit=20,
            virtual_record_ids_from_tool=list(req.caller_vrids) if req.caller_vrids is not None else None,
            time_range=req.time_range, caller_user_id="c" if req.delegated else None, admission_sink=sink,
        )
        assert {r["metadata"]["virtualRecordId"] for r in result.get("searchResults", [])} == plain == expected
        # One admission per search that ran its query, hits or not; a search stopped before it (nothing in scope) has none.
        assert len(sink) <= 1, f"seed={seed}"
        for admission in sink:
            assert set((await admission.admit(VRIDS)).records) == expected, f"seed={seed}"
        if expected:
            assert len(sink) == 1, f"seed={seed}: one admission per search that found hits"
            copies = (await sink[0].admit(VRIDS)).copies
            assert set(copies) == expected and all(copies[v] for v in expected), "every admitted record has its copies"
    finally:
        for patcher in service._patches:
            patcher.stop()


# ---- what the review is handed, and what it costs the search ----


def _has_hits(seed: int) -> bool:
    world, req = _world(seed)
    return bool(reference(world, req))


WITH_HITS = [seed for seed in FIXED if _has_hits(seed)]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", WITH_HITS[:60])
async def test_the_review_is_handed_only_hits_the_search_admitted(service: Any, seed: int) -> None:  # noqa: ANN401
    """A vector store can return a point outside its own filter. The search never answers with it, and the review is
    never handed it either: it would read the text of a record the person cannot read."""
    world, req = _world(seed)
    req.leaky = True
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        assert await _search(service, req) == expected, f"seed={seed} req={req}"
        assert service._review_hits, f"seed={seed}: the review was offered nothing"
        handed = {v for hits in service._review_hits for v in hits}
        assert handed <= expected, f"seed={seed}: handed {sorted(handed - expected)} that the search did not admit"
    finally:
        for patcher in service._patches:
            patcher.stop()


def test_a_world_with_a_store_that_ignores_its_filter_hands_the_review_a_record_it_may_not() -> None:
    """Negative control: in some worlds the leaky store does return a point the person may not read."""
    def leaks(seed: int) -> bool:
        world, req = _world(seed)
        return bool(reference(world, req)) and not req.caller_vrids and len(reference(world, req)) < len(VRIDS)

    assert sum(map(leaks, WITH_HITS)) >= 10


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", WITH_HITS[:40])
async def test_a_cache_pin_never_narrows_what_the_search_returns(service: Any, seed: int) -> None:  # noqa: ANN401
    world, req = _world(seed)
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        groups = _filters(req)
        if req.group:
            groups["recordGroups"] = [req.group]
        if req.entity_vrids is not None:
            groups["entityFilters"] = {"ids": ["e1"]}
        result = await service.search_with_filters(
            queries=["q"], user_id="u", org_id=ORG, filter_groups=groups or None, limit=20,
            virtual_record_ids_from_tool=list(req.caller_vrids) if req.caller_vrids is not None else None,
            time_range=req.time_range, caller_user_id="c" if req.delegated else None,
            cache_pin=[VRIDS[0]],
        )
        assert {r["metadata"]["virtualRecordId"] for r in result.get("searchResults", [])} == expected
    finally:
        for patcher in service._patches:
            patcher.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", FIXED[:40])
async def test_an_empty_narrowing_list_is_never_an_unrestricted_search(service: Any, seed: int) -> None:  # noqa: ANN401
    """The caller names no record: nothing is searched for, not everything the person may read."""
    world, req = _world(seed)
    req.caller_vrids = None
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        assert await _search(service, req, []) == set(), f"seed={seed} req={req}"
    finally:
        for patcher in service._patches:
            patcher.stop()


#: The time a search gives its review in these tests, unless a test says otherwise.
REVIEW_SECONDS = 0.01


class _Review:
    """Replaces ``edition_services.review_search`` for the tests of the search's own timing: ``behave()`` is the
    review's work, and what it returns its answer."""

    def __init__(self, behave: Any) -> None:  # noqa: ANN401
        self.behave = behave
        self.deadlines: list[float] = []

    async def __call__(self, admission: Any, hits: Any, call_id: str, deadline: float) -> Any:  # noqa: ANN401
        self.deadlines.append(deadline)
        self.admission = admission
        return await self.behave()


async def _with_review(
    service: Any, seed: int, behave: Any, *, records_take: float = 0.0, budget: float | None = REVIEW_SECONDS,  # noqa: ANN401
    seen: list[Any] | None = None, records_wait: Any = None,  # noqa: ANN401
) -> tuple[set[str], set[str], float]:
    import time

    from app import edition_services

    world, req = _world(seed)
    seen = [] if seen is None else seen
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        real = service.graph_provider.get_records_by_record_ids.side_effect

        async def slow_records(ids: Any, org_id: Any, **kw: Any) -> Any:  # noqa: ANN401
            await asyncio.sleep(records_take)
            if records_wait is not None:
                await records_wait()
            return real(ids, org_id, **kw)

        service.graph_provider.get_records_by_record_ids = AsyncMock(side_effect=slow_records)
        review = _Review(behave)
        service._review = review
        with patch.object(edition_services, "review_search", review), \
                patch.object(edition_services, "review_search_budget", lambda admission: budget):
            started = time.monotonic()
            hits = await _search(service, req)
            return hits, expected, time.monotonic() - started
    finally:
        for patcher in service._patches:
            patcher.stop()


@pytest.mark.asyncio
async def test_a_review_runs_beside_the_rest_of_the_search_not_after_it(service: Any) -> None:  # noqa: ANN401
    review_started = asyncio.Event()
    records_started = asyncio.Event()
    review_saw_records = asyncio.Event()

    # Each waits for the other to have started: run one after the other, neither would ever end.
    async def review() -> None:
        review_started.set()
        await records_started.wait()
        review_saw_records.set()

    async def records() -> None:
        records_started.set()
        await review_started.wait()

    hits, expected, _ = await settle(_with_review(service, WITH_HITS[0], review, budget=0.3, records_wait=records))
    assert hits == expected
    # A review run first and ended at its deadline would let the fetch start after it, never seeing it start.
    assert review_saw_records.is_set()


class _HeldClock:
    """``review_clock`` and its wait, held by the test: a wait for a positive time blocks until ``release``, then moves
    the clock on by that time. No real time passes, so a slow host cannot spend a deadline before the test looks."""

    def __init__(self) -> None:
        self.now = 100.0
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        self.waiting.set()
        await self.release.wait()
        self.now += seconds


async def _pending_once_its_work_is_done(service: Any, behave: Any, budget: float) -> tuple[set[str], set[str], float]:  # noqa: ANN401
    """The search, checked once its record fetch is done and it waits on the review's deadline: it is still pending, so
    what holds it is that deadline, not how long the rest of the search took. Returns the time the search's review
    clock moved on before it answered."""
    from app.modules.retrieval import retrieved_review as rr

    fetched = asyncio.Event()

    async def records() -> None:
        fetched.set()

    clock = _HeldClock()
    with patch.object(rr, "_monotonic", clock), patch.object(rr, "_sleep", clock.sleep):
        task = asyncio.ensure_future(_with_review(service, WITH_HITS[0], behave, budget=budget, records_wait=records))
        await settle(fetched.wait())
        await settle(clock.waiting.wait())
        assert not task.done(), "the search returned before its review's deadline"
        started = clock.now
        clock.release.set()
        hits, expected, _ = await settle(task)
    return hits, expected, clock.now - started


@pytest.mark.asyncio
async def test_a_review_that_never_ends_holds_the_search_until_its_deadline_and_no_longer(service: Any) -> None:  # noqa: ANN401
    cancelled = asyncio.Event()

    async def forever() -> None:
        try:
            await asyncio.Event().wait()  # ends only when cancelled
        except asyncio.CancelledError:
            cancelled.set()
            raise

    hits, expected, took = await _pending_once_its_work_is_done(service, forever, budget=0.2)
    assert hits == expected
    assert took >= 0.19, took
    # No longer: the search ended the review at its deadline.
    await settle(cancelled.wait())


@pytest.mark.asyncio
async def test_a_review_is_ended_at_its_deadline_while_the_search_is_still_at_work(service: Any) -> None:  # noqa: ANN401
    cancelled = asyncio.Event()

    async def forever() -> None:
        try:
            await asyncio.Event().wait()  # ends only when cancelled
        except asyncio.CancelledError:
            cancelled.set()
            raise

    # The record fetch ends only after the review was ended: so it was ended at its deadline, not when the fetch let
    # the search look at it again (which would hang here until `settle` fails).
    hits, expected, _ = await settle(_with_review(service, WITH_HITS[0], forever, budget=0.1, records_wait=cancelled.wait))
    assert hits == expected


@pytest.mark.asyncio
async def test_a_review_that_ignores_its_cancellation_cannot_hold_the_search(service: Any) -> None:  # noqa: ANN401
    finished = asyncio.Event()

    async def stubborn() -> None:
        for _ in range(30):
            try:
                await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                continue
        finished.set()

    hits, expected, _ = await _with_review(service, WITH_HITS[0], stubborn, budget=0.1)
    assert hits == expected
    # The search went on while the review was still ignoring its cancellation.
    assert not finished.is_set()


@pytest.mark.asyncio
async def test_a_quick_review_still_holds_the_search_until_its_deadline(service: Any) -> None:  # noqa: ANN401
    async def quick() -> None:
        return None

    _, _, took = await _pending_once_its_work_is_done(service, quick, budget=0.3)
    assert took >= 0.29, "how soon the review answered cannot be told from the search"


@pytest.mark.asyncio
async def test_with_no_budget_the_search_starts_no_review_and_waits_for_nothing(service: Any) -> None:  # noqa: ANN401
    async def review() -> None:
        raise AssertionError("not started")

    hits, expected, _ = await _with_review(service, WITH_HITS[0], review, budget=None)
    assert hits == expected
    assert service._review.deadlines == []
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "search.review"]


@pytest.mark.asyncio
async def test_an_answer_stamped_by_the_deadline_is_kept_on_the_admission(service: Any) -> None:  # noqa: ANN401
    from app.modules.retrieval.retrieved_review import review_clock

    async def answers() -> Any:  # noqa: ANN401
        return "the review's answer", review_clock()

    hits, expected, _ = await _with_review(service, WITH_HITS[0], answers, budget=0.1)
    assert hits == expected
    assert service._review.admission.review.answer == "the review's answer"


@pytest.mark.asyncio
async def test_an_answer_stamped_after_the_deadline_is_not_kept(service: Any) -> None:  # noqa: ANN401
    async def late() -> Any:  # noqa: ANN401
        return "late", service._review.deadlines[-1] + 0.001

    await _with_review(service, WITH_HITS[0], late, budget=0.1)
    assert service._review.admission.review.answer is None


@pytest.mark.asyncio
async def test_a_review_that_raises_changes_nothing(service: Any) -> None:  # noqa: ANN401
    async def boom() -> None:
        raise RuntimeError("down")

    hits, expected, _ = await _with_review(service, WITH_HITS[0], boom)
    assert hits == expected


@pytest.mark.asyncio
async def test_a_review_that_cancels_itself_does_not_cancel_the_search(service: Any) -> None:  # noqa: ANN401
    async def cancelled() -> None:
        raise asyncio.CancelledError

    hits, expected, _ = await _with_review(service, WITH_HITS[0], cancelled)
    assert hits == expected


@pytest.mark.asyncio
async def test_cancelling_the_search_cancels_its_review(service: Any) -> None:  # noqa: ANN401
    started, ended = asyncio.Event(), asyncio.Event()

    async def hang() -> None:
        started.set()
        try:
            await asyncio.Event().wait()  # ends only when cancelled
        finally:
            ended.set()

    task = asyncio.ensure_future(_with_review(service, WITH_HITS[0], hang, records_take=5.0, budget=30.0))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(ended.wait(), 5)


# ---- a search the container filter could not serve is admitted as the record-id search it became ----


def _replacement_differs(seed: int) -> bool:
    """A container-path world where the record-id search that replaces the page finds hits, and what that path admits
    is not what the container check would admit."""
    world, req = _world(seed)
    if not req.containers:
        return False
    by_record_ids = dataclasses.replace(req, containers=False)
    expected = reference(world, by_record_ids)
    return bool(expected) and expected != reference(world, req)


REPLACED = [seed for seed in FIXED if _replacement_differs(seed)]


def test_the_worlds_that_replace_a_container_page_are_not_empty() -> None:
    """Negative control: the test below has worlds in which the two admissions disagree."""
    assert len(REPLACED) >= 3


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", REPLACED)
async def test_a_page_the_record_id_search_replaced_hands_the_review_that_searchs_admission(
    service: Any, monkeypatch: pytest.MonkeyPatch, seed: int,  # noqa: ANN401
) -> None:
    """The container search is moved to the record-id filter (``plan.narrow_shortfall``). What the review is told is
    admitted is what the replacement admitted, not what the container check would have, or it could name a record the
    page it reviews never held."""
    monkeypatch.setattr(mod, "narrow_access_fallback_enabled", lambda: True)
    monkeypatch.setattr(mod.RetrievalService, "_narrow_shortfall", staticmethod(lambda **_: True))
    monkeypatch.setattr(mod.narrow_access_memo, "mark", lambda _key: None)
    world, req = _world(seed)
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, dataclasses.replace(req, containers=False))
        assert await _search(service, req) == expected, f"seed={seed} req={req}"
        assert len(seen) == 1, "the review is offered the admission once, when the hits are known"
        admission = seen[0]
        assert admission.uses_record_ids, f"seed={seed}: the replacement is a record-id search"
        assert set((await admission.admit(VRIDS)).records) == expected, f"seed={seed} req={req}"
    finally:
        for patcher in service._patches:
            patcher.stop()


def _narrowable(seed: int) -> bool:
    world, req = _world(seed)
    return bool(req.group) and not req.leaky and len(reference(world, req)) >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [s for s in FIXED if _narrowable(s)][:20])
async def test_a_vector_narrowing_to_records_bounds_what_the_admission_admits(service: Any, seed: int) -> None:  # noqa: ANN401
    """A narrowing of the vector query to some records: a record outside them can never be a hit, so the
    admission a review checks its choices against never admits it either. Never wider than the search."""
    from app.modules.retrieval.selection_scope import VectorNarrowing

    world, req = _world(seed)
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        kept = sorted(expected)[:1]
        narrowing = VectorNarrowing(key="virtualRecordId", values=kept)
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)):
            hits = await _search(service, req)
        assert hits == set(kept), f"seed={seed}"
        assert len(seen) == 1
        assert set((await seen[0].admit(VRIDS)).records) == set(kept), f"seed={seed}"
    finally:
        for patcher in service._patches:
            patcher.stop()


def _split_by_connector(world: World, req: Req, expected: set[str]) -> str | None:
    """A connector in the request's reach that some admitted record has a copy in and some has none in, if there is one."""
    reach = set(world.user_apps["u"]) & set(req.apps if req.apps is not None else APPS)
    apps_of = [{r.app for r in world.records if r.vrid == v} & reach for v in expected]
    return next((a for a in APPS if any(a in s for s in apps_of) and any(a not in s for s in apps_of)), None)


def _citable_in(world: World, req: Req, expected: set[str], app: str) -> set[str]:
    """Of the admitted records, those with a copy in ``app`` the search may cite (readable, indexed, in the request's
    apps and selection). Left out where a publication or a delegated caller decides the copy instead."""
    if req.publications or req.delegated:
        return set()
    return {
        v for v in expected
        if any(
            r.vrid == v and r.app == app and "u" in r.readers and r.indexed and not r.placeholder
            and (req.apps is None or r.app in req.apps) and (req.group is None or req.group in r.groups)
            for r in world.records
        )
    }


def _connector_narrowable(seed: int) -> bool:
    world, req = _world(seed)
    return bool(req.group) and not req.leaky and _split_by_connector(world, req, reference(world, req)) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [s for s in FIXED if _connector_narrowable(s)][:20])
async def test_a_vector_narrowing_to_connectors_bounds_what_the_admission_admits(service: Any, seed: int) -> None:  # noqa: ANN401
    """A narrowing of the vector query to a connector: a record with no copy there can never be a hit, so the admission
    never admits it, and what it does admit it cites by a copy in that connector."""
    from app.modules.retrieval.selection_scope import VectorNarrowing

    world, req = _world(seed)
    seen: list[Any] = []
    _install(service, world, req, seen)
    try:
        expected = reference(world, req)
        kept = _split_by_connector(world, req, expected)
        narrowing = VectorNarrowing(key="connectorIds", values=[kept])
        sink: list[Any] = []
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)):
            await _search(service, req, sink=sink)
        assert len(sink) == 1, f"seed={seed}"
        admitted = (await sink[0].admit(VRIDS)).records
        assert set(admitted) <= expected, f"seed={seed}"
        app_of = {r.rid: r.app for r in world.records}
        assert {app_of[rid] for rid in admitted.values()} <= {kept}, f"seed={seed} admitted={admitted}"
        # Never narrower either: a record with a copy it may cite in that connector stays admitted.
        assert _citable_in(world, req, expected, kept) <= set(admitted), f"seed={seed} admitted={admitted}"
    finally:
        for patcher in service._patches:
            patcher.stop()


def test_a_connector_narrowed_world_has_a_record_the_narrowing_keeps() -> None:
    """The check that a narrowing is never narrower than the search has a case to check (seed 22: ``v1``)."""
    seeds = [s for s in FIXED if _connector_narrowable(s)][:20]
    kept = {
        s: _citable_in(world, req, reference(world, req), _split_by_connector(world, req, reference(world, req)) or "")
        for s in seeds for world, req in [_world(s)]
    }
    assert any(kept.values()), kept


@pytest.mark.parametrize(
    ("narrowing", "expected"),
    [
        (None, None),
        # An incomplete narrowing that names no condition does not narrow the search, so it does not narrow admission.
        ({"key": "", "values": [], "incomplete": True}, None),
        # A narrowing that leaves the search nothing to match admits nothing.
        ({"key": "virtualRecordId", "values": []}, frozenset()),
        ({"key": "connectorIds", "values": []}, frozenset()),
        ({"key": "", "values": ["v1"]}, frozenset()),
        ({"key": "orgId", "values": ["o1"]}, frozenset()),
        # Record ids bound admission to exactly those, across every chunk the search runs.
        ({"key": "virtualRecordId", "values": ["v1", "v2"]}, frozenset({"v1", "v2"})),
        (
            {"key": "virtualRecordId", "values": ["v1"], "chunks": [["v1"], ["v2", "v3"]]},
            frozenset({"v1", "v2", "v3"}),
        ),
        # Another field's ids are not record ids: the access check holds each cited copy to them (``_narrowing_scopes``).
        ({"key": "connectorIds", "values": ["c1"]}, None),
    ],
)
def test_the_admission_reads_a_vector_narrowing_as_the_query_applies_it(
    narrowing: dict[str, Any] | None, expected: frozenset[str] | None
) -> None:
    """Never wider than the search: whatever the vector query can no longer match, admission does not admit."""
    from app.modules.retrieval.retrieval_service import _narrowed_vrids
    from app.modules.retrieval.selection_scope import VectorNarrowing

    assert _narrowed_vrids(None if narrowing is None else VectorNarrowing(**narrowing)) == expected


@pytest.mark.parametrize(
    ("narrowing", "row", "admitted"),
    [
        ({"key": "connectorIds", "values": ["c1"]}, {"connectorId": "c1"}, True),
        ({"key": "connectorIds", "values": ["c1"]}, {"connectorId": "c2"}, False),
        ({"key": "recordGroupIds", "values": ["g1"]}, {"groupIds": ["g1"]}, True),
        # The vector field holds a record's own groups: a group above them is no match.
        ({"key": "recordGroupIds", "values": ["parent"]}, {"groupIds": ["child"], "ancestorIds": ["parent"]}, False),
        ({"key": "connectorIds", "values": ["c1"], "incomplete": True}, {"connectorId": "c2"}, False),
    ],
)
def test_a_narrowing_on_another_field_holds_each_cited_copy_to_it(
    narrowing: dict[str, Any], row: dict[str, Any], admitted: bool
) -> None:
    from app.modules.retrieval.retrieval_service import _narrowing_scopes
    from app.modules.retrieval.selection_scope import VectorNarrowing

    (scope,) = _narrowing_scopes(VectorNarrowing(**narrowing))
    assert scope.admits(row) is admitted


@pytest.mark.parametrize("key", ["rootRecordGroupIds", "metadata.blockType", "departments"])
def test_a_narrowing_on_a_field_no_row_holds_rejects_no_row_and_bounds_the_handed_admission(key: str) -> None:
    """A root group or a block type is not on an access-check row: a scope on it would refuse every hit the query
    matched. The search's own hits stand; what it hands a review admits those hits only."""
    from app.modules.retrieval.retrieval_service import (
        _narrowing_scopes,
        _narrowing_unchecked,
    )
    from app.modules.retrieval.search_admission import SearchAdmission
    from app.modules.retrieval.selection_scope import VectorNarrowing

    narrowing = VectorNarrowing(key=key, values=["x"])
    assert _narrowing_scopes(narrowing) == ()
    assert _narrowing_unchecked(narrowing) is True
    admission = SearchAdmission(org_id=ORG, user_id="u", user_key="k", unchecked_narrowing=True)
    handed = admission.handed_over(["v1", "v2"])
    assert handed.narrowed_vrids == frozenset({"v1", "v2"})
    assert handed._asked(["v1", "v3"]) == ["v1"]
    assert SearchAdmission(org_id=ORG, user_id="u", user_key="k").handed_over(["v1"]).narrowed_vrids is None


@pytest.mark.parametrize("key", ["connectorIds", "recordGroupIds", "virtualRecordId"])
def test_a_narrowing_a_row_holds_is_not_unchecked(key: str) -> None:
    from app.modules.retrieval.retrieval_service import _narrowing_unchecked
    from app.modules.retrieval.selection_scope import VectorNarrowing

    assert _narrowing_unchecked(VectorNarrowing(key=key, values=["x"])) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [s for s in FIXED if _has_hits(s)][:10])
async def test_a_narrowing_on_a_field_no_row_holds_keeps_the_searchs_hits(service: Any, seed: int) -> None:  # noqa: ANN401
    """The store applies the condition (this one returns every point, as if all matched): the hits are what the
    search admits without it, and the admission a review is handed admits nothing but them."""
    from app.modules.retrieval.selection_scope import VectorNarrowing

    world, req = _world(seed)
    _install(service, world, req, [])
    try:
        expected = reference(world, req)
        narrowing = VectorNarrowing(key="metadata.blockType", values=["record_summary"])
        sink: list[Any] = []
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)):
            hits = await _search(service, req, sink=sink)
        assert hits == expected, f"seed={seed}"
        assert len(sink) == 1, f"seed={seed}"
        assert set((await sink[0].admit(VRIDS)).records) <= hits, f"seed={seed}"
    finally:
        for patcher in service._patches:
            patcher.stop()


@pytest.mark.parametrize(
    "narrowing",
    [None, {"key": "", "values": [], "incomplete": True}, {"key": "virtualRecordId", "values": ["v1"]},
     {"key": "connectorIds", "values": []}, {"key": "orgId", "values": ["o1"]}],
)
def test_a_narrowing_the_record_ids_already_bound_adds_no_scope(narrowing: dict[str, Any] | None) -> None:
    from app.modules.retrieval.retrieval_service import _narrowing_scopes
    from app.modules.retrieval.selection_scope import VectorNarrowing

    assert _narrowing_scopes(None if narrowing is None else VectorNarrowing(**narrowing)) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [s for s in FIXED if _has_hits(s)][:5])
async def test_a_search_whose_query_matched_nothing_still_hands_over_its_admission(service: Any, seed: int) -> None:  # noqa: ANN401
    """A review may name, for a requery or a disclosure, a record this search's scope admits though its query matched
    nothing: the search's admission is handed over all the same."""
    world, req = _world(seed)
    _install(service, world, req, [])
    try:
        expected = reference(world, req)
        service._execute_parallel_searches = AsyncMock(return_value=[])
        sink: list[Any] = []
        groups = _filters(req)
        if req.group:
            groups["recordGroups"] = [req.group]
        if req.entity_vrids is not None:
            groups["entityFilters"] = {"ids": ["e1"]}
        result = await service.search_with_filters(
            queries=["q"], user_id="u", org_id=ORG, filter_groups=groups or None, limit=20,
            virtual_record_ids_from_tool=list(req.caller_vrids) if req.caller_vrids is not None else None,
            time_range=req.time_range, caller_user_id="c" if req.delegated else None, admission_sink=sink,
        )
        assert result.get("searchResults", []) == []
        assert len(sink) == 1, f"seed={seed}"
        assert set((await sink[0].admit(VRIDS)).records) == expected, f"seed={seed}"
    finally:
        for patcher in service._patches:
            patcher.stop()


@pytest.mark.asyncio
async def test_a_chunks_review_ends_inside_the_chunks_deadline_so_its_hits_are_kept(service: Any) -> None:  # noqa: ANN401
    """Each chunk of a chunked narrowing waits for its review before it hands back its hits. A review given more time
    than the chunks' deadline has left ends before it, and the chunk's hits reach the answer."""
    import app.modules.retrieval.retrieval_service as mod
    from app.modules.retrieval.retrieved_review import review_clock
    from app.modules.retrieval.selection_scope import VectorNarrowing

    seed = next(s for s in FIXED if _narrowable(s))
    world, req = _world(seed)
    _install(service, world, req, [])
    try:
        expected = sorted(reference(world, req))
        narrowing = VectorNarrowing(key="virtualRecordId", values=expected[:1], chunks=[expected[:1], expected[1:2]])
        review = _Review(lambda: asyncio.sleep(0))
        from app import edition_services

        started = review_clock()
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)), \
                patch.object(edition_services, "review_search", review), \
                patch.object(edition_services, "review_search_budget", lambda admission: 60.0), \
                patch.object(mod, "_NARROWING_REQUEST_SECONDS", 3.0):
            hits = await settle(_search(service, req))
        assert expected[0] in hits, f"seed={seed}: the first chunk's hit was kept"
        assert review.deadlines and all(d <= started + 3.0 for d in review.deadlines), review.deadlines
    finally:
        for patcher in service._patches:
            patcher.stop()


@pytest.mark.asyncio
async def test_a_record_whose_enumerated_copy_is_denied_is_admitted_by_its_readable_copy_alone(service: Any) -> None:  # noqa: ANN401
    """Enumeration takes the first copy of a virtual record, with no grant check; the access check finds the person
    cannot read it and substitutes a copy they can. The admission cites that copy, and the denied one is in no list."""
    def rec(rid: str, readers: frozenset[str]) -> Rec:
        return Rec(rid=rid, vrid="v0", app="a1", dept="hr", ts=10, indexed=True, placeholder=False,
                   groups=frozenset(), readers=readers)

    world = World([rec("r00", frozenset({"c"})), rec("r01", frozenset({"u"}))], {"u": frozenset(APPS), "c": frozenset(APPS)})
    req = Req()
    assert _enumerate(world, "u", {}, None, frozenset()) == {"v0": "r00"}
    _install(service, world, req, [])
    try:
        sink: list[Any] = []
        result = await service.search_with_filters(
            queries=["q"], user_id="u", org_id=ORG, filter_groups=None, limit=20, admission_sink=sink,
        )
        assert {r["metadata"]["virtualRecordId"] for r in result.get("searchResults", [])} == {"v0"}
        admitted = await sink[0].admit(["v0"])
        assert admitted.records == {"v0": "r01"}
        assert admitted.copies == {"v0": ("r01",)}
    finally:
        for patcher in service._patches:
            patcher.stop()


def _plain_with_hits(seed: int) -> bool:
    """An edition's narrowing is asked for only when the search carries a selection request, so the seed needs a group."""
    _, req = _world(seed)
    return _has_hits(seed) and bool(req.group) and not req.publications and not req.delegated


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [s for s in FIXED if _plain_with_hits(s)][:5])
async def test_the_deeper_read_keeps_the_admission_the_review_bound_is_only_what_is_handed_over(
    service: Any, seed: int,  # noqa: ANN401
) -> None:
    """Under a narrowing no row holds, only what a review is handed is held to the first hits: the search's deeper read
    for source variety checks its own candidates with the admission itself, so a record only it finds can be admitted."""
    from app.modules.retrieval.selection_scope import VectorNarrowing

    world, req = _world(seed)
    _install(service, world, req, [])
    deeper: list[Any] = []

    async def candidates(*_a: Any, **kw: Any) -> tuple[list, dict]:  # noqa: ANN401
        deeper.append(kw.get("admission"))
        return [], {}

    diversity = MagicMock()
    diversity.fetch_limit = lambda limit: limit + 10
    service._diversity_candidates = candidates
    try:
        groups = _filters(req)
        if req.group:
            groups["recordGroups"] = [req.group]
        if req.entity_vrids is not None:
            groups["entityFilters"] = {"ids": ["e1"]}
        sink: list[Any] = []
        narrowing = VectorNarrowing(key="metadata.blockType", values=["record_summary"])
        hook = AsyncMock(return_value=narrowing)
        with patch("app.edition_services.extra_vector_narrowing", hook), \
                patch.object(mod, "active_source_diversity", lambda **_: diversity), \
                patch.object(mod, "_vary_sources", lambda _d, hits, records, _p: (hits, records, None)):
            result = await service.search_with_filters(
                queries=["q"], user_id="u", org_id=ORG, filter_groups=groups or None, limit=20,
                virtual_record_ids_from_tool=list(req.caller_vrids) if req.caller_vrids is not None else None,
                time_range=req.time_range, admission_sink=sink, knowledge_search=True,
            )
        hits = {r["metadata"]["virtualRecordId"] for r in result.get("searchResults", [])}
        assert hook.await_count == 1, f"seed={seed}: the search did not ask for the narrowing"
        assert deeper, f"seed={seed}: the deeper read did not run"
        assert deeper[0].unchecked_narrowing and deeper[0].narrowed_vrids is None, f"seed={seed}"
        assert len(sink) == 1 and sink[0].narrowed_vrids == frozenset(hits), f"seed={seed}"
    finally:
        for patcher in service._patches:
            patcher.stop()
