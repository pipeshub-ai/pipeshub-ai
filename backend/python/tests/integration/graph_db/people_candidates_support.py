"""The cases of the per-person candidate query, one body for every store.

``get_entity_candidate_records`` is asked for the records one person is linked to by chosen roles. Each ``check_*``
function takes ``read(org_id, nodes, roles)``, which asks the store under test and returns the rows of the ref
(with ``.capped``), and ``cap``, the scan cap the store was opened with. The world is the oracle's spec world.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.modules.retrieval.entity_permissions import _person_ref
from app.modules.retrieval.person_roles import AUTHOR_FACET_ROLES, edge_types_for
from app.services.graph_db.common.utils import person_query_ref
from tests.unit.modules.retrieval.people_oracle import allowed, build_spec_world
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    G1,
    J1,
    K1,
    K2,
    MEI,
    ORG_A,
    ORG_B,
    P1,
    P2,
    PRIYA,
    PRIYA_B_PERSON,
    SAM,
    SAM_B_PERSON,
    Edge,
    World,
    _rec,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

Read = Callable[..., Awaitable[Any]]

def candidate_ref(nodes: Iterable[tuple[str, str]], roles: Iterable[str], org_id: str) -> dict[str, Any]:
    """The ref the retrieval code builds for a person, plus the connector its org's records live in."""
    return {**_person_ref(nodes, edge_types_for(roles)), "connectorIds": [f"app-{org_id}"]}


def with_org_ids(world: World, ids: dict[str, str]) -> World:
    """``world`` with each org id replaced by ``ids[org]``, for a store that only takes ids of a fixed shape."""
    swap = lambda org: ids.get(org, org)  # noqa: E731
    return World(
        orgs=[swap(o) for o in world.orgs],
        users={k: {**v, "org": swap(v["org"])} for k, v in world.users.items()},
        person_nodes={k: {**v, "org": swap(v["org"])} for k, v in world.person_nodes.items()},
        records={k: {**v, "org": swap(v["org"])} for k, v in world.records.items()},
        edges=list(world.edges),
        grants=[{**g, "org": swap(g["org"])} if "org" in g else dict(g) for g in world.grants],
    )


def keys(rows: Iterable[dict[str, Any]]) -> set[str]:
    return {r["_key"] for r in rows}


def spec_world() -> World:
    return build_spec_world()


def leaking_world() -> World:
    """The spec world plus an org A record that names org B's user and person as its author: the org gate on the person must drop both."""
    world = build_spec_world()
    world.records["L1"] = _rec("L1", ORG_A, "FILE", 1800, 1800)
    world.edges += [Edge("records", "L1", "users", SAM, "AUTHORED_BY"), Edge("records", "L1", "person", SAM_B_PERSON, "AUTHORED_BY")]
    world.grants.append({"kind": "org", "org": ORG_A, "record": "L1"})
    return world


def decoy_world() -> World:
    """The spec world plus edges stored the other way round: a user -> record AUTHORED_BY and a record -> user MENTIONED_IN."""
    world = build_spec_world()
    world.edges += [
        Edge("users", PRIYA, "records", K2, "AUTHORED_BY"),
        Edge("users", ARJUN, "records", P2, "AUTHORED_BY"),
        Edge("records", K1, "users", PRIYA, "MENTIONED_IN"),
        Edge("records", P2, "users", MEI, "MENTIONED_IN"),
    ]
    return world


def capped_world(authored: int) -> World:
    """The spec world plus ``authored`` more org A records that Priya authored."""
    world = build_spec_world()
    for n in range(authored):
        rid = f"X{n:03d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 7000 + n, 7000 + n)
        world.edges.append(Edge("records", rid, "users", PRIYA, "AUTHORED_BY"))
        world.grants.append({"kind": "org", "org": ORG_A, "record": rid})
    return world


async def check_author_ref_returns_only_authored_by(read: Read) -> None:
    ref = candidate_ref([("users", PRIYA)], AUTHOR_FACET_ROLES, ORG_A)
    assert ref["outTypes"] == ["AUTHORED_BY"] and ref["inTypes"] == []
    assert person_query_ref(ref)["outTypes"] == ["AUTHORED_BY"]
    # P1 only: K1 is hers by CREATED_BY, which is another role
    assert keys(await read(ORG_A, [("users", PRIYA)], ["author"])) == {P1}
    assert keys(await read(ORG_A, [("users", PRIYA)], ["creator"])) == {K1}
    # Arjun last changed P1 and created J1, and wrote neither
    assert keys(await read(ORG_A, [("users", ARJUN)], ["author"])) == set()
    assert keys(await read(ORG_A, [("users", ARJUN)], ["editor"])) == {P1}
    assert keys(await read(ORG_A, [("users", ARJUN)], ["creator"])) == {J1}
    # a role list unions its edges, and the oracle agrees
    both = await read(ORG_A, [("users", PRIYA)], ["author", "creator"])
    assert keys(both) == {P1, K1}
    # an outside person (a node that is not a user) is a different collection
    assert keys(await read(ORG_A, [("person", "p-lena")], ["author"])) == {P2}
    # the reference model, asked as a reader of every org A record, names the same records
    reader = allowed(spec_world(), ORG_A, ARJUN, people=[{"roles": ["author"], "ids": [PRIYA]}], time_range=None)
    assert reader == {P1}


async def check_in_edges_for_mentioned(read: Read) -> None:
    # MENTIONED_IN runs from the person to the record: it is read through inTypes only
    ref = candidate_ref([("users", MEI)], ["mentioned"], ORG_A)
    assert ref["inTypes"] == ["MENTIONED_IN"] and ref["outTypes"] == []
    assert keys(await read(ORG_A, [("users", MEI)], ["mentioned"])) == {J1}
    # her record -> person edges (assigned to J1, creator of K2) are not mentions
    assert keys(await read(ORG_A, [("users", MEI)], ["assignee"])) == {J1}
    assert keys(await read(ORG_A, [("users", MEI)], ["creator"])) == {K2}
    assert keys(await read(ORG_A, [("users", MEI)], ["author"])) == set()
    # nobody is involved in anything in the spec world
    assert keys(await read(ORG_A, [("users", MEI)], ["involved"])) == set()
    # a mention is not an authorship
    assert keys(await read(ORG_A, [("users", MEI)], ["mentioned", "involved"])) == {J1}


async def check_role_edges_count_either_way(read: Read) -> None:
    """Needs ``decoy_world()`` loaded: a role is its edge type in either direction, as a connector may store it either
    way (``person_query_ref``), with the far end a users or person node."""
    assert keys(await read(ORG_A, [("users", PRIYA)], ["author"])) == {P1, K2}
    assert keys(await read(ORG_A, [("users", ARJUN)], ["author"])) == {P2}
    assert keys(await read(ORG_A, [("users", PRIYA)], ["mentioned"])) == {K1}
    assert keys(await read(ORG_A, [("users", MEI)], ["mentioned"])) == {J1, P2}
    assert keys(await read(ORG_A, [("users", PRIYA)], ["author", "mentioned"])) == {P1, K1, K2}
    # another role's edge still never counts: K1 is Priya's by CREATED_BY, not AUTHORED_BY
    assert keys(await read(ORG_A, [("users", PRIYA)], ["editor"])) == set()


async def check_other_org_ref_returns_nothing(read: Read) -> None:
    """Needs ``leaking_world()`` loaded."""
    # positive controls: org B finds its own record through its own nodes
    assert keys(await read(ORG_B, [("users", SAM)], ["author"])) == {G1}
    assert keys(await read(ORG_B, [("person", PRIYA_B_PERSON)], ["author"])) == {G1}
    # org A asks with org B's nodes: the person is gated on the asking org, and G1 is not org A's record anyway
    assert keys(await read(ORG_A, [("users", SAM)], ["author"])) == set()
    assert keys(await read(ORG_A, [("person", SAM_B_PERSON)], ["author"])) == set()  # L1 names both, in org A
    assert keys(await read(ORG_A, [("person", PRIYA_B_PERSON)], ["author"])) == set()
    # org B asks with org A's user and person nodes: nothing of org A comes back
    assert keys(await read(ORG_B, [("users", PRIYA)], ["author", "creator"])) == set()
    assert keys(await read(ORG_B, [("person", "p-lena")], ["author"])) == set()
    # an id that exists nowhere
    assert keys(await read(ORG_A, [("users", "u-nobody")], ["author"])) == set()
    # org A's own people still see org A's records only
    assert G1 not in keys(await read(ORG_A, [("users", PRIYA), ("person", PRIYA_B_PERSON)], ["author"]))


async def check_cap_reports_truncation(read_capped: Callable[[int], Awaitable[Any]], cap: int) -> None:
    """``read_capped(authored)`` makes Priya the author of ``authored`` records in all (the spec world's P1 included) and reads her author ref.

    Called in ascending order: a store without a clear keeps what an earlier call wrote. Exactly ``cap`` rows reports truncation too:
    the scan cannot tell a full set from a cut one, and over-reporting is the safe side.
    """
    under = await read_capped(cap - 1)
    assert under.capped is False and len(under) == cap - 1
    exact = await read_capped(cap)
    assert exact.capped is True and len(exact) == cap
    over = await read_capped(cap + 1)
    assert over.capped is True and len(over) == cap
