"""A restricted page never crowds a readable one out of the content search under people.

The world: a space whose members are Mei and Arjun; in it a RESTRICTED page only Arjun may open, and an open page every
member reads. The enumeration of a member's records admits the restricted page (it hangs under a space the member
holds); only the access check denies it. The stand-in vector index ranks the restricted page first, so with a limit
of one its passage is the whole top-k unless the vector query is filtered on what the reader may read.

The graph, the enumeration, the access checks, the people and type filters and the read gate are the real ones; only
the vector index, the publications store and the demo-app list are stand-ins, at their interfaces.
"""
from __future__ import annotations

import json
import random
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.exceptions.fastapi_responses import Status
from app.modules.retrieval import search_trace
from app.modules.retrieval.allowed_scope import ScopeFlights
from app.modules.retrieval.retrieval_service import RetrievalService
from tests.integration.graph_db.search_under_filters_support import LOG, Publications
from tests.unit.modules.retrieval.people_oracle import token
from tests.unit.modules.retrieval.people_world import Edge, World

if TYPE_CHECKING:
    from tests.integration.graph_db.title_store_support import Store

ORG, OTHER_ORG = "org-rp-acme", "org-rp-globex"
MEI, ARJUN, PRIYA, SAM = "u-rp-mei", "u-rp-arjun", "u-rp-priya", "u-rp-sam"
RESTRICTED, READABLE, OTHER_ORG_RESTRICTED = "RP-restricted", "RP-readable", "RP-globex-restricted"
SPACE, OTHER_SPACE = "falcon", "globex-falcon"
_PDF = "application/pdf"
AUTHOR_PRIYA = [{"roles": ["author"], "ids": [PRIYA]}]
FILTERS: dict[str, dict[str, Any]] = {"people": {"people": AUTHOR_PRIYA}}


# PIN. Whether the store's enumeration of a member's records admits the RESTRICTED page of their space. Every store applies
# the page's own rule in the enumeration, so a member without a grant on the page is not listed it. The search cases below
# therefore no longer show that the access check refuses it too: ``check_delegated_checked_is_the_intersection`` hands the
# page to the check by its id and shows that. A grant on the page itself still lists it
# (``check_granted_restricted_page_is_listed``).
ENUMERATION_ADMITS_RESTRICTED = {"neo4j": False, "arango": False, "postgres": False}


def vrid(record_id: str) -> str:
    return f"v-{record_id}"


def _pdf(rid: str, org: str, space: str, *, rule: str, created: int) -> dict:
    return {"id": rid, "org": org, "recordType": "FILE", "created": created, "updated": created, "extension": "pdf",
            "mimeType": _PDF, "space": space, "rule": rule}


FALCON = "ne-rp-falcon"


def world(*, restricted: bool = True, other_org: bool = False, readable: bool = True, restricted_mentions: bool = False,
          readable_mentions: bool = False, elsewhere: int = 0) -> World:
    """Mei and Arjun are members of the space; Priya wrote both pages. ``restricted`` adds the page only Arjun may open,
    ``other_org`` a restricted page in a space of another org, ``readable=False`` drops the page Mei reads. The two
    ``*_mentions`` make that page mention the named entity ``FALCON``; ``elsewhere`` adds that many records by Priya,
    mentioning it, outside the space and readable by Arjun alone (they are never in Mei's map: they only make the
    org-wide scans of the people and entity filters exceed a lowered cap)."""
    w = World(
        orgs=[ORG, OTHER_ORG],
        users={
            MEI: {"id": MEI, "org": ORG, "email": "mei@rp-acme.test"},
            ARJUN: {"id": ARJUN, "org": ORG, "email": "arjun@rp-acme.test"},
            PRIYA: {"id": PRIYA, "org": ORG, "email": "priya@rp-acme.test"},
            SAM: {"id": SAM, "org": OTHER_ORG, "email": "sam@rp-globex.test"},
        },
        grants=[{"kind": "space", "user": MEI, "space": SPACE}, {"kind": "space", "user": ARJUN, "space": SPACE}],
    )
    if readable:
        w.records[READABLE] = _pdf(READABLE, ORG, SPACE, rule="OPEN", created=3000)
        w.edges.append(Edge("records", READABLE, "users", PRIYA, "AUTHORED_BY"))
        if readable_mentions:
            w.records[READABLE]["mentions"] = [FALCON]
    if restricted:
        w.records[RESTRICTED] = _pdf(RESTRICTED, ORG, SPACE, rule="RESTRICTED", created=3100)
        w.edges.append(Edge("records", RESTRICTED, "users", PRIYA, "AUTHORED_BY"))
        w.grants.append({"kind": "user", "user": ARJUN, "record": RESTRICTED})
        if restricted_mentions:
            w.records[RESTRICTED]["mentions"] = [FALCON]
    for n in range(elsewhere):
        rid = f"RP-elsewhere-{n}"
        w.records[rid] = {"id": rid, "org": ORG, "recordType": "FILE", "created": 2000 + n, "updated": 2000 + n,
                          "extension": "pdf", "mimeType": _PDF, "mentions": [FALCON]}
        w.edges.append(Edge("records", rid, "users", PRIYA, "AUTHORED_BY"))
        w.grants.append({"kind": "user", "user": ARJUN, "record": rid})
    if other_org:
        w.records[OTHER_ORG_RESTRICTED] = _pdf(OTHER_ORG_RESTRICTED, OTHER_ORG, OTHER_SPACE, rule="RESTRICTED", created=3200)
        w.edges.append(Edge("records", OTHER_ORG_RESTRICTED, "users", SAM, "AUTHORED_BY"))
        w.grants.append({"kind": "space", "user": SAM, "space": OTHER_SPACE})
    return w


class RankedIndex:
    """The vector index at its interface. Every record of every org holds one passage, ranked in ``RANK`` order
    whatever the query; a search returns the top ``limit`` passages its filter admits (org and virtual record ids)."""

    RANK = (OTHER_ORG_RESTRICTED, RESTRICTED, READABLE)

    def __init__(self, w: World, store: Store) -> None:
        self.world, self.store = w, store
        self.rank: tuple[str, ...] = getattr(w, "rank", self.RANK)
        self.supports_scope_filter = False
        self.sent: list[list[str]] = []

    def get_capabilities(self) -> MagicMock:
        caps = MagicMock()
        caps.supports_sparse_vectors = False
        caps.supports_server_side_text_search = False
        return caps

    def get_service_name(self) -> str:
        return "fake"

    async def filter_collection(self, must: dict | None = None, should: Any = None, **_kw: Any) -> dict:  # noqa: ANN401
        return {"must": dict(must or {}), "should": should}

    async def search(self, queries: list[str], filter: dict, limit: int, org_id: str, *_a: Any, **_kw: Any) -> list[dict]:  # noqa: A002, ANN401
        must = (filter or {}).get("must") or {}
        named = must.get("virtualRecordId")
        assert named, "a record-id search always names its records"
        self.sent.append(sorted(named))
        out: list[dict] = []
        seen: set[str] = set()
        for rank, rid in enumerate(self.rank):
            rec = self.world.records.get(rid)
            # Records sharing a virtual record id share its passages: the index holds content, not records.
            v = (rec or {}).get("vrid") or vrid(rid)
            if rec is None or self.store.org(rec["org"]) != must.get("orgId") or v not in named or v in seen:
                continue
            seen.add(v)
            out.append({
                "metadata": {"virtualRecordId": v, "orgId": must["orgId"], "point_id": f"pt-{v}",
                             "blockIndex": 0, "isBlockGroup": False},
                "score": 1.0 - rank / 100, "content": f"passage of {rid}",
            })
        return out[:limit]


def stored_content() -> MagicMock:
    """The content storage at its interface: one passage for each virtual record id, the same in every world."""
    async def read(virtual_record_id: str, org_id: str, **_kw: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"virtual_record_id": virtual_record_id, "org_id": org_id,
                "block_containers": {"blocks": [{"index": 0, "type": "text", "format": "txt", "data": f"passage of {virtual_record_id}"}],
                                     "block_groups": []}}

    blob = MagicMock()
    blob.get_record_from_storage = AsyncMock(side_effect=read)
    return blob


def retrieval_for(store: Store, w: World, *, publications_on: bool = False,
                  excluded_apps: frozenset[str] = frozenset(),
                  excluded_for: dict[str, frozenset[str]] | None = None) -> tuple[RetrievalService, RankedIndex]:
    """``excluded_apps``: the demo apps every person switched off; ``excluded_for``: per person (a token), instead."""
    registry = MagicMock()
    registry.strategy_name = "single"
    registry.resolve_for_query = AsyncMock(return_value=["records"])
    config = MagicMock()
    config.get_config = AsyncMock(return_value={})
    index = RankedIndex(w, store)
    retrieval = RetrievalService(LOG, config, registry, index, store.provider, stored_content())
    retrieval.publications = Publications(store, w, {}, on=publications_on)
    retrieval._execute_parallel_searches = index.search  # type: ignore[method-assign]
    if excluded_for is None:
        retrieval._excluded_demo_apps = AsyncMock(return_value=excluded_apps)  # type: ignore[method-assign]
    else:
        retrieval._excluded_demo_apps = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda user_id, _org: excluded_for.get(user_id, frozenset()),
        )
    return retrieval, index


def summary(response: dict[str, Any]) -> dict[str, Any]:
    """Everything the reader sees: hits in order, their records, the counts, status, message and notes. A search that
    failed is no answer: two worlds that both fail do not answer the same."""
    assert response.get("status") != Status.ERROR.value, response
    results = [r for r in response.get("searchResults") or [] if isinstance(r, dict)]
    return {
        "status": response.get("status"),
        "status_code": response.get("status_code"),
        "message": response.get("message"),
        "hits": [(r.get("metadata") or {}).get("virtualRecordId") for r in results],
        "records": [(r.get("metadata") or {}).get("recordId") for r in results],
        "count": len(results),
        "map": sorted((response.get("virtual_to_record_map") or {}).keys()),
        "notices": response.get("accessNotices"),
        "incomplete": response.get("searchIncomplete"),
        "degraded": response.get("searchDegraded"),
    }


async def search(store: Store, w: World, filter_groups: dict[str, Any], *, reader: str = MEI, caller: str | None = None,
                 shared: bool = False, limit: int = 1, time_range: dict[str, int] | None = None,
                 demo_excluded: bool = False, demo_off: tuple[str, ...] | None = None,
                 publications_on: bool | None = None) -> tuple[dict[str, Any], RankedIndex]:
    """``publications_on`` defaults to on for a delegated search. ``demo_excluded``: the reader switched the demo connector (``demo_app``) off. ``demo_off``: instead, the people
    (reader, caller) who did, each read under their own exclusion."""
    excluded = frozenset({demo_app(store)}) if demo_excluded else frozenset()
    per_person = None if demo_off is None else {token(p): frozenset({demo_app(store)}) for p in demo_off}
    retrieval, index = retrieval_for(
        store, w, publications_on=caller is not None if publications_on is None else publications_on, excluded_apps=excluded, excluded_for=per_person,
    )
    with store.scope(ORG), search_trace.recording():
        response = await retrieval.search_with_filters(
            queries=["falcon acquisition terms"], user_id=token(reader), org_id=store.org(ORG),
            filter_groups=json.loads(json.dumps(filter_groups)), limit=limit, time_range=time_range,
            caller_user_id=token(caller) if caller else None, people_self_user_id=token(caller or reader),
            **({"scope_flights": ScopeFlights()} if shared else {}),
        )
    return summary(response), index


async def _enumerated(store: Store, reader: str) -> set[str]:
    """The vrids the store's enumeration passes for ``reader``, before any access check (every page here is a pdf, so
    the type filter narrows nothing; ``Scope.accessible`` holds the checked deciders, not this)."""
    with store.scope(ORG):
        return set(await store.provider.get_accessible_virtual_record_copies(token(reader), store.org(ORG)))


async def _answers_without(store: Store, flt: dict[str, Any], **kw: Any) -> dict[str, Any]:  # noqa: ANN401
    """The same search in the world without the restricted page."""
    await store.clear(everything())
    await store.load(world(restricted=False))
    got, _ = await search(store, world(restricted=False), flt, **kw)
    return got


async def check_restricted_page_never_crowds_out_readable_hits(store: Store, which: str) -> None:
    flt = FILTERS[which]
    w = world()
    await store.load(w)
    admitted = vrid(RESTRICTED) in await _enumerated(store, MEI)
    assert admitted == ENUMERATION_ADMITS_RESTRICTED[store.kind], f"{store.kind}: enumeration admits the page: {admitted}"
    got, index = await search(store, w, flt)
    shared, _ = await search(store, w, flt, shared=True)
    assert got["hits"] == [vrid(READABLE)], got
    assert shared == got
    assert all(vrid(RESTRICTED) not in sent for sent in index.sent), index.sent
    assert got == await _answers_without(store, flt)


async def check_restricted_pages_here_and_in_another_org_change_nothing(store: Store, which: str) -> None:
    """Another org's restricted page ranks above both of the reader's org's pages. Alone it never reaches the reader's
    map (the org bounds the enumeration and the vector filter): that half is a PIN of the org boundary, it cannot fail
    on the reader check's account. With the reader's own restricted page beside it, the readable page must still hold
    the one place."""
    flt = FILTERS[which]
    alone = world(restricted=False, other_org=True)
    await store.clear(everything())
    await store.load(alone)
    got_alone, index = await search(store, alone, flt)
    assert all(vrid(OTHER_ORG_RESTRICTED) not in sent for sent in index.sent), index.sent
    w = world(other_org=True)
    await store.clear(w)
    await store.load(w)
    got, index = await search(store, w, flt)
    assert got["hits"] == [vrid(READABLE)], got
    assert all(vrid(OTHER_ORG_RESTRICTED) not in sent and vrid(RESTRICTED) not in sent for sent in index.sent), index.sent
    assert got == got_alone == await _answers_without(store, flt)


async def check_delegated_checked_is_the_intersection(store: Store, which: str) -> None:
    """Arjun's agent answers Mei: Arjun may open both pages, Mei only the readable one. ``checked`` is what both may
    read, each by the real access check, and the restricted page never takes the one place."""
    flt = FILTERS[which]
    w = world()
    await store.load(w)
    got, index = await search(store, w, flt, reader=ARJUN, caller=MEI)
    assert got["hits"] == [vrid(READABLE)], got
    assert all(vrid(RESTRICTED) not in sent for sent in index.sent), index.sent
    retrieval, _ = retrieval_for(store, w, publications_on=True)
    provider = store.provider
    with store.scope(ORG):
        org = store.org(ORG)
        scope = await retrieval.allowed_scope(
            token(ARJUN), org, json.loads(json.dumps(flt)), caller_user_id=token(MEI), people_self_user_id=token(MEI),
        )
        # The delegated enumeration: the records both enumerations passed (by record, each under its own narrowing).
        agent_copies = await provider.get_accessible_virtual_record_copies(token(ARJUN), org)
        caller_copies = await provider.get_accessible_virtual_record_copies(token(MEI), org)
        enumerated = {v for v, ids in agent_copies.items() if set(ids) & set(caller_copies.get(v, ()))}
        both = sorted({*enumerated, vrid(RESTRICTED), vrid(READABLE)})
        agent = await provider.filter_accessible_virtual_record_ids(both, token(ARJUN), org)
        caller = await provider.filter_accessible_virtual_record_ids(both, token(MEI), org)
    admitted = vrid(RESTRICTED) in enumerated
    assert admitted == ENUMERATION_ADMITS_RESTRICTED[store.kind], f"{store.kind}: enumeration admits the page: {admitted}"
    assert vrid(RESTRICTED) in agent and vrid(RESTRICTED) not in caller
    assert set(scope.checked or {}) == set(agent) & set(caller) & enumerated == {vrid(READABLE)}
    assert got == await _answers_without(store, flt, reader=ARJUN, caller=MEI)


async def check_granted_restricted_page_is_listed(store: Store, which: str) -> None:
    """A RESTRICTED page takes both its space and a grant of its own (docs/connectors/06-permissions.md): Arjun, granted it
    directly, and Priya, through a group, are listed it and find it as members of the space. Outside the space the same
    group's grant finds Priya nothing."""
    w = world()
    w.grants += [{"kind": "member", "user": PRIYA, "group": "g-rp-legal"}, {"kind": "group", "group": "g-rp-legal", "record": RESTRICTED}]
    await store.load(w)
    outside, _ = await search(store, w, FILTERS[which], reader=PRIYA)
    assert outside["hits"] == [], outside
    await store.clear(w)
    w.grants.append({"kind": "space", "user": PRIYA, "space": SPACE})
    await store.load(w)
    for reader in (ARJUN, PRIYA):
        assert vrid(RESTRICTED) in await _enumerated(store, reader), reader
        got, _ = await search(store, w, FILTERS[which], reader=reader)
        assert got["hits"] == [vrid(RESTRICTED)], (reader, got)
    await store.clear(w)


_MAX_ELSEWHERE = 3


def everything() -> World:
    """Every record any case here writes: what a clear removes before the next load."""
    return world(other_org=True, restricted_mentions=True, readable_mentions=True, elsewhere=_MAX_ELSEWHERE)


async def _same_without(store: Store, flt: dict[str, Any], with_kw: dict[str, Any], without_kw: dict[str, Any],
                        **search_kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:  # noqa: ANN401
    """The same search in the world ``with_kw`` builds and in the one ``without_kw`` builds."""
    answers = []
    for kw in (with_kw, without_kw):
        w = world(**kw)
        await store.clear(everything())
        await store.load(w)
        got, _ = await search(store, w, flt, **search_kw)
        answers.append(got)
    return answers[0], answers[1]


async def check_entity_match_on_an_unreadable_page_changes_nothing(store: Store, which: str) -> None:
    """The entity filter matches only the restricted page: neither the answer nor its message may tell (R28-1). Then the
    readable page mentions it too, and is the one hit in both worlds."""
    flt = {**FILTERS[which], "entityFilters": {"entityIds": [FALCON]}}
    got, without = await _same_without(store, flt, {"restricted_mentions": True}, {"restricted": False})
    assert got["hits"] == [], got
    assert got == without
    got, without = await _same_without(
        store, flt, {"restricted_mentions": True, "readable_mentions": True}, {"restricted": False, "readable_mentions": True},
    )
    assert got["hits"] == [vrid(READABLE)], got
    assert got == without


async def check_only_unreadable_records_answer_as_none(store: Store, which: str) -> None:
    """Every record in the reader's range is one they cannot open: the answer, its status and its HTTP code are those
    of a range that holds nothing (R28-2). The time range leaves only the restricted page."""
    flt = FILTERS[which]
    window = {"source_created_after_ms": 3050}
    got, without = await _same_without(store, flt, {}, {"restricted": False}, time_range=window)
    assert got["hits"] == [], got
    assert got == without


async def check_too_broad_counts_only_readable_records(store: Store, which: str, monkeypatch: Any) -> None:  # noqa: ANN401
    """With the people filter's bound lowered to one readable match (``RECORD_FILTER_K``) and the entity cap to one, the
    org-wide records exceed them (the ``elsewhere`` records), so each filter counts inside the reader's scope. The restricted page must not count (R28-3); a second readable
    record must (the control: the count still works)."""
    from app.modules.named_entities import graph_ops
    from app.modules.retrieval.entity_filters import TOO_BROAD_MESSAGE
    from app.services.graph_db.postgres import entity_reads

    store_module = sys.modules[type(store.provider).__module__] if store.kind != "postgres" else sys.modules[
        "app.services.graph_db.postgres.entity_access"]
    # The people filter is too broad past ``RECORD_FILTER_K`` readable matches; the entity filter's scan when it holds
    # more than the cap.
    monkeypatch.setenv("RECORD_FILTER_K", "1")
    monkeypatch.setattr(store_module, "ENTITY_CANDIDATE_SCAN_CAP", 2)
    monkeypatch.setattr(graph_ops, "_SCAN_CAP", 1)
    monkeypatch.setattr(entity_reads, "_SCAN_CAP", 1)
    flt = (
        {"people": AUTHOR_PRIYA} if which == "people"
        else {"people": AUTHOR_PRIYA, "entityFilters": {"entityIds": [FALCON]}}
    )
    base = {"readable_mentions": True, "elsewhere": _MAX_ELSEWHERE}
    got, without = await _same_without(store, flt, {**base, "restricted_mentions": True}, {**base, "restricted": False})
    assert got["hits"] == [vrid(READABLE)], got
    assert got == without
    # the control: the restricted page made readable to Mei (a grant) is counted, and the filter is too broad
    w = world(**base, restricted_mentions=True)
    w.grants.append({"kind": "user", "user": MEI, "record": RESTRICTED})
    await store.clear(everything())
    await store.load(w)
    control, _ = await search(store, w, flt)
    assert control["message"] == TOO_BROAD_MESSAGE, control


def generated_world(seed: int) -> tuple[World, World]:
    """A random world and the same world without any record Mei cannot read (in her org or another): ``n`` pages she
    reads and ``m`` restricted pages in the space, some of each by Priya, of each type, mentioning ``FALCON``; ``k``
    restricted pages of another org; a random rank order over all of them."""
    rng = random.Random(seed)
    w = world(restricted=False, readable=False)
    hidden: list[str] = []
    for kind, count in (("r", rng.randint(1, 4)), ("u", rng.randint(1, 4)), ("x", rng.randint(0, 2))):
        for n in range(count):
            rid = f"RP-g{seed}-{kind}{n}"
            org, space = (OTHER_ORG, OTHER_SPACE) if kind == "x" else (ORG, SPACE)
            rec = _pdf(rid, org, space, rule="OPEN" if kind == "r" else "RESTRICTED", created=1000 + rng.randint(0, 5000))
            if rng.random() < 0.3:
                rec.update(extension="txt", mimeType="text/plain")
            if rng.random() < 0.5:
                rec["mentions"] = [FALCON]
            w.records[rid] = rec
            if org == ORG and rng.random() < 0.7:
                w.edges.append(Edge("records", rid, "users", PRIYA, "AUTHORED_BY"))
            elif org == OTHER_ORG:
                w.edges.append(Edge("records", rid, "users", SAM, "AUTHORED_BY"))
            if kind == "u":
                w.grants.append({"kind": "user", "user": ARJUN, "record": rid})
            if kind != "r":
                hidden.append(rid)
    w.grants.append({"kind": "space", "user": SAM, "space": OTHER_SPACE})
    # Shared content (R28F1-1): a readable page may have a restricted twin carrying its virtual record id, with its
    # own author, type, date and mentions. Mei reaches the readable page by a grant of her own, so whichever record
    # her enumeration picks, only the readable one's attributes may decide.
    for rid in [r for r in list(w.records) if r.startswith(f"RP-g{seed}-r")]:
        if rng.random() < 0.5:
            twin = f"{rid}-twin"
            w.records[rid]["vrid"] = w.records[rid].get("vrid") or vrid(rid)
            w.grants.append({"kind": "user", "user": MEI, "record": rid})
            rec = {**_pdf(twin, ORG, SPACE, rule="RESTRICTED", created=1000 + rng.randint(0, 5000)), "vrid": w.records[rid]["vrid"]}
            if rng.random() < 0.5:
                rec.update(extension="txt", mimeType="text/plain")
            if rng.random() < 0.6:
                rec["mentions"] = [FALCON]
            w.records[twin] = rec
            if rng.random() < 0.7:
                w.edges.append(Edge("records", twin, "users", PRIYA, "AUTHORED_BY"))
            w.grants.append({"kind": "user", "user": ARJUN, "record": twin})
            hidden.append(twin)
    order = list(w.records)
    rng.shuffle(order)
    w.rank = tuple(order)  # type: ignore[attr-defined]
    without = World(
        orgs=list(w.orgs), users=dict(w.users), person_nodes=dict(w.person_nodes),
        records={r: rec for r, rec in w.records.items() if r not in hidden},
        edges=[e for e in w.edges if e.src not in hidden and e.dst not in hidden],
        grants=[g for g in w.grants if g.get("record") not in hidden],
    )
    without.rank = tuple(r for r in order if r not in hidden)  # type: ignore[attr-defined]
    return w, without


GENERATED_FILTERS: tuple[dict[str, Any], ...] = (
    {"people": AUTHOR_PRIYA},
    {"people": AUTHOR_PRIYA, "entityFilters": {"entityIds": [FALCON]}},
)


async def check_generated_worlds_answer_as_without_unreadable_records(store: Store, seeds: range) -> None:
    """For each seed, every filter and limit 1-4: the full answer (hits in order, records, count, status, code,
    message, notes) is the same as in the world without the records Mei cannot read."""
    for seed in seeds:
        w, without = generated_world(seed)
        answers: list[dict[tuple[int, int], dict[str, Any]]] = []
        for one in (w, without):
            await store.clear(w)
            await store.load(one)
            answers.append({
                (f, limit): (await search(store, one, flt, limit=limit))[0]
                for f, flt in enumerate(GENERATED_FILTERS) for limit in (1, 2, 4)
            })
            await store.clear(one)
        for key, got in answers[0].items():
            assert got == answers[1][key], f"seed {seed} filter {GENERATED_FILTERS[key[0]]} limit {key[1]}: {got} != {answers[1][key]}"


SHARED, COPY_RESTRICTED, COPY_READABLE = "v-RP-shared", "RP-copy-restricted", "RP-copy-readable"


def shared_world(*, restricted_copy: bool = True) -> World:
    """One content, two records with its virtual record id ``SHARED``: a copy attached to the restricted page's place
    (only Arjun opens it; by Priya, a pdf, dated 3100, mentioning ``FALCON``) and a copy Mei may open by a grant of her
    own, outside the space (by Sam, a text file, dated 1500, mentioning nothing). Every filter here matches only the
    restricted copy."""
    w = world(restricted=False, readable=False)
    w.users[SAM_HERE] = {"id": SAM_HERE, "org": ORG, "email": "sam@rp-acme.test"}
    if restricted_copy:
        w.records[COPY_RESTRICTED] = {**_pdf(COPY_RESTRICTED, ORG, SPACE, rule="RESTRICTED", created=3100),
                                      "vrid": SHARED, "mentions": [FALCON]}
        w.edges.append(Edge("records", COPY_RESTRICTED, "users", PRIYA, "AUTHORED_BY"))
        w.grants.append({"kind": "user", "user": ARJUN, "record": COPY_RESTRICTED})
    w.records[COPY_READABLE] = {"id": COPY_READABLE, "org": ORG, "recordType": "FILE", "created": 1500, "updated": 1500,
                                "extension": "txt", "mimeType": "text/plain", "vrid": SHARED}
    w.edges.append(Edge("records", COPY_READABLE, "users", SAM_HERE, "AUTHORED_BY"))
    w.grants.append({"kind": "user", "user": MEI, "record": COPY_READABLE})
    w.rank = (COPY_RESTRICTED, COPY_READABLE)  # type: ignore[attr-defined]
    return w


SAM_HERE = "u-rp-sam-acme"
SHARED_FILTERS: dict[str, tuple[dict[str, Any], dict[str, int] | None]] = {
    "people": ({"people": AUTHOR_PRIYA}, None),
    "people_entity": ({"people": AUTHOR_PRIYA, "entityFilters": {"entityIds": [FALCON]}}, None),
    # Controls: a filter the readable copy matches too, so the content answers, cited through that copy, in both worlds.
    "people_readable": ({"people": [{"roles": ["author"], "ids": [SAM_HERE]}]}, None),
}
# The filters above the controls match only the restricted copy: no answer.
SHARED_ANSWERED = {"people_readable"}


async def check_shared_vrid_decided_by_the_readable_copy_only(store: Store, which: str) -> None:
    """A filter that matches only the restricted copy must not return the content through the readable copy: the
    decision is the readable record's own (R28F1-1). The answer equals the world without the restricted copy."""
    flt, window = SHARED_FILTERS[which]
    answers = []
    for restricted_copy in (True, False):
        w = shared_world(restricted_copy=restricted_copy)
        await store.clear(shared_world())
        await store.load(w)
        got, _ = await search(store, w, flt, time_range=window)
        answers.append(got)
    if which in SHARED_ANSWERED:
        assert answers[0]["hits"] == [SHARED] and answers[0]["records"] == [COPY_READABLE], answers[0]
    else:
        assert answers[0]["hits"] == [], answers[0]
    # every filter here is a valid one: an empty answer is "nothing matched", never a refused filter
    assert answers[0]["status"] != Status.INVALID_FILTER.value, answers[0]
    assert answers[0] == answers[1]


# ---- copies of one content (R28F2-1, R28F2-2) ---------------------------------------------------------------------------
# Several records share a virtual record id. Whatever the copies Mei cannot read say (their author, type, date,
# department, connector), and whichever copy an enumeration happens to meet first, the answer, its citation and its
# order must be those of the world without them.

DEMO = "demo-{org}"  # a second connector of the org, the one the demo exclusion switches off


def demo_app(store: Store) -> str:
    return DEMO.replace("{org}", store.org(ORG))


def _copy(rid: str, v: str, *, readable: bool, ext: str = "pdf", created: int = 2000, departments: tuple[str, ...] = (),
          app: str | None = None, org: str = ORG) -> dict:
    """A copy of content ``v``: readable by Mei through a grant of her own (outside the space), or a RESTRICTED page of
    the space only Arjun opens; another org's copy sits in that org's space."""
    if org != ORG:
        rec = _pdf(rid, org, OTHER_SPACE, rule="RESTRICTED", created=created)
    elif readable:
        rec = {"id": rid, "org": org, "recordType": "FILE", "created": created, "updated": created, "extension": "pdf", "mimeType": _PDF}
    else:
        rec = _pdf(rid, org, SPACE, rule="RESTRICTED", created=created)
    if ext != "pdf":
        rec.update(extension=ext, mimeType="text/plain" if ext == "txt" else "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    rec["vrid"] = v
    if departments:
        rec["departments"] = list(departments)
    if app is not None:
        rec["app"] = app
    return rec


def copies_world(copies: list[tuple[dict, str | None]], *, arjun_reads_all: bool = False) -> World:
    """``copies``: each record with its author (``PRIYA``, ``SAM_HERE`` or None). Grants follow ``_copy``;
    ``arjun_reads_all``: Arjun is granted Mei's copies too (a delegated world: his agent answers her)."""
    w = world(restricted=False, readable=False)
    w.users[SAM_HERE] = {"id": SAM_HERE, "org": ORG, "email": "sam@rp-acme.test"}
    for rec, author in copies:
        w.records[rec["id"]] = rec
        if author is not None:
            w.edges.append(Edge("records", rec["id"], "users", author, "AUTHORED_BY"))
        if rec["org"] != ORG:
            w.grants.append({"kind": "user", "user": SAM, "record": rec["id"]})
        elif rec.get("rule") == "RESTRICTED":
            w.grants.append({"kind": "user", "user": ARJUN, "record": rec["id"]})
        else:
            w.grants.append({"kind": "user", "user": MEI, "record": rec["id"]})
            if arjun_reads_all:
                w.grants.append({"kind": "user", "user": ARJUN, "record": rec["id"]})
    w.grants.append({"kind": "space", "user": SAM, "space": OTHER_SPACE})
    w.rank = tuple(sorted(w.records))  # type: ignore[attr-defined]
    return w


def readable_part(w: World) -> World:
    """``w`` without every record Mei cannot read (in her org or another)."""
    hidden = {r for r, rec in w.records.items() if rec["org"] != ORG or rec.get("rule") == "RESTRICTED"}
    out = World(
        orgs=list(w.orgs), users=dict(w.users), person_nodes=dict(w.person_nodes),
        records={r: rec for r, rec in w.records.items() if r not in hidden},
        edges=[e for e in w.edges if e.src not in hidden and e.dst not in hidden],
        grants=[g for g in w.grants if g.get("record") not in hidden],
    )
    out.rank = tuple(r for r in getattr(w, "rank", ()) if r not in hidden)  # type: ignore[attr-defined]
    return out


async def _with_and_without(store: Store, w: World, flt: dict[str, Any], **kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:  # noqa: ANN401
    answers = []
    for one in (w, readable_part(w)):
        await store.clear(w)
        await store.load(one)
        got, _ = await search(store, one, flt, **kw)
        answers.append(got)
    await store.clear(w)
    return answers[0], answers[1]


V_COPY = "v-RP-copies"


async def check_legal_copy_never_admits_a_sales_copy(store: Store) -> None:
    """The reviewer's counter-example (R28F2-1). r1, a restricted PDF filed under Legal, and r2, Mei's own PDF filed
    under Sales, are one content. Searching PDFs in Legal must not return the content through r2: that would tell Mei
    a copy she cannot read is filed under Legal."""
    w = copies_world([
        (_copy("RP-legal-r1", V_COPY, readable=False, departments=("Legal",)), PRIYA),
        (_copy("RP-sales-r2", V_COPY, readable=True, departments=("Sales",)), PRIYA),
    ])
    got, without = await _with_and_without(store, w, {"people": AUTHOR_PRIYA, "departments": ["Legal"]})
    assert got["hits"] == [], got
    assert got == without
    # the control: Sales finds the content through Mei's own copy, in both worlds
    got, without = await _with_and_without(store, w, {"people": AUTHOR_PRIYA, "departments": ["Sales"]})
    assert got["hits"] == [V_COPY] and got["records"] == ["RP-sales-r2"], got
    assert got == without


async def check_demo_copy_stays_excluded(store: Store) -> None:
    """r2, Mei's copy, sits in the demo connector she switched off; r1, a restricted copy, in the main one. The content
    must not come back through r2 (R28F2-1)."""
    w = copies_world([
        (_copy("RP-demo-r1", V_COPY, readable=False), PRIYA),
        (_copy("RP-demo-r2", V_COPY, readable=True, app=DEMO), PRIYA),
    ])
    got, without = await _with_and_without(store, w, {"people": AUTHOR_PRIYA}, demo_excluded=True)
    assert got["hits"] == [], got
    assert got == without


async def check_three_copies_authors(store: Store) -> None:
    """R28F2-2. r2 (Sam's) and r3 (Priya's) both readable: a search for either author answers the same whether r1
    (Priya's, unreadable) exists or not. The record-filter engine decides a content by its smallest readable copy that
    the filter matches, so each author's search cites that author's own readable copy, never r1. (The removed allow-list
    path decided by the smallest readable copy first, r2, and then matched the filter on it alone.)"""
    w = copies_world([
        (_copy("RP-c3-r1", V_COPY, readable=False), PRIYA),
        (_copy("RP-c3-r2", V_COPY, readable=True), SAM_HERE),
        (_copy("RP-c3-r3", V_COPY, readable=True), PRIYA),
    ])
    authors = {e.src: e.dst for e in w.edges if e.src_coll == "records" and e.edge_type == "AUTHORED_BY"}
    readable_by_mei = set(readable_part(w).records)
    for flt, cited in (({"people": AUTHOR_PRIYA}, "RP-c3-r3"), ({"people": [{"roles": ["author"], "ids": [SAM_HERE]}]}, "RP-c3-r2")):
        got, without = await _with_and_without(store, w, flt)
        assert got == without, (flt, got, without)
        assert got["records"] == [cited], got
        # the cited copy is one the reader may read and one the people filter matches
        assert cited in readable_by_mei and authors[cited] == flt["people"][0]["ids"][0], (cited, authors)


def generated_copies_world(seed: int, *, arjun_reads_all: bool = False) -> World:
    """1-4 contents, each with 1-3 copies: readable by Mei, restricted in her org, or in another org; each copy of a
    random type, date, author, department and connector (the main one or the demo one)."""
    rng = random.Random(10_000 + seed)
    copies: list[tuple[dict, str | None]] = []
    for c in range(rng.randint(1, 4)):
        v = f"v-RP-gc{seed}-{c}"
        for n in range(rng.randint(1, 3)):
            kind = rng.choices(["r", "u", "x"], weights=[5, 4, 1])[0]
            rec = _copy(
                f"RP-gc{seed}-{c}-{n}{kind}", v, readable=kind == "r", ext=rng.choice(["pdf", "pdf", "txt", "docx"]),
                created=1000 + rng.randint(0, 5000), departments=tuple(rng.sample(["Legal", "Sales"], rng.randint(0, 2))),
                app=DEMO if kind != "x" and rng.random() < 0.25 else None, org=OTHER_ORG if kind == "x" else ORG,
            )
            if rng.random() < 0.5:
                rec["mentions"] = [FALCON]
            author = SAM if kind == "x" else rng.choice([PRIYA, PRIYA, SAM_HERE, None])
            copies.append((rec, author))
    w = copies_world(copies, arjun_reads_all=arjun_reads_all)
    # The index ranks contents, not records: every copy of a content holds the same passages. A random order of the
    # contents, each content's records together, so removing a copy never moves its content.
    contents = sorted({rec["vrid"] for rec, _ in copies})
    rng.shuffle(contents)
    w.rank = tuple(r for v in contents for r in sorted(w.records) if w.records[r]["vrid"] == v)  # type: ignore[attr-defined]
    return w


COPY_FILTERS: tuple[tuple[dict[str, Any], dict[str, int] | None], ...] = (
    ({"people": AUTHOR_PRIYA}, None),
    ({"people": AUTHOR_PRIYA, "departments": ["Legal"]}, None),
    ({"people": AUTHOR_PRIYA}, {"source_created_after_ms": 3000}),
    ({"people": AUTHOR_PRIYA, "entityFilters": {"entityIds": [FALCON]}}, None),
    ({"people": AUTHOR_PRIYA, "departments": ["Sales"]}, None),
    ({"people": [{"roles": ["author"], "ids": [SAM_HERE]}]}, None),
)


async def check_generated_copies_answer_as_without_unreadable_records(store: Store, seeds: range) -> None:
    """For each seed, every filter, limits 1 and 4, with and without the demo connector switched off: the full answer
    (hits in order, the records cited, count, status, code, message, notes) equals the answer in the world without
    every copy Mei cannot read."""
    for seed in seeds:
        w = generated_copies_world(seed)
        answers: list[dict[tuple[int, int, bool], dict[str, Any]]] = []
        for one in (w, readable_part(w)):
            await store.clear(w)
            await store.load(one)
            answers.append({
                (f, limit, demo): (await search(store, one, flt, limit=limit, time_range=window, demo_excluded=demo))[0]
                for f, (flt, window) in enumerate(COPY_FILTERS) for limit in (1, 4) for demo in (False, True)
            })
            await store.clear(one)
        for key, got in answers[0].items():
            assert got["status"] != Status.INVALID_FILTER.value, (COPY_FILTERS[key[0]], got)
            assert got == answers[1][key], (
                f"seed {seed} filter {COPY_FILTERS[key[0]]} limit {key[1]} demo_excluded {key[2]}: {got} != {answers[1][key]}"
            )


async def check_delegated_caller_demo_copy_never_admitted_by_an_unreadable_one(store: Store) -> None:
    """R28F3-1. Arjun's agent answers Mei, publications on. Mei switched the demo connector off; Arjun did not. r1 is a
    RESTRICTED page of the space (Arjun opens it, Mei is a member and cannot); r2 is a copy of the same content in the
    demo connector, which both may read. The only copy both enumerations pass is r1, which Mei cannot read: no answer,
    as in the world without r1. A caller bound by vrid would admit the content through r1 and cite r2 from the
    connector Mei switched off. The control: with nobody's demo connector off, r2 answers in both worlds."""
    w = copies_world([
        (_copy("RP-dl-r1", V_COPY, readable=False), PRIYA),
        (_copy("RP-dl-r2", V_COPY, readable=True, app=DEMO), PRIYA),
    ], arjun_reads_all=True)
    kw: dict[str, Any] = {"reader": ARJUN, "caller": MEI}
    got, without = await _with_and_without(store, w, {"people": AUTHOR_PRIYA}, demo_off=(MEI,), **kw)
    assert got["hits"] == [], got
    assert got == without
    got, without = await _with_and_without(store, w, {"people": AUTHOR_PRIYA}, demo_off=(), **kw)
    assert got["hits"] == [V_COPY] and got["records"] == ["RP-dl-r2"], got
    assert got == without


DEMO_OFF: tuple[tuple[str, ...], ...] = ((), (MEI,), (ARJUN,), (MEI, ARJUN))


async def check_generated_delegated_copies_answer_as_without_unreadable_records(store: Store, seeds: range) -> None:
    """Delegated generated worlds: Arjun's agent answers Mei (publications on). Arjun may read Mei's copies too and the
    restricted ones; each of them may have switched the demo connector off. For each seed, filter, limit 1 and 4 and
    who switched it off, the full answer equals the answer in the world without every copy Mei cannot read."""
    for seed in seeds:
        w = generated_copies_world(seed, arjun_reads_all=True)
        answers: list[dict[tuple[int, int, int], dict[str, Any]]] = []
        for one in (w, readable_part(w)):
            await store.clear(w)
            await store.load(one)
            answers.append({
                (f, limit, d): (await search(
                    store, one, flt, reader=ARJUN, caller=MEI, limit=limit, time_range=window, demo_off=DEMO_OFF[d],
                ))[0]
                for f, (flt, window) in enumerate(COPY_FILTERS) for limit in (1, 4) for d in range(len(DEMO_OFF))
            })
            await store.clear(one)
        for key, got in answers[0].items():
            assert got["status"] != Status.INVALID_FILTER.value, (COPY_FILTERS[key[0]], got)
            assert got == answers[1][key], (
                f"seed {seed} filter {COPY_FILTERS[key[0]]} limit {key[1]} demo_off {DEMO_OFF[key[2]]}: {got} != {answers[1][key]}"
            )


# Who may read a copy in the two-party worlds: B both, M Mei only, A Arjun only (a grant), R a RESTRICTED page of the
# space only Arjun opens (both enumerations list it), N a RESTRICTED page neither opens, X another org's.
_TWO_PARTY_KINDS = ("B", "M", "A", "R", "N", "X")


def two_party_world(seed: int) -> World:
    """1-5 contents, each with 1-4 copies of random kinds (``_TWO_PARTY_KINDS``), types, dates, departments,
    connectors (main or demo) and authors. Arjun's agent answers Mei: a copy may decide only when both may read it."""
    rng = random.Random(30_000 + seed)
    w = world(restricted=False, readable=False)
    w.users[SAM_HERE] = {"id": SAM_HERE, "org": ORG, "email": "sam@rp-acme.test"}
    w.grants.append({"kind": "space", "user": SAM, "space": OTHER_SPACE})
    contents = []
    for c in range(rng.randint(1, 5)):
        v = f"v-RP-tp{seed}-{c}"
        contents.append(v)
        for n in range(rng.randint(1, 4)):
            kind = rng.choices(_TWO_PARTY_KINDS, weights=[4, 3, 3, 3, 1, 1])[0]
            rid = f"RP-tp{seed}-{c}-{n}{kind}"
            rec = _copy(rid, v, readable=kind in "BMA", ext=rng.choice(["pdf", "pdf", "txt"]),
                        created=1000 + rng.randint(0, 5000), departments=tuple(rng.sample(["Legal", "Sales"], rng.randint(0, 2))),
                        app=DEMO if kind != "X" and rng.random() < 0.2 else None, org=OTHER_ORG if kind == "X" else ORG)
            if rng.random() < 0.5:
                rec["mentions"] = [FALCON]
            rec["party"] = kind
            w.records[rid] = rec
            author = SAM if kind == "X" else rng.choice([PRIYA, PRIYA, SAM_HERE, None])
            if author is not None:
                w.edges.append(Edge("records", rid, "users", author, "AUTHORED_BY"))
            grants = {"B": (MEI, ARJUN), "M": (MEI,), "A": (ARJUN,), "R": (ARJUN,), "N": (), "X": (SAM,)}[kind]
            w.grants += [{"kind": "user", "user": u, "record": rid} for u in grants]
    rng.shuffle(contents)
    w.rank = tuple(r for v in contents for r in sorted(w.records) if w.records[r]["vrid"] == v)  # type: ignore[attr-defined]
    return w


def both_readable_part(w: World) -> World:
    """``w`` without every record either Mei or Arjun cannot read."""
    hidden = {r for r, rec in w.records.items() if rec.get("party") != "B"}
    out = World(
        orgs=list(w.orgs), users=dict(w.users), person_nodes=dict(w.person_nodes),
        records={r: rec for r, rec in w.records.items() if r not in hidden},
        edges=[e for e in w.edges if e.src not in hidden and e.dst not in hidden],
        grants=[g for g in w.grants if g.get("record") not in hidden],
    )
    out.rank = tuple(r for r in getattr(w, "rank", ()) if r not in hidden)  # type: ignore[attr-defined]
    return out


async def check_generated_two_party_delegated_answers(store: Store, seeds: range) -> None:
    """Delegated generated worlds where Mei and Arjun each read their own part: for each seed, filter, limit 1 and 4,
    who switched the demo connector off and publications on or off (off is the default: the caller's own check still
    bounds the people search), every record cited is one both may read and the
    filter's people wrote, and the full answer equals the answer in the world without every record either cannot
    read."""
    for seed in seeds:
        w = two_party_world(seed)
        answers: list[dict[tuple[int, int, int, bool], dict[str, Any]]] = []
        for one in (w, both_readable_part(w)):
            await store.clear(w)
            await store.load(one)
            answers.append({
                (f, limit, d, pub): (await search(
                    store, one, flt, reader=ARJUN, caller=MEI, limit=limit, time_range=window, demo_off=DEMO_OFF[d],
                    publications_on=pub,
                ))[0]
                for f, (flt, window) in enumerate(COPY_FILTERS) for limit in (1, 4) for d in (0, 1)
                for pub in (True, False)
            })
            await store.clear(one)
        authors = {e.src: e.dst for e in w.edges if e.src_coll == "records" and e.edge_type == "AUTHORED_BY"}
        for key, got in answers[0].items():
            where = f"seed {seed} filter {COPY_FILTERS[key[0]]} limit {key[1]} demo_off {DEMO_OFF[key[2]]} pub {key[3]}"
            assert got["status"] != Status.INVALID_FILTER.value, (where, got)
            for rid in got["records"]:
                assert w.records[rid]["party"] == "B", (where, rid, got)
                assert authors.get(rid) in COPY_FILTERS[key[0]][0]["people"][0]["ids"], (where, rid, got)
            assert got == answers[1][key], f"{where}: {got} != {answers[1][key]}"


async def check_copies_enumeration_keeps_every_passing_record(store: Store) -> None:
    """``get_accessible_virtual_record_copies`` keeps every record of a virtual record id that passes the enumeration
    (department, demo exclusion), sorted, and nothing that fails it; the one-record map names one of them."""
    w = copies_world([
        (_copy("RP-en-r1", V_COPY, readable=False, departments=("Legal",)), PRIYA),
        (_copy("RP-en-r2", V_COPY, readable=True, ext="docx", departments=("Legal",)), PRIYA),
        (_copy("RP-en-r3", V_COPY, readable=True, departments=("Legal",)), PRIYA),
        (_copy("RP-en-r4", V_COPY, readable=True, departments=("Sales",)), PRIYA),
        (_copy("RP-en-r5", V_COPY, readable=True, departments=("Legal",), app=DEMO), PRIYA),
    ])
    await store.clear(w)
    await store.load(w)
    provider = store.provider
    with store.scope(ORG):
        org = store.org(ORG)
        legal = {"departments": ["Legal"]}
        got = await provider.get_accessible_virtual_record_copies(token(MEI), org, legal)
        demo_off = await provider.get_accessible_virtual_record_copies(
            token(MEI), org, legal, exclude_app_ids=frozenset({demo_app(store)}),
        )
        one = await provider.get_accessible_virtual_record_ids(token(MEI), org, legal, raise_on_error=True)
    unreadable = ("RP-en-r1",) if ENUMERATION_ADMITS_RESTRICTED[store.kind] else ()
    assert got == {V_COPY: tuple(sorted((*unreadable, "RP-en-r2", "RP-en-r3", "RP-en-r5")))}, got
    assert demo_off == {V_COPY: tuple(sorted((*unreadable, "RP-en-r2", "RP-en-r3")))}, demo_off
    assert one[V_COPY] in got[V_COPY], one
    await store.clear(w)


COPY_CASES = (
    "copies_enumeration_keeps_every_passing_record",
    "legal_copy_never_admits_a_sales_copy",
    "demo_copy_stays_excluded",
    "three_copies_authors",
    "delegated_caller_demo_copy_never_admitted_by_an_unreadable_one",
)


CASES = (
    "restricted_page_never_crowds_out_readable_hits",
    "restricted_pages_here_and_in_another_org_change_nothing",
    "delegated_checked_is_the_intersection",
    "granted_restricted_page_is_listed",
    "entity_match_on_an_unreadable_page_changes_nothing",
    "only_unreadable_records_answer_as_none",
)

__all__ = ["CASES", "COPY_CASES", "ENUMERATION_ADMITS_RESTRICTED", "FILTERS", "everything", "world"]
