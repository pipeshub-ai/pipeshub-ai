"""The data explorer's reads against a real Neo4j and a real ArangoDB: the same answers as on PostgreSQL, and nothing of another org.

Requires: docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml up -d
Run: pytest tests/integration/graph_db/test_explorer_backends.py -m integration

Neo4j and ArangoDB do not scope by the bound org, so the reads filter on ``orgId``: a user of another org must never show, not as a search
hit, not as a neighbour, and not in a count.
"""
from __future__ import annotations

import uuid

import pytest

from .test_connector_entities import arango_provider, neo4j_provider  # noqa: F401  (fixtures)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


def _ids() -> dict[str, str]:
    t = uuid.uuid4().hex[:8]
    return {"orgA": f"orgA-{t}", "orgB": f"orgB-{t}", "rec": f"rec-{t}", "stranger": f"stranger-{t}", "type": f"file-{t}",
            **{f"u{i}": f"u{i}-{t}" for i in range(5)}}


async def _seed_neo4j(p, i: dict[str, str]) -> None:
    q = p.client.execute_query
    await q("CREATE (:Record {id: $id, orgId: $org, recordName: 'Plan.pdf'})", parameters={"id": i["rec"], "org": i["orgA"]})
    await q("CREATE (:File {id: $id})", parameters={"id": i["type"]})               # a type node has no orgId
    await q("MATCH (r:Record {id: $r}), (f:File {id: $f}) CREATE (r)-[:IS_OF_TYPE]->(f)", parameters={"r": i["rec"], "f": i["type"]})
    for n in range(5):
        await q("CREATE (:User {id: $id, orgId: $org, fullName: $name, accessToken: 'abc'})",
                parameters={"id": i[f"u{n}"], "org": i["orgA"], "name": f"User {n}"})
        await q("MATCH (u:User {id: $u}), (r:Record {id: $r}) CREATE (u)-[:PERMISSION {role: 'READER'}]->(r)",
                parameters={"u": i[f"u{n}"], "r": i["rec"]})
    await q("CREATE (:User {id: $id, orgId: $org, fullName: 'Stranger'})", parameters={"id": i["stranger"], "org": i["orgB"]})
    await q("MATCH (u:User {id: $u}), (r:Record {id: $r}) CREATE (u)-[:PERMISSION {role: 'OWNER'}]->(r)",
            parameters={"u": i["stranger"], "r": i["rec"]})


async def _seed_arango(p, i: dict[str, str]) -> None:
    import aiohttp

    client = p.http_client
    async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("root", client.password)) as s:
        for name, kind in (("users", 2), ("records", 2), ("files", 2), ("permission", 3), ("isOfType", 3)):
            async with s.post(f"{client.base_url}/_db/{client.database}/_api/collection", json={"name": name, "type": kind}) as r:
                if r.status not in (200, 201, 409):
                    raise RuntimeError(f"cannot create collection {name}: {r.status}")
    q = p.http_client.execute_aql
    await q("INSERT {_key: @k, orgId: @o, recordName: 'Plan.pdf'} INTO records", bind_vars={"k": i["rec"], "o": i["orgA"]})
    await q("INSERT {_key: @k} INTO files", bind_vars={"k": i["type"]})
    await q("INSERT {_from: CONCAT('records/', @r), _to: CONCAT('files/', @f)} INTO isOfType", bind_vars={"r": i["rec"], "f": i["type"]})
    for n in range(5):
        await q("INSERT {_key: @k, orgId: @o, fullName: @name, accessToken: 'abc'} INTO users",
                bind_vars={"k": i[f"u{n}"], "o": i["orgA"], "name": f"User {n}"})
        await q("INSERT {_from: CONCAT('users/', @u), _to: CONCAT('records/', @r), role: 'READER'} INTO permission",
                bind_vars={"u": i[f"u{n}"], "r": i["rec"]})
    await q("INSERT {_key: @k, orgId: @o, fullName: 'Stranger'} INTO users", bind_vars={"k": i["stranger"], "o": i["orgB"]})
    await q("INSERT {_from: CONCAT('users/', @u), _to: CONCAT('records/', @r), role: 'OWNER'} INTO permission",
            bind_vars={"u": i["stranger"], "r": i["rec"]})


async def _check(p, i: dict[str, str]) -> None:
    a = i["orgA"]
    counts = await p.explorer_collection_counts(a, cap=1000)
    assert counts["nodes"]["users"] == 5 and counts["nodes"]["records"] == 1
    assert counts["edges"]["permission"] == 5          # the stranger's grant starts in another org

    users = await p.explorer_find_nodes(a, "users", field="fullName", op="prefix", value="User", limit=3)
    assert [u["id"] for u in users] == [i["u0"], i["u1"], i["u2"]]
    more = await p.explorer_find_nodes(a, "users", field="fullName", op="prefix", value="User", limit=3, after=users[-1]["id"])
    assert [u["id"] for u in more] == [i["u3"], i["u4"]]
    assert await p.explorer_find_nodes(a, "users", field="id", value=i["stranger"]) == []
    assert [u["id"] for u in await p.explorer_find_nodes(a, "users", field="fullName", op="contains", value="user 3")] == [i["u3"]]

    counts = {(c["edgeCollection"], c["direction"]): c["count"] for c in await p.explorer_edge_counts(a, "records", i["rec"], cap=100)}
    assert counts[("permission", "in")] == 5 and counts[("isOfType", "out")] == 1

    page1 = await p.explorer_neighbours(a, "records", i["rec"], edge_collection="permission", direction="in", limit=3)
    page2 = await p.explorer_neighbours(a, "records", i["rec"], edge_collection="permission", direction="in", limit=3,
                                        after=page1[-1]["cursor"])
    got = [it["node"]["id"] for it in page1 + page2]
    assert sorted(got) == sorted(i[f"u{n}"] for n in range(5)) and len(set(got)) == 5     # the stranger never shows
    assert page1[0]["edge"]["to"] == f"records/{i['rec']}" and page1[0]["node"]["collection"] == "users"
    typed = await p.explorer_neighbours(a, "records", i["rec"], edge_collection="isOfType", direction="out")
    assert [it["node"]["id"] for it in typed] == [i["type"]]              # an org-less type node, through an anchor in the org

    # an anchor of another org shows nothing
    assert await p.explorer_neighbours(i["orgB"], "records", i["rec"], edge_collection="permission", direction="in") == []
    with pytest.raises(ValueError, match="unknown"):
        await p.explorer_neighbours(a, "records", i["rec"], edge_collection="no_such_edges", direction="in")


async def test_neo4j_explorer_reads_stay_in_the_org(neo4j_provider) -> None:  # noqa: F811
    i = _ids()
    await _seed_neo4j(neo4j_provider, i)
    await _check(neo4j_provider, i)


async def test_arango_explorer_reads_stay_in_the_org(arango_provider) -> None:  # noqa: F811
    i = _ids()
    await _seed_arango(arango_provider, i)
    await _check(arango_provider, i)


async def test_a_failed_read_raises_on_neo4j(neo4j_provider, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(neo4j_provider.client, "execute_query", boom)
    with pytest.raises(RuntimeError, match="db down"):
        await neo4j_provider.explorer_find_nodes("o", "users")


async def test_a_failed_read_raises_on_arango(arango_provider, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(arango_provider.http_client, "execute_aql", boom)
    with pytest.raises(RuntimeError, match="db down"):
        await arango_provider.explorer_find_nodes("o", "users")
