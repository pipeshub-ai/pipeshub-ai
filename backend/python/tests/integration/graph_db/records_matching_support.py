"""``get_record_ids_matching`` on a real store, held to the reference model.

The read carries no permission check and no indexing gate (the caller checks access itself), so the model here is the record predicates alone: org, live, not a placeholder or internal, every people
clause (``people_oracle``'s nodes and holders).
Each ``check_*`` takes a ``Store``: ``load(world)`` writes an oracle world through the provider, ``org(o)`` is the id the
store holds for org ``o`` and ``scope(o)`` binds it.
"""
from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any, Protocol

import pytest

from app.config.constants.arangodb import FOLDER_MIME_TYPES
from app.modules.retrieval.people_filter import (
    resolve_people_refs,
    resolve_people_scope,
)
from app.services.graph_db.common.utils import RECORDS_MATCHING_MAX_IDS
from tests.unit.modules.retrieval.people_oracle import (
    _clause_nodes,
    _holders,
    _readable,
    generated_world,
    token,
)
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    LENA,
    MEI,
    ORG_A,
    ORG_B,
    P1,
    PERSON_TO_RECORD_EDGES,
    PRIYA,
    PRIYA_B_PERSON,
    ROLE_TO_EDGE,
    SAM,
    Edge,
    World,
    _rec,
    build_spec_world,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_PDF = "application/pdf"
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_FOLDER = FOLDER_MIME_TYPES[0]


class Store(Protocol):
    provider: IGraphDBProvider

    async def load(self, world: World) -> None: ...

    async def clear(self, world: World) -> None: ...

    def org(self, org: str) -> str: ...

    def scope(self, org: str) -> AbstractContextManager[object]: ...


# ---- the reference model ----------------------------------------------------------------------------------------------

def plain(world: World, rid: str) -> bool:
    r = world.records[rid]
    return not (r.get("deleted") or r.get("placeholder") or r.get("internal"))


def _passes(world: World, org: str, user: str, rid: str, people: list[dict] | None) -> bool:
    r = world.records[rid]
    if r["org"] != org or not plain(world, rid):
        return False
    for clause in people or ():
        who = _clause_nodes(world, org, user, clause)
        if not (_holders(world, {rid}, tuple(clause["roles"])).get(rid, set()) & who):
            return False
    return True


def matching(world: World, org: str, user: str, ids: list[str], *, people: list[dict] | None = None) -> set[str]:
    """What ``get_record_ids_matching`` answers: ``user`` only names whom ``self`` is."""
    return {i for i in ids if i in world.records and _passes(world, org, user, i, people)}


def refs(world: World, org: str, user: str, clauses: list[dict] | None) -> list[dict] | None:
    """Person refs built by the model (not by the code under test): each clause's nodes and edge types."""
    if clauses is None:
        return None
    out = []
    for clause in clauses:
        nodes = _clause_nodes(world, org, user, clause)
        edges = [ROLE_TO_EDGE[r] for r in clause["roles"]]
        out.append({"userIds": sorted(i for c, i in nodes if c == "users"), "personIds": sorted(i for c, i in nodes if c == "person"),
                    "outTypes": [e for e in edges if e not in PERSON_TO_RECORD_EDGES], "inTypes": [e for e in edges if e in PERSON_TO_RECORD_EDGES]})
    return out


# ---- worlds -----------------------------------------------------------------------------------------------------------

U_PRIYA_PDF, U_MEI_DOCX, U_ARJUN_MENTION, U_COPY, U_STUB, U_INTERNAL, U_DELETED, U_FOLDER = (
    "U1", "U2", "U3", "U4", "U5", "U6", "U7", "U8")
U_FOREIGN_AUTHOR, U_EMPTY_EXT_PDF, U_EMPTY_EXT_BARE, U_LENA, U_B, U_PRIYA_OLD, U_KB = (
    "U9", "U10", "U11", "U12", "UB1", "U13", "U14")


def _u(rid: str, org: str, kind: str, created: int | None, updated: int | None, *, status: str = "QUEUED", **extra: Any) -> dict:  # noqa: ANN401
    return {**_rec(rid, org, kind, created, updated, extension=extra.pop("extension", None), mime_type=extra.pop("mime_type", None)),
            "status": status, "name": extra.pop("name", f"report {rid}"), **extra}


def title_world() -> World:
    """The spec world (every record indexed) plus org A and org B records whose content is not indexed, in every state
    the reads must tell apart. Every record is readable org-wide."""
    world = build_spec_world()
    add = {
        U_PRIYA_PDF: _u(U_PRIYA_PDF, ORG_A, "FILE", 3000, 3000, mime_type=_PDF),
        U_MEI_DOCX: _u(U_MEI_DOCX, ORG_A, "FILE", 3100, 3100, status="NOT_STARTED", extension="docx", noVrid=True),
        U_ARJUN_MENTION: _u(U_ARJUN_MENTION, ORG_A, "WEBPAGE", 2000, 5000, status="AUTO_INDEX_OFF"),
        U_COPY: _u(U_COPY, ORG_A, "FILE", 3200, 3200, mime_type=_PDF, indexedCopy=True),
        U_STUB: _u(U_STUB, ORG_A, "FILE", 3300, 3300, mime_type=_PDF, placeholder=True),
        U_INTERNAL: _u(U_INTERNAL, ORG_A, "FILE", 3400, 3400, mime_type=_PDF, internal=True),
        U_DELETED: _u(U_DELETED, ORG_A, "FILE", 3500, 3500, mime_type=_PDF, deleted=True),
        U_FOLDER: _u(U_FOLDER, ORG_A, "FILE", 3600, 3600, mime_type=_FOLDER),
        U_FOREIGN_AUTHOR: _u(U_FOREIGN_AUTHOR, ORG_A, "FILE", 3700, 3700, mime_type=_PDF),
        U_EMPTY_EXT_PDF: _u(U_EMPTY_EXT_PDF, ORG_A, "FILE", 3800, 3800, extension="", mime_type=_PDF),
        U_EMPTY_EXT_BARE: _u(U_EMPTY_EXT_BARE, ORG_A, "FILE", 3900, 3900, extension=""),
        U_LENA: _u(U_LENA, ORG_A, "TICKET", None, None),
        U_B: _u(U_B, ORG_B, "FILE", 3000, 3000, mime_type=_PDF),
        U_PRIYA_OLD: _u(U_PRIYA_OLD, ORG_A, "FILE", 1000, 1000, extension="pdf"),
        U_KB: {**_u(U_KB, ORG_A, "FILE", 3050, 3050, mime_type=_PDF), "collection": True},
    }
    world.records.update(add)
    world.edges += [
        Edge("records", U_PRIYA_PDF, "users", PRIYA, "AUTHORED_BY"),
        Edge("records", U_MEI_DOCX, "users", MEI, "CREATED_BY"),
        Edge("users", ARJUN, "records", U_ARJUN_MENTION, "MENTIONED_IN"),
        *(Edge("records", r, "users", PRIYA, "AUTHORED_BY")
          for r in (U_COPY, U_STUB, U_INTERNAL, U_DELETED, U_FOLDER, U_EMPTY_EXT_PDF, U_EMPTY_EXT_BARE, U_PRIYA_OLD, U_KB)),
        # this org's record naming another org's user and another org's person of Priya's email: neither is Priya here
        Edge("records", U_FOREIGN_AUTHOR, "users", SAM, "AUTHORED_BY"),
        Edge("records", U_FOREIGN_AUTHOR, "person", PRIYA_B_PERSON, "AUTHORED_BY"),
        Edge("records", U_LENA, "person", LENA, "AUTHORED_BY"),
        Edge("records", U_B, "users", SAM, "AUTHORED_BY"),
        Edge("records", U_B, "person", PRIYA_B_PERSON, "AUTHORED_BY"),
        # two roles on one record: both clauses must hold
        Edge("records", U_PRIYA_PDF, "users", MEI, "LAST_MODIFIED_BY"),
    ]
    world.grants += [{"kind": "org", "org": world.records[r]["org"], "record": r} for r in add]
    return world


AUTHOR_PRIYA = [{"roles": ["author"], "ids": [PRIYA]}]
_STATUSES = ("COMPLETED", "COMPLETED", "QUEUED", "NOT_STARTED", "AUTO_INDEX_OFF", "FAILED")


def title_generated_world(seed: int) -> World:
    """A generated world whose records are in random indexing states, some stubs, internal or holding an indexed
    copy, every name "report <id>"."""
    world = generated_world(seed)
    rng = random.Random(f"titles-{seed}")
    for record in world.records.values():
        record["status"] = rng.choice(_STATUSES)
        record["name"] = f"report {record['id']}"
        roll = rng.random()
        if roll < 0.05:
            record["placeholder"] = True
        elif roll < 0.1:
            record["internal"] = True
        elif roll < 0.15:
            record["indexedCopy"] = True
    return world


def random_people(world: World, rng: random.Random) -> list[dict] | None:
    roles = sorted(ROLE_TO_EDGE)
    people = None
    if rng.random() < 0.7:
        nodes = sorted(world.users) + sorted(world.person_nodes)
        people = [{"roles": rng.sample(roles, rng.choice([1, 2])), "ids": [rng.choice(nodes)]} for _ in range(rng.choice([1, 1, 2]))]
        if rng.random() < 0.3:
            people[0] = {"roles": people[0]["roles"], "self": True}
    return people


# ---- (a) get_record_ids_matching --------------------------------------------------------------------------------------

async def _ids_matching(store: Store, world: World, org: str, user: str, ids: list[str], *, people: list[dict] | None = None,
                        model_refs: bool = True) -> set[str]:
    with store.scope(org):
        got = await store.provider.get_record_ids_matching(
            ids, store.org(org), people=refs(world, org, user, people) if model_refs else people,
        )
    want = matching(world, org, user, ids, people=people)
    assert set(got) == want, (org, user, people)
    return set(got)


def _a_ids(world: World) -> list[str]:
    return sorted(r for r, rec in world.records.items() if rec["org"] == ORG_A)


async def check_unindexed_record_of_p_matches_people_p_not_q(store: Store) -> None:
    world = title_world()
    await store.load(world)
    got = await _ids_matching(store, world, ORG_A, MEI, _a_ids(world), people=AUTHOR_PRIYA)
    # unindexed records Priya authored count, whatever their status; another author's never do
    assert {U_PRIYA_PDF, U_COPY, U_FOLDER, U_EMPTY_EXT_PDF, U_PRIYA_OLD, U_KB, P1} <= got
    assert U_MEI_DOCX not in got and U_LENA not in got
    mei = await _ids_matching(store, world, ORG_A, MEI, _a_ids(world), people=[{"roles": ["creator"], "self": True}])
    assert U_MEI_DOCX in mei and U_PRIYA_PDF not in mei


async def check_people_both_directions_and_clauses_and(store: Store) -> None:
    world = title_world()
    await store.load(world)
    ids = _a_ids(world)
    assert U_ARJUN_MENTION in await _ids_matching(store, world, ORG_A, MEI, ids, people=[{"roles": ["mentioned"], "ids": [ARJUN]}])
    both = await _ids_matching(store, world, ORG_A, MEI, ids, people=[*AUTHOR_PRIYA, {"roles": ["editor"], "self": True}])
    assert both == {U_PRIYA_PDF}
    # a role in the other direction does not match
    assert U_ARJUN_MENTION not in await _ids_matching(store, world, ORG_A, MEI, ids, people=[{"roles": ["author"], "ids": [ARJUN]}])


async def check_other_org_record_never_matches(store: Store) -> None:
    world = title_world()
    await store.load(world)
    got = await _ids_matching(store, world, ORG_A, MEI, [*_a_ids(world), U_B, "G1"])
    assert U_B not in got and "G1" not in got
    assert await _ids_matching(store, world, ORG_B, SAM, [U_PRIYA_PDF, U_B]) == {U_B}


async def check_person_of_other_org_on_this_org_record_never_matches(store: Store) -> None:
    """The refs name org B's Sam and org B's Priya person directly: the store's own org gate on the person drops them."""
    world = title_world()
    await store.load(world)
    foreign = [{"userIds": [SAM], "personIds": [PRIYA_B_PERSON], "outTypes": ["AUTHORED_BY"], "inTypes": []}]
    with store.scope(ORG_A):
        got = await store.provider.get_record_ids_matching(_a_ids(world), store.org(ORG_A), people=foreign)
    assert got == frozenset()


async def check_same_email_person_in_two_orgs_matches_only_own(store: Store) -> None:
    world = title_world()
    await store.load(world)
    by_email = [{"roles": ["author"], "emails": ["priya@acme.test"]}]
    got = await _ids_matching(store, world, ORG_A, MEI, _a_ids(world), people=by_email)
    assert U_FOREIGN_AUTHOR not in got and U_PRIYA_PDF in got
    assert await _ids_matching(store, world, ORG_B, SAM, [U_B, "G1"], people=by_email) == {U_B, "G1"}


async def check_deleted_placeholder_internal_never_match(store: Store) -> None:
    world = title_world()
    await store.load(world)
    got = await _ids_matching(store, world, ORG_A, MEI, _a_ids(world), people=AUTHOR_PRIYA)
    assert not {U_STUB, U_INTERNAL, U_DELETED} & got


async def check_differential_against_resolve_people_scope_on_indexed_records(store: Store, seeds: range) -> None:
    """On indexed records the two people readers agree: the record-side probe (a) with the refs the code resolves, and
    the candidate query behind ``resolve_people_scope``."""
    for seed in seeds:
        world = generated_world(seed)
        await store.load(world)
        rng = random.Random(f"diff-{seed}")
        try:
            for user in sorted(world.users):
                org = world.users[user]["org"]
                readable = sorted(_readable(world, org, user))
                accessible = {f"v-{r}": r for r in readable}
                for _ in range(2):
                    people = random_people(world, rng)
                    if people is None:
                        continue
                    with store.scope(org):
                        scope = await resolve_people_scope(store.provider, org_id=store.org(org), user_id=token(user),
                                                           clauses=people, accessible=accessible)
                        resolved = await resolve_people_refs(store.provider, org_id=store.org(org), user_id=token(user), clauses=people)
                        got: set[str] = set()
                        if resolved is not None:
                            for i in range(0, len(readable), RECORDS_MATCHING_MAX_IDS):
                                got |= await store.provider.get_record_ids_matching(
                                    readable[i:i + RECORDS_MATCHING_MAX_IDS], store.org(org), people=resolved)
                    if scope.virtual_ids is None:
                        continue  # too broad: the scope gives no set to compare
                    assert got == {accessible[v] for v in scope.virtual_ids}, (seed, user, people)
                    assert got == matching(world, org, user, readable, people=people), (seed, user, people)
        finally:
            await store.clear(world)


async def check_over_cap_raises_and_empty_reads_nothing(store: Store) -> None:
    world = title_world()
    await store.load(world)
    with store.scope(ORG_A):
        assert await store.provider.get_record_ids_matching([], store.org(ORG_A), people=refs(world, ORG_A, MEI, AUTHOR_PRIYA)) == frozenset()
        with pytest.raises(ValueError):
            await store.provider.get_record_ids_matching([f"x{i}" for i in range(RECORDS_MATCHING_MAX_IDS + 1)], store.org(ORG_A))
        # exactly the cap is served, and unknown ids are no match
        assert await store.provider.get_record_ids_matching(
            [U_PRIYA_PDF, *(f"x{i}" for i in range(RECORDS_MATCHING_MAX_IDS - 1))], store.org(ORG_A)) == frozenset({U_PRIYA_PDF})

