"""``check_agent_permission`` counts a direct grant or an organisation grant only when the user and the agent are both of the request's
organisation (both graph engines).

An agent has no organisation of its own: it belongs to the organisation of the user who created it (``createdBy``). A user of one
organisation holding a forged direct grant on an agent of another, an organisation grant forged onto another organisation's agent, an
id that names no user, and a missing or empty organisation all get nothing, whatever edges exist.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import TS
from .test_kh_root_one_row_per_app import PREFIX, _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

P = f"{PREFIX}ag-"
OA, OB = f"{P}oa", f"{P}ob"            # the two organisations
UA, UA2 = f"{P}ua", f"{P}ua2"          # users of org A: the agent's creator, and a colleague with no direct grant
UB = f"{P}ub"                          # a user of org B
AG_A, AG_B = f"{P}ag-a", f"{P}ag-b"    # an agent created by UA, one created by UB
AG_N = f"{P}ag-n"                      # an agent whose creator is empty
AG_B_ORG = f"{P}ag-b-org"              # an agent of org B that org A's organisation grant points at
UNKNOWN = f"{P}nobody"                 # an id that is no user


def _world() -> tuple[list[tuple[str, str, dict]], list[tuple[str, str, str, str, str, str]]]:
    """(collection, key, props) nodes and (from collection, from key, to collection, to key, type, role) permission edges."""
    nodes = [("organizations", OA, {"name": "a", "accountType": "enterprise", "isActive": True}),
             ("organizations", OB, {"name": "b", "accountType": "enterprise", "isActive": True})]
    nodes += [("users", u, {"orgId": o, "userId": f"{u}-m", "email": f"{u}@example.com", "fullName": u, "isActive": True})
              for u, o in ((UA, OA), (UA2, OA), (UB, OB))]
    nodes += [("agentInstances", a, {"name": a, "description": a, "startMessage": "hi", "systemPrompt": "p", "models": [], "createdBy": c,
                                   "createdAtTimestamp": TS, "isDeleted": False})
              for a, c in ((AG_A, UA), (AG_B, UB), (AG_B_ORG, UB), (AG_N, ""))]
    edges = [
        ("users", UA, "agentInstances", AG_A, "USER", "OWNER"),        # the creator
        ("users", UB, "agentInstances", AG_B, "USER", "OWNER"),
        ("users", UB, "agentInstances", AG_A, "USER", "WRITER"),       # forged: an org-B user on an org-A agent
        ("users", UA, "agentInstances", AG_B, "USER", "WRITER"),       # forged: an org-A user on an org-B agent
        ("organizations", OA, "agentInstances", AG_A, "ORG", "READER"),      # org A shares its agent with the org
        ("organizations", OA, "agentInstances", AG_B_ORG, "ORG", "READER"),  # forged: org A's grant on an org-B agent
        ("organizations", OA, "agentInstances", AG_N, "ORG", "READER"),      # a grant on an agent whose creator is empty
        ("users", UA, "agentInstances", AG_N, "USER", "OWNER"),
    ]
    return nodes, edges


class _NeoAgents(_Neo4j):
    async def load(self, nodes, edges) -> None:        # type: ignore[override]
        q = self.provider.client.execute_query
        labels = {"organizations": "Organization", "users": "User", "agentInstances": "AgentInstance"}
        for coll, key, props in nodes:
            await q(f"CREATE (n:{labels[coll]}) SET n = $props", parameters={"props": {"id": key, **{k: v for k, v in props.items() if v is not None}}})
        for fc, fk, tc, tk, typ, role in edges:
            await q(f"MATCH (a:{labels[fc]} {{id: $f}}), (b:{labels[tc]} {{id: $t}}) "
                    "CREATE (a)-[:PERMISSION {type: $typ, role: $role, createdAtTimestamp: $ts}]->(b)",
                    parameters={"f": fk, "t": tk, "typ": typ, "role": role, "ts": TS})


class _ArangoAgents(_Arango):
    async def load(self, nodes, edges) -> None:        # type: ignore[override]
        for coll, key, props in nodes:
            await self._aql("INSERT @doc IN @@c", {"doc": {"_key": key, **props}, "@c": coll})
        for fc, fk, tc, tk, typ, role in edges:
            await self._aql("INSERT @doc IN permission",
                            {"doc": {"_from": f"{fc}/{fk}", "_to": f"{tc}/{tk}", "type": typ, "role": role, "createdAtTimestamp": TS}})

    async def drop(self) -> None:
        await self._aql(f"FOR e IN permission FILTER CONTAINS(e._from, '/{P}') OR CONTAINS(e._to, '/{P}') REMOVE e IN permission", {})
        for coll in ("agentInstances", "users", "organizations"):
            await self._aql(f"FOR d IN @@c FILTER STARTS_WITH(d._key, '{P}') REMOVE d IN @@c", {"@c": coll})


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = (_ArangoAgents(arango_provider, arango_settings) if request.param == "arango"
             else _NeoAgents(neo4j_provider, neo4j_settings))
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def _access(be, agent: str, user: str, org: str | None) -> str | None:
    got = await be.provider.check_agent_permission(agent, user, org)
    return None if got is None else got["access_type"]


@pytest.mark.parametrize(("agent", "user", "org", "want"), [
    (AG_A, UA, OA, "INDIVIDUAL"),          # the creator, in their own org
    (AG_B, UB, OB, "INDIVIDUAL"),
    (AG_A, UA2, OA, "ORG"),                # a colleague through the organisation grant
])
async def test_the_same_org_paths_still_grant(be, agent: str, user: str, org: str, want: str) -> None:
    assert await _access(be, agent, user, org) == want


@pytest.mark.parametrize(("agent", "user", "org"), [
    (AG_A, UB, OA),        # an org-B user with a direct grant on an org-A agent, asked in org A
    (AG_A, UB, OB),        # the same grant, asked in the user's own org: the agent is not of that org
    (AG_B, UA, OA),        # an org-A user with a direct grant on an org-B agent, asked in org A
    (AG_B, UA, OB),
    (AG_B_ORG, UA2, OA),   # org A's organisation grant forged onto an org-B agent
    (AG_B_ORG, UB, OA),
    (AG_B_ORG, UB, OB),    # org B has no grant on it
])
async def test_a_grant_across_organisations_gives_nothing(be, agent: str, user: str, org: str) -> None:
    assert await _access(be, agent, user, org) is None


@pytest.mark.parametrize("org", [None, ""])
@pytest.mark.parametrize(("agent", "user"), [(AG_A, UA), (AG_A, UA2), (AG_B, UB)])
async def test_a_missing_or_empty_org_gives_nothing(be, agent: str, user: str, org: str | None) -> None:
    assert await _access(be, agent, user, org) is None


@pytest.mark.parametrize("user", [UNKNOWN, OA, AG_A, ""])
async def test_an_id_that_names_no_user_gets_no_organisation_grant(be, user: str) -> None:
    # the organisation grant is held by members of the organisation: an id that is no user is none
    assert await _access(be, AG_A, user, OA) is None


async def test_an_agent_with_no_creator_belongs_to_no_organisation(be) -> None:
    assert await _access(be, AG_N, UA, OA) is None
