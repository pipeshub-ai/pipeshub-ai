"""The knowledge tools' ``people`` argument on a real store, held to the isolation property (TS-ISO-01, TS-ISO-04).

The answer a reader gets for ``people`` (the reply that replaces the search, or the clauses and the records the search
then admits) is the same for a world and for that world with every record the reader cannot read deleted, along with
every person node left linked to no record. So a person linked only to records the reader cannot read is never named,
offered as a choice, used for a label or matched, and an ambiguous-name reply (which ``summarize`` passes to the agent as
it is) names only people the reader can reach. In an on-behalf run "the reader" is the agent identity bounded by the
caller, as the search is.

Real: the store, ``RetrievalService.allowed_scope`` (the reader-checked map the lookup and the search read) and the
people filter. Stand-ins at their interfaces: the vector index and the publications store (``search_under_filters_support``),
and the entity access context, which only words the no-match reply.

``Store`` is the protocol of ``title_store_support`` (``load``, ``clear``, ``org``, ``scope``).
"""
from __future__ import annotations

import contextlib
import copy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

from app.agents.actions.knowledge_graph.ops import people_args
from app.agents.actions.knowledge_graph.ops.people_args import (
    PeopleArgsError,
    resolve_people_args,
)
from app.modules.retrieval import entity_permissions
from app.modules.retrieval.entity_permissions import get_entity_access_context
from app.modules.retrieval.person_roles import ROLE_NAMES, edge_types_for
from tests.integration.graph_db.people_filter_support import readable
from tests.integration.graph_db.search_under_filters_support import (
    Publications,
    _people_k,
    _scan_cap,
    retrieval_for,
)
from tests.unit.modules.retrieval.people_oracle import token
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    G1,
    LENA,
    MEI,
    ORG_A,
    ORG_B,
    PRIYA,
    PRIYA_B_PERSON,
    Edge,
    World,
    _rec,
    _user,
    build_spec_world,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.integration.graph_db.title_store_support import Store

# An org A person of Priya's name and another email, the author of HX only, which no one reads.
NAMESAKE, HX = "p-priya-namesake", "HX"
NAMESAKE_EMAIL = "priya.r@outside.test"
# An org A person node of Priya's own email under another name, linked only to HX: its name must never label Priya.
CODENAME, CODENAME_NAME = "p-priya-codename", "Priya Codename"
# An org B person of Priya's name: never found in org A.
OTHER_ORG_NAMESAKE = "p-priya-raman-globex"
# A person only Mei's records name (MX: only Mei reads it): hidden from an on-behalf run bounded by Arjun.
MEI_ONLY_PERSON, MX = "p-priya-mei-only", "MX"
MEI_ONLY_EMAIL = "priya.m@outside.test"

_ASKED = (
    "Priya", "Priya Raman", "priya@acme.test", NAMESAKE_EMAIL, "Lena", "lena@outside.test", "Arjun", "Mei",
    "sam@globex.test", "me", "nobody@nowhere.test", "Priya Codename", MEI_ONLY_EMAIL,
)
_ROLES = (["author"], ["creator"], ["author", "creator", "editor", "assignee", "mentioned"])


def agent_world() -> World:
    """The spec world with names; an unreadable namesake of Priya in org A, a node of Priya's email under another name
    linked only to the unreadable HX, one in org B, and a person only Mei's record MX names."""
    world = build_spec_world()
    names = {PRIYA: "Priya Raman", ARJUN: "Arjun Rao", MEI: "Mei Lin", LENA: "Priya Lena", PRIYA_B_PERSON: "Priya Raman"}
    for node_id, name in names.items():
        (world.users.get(node_id) or world.person_nodes[node_id])["name"] = name
    world.person_nodes[NAMESAKE] = {**_user(NAMESAKE, ORG_A, NAMESAKE_EMAIL), "name": "Priya Raman"}
    world.person_nodes[CODENAME] = {**_user(CODENAME, ORG_A, "priya@acme.test"), "name": CODENAME_NAME}
    world.person_nodes[OTHER_ORG_NAMESAKE] = {**_user(OTHER_ORG_NAMESAKE, ORG_B, "praman@globex.test"), "name": "Priya Raman"}
    world.person_nodes[MEI_ONLY_PERSON] = {**_user(MEI_ONLY_PERSON, ORG_A, MEI_ONLY_EMAIL), "name": "Priya Mehta"}
    world.records[HX] = _rec(HX, ORG_A, "FILE", 5000, 5000)
    world.records[MX] = _rec(MX, ORG_A, "FILE", 5100, 5100)
    world.edges += [
        Edge("records", HX, "person", NAMESAKE, "AUTHORED_BY"),
        Edge("records", HX, "person", NAMESAKE, "CREATED_BY"),
        Edge("records", HX, "person", CODENAME, "AUTHORED_BY"),
        Edge("records", G1, "person", OTHER_ORG_NAMESAKE, "AUTHORED_BY"),
        Edge("records", MX, "person", MEI_ONLY_PERSON, "AUTHORED_BY"),
    ]
    world.grants.append({"kind": "user", "user": MEI, "record": MX})
    return world


def readable_by_all(world: World, org: str, readers: tuple[str, ...]) -> dict[str, str]:
    """The records every one of ``readers`` may read (an on-behalf run: the agent identity and the caller)."""
    maps = [readable(world, org, r) for r in readers]
    return {v: r for v, r in maps[0].items() if all(m.get(v) == r for m in maps[1:])}


def without_unreadable(world: World, org: str, reader: str, *also: str) -> World:
    """``world`` with every record ``reader`` (and each of ``also``) cannot read deleted, in every org, with its edges
    and grants, and every person node no record links to any more."""
    kept = set(readable_by_all(world, org, (reader, *also)).values())
    out = copy.deepcopy(world)
    out.records = {r: rec for r, rec in out.records.items() if r in kept}
    out.edges = [e for e in out.edges if not ({e.src_coll, e.dst_coll} & {"records"}) or
                 (e.src if e.src_coll == "records" else e.dst) in kept]
    out.grants = [g for g in out.grants if "record" not in g or g["record"] in kept]
    linked = {e.src if e.src_coll == "person" else e.dst for e in out.edges if "person" in (e.src_coll, e.dst_coll)}
    out.person_nodes = {i: n for i, n in out.person_nodes.items() if i in linked}
    return out


@contextlib.contextmanager
def small_bounds(store: Store, cap: int) -> Iterator[None]:
    """The candidate scan cap at ``cap`` on the store, the people filter's bound (``RECORD_FILTER_K``) at ``cap``, and
    no time for the listing probe: no bound may decide who is shown."""
    with _scan_cap(store, cap), _people_k(cap), \
            patch.object(entity_permissions, "LISTING_DEADLINE_SECONDS", 0.0), \
            patch.object(entity_permissions, "PROBE_ROUND_BUDGET", 1):
        yield


async def answer(
    store: Store, world: World, org: str, reader: str, people: list[dict], *, caller: str | None = None,
    publications: bool | None = None,
) -> tuple[Any, ...]:
    """What the tool call gets for ``people``: a refusal, the reply, or the clauses and what the search then admits.
    ``caller``: an on-behalf run, the agent reading as ``reader`` for the person ``caller``, who is also the token user.
    ``publications`` (default: on exactly when there is a caller): on, the search bounds by the caller too."""
    org_id = store.org(org)
    asker = caller or reader
    on = caller is not None if publications is None else publications
    retrieval = retrieval_for(store, world, Publications(store, world, on=on))
    user_info: dict[str, Any] = {"userId": token(asker), "orgId": org_id}
    if caller:
        user_info["callerUserId"] = token(caller)
    state = {
        "org_id": org_id, "user_id": token(asker), "knowledge_user_id": token(reader), "user_info": user_info,
        "user_email": world.users[asker]["email"], "graph_provider": store.provider, "retrieval_service": retrieval,
        "filters": {},
    }
    with store.scope(org):
        context = await get_entity_access_context(None, store.provider, org_id=org_id, user_id=token(reader))
        with patch.object(people_args, "load_entity_access_context", AsyncMock(return_value=context)):
            try:
                resolved = await resolve_people_args(state, people)  # type: ignore[arg-type]
            except PeopleArgsError as exc:
                return ("refused", str(exc))
        if resolved.reply is not None:
            return ("reply", resolved.reply)
        scope = await retrieval.allowed_scope(
            token(reader), org_id, {"people": resolved.clauses},
            caller_user_id=token(caller) if caller else None, people_self_user_id=token(asker),
        )
    admitted = sorted(scope.checked or {}) if scope.early is None else (scope.early.get("status"), scope.early.get("message"))
    return ("search", resolved.clauses, admitted)


def _calls() -> list[list[dict]]:
    single = [[{"person": asked, "roles": roles}] for asked in _ASKED for roles in _ROLES]
    pairs = [
        [{"person": "Priya Raman", "roles": ["author"]}, {"person": "me", "roles": ["mentioned", "assignee"]}],
        [{"person": "lena@outside.test", "roles": ["author"]}, {"person": "Arjun", "roles": ["editor"]}],
    ]
    return [*single, *pairs]


# (reader, caller, publications on). With publications off the search reads as the agent identity alone, so the
# world it is compared with deletes only what the reader cannot read.
_RUNS = ((MEI, None, False), (ARJUN, None, False), (PRIYA, None, False), (MEI, ARJUN, True), (MEI, ARJUN, False))


def _bound_by(reader: str, caller: str | None, publications: bool) -> tuple[str, ...]:
    """Who bounds a people search: the reader, and on someone's behalf the caller too, with publications on or off
    (``publications`` no longer changes the bound under people)."""
    del publications
    return (reader, caller) if caller else (reader,)


async def check_answer_ignores_records_the_reader_cannot_read(store: Store) -> None:
    """The unreadable-records property, for each reader of org A and two on-behalf runs (the agent reading as Mei for Arjun, with
    publications on and off), every name and role set above."""
    world = agent_world()
    compared = 0
    for reader, caller, pubs in _RUNS:
        bound = _bound_by(reader, caller, pubs)
        lean = without_unreadable(world, ORG_A, *bound)
        assert readable_by_all(lean, ORG_A, bound) == readable_by_all(world, ORG_A, bound)
        await store.load(world)
        full = [await answer(store, world, ORG_A, reader, call, caller=caller, publications=pubs) for call in _calls()]
        await store.clear(world)
        await store.load(lean)
        cut = [await answer(store, lean, ORG_A, reader, call, caller=caller, publications=pubs) for call in _calls()]
        await store.clear(lean)
        for call, got, want in zip(_calls(), full, cut, strict=True):
            assert got == want, (reader, caller, pubs, call, got, want)
            compared += 1
        # Nobody known only through records the reader cannot read is ever named, whoever asks and however.
        for got in full:
            text = repr(got)
            for hidden in (NAMESAKE_EMAIL, NAMESAKE, CODENAME, CODENAME_NAME, "praman@globex.test", OTHER_ORG_NAMESAKE):
                assert hidden not in text, (reader, caller, got)
            if caller == ARJUN and pubs:
                assert MEI_ONLY_EMAIL not in text and MEI_ONLY_PERSON not in text and "Priya Mehta" not in text, got
        assert any(got[0] == "search" and got[2] and not isinstance(got[2], tuple) for got in full), "nothing was searched"
    assert compared == len(_RUNS) * len(_calls())


async def check_ambiguous_reply_names_only_reachable_people(store: Store) -> None:
    """"Priya" names Priya Raman (P1, readable), Priya Lena (P2, readable), the org A namesake and a node of Priya's
    email under another name (HX, unreadable), Priya Mehta (MX, only Mei) and org B's namesake. The pick-by-email
    reply lists the people the reader can reach, labelled only from readable nodes, and nothing is searched."""
    world = agent_world()
    await store.load(world)
    kind, reply = await answer(store, world, ORG_A, MEI, [{"person": "Priya", "roles": ["author"]}])
    assert kind == "reply"
    assert "Priya Raman (priya@acme.test)" in reply and "Priya Lena" in reply and "Priya Mehta" in reply
    assert NAMESAKE_EMAIL not in reply and "globex" not in reply and CODENAME_NAME not in reply
    # On behalf of Arjun, Mei's own record MX is out of reach: Priya Mehta is not offered.
    kind, reply = await answer(store, world, ORG_A, MEI, [{"person": "Priya", "roles": ["author"]}], caller=ARJUN)
    assert kind == "reply" and "Priya Mehta" not in reply and "Priya Raman (priya@acme.test)" in reply
    # Arjun reads P1 and P2 as well; a role neither readable record carries is no match, one reply for every name.
    no_match = {await answer(store, world, ORG_A, ARJUN, [{"person": asked, "roles": ["reviewer"]}])
                for asked in ("Priya", NAMESAKE_EMAIL, "nobody@nowhere.test", "sam@globex.test")}
    assert len(no_match) == 1 and next(iter(no_match))[0] == "reply"


# A person with one record Mei reads (BR) and more records than the scan cap that no one reads, among namesakes with
# nothing readable: the scan cap, a round budget and the probe deadline at their smallest decide nothing.
BIG, BR = "p-big-author", "BR"


def bounded_world(unreadable: int = 12, namesakes: int = 5) -> World:
    world = build_spec_world()
    world.person_nodes[BIG] = {**_user(BIG, ORG_A, "big@outside.test"), "name": "Quinn Big"}
    world.records[BR] = _rec(BR, ORG_A, "FILE", 1000, 1000)
    world.edges.append(Edge("records", BR, "person", BIG, "AUTHORED_BY"))
    world.grants.append({"kind": "user", "user": MEI, "record": BR})
    for n in range(unreadable):
        rid = f"BU{n:03d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 9000 + n, 9000 + n)
        world.edges.append(Edge("records", rid, "person", BIG, "AUTHORED_BY"))
    for k in range(namesakes):
        pid, rid = f"p-quinn-{k}", f"QU{k}"
        world.person_nodes[pid] = {**_user(pid, ORG_A, f"quinn{k}@outside.test"), "name": f"Quinn Shadow{k}"}
        world.records[rid] = _rec(rid, ORG_A, "FILE", 9500 + k, 9500 + k)
        world.edges.append(Edge("records", rid, "person", pid, "AUTHORED_BY"))
    return world


async def check_no_bound_decides_who_is_shown(store: Store) -> None:
    """R1-1: with the scan cap at 3, the probe deadline at 0 and a round budget of 1, the one person Mei can read is
    still found and searched; the answer equals the one with every unreadable record and orphan person deleted."""
    world = bounded_world()
    lean = without_unreadable(world, ORG_A, MEI)
    assert set(lean.person_nodes) & {BIG} and not set(lean.person_nodes) & {f"p-quinn-{k}" for k in range(5)}
    calls = [[{"person": "Quinn", "roles": ["author"]}], [{"person": "big@outside.test", "roles": ["author"]}]]
    out = []
    for w in (world, lean):
        await store.load(w)
        with small_bounds(store, 3):
            out.append([await answer(store, w, ORG_A, MEI, call) for call in calls])
        await store.clear(w)
    assert out[0] == out[1], out
    for got in out[0]:
        assert got[0] == "search" and got[2] == ["v-BR"], got


async def check_no_bound_decides_who_is_shown_on_behalf(store: Store) -> None:
    """R2-1 and R1-6: the agent reads as Mei and Arjun (the token user) chats with it. Quinn has more records than the
    scan cap, and BR, his one readable record, is readable only by Mei. With publications on or off the people search
    is bounded by Arjun too (his own check on every copy and every hit), who reads none of Quinn's records. Each
    answer equals the one for the world with every record outside that bound, and every orphan person, deleted: the
    recount at the cap never reads the token user's own permissions."""
    world = bounded_world()
    assert not any(g.get("user") == ARJUN and g.get("record") == BR for g in world.grants)
    calls = [[{"person": "Quinn", "roles": ["author"]}], [{"person": "big@outside.test", "roles": ["author"]}]]
    for pubs in (False, True):
        lean = without_unreadable(world, ORG_A, *_bound_by(MEI, ARJUN, pubs))
        out = []
        for w in (world, lean):
            await store.load(w)
            with small_bounds(store, 3):
                out.append([await answer(store, w, ORG_A, MEI, call, caller=ARJUN, publications=pubs) for call in calls])
            await store.clear(w)
        assert out[0] == out[1], (pubs, out)
        for got in out[0]:
            assert got[0] == "reply" and "Quinn" not in got[1] and "big@outside" not in got[1], (pubs, got)


def _authored_only_unreadable(records: int) -> World:
    """``bounded_world`` with Quinn Big the author of ``records`` records no one reads, and nothing else."""
    world = bounded_world(unreadable=records, namesakes=0)
    world.records.pop(BR)
    world.edges = [e for e in world.edges if BR not in (e.src, e.dst)]
    world.grants = [g for g in world.grants if g.get("record") != BR]
    return world


async def check_missing_token_user_never_depends_on_the_count(store: Store) -> None:
    """R2-1: a search reads as Mei for a token user with no graph user in the org, filtered to Quinn Big as author.
    Whether Quinn has 0 records or more than the scan cap, none readable, the answer is the same: the recount at the
    cap walks as the reader, so "unavailable" never tells that a person has at least the cap of records."""
    ghost = "token-of-no-graph-user"
    clauses = [{"roles": ["author"], "ids": [BIG]}]
    out = []
    for records in (0, 4):
        world = _authored_only_unreadable(records)
        assert not [r for r in readable(world, ORG_A, MEI).values() if r.startswith("BU")]
        await store.load(world)
        org_id = store.org(ORG_A)
        retrieval = retrieval_for(store, world, Publications(store, world))
        with store.scope(ORG_A), small_bounds(store, 3):
            scope = await retrieval.allowed_scope(
                token(MEI), org_id, {"people": clauses}, caller_user_id=None, people_self_user_id=ghost,
            )
        await store.clear(world)
        out.append(sorted(scope.checked or {}) if scope.early is None else (scope.early.get("status"), scope.early.get("message")))
    from app.modules.retrieval.retrieval_service import (
        PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
    )

    assert out[0] == out[1], out
    # Not vacuous: the answer is "no match", not the outage reply both would give if the reader's lookup failed.
    assert not (isinstance(out[0], tuple) and out[0][1] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE), out


# More people of one name than the old name lookup's ceiling (3200), none linked to a record anyone reads, and one
# readable person of the same name.
MANY_NAMESAKES = 3300


def crowded_world(namesakes: int = MANY_NAMESAKES) -> World:
    world = bounded_world(unreadable=0, namesakes=0)
    world.person_nodes["p-quinn-exact"] = {**_user("p-quinn-exact", ORG_A, "quinn@outside.test"), "name": "Quinn"}
    world.records["QX"] = _rec("QX", ORG_A, "FILE", 9400, 9400)
    world.edges.append(Edge("records", "QX", "person", "p-quinn-exact", "AUTHORED_BY"))
    for k in range(namesakes):
        pid = f"p-quinn-many-{k:04d}"
        world.person_nodes[pid] = {**_user(pid, ORG_A, f"q{k}@outside.test"), "name": f"Quinn A{k:04d}"}
        world.edges.append(Edge("records", "QX", "person", pid, "AUTHORED_BY"))
    return world


async def check_more_hidden_namesakes_than_any_ceiling(store: Store) -> None:
    """R1-5: 3300 people named "Quinn A...", and one named exactly "Quinn", linked only to QX, which no one reads, do
    not push out, outnumber or out-match Quinn Big (BR, readable by Mei): "Quinn" is Quinn Big, as in the world with
    QX and the orphans deleted."""
    world = crowded_world()
    lean = without_unreadable(world, ORG_A, MEI)
    assert len(world.person_nodes) - len(lean.person_nodes) > MANY_NAMESAKES
    calls = [[{"person": "Quinn", "roles": ["author"]}], [{"person": "Quinn A0001", "roles": ["author"]}]]
    out = []
    for w in (world, lean):
        await store.load(w)
        out.append([await answer(store, w, ORG_A, MEI, call) for call in calls])
        await store.clear(w)
    assert out[0] == out[1], out
    assert out[0][0][0] == "search" and out[0][0][2] == ["v-BR"], out[0][0]
    assert out[0][1][0] == "reply" and "p-quinn-many" not in out[0][1][1] and "q1@outside" not in out[0][1][1], out[0][1]


def _linked_in_model(world: World, org: str, records: set[str], edge_types: set[str], fragment: str) -> set[str]:
    """``find_people_linked_to_records`` by the reference model: the org's user and person nodes linked by one of
    ``edge_types`` to one of ``records`` of the org, whose lower-cased name or email contains ``fragment``."""
    nodes = {**world.users, **world.person_nodes}
    found = set()
    for e in world.edges:
        if e.edge_type not in edge_types:
            continue
        for rec_coll, rec, node_coll, node in ((e.src_coll, e.src, e.dst_coll, e.dst), (e.dst_coll, e.dst, e.src_coll, e.src)):
            if rec_coll == "records" and rec in records and world.records[rec]["org"] == org and node_coll in ("users", "person"):
                n = nodes.get(node)
                if n and n["org"] == org and (
                    fragment in str(n.get("name") or "").lower() or fragment in str(n.get("email") or "").lower()
                ):
                    found.add(node)
    return found


async def check_people_linked_to_records(store: Store) -> None:
    """The join itself: only nodes of the asked org linked by the asked edge types to the given records come back,
    with their collection; another org's node linked to an org A record (MX) never does, nor does anyone through
    another org's records, and records not given link no one."""
    world = agent_world()
    # MX (org A, Mei reads it) also names org B's Priya Raman: an edge across orgs, which the join must not follow.
    world.edges.append(Edge("records", MX, "person", OTHER_ORG_NAMESAKE, "AUTHORED_BY"))
    await store.load(world)
    provider = store.provider
    org_a = store.org(ORG_A)
    mei = sorted(readable(world, ORG_A, MEI).values())
    every_a = sorted(r for r, rec in world.records.items() if rec["org"] == ORG_A)
    every_b = sorted(r for r, rec in world.records.items() if rec["org"] == ORG_B)
    all_roles = edge_types_for(list(ROLE_NAMES))
    with store.scope(ORG_A):
        for records, roles, fragment in (
            (mei, all_roles, "priya"), (mei, all_roles, ""), (every_a, all_roles, "priya"),
            (every_a, edge_types_for(["author"]), ""), (mei, edge_types_for(["assignee"]), ""),
            (every_b, all_roles, ""), ([*every_a, *every_b], all_roles, "raman"),
        ):
            rows = await provider.find_people_linked_to_records(org_a, fragment, record_ids=records, edge_types=roles)
            want = _linked_in_model(world, ORG_A, set(records), set(roles), fragment)
            assert {r["id"] for r in rows} == want, (records, roles, fragment, rows)
            assert all(r["collection"] == ("users" if r["id"] in world.users else "person") for r in rows), rows
            assert [(r["collection"], r["id"]) for r in rows] == sorted((r["collection"], r["id"]) for r in rows), rows
            assert OTHER_ORG_NAMESAKE not in {r["id"] for r in rows}
            assert "praman@globex.test" not in repr(rows)
        assert {r["id"] for r in await provider.find_people_linked_to_records(
            org_a, "", record_ids=every_a, edge_types=all_roles)} >= {NAMESAKE, CODENAME, MEI_ONLY_PERSON}
        # Records not in the list link no one, whatever links them.
        assert await provider.find_people_linked_to_records(org_a, "", record_ids=["no-such-record"], edge_types=all_roles) == []
    await store.clear(world)


async def _tool_answer(h: Any, people: list[dict]) -> str:  # noqa: ANN401
    """The text ``knowledgegraph__search`` returns for ``people``: resolved as ``KnowledgeService.search`` resolves it,
    then the real ``execute_search``. Load-specific ids (vrids, org ids) are read back as the world's."""
    from app.agents.actions.knowledge_graph.ops import search as search_ops
    from app.agents.actions.knowledge_graph.ops.people_args import (
        people_clauses_or_answer,
    )
    from tests.integration.graph_db.search_e2e_support import QUERY, refs_by_position

    with h.running():
        state = h.state()
        clauses, reply = await people_clauses_or_answer(state, people)
        out = reply if reply is not None else await search_ops.execute_search(state, QUERY, people=clauses)
    import json

    text = out if isinstance(out, str) else json.dumps(out, default=str, sort_keys=True)
    for rid, rec in h.world.records.items():
        if rec.get("vrid"):
            text = text.replace(rec["vrid"], f"<{rid}>")
    for org in h.world.orgs:
        text = text.replace(h.store.org(org), org)
    return refs_by_position(text)


def tool_world() -> World:
    """The end-to-end search world (``search_e2e_support``) with Priya named, and a namesake of hers who authored only
    records Mei cannot open."""
    from tests.integration.graph_db.search_e2e_support import (
        HIDDEN,
        add_unreadable,
        e2e_world,
    )

    world = e2e_world()
    add_unreadable(world)
    world.users[PRIYA]["name"] = "Priya Raman"
    world.users[ARJUN]["name"] = "Arjun Rao"
    world.person_nodes[NAMESAKE] = {**_user(NAMESAKE, ORG_A, NAMESAKE_EMAIL), "name": "Priya Raman"}
    world.edges += [Edge("records", HIDDEN, "person", NAMESAKE, "AUTHORED_BY"),
                    Edge("records", "E-LEAK-A", "person", NAMESAKE, "AUTHORED_BY")]
    return world


async def check_tool_answer_ignores_records_the_reader_cannot_read(
    store: Store, home: str, monkeypatch: Any,  # noqa: ANN401
) -> None:
    """R1-6: the whole ``knowledgegraph__search`` answer (the reply, or the records, notes and counts) for Mei is the
    same text for the world and for the world with every record she cannot read, and every orphan person, deleted."""
    import os

    from tests.integration.graph_db.search_e2e_support import Harness

    world = tool_world()
    lean = without_unreadable(world, ORG_A, MEI)
    calls = [
        [{"person": "Priya Raman", "roles": ["author"]}],
        [{"person": "priya@acme.test", "roles": ["author"]}],
        [{"person": NAMESAKE_EMAIL, "roles": ["author"]}],
        [{"person": "Arjun", "roles": ["author"]}],
    ]
    answers = []
    for name, w in (("full", world), ("lean", lean)):
        h = Harness(store, w, os.path.join(home, name), monkeypatch)
        await h.load()
        answers.append([await _tool_answer(h, call) for call in calls])
        await store.clear(w)
    for call, got, want in zip(calls, *answers, strict=True):
        assert got == want, (call, got, want)
    assert NAMESAKE_EMAIL not in "".join(answers[0]) and NAMESAKE not in "".join(answers[0])
    # Not vacuous: Priya's readable records are listed.
    assert "supplier terms" in answers[0][0] or "board deck" in answers[0][0], answers[0][0]


class _SeenSummarizer:
    """The quarantined summarizer, as a recorder: what it would read is the answer (it is the only reader of the
    results); it then declines, so ``summarize`` returns its fixed error text."""

    def __init__(self) -> None:
        self.read: list[str] = []

    async def summarize(self, texts: list[str], **_: Any) -> None:  # noqa: ANN401
        from harness_core.context.quarantine import QuarantineFailed

        self.read.extend(texts)
        raise QuarantineFailed("recorded")


async def _other_tool_answer(h: Any, tool: str, people: list[dict], *, caller: str | None = None) -> str:  # noqa: ANN401
    """The text ``knowledgegraph__<tool>`` returns for ``people`` through ``KnowledgeGraph`` (for summarize: also what
    its summarizer read), with load-specific ids read back as the world's."""
    import json

    from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
    from app.core.org_context import OrgContext, bind, bound_org_id
    from tests.integration.graph_db.search_e2e_support import QUERY, refs_by_position

    seen = _SeenSummarizer()
    with h.running(), patch("app.harness.quarantine.summarizer_in", return_value=seen), \
            patch("app.modules.transformers.blob_storage.BlobStorage", return_value=h.blob()), contextlib.ExitStack() as org:
        state = h.state(caller=caller)
        if bound_org_id() is None:  # as a request binds it (PostgreSQL's store scope already has)
            org.enter_context(bind(OrgContext(state["org_id"], state["user_id"], "user", "jwt", "req-s6")))
        tool_obj = KnowledgeGraph(state)
        if tool == "search_timeline":
            out: Any = await tool_obj.search_timeline(query=QUERY, people=people)
        elif tool == "summarize":
            out = [await tool_obj.summarize(query=QUERY, people=people), seen.read]
        else:
            out = await tool_obj.navigate(people=people)
    text = out if isinstance(out, str) else json.dumps(out, default=str, sort_keys=True)
    for rid, rec in h.world.records.items():
        if rec.get("vrid"):
            text = text.replace(rec["vrid"], f"<{rid}>")
    for org in h.world.orgs:
        text = text.replace(h.store.org(org), org)
    return refs_by_position(text)


async def check_other_tools_ignore_records_the_reader_cannot_read(
    store: Store, home: str, monkeypatch: Any, tool: str,  # noqa: ANN401
) -> None:
    """R1-6: ``search_timeline``, ``summarize`` (with what its summarizer reads) and ``navigate`` answer Mei, and the
    agent reading as Mei for Arjun, the same text for the world and for the world with every record outside the bound,
    and every orphan person, deleted. Publications are off in this harness, so the on-behalf bound is Mei's."""
    import os

    from tests.integration.graph_db.search_e2e_support import Harness

    world = tool_world()
    lean = without_unreadable(world, ORG_A, MEI)
    calls = [
        [{"person": "Priya Raman", "roles": ["author"]}],
        [{"person": "priya@acme.test", "roles": ["author"]}],
        [{"person": NAMESAKE_EMAIL, "roles": ["author"]}],
    ]
    answers = []
    for name, w in (("full", world), ("lean", lean)):
        h = Harness(store, w, os.path.join(home, f"{tool}-{name}"), monkeypatch)
        await h.load()
        answers.append([await _other_tool_answer(h, tool, call, caller=caller) for caller in (None, ARJUN) for call in calls])
        await store.clear(w)
    for got, want in zip(*answers, strict=True):
        assert got == want, (tool, got, want)
    joined = "".join(answers[0])
    assert NAMESAKE_EMAIL not in joined and NAMESAKE not in joined, joined
    # Not vacuous: Priya's readable record is in the answer (for summarize: in what the summarizer read).
    assert "board deck" in answers[0][0] or "supplier terms" in answers[0][0], answers[0][0][:4000]


# ---- Fix round 3 ------------------------------------------------------------------------------------------------------


async def check_join_never_follows_another_orgs_record(store: Store) -> None:
    """R3-2: the join checks the record side too. An org B record (G1) linked to an org A node (Priya, as author)
    links no one in org A, alone or next to org A's own records."""
    world = agent_world()
    world.edges.append(Edge("records", G1, "users", PRIYA, "AUTHORED_BY"))
    await store.load(world)
    org_a = store.org(ORG_A)
    all_roles = edge_types_for(list(ROLE_NAMES))
    with store.scope(ORG_A):
        alone = await store.provider.find_people_linked_to_records(org_a, "", record_ids=[G1], edge_types=all_roles)
        assert alone == [], alone
        mx_only = await store.provider.find_people_linked_to_records(org_a, "", record_ids=[MX], edge_types=all_roles)
        both = await store.provider.find_people_linked_to_records(org_a, "", record_ids=[G1, MX], edge_types=all_roles)
        assert both == mx_only and PRIYA not in {r["id"] for r in both}, both
    await store.clear(world)


# R3-1: one content (virtual record id ``TWIN_V``) in three records of the restricted-page world, where Mei and Arjun
# are members of the space. TW_A is restricted to Arjun (Mei's enumeration admits it; she cannot read it) and by
# Priya; TW_B and TW_C are open to the space, by Priya and by Lena. Which copy decides the vrid must not depend on TW_A.
TWIN_V, TW_A, TW_B, TW_C, RP_LENA = "v-RP-twin", "RP-twin-a", "RP-twin-b", "RP-twin-c", "p-rp-lena"


def twin_world(*, with_unreadable: bool = True) -> World:
    from tests.integration.graph_db import restricted_page_support as rp

    w = rp.world(restricted=False, readable=False)
    w.users[rp.PRIYA]["name"] = "Priya Raman"
    w.person_nodes[RP_LENA] = {"id": RP_LENA, "org": rp.ORG, "email": "lena@rp-outside.test", "name": "Lena Park"}
    if with_unreadable:
        w.records[TW_A] = {**rp._pdf(TW_A, rp.ORG, rp.SPACE, rule="RESTRICTED", created=3100), "vrid": TWIN_V}
        w.edges.append(Edge("records", TW_A, "users", rp.PRIYA, "AUTHORED_BY"))
        w.grants.append({"kind": "user", "user": rp.ARJUN, "record": TW_A})
    w.records[TW_B] = {**rp._pdf(TW_B, rp.ORG, rp.SPACE, rule="OPEN", created=3000), "vrid": TWIN_V}
    w.edges.append(Edge("records", TW_B, "users", rp.PRIYA, "AUTHORED_BY"))
    w.records[TW_C] = {**rp._pdf(TW_C, rp.ORG, rp.SPACE, rule="OPEN", created=2900), "vrid": TWIN_V}
    w.edges.append(Edge("records", TW_C, "person", RP_LENA, "AUTHORED_BY"))
    w.rank = tuple(r for r in (TW_A, TW_B, TW_C) if r in w.records)  # type: ignore[attr-defined]
    return w


_TWIN_ASKS = (
    [{"person": "Lena", "roles": ["author"]}],
    [{"person": "lena@rp-outside.test", "roles": ["author"]}],
    [{"person": "Priya", "roles": ["author"]}],
)


async def check_twin_vrid_people_lookup_ignores_the_unreadable_copy(store: Store) -> None:
    """R3-1, the people lookup: asking for Lena (or Priya) as author gives the same answer as the world with the
    unreadable copy TW_A deleted."""
    from tests.integration.graph_db import restricted_page_support as rp

    out = []
    for with_unreadable in (True, False):
        w = twin_world(with_unreadable=with_unreadable)
        await store.load(w)
        out.append([await answer(store, w, rp.ORG, rp.MEI, ask) for ask in _TWIN_ASKS])
        await store.clear(w)
    for ask, got, want in zip(_TWIN_ASKS, *out, strict=True):
        assert got == want, (ask, got, want)


async def check_twin_vrid_search_answer_ignores_the_unreadable_copy(store: Store) -> None:
    """R3-1, the search the tool runs: the people argument resolved for Mei, then the search under those clauses.
    The hits (or the reply) equal those of the world with TW_A deleted."""
    from app.agents.actions.knowledge_graph.ops.people_args import (
        people_clauses_or_answer,
    )
    from tests.integration.graph_db import restricted_page_support as rp

    out = []
    for with_unreadable in (True, False):
        w = twin_world(with_unreadable=with_unreadable)
        await store.load(w)
        got = []
        for ask in _TWIN_ASKS:
            org_id = store.org(rp.ORG)
            retrieval, _ = rp.retrieval_for(store, w)
            state = {
                "org_id": org_id, "user_id": token(rp.MEI), "user_info": {"userId": token(rp.MEI), "orgId": org_id},
                "user_email": w.users[rp.MEI]["email"], "graph_provider": store.provider, "retrieval_service": retrieval,
                "filters": {},
            }
            with store.scope(rp.ORG):
                context = await get_entity_access_context(None, store.provider, org_id=org_id, user_id=token(rp.MEI))
                with patch.object(people_args, "load_entity_access_context", AsyncMock(return_value=context)):
                    clauses, reply = await people_clauses_or_answer(state, ask)  # type: ignore[arg-type]
            if reply is not None:
                got.append(("reply", reply))
                continue
            response, _ = await rp.search(store, w, {"people": clauses}, limit=5)
            got.append(("search", clauses, response))
        await store.clear(w)
        out.append(got)
    for ask, got, want in zip(_TWIN_ASKS, *out, strict=True):
        assert got == want, (ask, got, want)
