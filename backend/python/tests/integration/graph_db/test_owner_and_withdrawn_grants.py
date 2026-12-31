"""Taking grants away, against a real Neo4j and a real ArangoDB.

Requires: docker compose -f deployment/docker-compose/docker-compose.integration.graph-db.yml up -d
Run: pytest tests/integration/graph_db/test_owner_and_withdrawn_grants.py -m integration

Two writes a connector makes when the source shuts people out, and the two reads that put people back (the PostgreSQL
cases are in ``postgres/test_grants.py``):
- ``remove_grants_on_records_owned_by``: content the source shows to no one now (an owner it hides). Every grant on the
  connector's records whose stored owner (an OWNED_BY entity relation) is that member or person goes, users', groups'
  and the organization's alike, and so does every grant on the records in the owner's drive (a record group named by
  its external id), which holds records written before owners were stored; another owner's records and the same
  owner's records of another connector keep theirs.
- ``remove_user_access_to_connector``, what a withdrawal with ``drop_grants`` runs: the withdrawn user's own grants on
  the connector's records, record groups and groups go, and nobody else's.
- ``get_records_owned_by``: the same owners' live records, found the same two ways, for reading them again.
- ``get_record_group_grantees``: the users holding a grant on each of the connector's record groups by external id.
- ``get_people_by_emails``: the org's people by email, by the (org, email) key.
Another owner's record that the owner only created or last changed (AUTHORED_BY, LAST_MODIFIED_BY) is not its content and
keeps its grants. Each lookup starts at an index with the production schema (the plan tests).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import MissingOrgContext

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

from .test_connector_entities import arango_provider, neo4j_provider  # noqa: F401  (fixtures)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


def _world() -> dict[str, str]:
    t = uuid.uuid4().hex[:8]
    return {k: f"{k}-{t}" for k in (
        "app", "other_app", "org", "own", "seer", "gone", "person",
        "mine1", "mine2", "pmine", "theirs", "elsewhere", "grp", "rg", "rg_ext",
        "drive", "other_drive", "drive_ext", "legacy", "trashed", "other_legacy",
    )}


FOLDER = "application/vnd.folder"


# Records in a drive: (record, its connector key, the drive key, in the trash). mine1 is also the owner's by OWNED_BY;
# legacy and trashed were written before owners were stored; other_legacy is in another connector's drive with the same
# external id.
def _in_drives(i: dict[str, str]) -> list[tuple[str, str, str, bool]]:
    return [
        (i["mine1"], "app", "drive", False),
        (i["legacy"], "app", "drive", False),
        (i["trashed"], "app", "drive", True),
        (i["other_legacy"], "other_app", "other_drive", False),
    ]


# (record, its connector key, its stored owner as (collection, key)); grants: (holder collection, holder key, record)
def _owned(i: dict[str, str]) -> list[tuple[str, str, tuple[str, str]]]:
    return [
        (i["mine1"], "app", ("users", i["own"])),
        (i["mine2"], "app", ("users", i["own"])),
        (i["pmine"], "app", ("person", i["person"])),
        (i["theirs"], "app", ("users", i["seer"])),
        (i["elsewhere"], "other_app", ("users", i["own"])),
    ]


# Relations other than OWNED_BY: the owner only created and last changed another owner's record.
def _other_relations(i: dict[str, str]) -> list[tuple[str, str, tuple[str, str]]]:
    return [(i["theirs"], "AUTHORED_BY", ("users", i["own"])), (i["theirs"], "LAST_MODIFIED_BY", ("users", i["own"]))]


def _grants(i: dict[str, str]) -> list[tuple[str, str, str]]:
    return [
        ("users", i["seer"], i["mine1"]),
        ("organizations", i["org"], i["mine1"]),
        ("groups", i["grp"], i["mine2"]),
        ("users", i["gone"], i["pmine"]),
        ("users", i["seer"], i["theirs"]),
        ("users", i["seer"], i["elsewhere"]),
        ("users", i["seer"], i["legacy"]),
        ("users", i["seer"], i["trashed"]),
        ("users", i["seer"], i["other_legacy"]),
    ]


# Grants on record groups: (holder collection, holder key, record group key, role).
def _group_grants(i: dict[str, str]) -> list[tuple[str, str, str, str]]:
    return [
        ("users", i["gone"], i["rg"], "OWNER"),
        ("users", i["own"], i["drive"], "OWNER"),
        ("person", i["person"], i["drive"], "READER"),
        ("users", i["seer"], i["other_drive"], "OWNER"),
    ]


def _ext(record: str) -> str:
    return f"x-{record}"


def _mime(i: dict[str, str], record: str) -> str:
    return FOLDER if record == i["mine2"] else "text/plain"


NEO4J_LABEL = {"users": "User", "person": "Person", "organizations": "Organization", "groups": "Group", "records": "Record",
               "recordGroups": "RecordGroup"}


async def _seed_neo4j(p, i: dict[str, str]) -> None:
    q = p.client.execute_query
    for user in (i["own"], i["seer"], i["gone"]):
        await q("CREATE (:User {id: $id, orgId: $org})", parameters={"id": user, "org": i["org"]})
    await q("CREATE (:Person {id: $id, orgId: $org})", parameters={"id": i["person"], "org": i["org"]})
    await q("CREATE (:Organization {id: $id})", parameters={"id": i["org"]})
    await q("CREATE (:Group {id: $id, connectorId: $c})", parameters={"id": i["grp"], "c": i["app"]})
    for group, app, ext in ((i["rg"], "app", i["rg_ext"]), (i["drive"], "app", i["drive_ext"]), (i["other_drive"], "other_app", i["drive_ext"])):
        await q("CREATE (:RecordGroup {id: $id, connectorId: $c, externalGroupId: $e})", parameters={"id": group, "c": i[app], "e": ext})
    for record, app, (coll, key) in _owned(i):
        await q("CREATE (:Record {id: $id, connectorId: $c, externalRecordId: $x, mimeType: $m})",
                parameters={"id": record, "c": i[app], "x": _ext(record), "m": _mime(i, record)})
        await q(
            f"MATCH (r:Record {{id: $r}}), (o:{NEO4J_LABEL[coll]} {{id: $o}}) CREATE (r)-[:ENTITYRELATIONS {{edgeType: 'OWNED_BY'}}]->(o)",
            parameters={"r": record, "o": key},
        )
    for record, edge_type, (coll, key) in _other_relations(i):
        await q(
            f"MATCH (r:Record {{id: $r}}), (o:{NEO4J_LABEL[coll]} {{id: $o}}) CREATE (r)-[:ENTITYRELATIONS {{edgeType: $t}}]->(o)",
            parameters={"r": record, "o": key, "t": edge_type},
        )
    for record, app, drive, trashed in _in_drives(i):
        await q("MERGE (r:Record {id: $id}) SET r.connectorId = $c, r.externalRecordId = $x, r.mimeType = $m, r.isDeleted = $d",
                parameters={"id": record, "c": i[app], "x": _ext(record), "m": _mime(i, record), "d": trashed})
        await q("MATCH (r:Record {id: $r}), (g:RecordGroup {id: $g}) CREATE (r)-[:BELONGS_TO]->(g)",
                parameters={"r": record, "g": i[drive]})
    for coll, holder, record in _grants(i):
        await q(
            f"MATCH (h:{NEO4J_LABEL[coll]} {{id: $h}}), (r:Record {{id: $r}}) CREATE (h)-[:PERMISSION {{role: 'READER'}}]->(r)",
            parameters={"h": holder, "r": record},
        )
    await q("MATCH (u:User {id: $u}), (t:Group {id: $t}) CREATE (u)-[:PERMISSION {role: 'OWNER'}]->(t)",  # the gone user's membership
            parameters={"u": i["gone"], "t": i["grp"]})
    for coll, holder, group, role in _group_grants(i):
        await q(
            f"MATCH (h:{NEO4J_LABEL[coll]} {{id: $h}}), (g:RecordGroup {{id: $g}}) CREATE (h)-[:PERMISSION {{role: $role}}]->(g)",
            parameters={"h": holder, "g": group, "role": role},
        )


async def _neo4j_grants_into(p, node: str) -> set[str]:
    rows = await p.client.execute_query("MATCH (h)-[:PERMISSION]->({id: $id}) RETURN h.id AS h", parameters={"id": node})
    return {r["h"] for r in rows}


async def test_neo4j_every_grant_on_the_records_an_owner_holds_goes(neo4j_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_neo4j(neo4j_provider, i)

    assert await neo4j_provider.remove_grants_on_records_owned_by(i["app"], [i["own"], i["person"]]) == 4

    for record in (i["mine1"], i["mine2"], i["pmine"]):
        assert await _neo4j_grants_into(neo4j_provider, record) == set()
    assert await _neo4j_grants_into(neo4j_provider, i["theirs"]) == {i["seer"]}        # another owner's, only authored and changed by own
    assert await _neo4j_grants_into(neo4j_provider, i["elsewhere"]) == {i["seer"]}     # the same owner, another connector
    assert await _neo4j_grants_into(neo4j_provider, i["grp"]) == {i["gone"]}           # memberships are not records
    assert await neo4j_provider.remove_grants_on_records_owned_by(i["app"], [i["own"], i["person"]]) == 0
    assert await neo4j_provider.remove_grants_on_records_owned_by(i["app"], []) == 0


async def test_neo4j_a_withdrawn_user_loses_every_grant_of_their_own_on_the_connector(neo4j_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_neo4j(neo4j_provider, i)

    assert await neo4j_provider.remove_user_access_to_connector(i["app"], i["gone"]) == 3   # pmine, the group, the record group

    for node in (i["pmine"], i["grp"], i["rg"]):
        assert i["gone"] not in await _neo4j_grants_into(neo4j_provider, node)
    assert await _neo4j_grants_into(neo4j_provider, i["mine1"]) == {i["seer"], i["org"]}
    assert await neo4j_provider.remove_user_access_to_connector(i["app"], i["gone"]) == 0


async def test_neo4j_the_records_in_an_owners_drive_lose_their_grants_too(neo4j_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_neo4j(neo4j_provider, i)

    # mine1 is found both ways and counted once; legacy and trashed only through the drive.
    assert await neo4j_provider.remove_grants_on_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]]) == 5

    for record in (i["mine1"], i["mine2"], i["legacy"], i["trashed"]):
        assert await _neo4j_grants_into(neo4j_provider, record) == set()
    assert await _neo4j_grants_into(neo4j_provider, i["other_legacy"]) == {i["seer"]}   # another connector's drive, same id
    assert await _neo4j_grants_into(neo4j_provider, i["pmine"]) == {i["gone"]}          # not asked for
    assert await _neo4j_grants_into(neo4j_provider, i["drive"]) == {i["own"], i["person"]}  # the drive's own grants stay
    assert await neo4j_provider.remove_grants_on_records_owned_by(i["app"], [], [i["drive_ext"]]) == 0


async def test_neo4j_an_owners_live_records_are_found_by_stored_owner_and_by_drive(neo4j_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_neo4j(neo4j_provider, i)

    got = await neo4j_provider.get_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]])

    assert sorted(got, key=lambda r: r["externalRecordId"]) == sorted(
        [{"externalRecordId": _ext(r), "mimeType": _mime(i, r)} for r in (i["mine1"], i["mine2"], i["legacy"])],
        key=lambda r: r["externalRecordId"],
    )
    assert [r["externalRecordId"] for r in await neo4j_provider.get_records_owned_by(i["app"], [i["person"]])] == [_ext(i["pmine"])]
    assert await neo4j_provider.get_records_owned_by(i["app"], [], []) == []


async def test_neo4j_the_users_holding_a_grant_on_each_record_group(neo4j_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_neo4j(neo4j_provider, i)

    assert await neo4j_provider.get_record_group_grantees(i["app"], [i["drive_ext"], i["rg_ext"], "missing"]) == {
        i["drive_ext"]: [i["own"]], i["rg_ext"]: [i["gone"]],   # a person's grant is not a user's; other_drive is another connector's
    }
    await neo4j_provider.remove_user_access_to_connector(i["app"], i["gone"])
    assert await neo4j_provider.get_record_group_grantees(i["app"], [i["rg_ext"]]) == {}
    assert await neo4j_provider.get_record_group_grantees(i["app"], []) == {}


async def _ensure_arango_collections(provider) -> None:
    import aiohttp

    client = provider.http_client
    async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("root", client.password)) as s:
        for name, kind in (("users", 2), ("person", 2), ("organizations", 2), ("apps", 2), ("groups", 2), ("records", 2),
                           ("recordGroups", 2), ("permission", 3), ("entityRelations", 3), ("belongsTo", 3)):
            async with s.post(f"{client.base_url}/_db/{client.database}/_api/collection", json={"name": name, "type": kind}) as r:
                if r.status not in (200, 201, 409):
                    raise RuntimeError(f"cannot create collection {name}: {r.status}")


async def _lock_documents(p, org: str, *apps: str) -> None:
    """The org's and its connectors' app documents, as a real store holds them: on ArangoDB the lock a grant's write, a revoke too, takes."""
    q = p.http_client.execute_aql
    await q("UPSERT {_key: @k} INSERT {_key: @k} UPDATE {} IN organizations", bind_vars={"k": org})
    for app in apps:
        await q("UPSERT {_key: @k} INSERT {_key: @k, orgId: @o} UPDATE {} IN apps", bind_vars={"k": app, "o": org})


async def _seed_arango(p, i: dict[str, str]) -> None:
    await _ensure_arango_collections(p)
    q = p.http_client.execute_aql
    for user in (i["own"], i["seer"], i["gone"]):
        await q("INSERT {_key: @k, orgId: @o} INTO users", bind_vars={"k": user, "o": i["org"]})
    await q("INSERT {_key: @k, orgId: @o} INTO person", bind_vars={"k": i["person"], "o": i["org"]})
    await _lock_documents(p, i["org"], i["app"], i["other_app"])
    await q("INSERT {_key: @k, connectorId: @c} INTO groups", bind_vars={"k": i["grp"], "c": i["app"]})
    for group, app, ext in ((i["rg"], "app", i["rg_ext"]), (i["drive"], "app", i["drive_ext"]), (i["other_drive"], "other_app", i["drive_ext"])):
        await q("INSERT {_key: @k, connectorId: @c, externalGroupId: @e} INTO recordGroups", bind_vars={"k": group, "c": i[app], "e": ext})
    for record, app, (coll, key) in _owned(i):
        await q("INSERT {_key: @k, connectorId: @c, externalRecordId: @x, mimeType: @m} INTO records",
                bind_vars={"k": record, "c": i[app], "x": _ext(record), "m": _mime(i, record)})
        await q(
            "INSERT {_from: CONCAT('records/', @r), _to: @o, edgeType: 'OWNED_BY'} INTO entityRelations",
            bind_vars={"r": record, "o": f"{coll}/{key}"},
        )
    for record, edge_type, (coll, key) in _other_relations(i):
        await q(
            "INSERT {_from: CONCAT('records/', @r), _to: @o, edgeType: @t} INTO entityRelations",
            bind_vars={"r": record, "o": f"{coll}/{key}", "t": edge_type},
        )
    for record, app, drive, trashed in _in_drives(i):
        await q("UPSERT {_key: @k} INSERT {_key: @k, connectorId: @c, externalRecordId: @x, mimeType: @m, isDeleted: @d} "
                "UPDATE {isDeleted: @d} IN records",
                bind_vars={"k": record, "c": i[app], "x": _ext(record), "m": _mime(i, record), "d": trashed})
        await q("INSERT {_from: CONCAT('records/', @r), _to: CONCAT('recordGroups/', @g)} INTO belongsTo",
                bind_vars={"r": record, "g": i[drive]})
    for coll, holder, record in _grants(i):
        await q(
            "INSERT {_from: @h, _to: CONCAT('records/', @r), role: 'READER'} INTO permission",
            bind_vars={"h": f"{coll}/{holder}", "r": record},
        )
    await q("INSERT {_from: @u, _to: @t, role: 'OWNER'} INTO permission", bind_vars={"u": f"users/{i['gone']}", "t": f"groups/{i['grp']}"})
    for coll, holder, group, role in _group_grants(i):
        await q("INSERT {_from: @h, _to: CONCAT('recordGroups/', @g), role: @role} INTO permission",
                bind_vars={"h": f"{coll}/{holder}", "g": group, "role": role})


async def _arango_grants_into(p, node: str) -> set[str]:
    rows = await p.http_client.execute_aql(
        "FOR e IN permission FILTER e._to == @to RETURN PARSE_IDENTIFIER(e._from).key", bind_vars={"to": node}
    )
    return set(rows or [])


async def test_arango_every_grant_on_the_records_an_owner_holds_goes(arango_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_arango(arango_provider, i)

    assert await arango_provider.remove_grants_on_records_owned_by(i["app"], [i["own"], i["person"]]) == 4

    for record in (i["mine1"], i["mine2"], i["pmine"]):
        assert await _arango_grants_into(arango_provider, f"records/{record}") == set()
    assert await _arango_grants_into(arango_provider, f"records/{i['theirs']}") == {i["seer"]}   # only authored and changed by own
    assert await _arango_grants_into(arango_provider, f"records/{i['elsewhere']}") == {i["seer"]}
    assert await _arango_grants_into(arango_provider, f"groups/{i['grp']}") == {i["gone"]}
    assert await arango_provider.remove_grants_on_records_owned_by(i["app"], [i["own"], i["person"]]) == 0
    assert await arango_provider.remove_grants_on_records_owned_by(i["app"], []) == 0


async def test_arango_a_withdrawn_user_loses_every_grant_of_their_own_on_the_connector(arango_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_arango(arango_provider, i)

    assert await arango_provider.remove_user_access_to_connector(i["app"], i["gone"]) == 3

    for node in (f"records/{i['pmine']}", f"groups/{i['grp']}", f"recordGroups/{i['rg']}"):
        assert i["gone"] not in await _arango_grants_into(arango_provider, node)
    assert await _arango_grants_into(arango_provider, f"records/{i['mine1']}") == {i["seer"], i["org"]}
    assert await arango_provider.remove_user_access_to_connector(i["app"], i["gone"]) == 0


async def test_arango_the_records_in_an_owners_drive_lose_their_grants_too(arango_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_arango(arango_provider, i)

    assert await arango_provider.remove_grants_on_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]]) == 5

    for record in (i["mine1"], i["mine2"], i["legacy"], i["trashed"]):
        assert await _arango_grants_into(arango_provider, f"records/{record}") == set()
    assert await _arango_grants_into(arango_provider, f"records/{i['other_legacy']}") == {i["seer"]}
    assert await _arango_grants_into(arango_provider, f"records/{i['pmine']}") == {i["gone"]}
    assert await _arango_grants_into(arango_provider, f"recordGroups/{i['drive']}") == {i["own"], i["person"]}
    assert await arango_provider.remove_grants_on_records_owned_by(i["app"], [], [i["drive_ext"]]) == 0


async def test_arango_an_owners_live_records_are_found_by_stored_owner_and_by_drive(arango_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_arango(arango_provider, i)

    got = await arango_provider.get_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]])

    assert sorted(got, key=lambda r: r["externalRecordId"]) == sorted(
        [{"externalRecordId": _ext(r), "mimeType": _mime(i, r)} for r in (i["mine1"], i["mine2"], i["legacy"])],
        key=lambda r: r["externalRecordId"],
    )
    assert [r["externalRecordId"] for r in await arango_provider.get_records_owned_by(i["app"], [i["person"]])] == [_ext(i["pmine"])]
    assert await arango_provider.get_records_owned_by(i["app"], [], []) == []


async def test_arango_the_users_holding_a_grant_on_each_record_group(arango_provider) -> None:  # noqa: F811
    i = _world()
    await _seed_arango(arango_provider, i)

    assert await arango_provider.get_record_group_grantees(i["app"], [i["drive_ext"], i["rg_ext"], "missing"]) == {
        i["drive_ext"]: [i["own"]], i["rg_ext"]: [i["gone"]],
    }
    await arango_provider.remove_user_access_to_connector(i["app"], i["gone"])
    assert await arango_provider.get_record_group_grantees(i["app"], [i["rg_ext"]]) == {}
    assert await arango_provider.get_record_group_grantees(i["app"], []) == {}



# ---------------------------------------------------------------- trashed records, people, link ids, and the plans


def _ids() -> dict[str, str]:
    t = uuid.uuid4().hex[:8]
    return {k: f"{k}-{t}" for k in ("app", "org", "own", "seer", "live", "trashed", "dlive", "dtrashed", "drive", "drive_ext", "box")}


async def test_neo4j_trashed_records_found_either_way_lose_their_grants_but_are_not_read_again(neo4j_provider) -> None:  # noqa: F811
    i = _ids()
    q = neo4j_provider.client.execute_query
    for user in (i["own"], i["seer"]):
        await q("CREATE (:User {id: $id, orgId: $org})", parameters={"id": user, "org": i["org"]})
    await q("CREATE (:RecordGroup {id: $id, connectorId: $c, externalGroupId: $e})", parameters={"id": i["drive"], "c": i["app"], "e": i["drive_ext"]})
    for record, deleted in ((i["live"], False), (i["trashed"], True), (i["dlive"], False), (i["dtrashed"], True)):
        await q("CREATE (:Record {id: $id, connectorId: $c, isDeleted: $d, externalRecordId: $id, mimeType: 'text/plain'})",
                parameters={"id": record, "c": i["app"], "d": deleted})
        await q("MATCH (h:User {id: $h}), (r:Record {id: $r}) CREATE (h)-[:PERMISSION {role: 'READER'}]->(r)", parameters={"h": i["seer"], "r": record})
    for record in (i["live"], i["trashed"]):
        await q("MATCH (r:Record {id: $r}), (o:User {id: $o}) CREATE (r)-[:ENTITYRELATIONS {edgeType: 'OWNED_BY'}]->(o)",
                parameters={"r": record, "o": i["own"]})
    for record in (i["dlive"], i["dtrashed"]):
        await q("MATCH (r:Record {id: $r}), (g:RecordGroup {id: $g}) CREATE (r)-[:BELONGS_TO]->(g)", parameters={"r": record, "g": i["drive"]})

    assert await neo4j_provider.remove_grants_on_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]]) == 4

    for record in (i["live"], i["trashed"], i["dlive"], i["dtrashed"]):
        assert await _neo4j_grants_into(neo4j_provider, record) == set()
    live = await neo4j_provider.get_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]])
    assert sorted(r["externalRecordId"] for r in live) == sorted([i["live"], i["dlive"]])


async def test_neo4j_people_are_read_by_email_in_their_org_only(neo4j_provider) -> None:  # noqa: F811
    i = _ids()
    q = neo4j_provider.client.execute_query
    address = f"{i['own']}@x.test"
    await q("CREATE (:Person {id: $id, orgId: $org, email: $e})", parameters={"id": i["own"], "org": i["org"], "e": address})
    await q("CREATE (:Person {id: $id, orgId: $org, email: $e})", parameters={"id": i["seer"], "org": f"other-{i['org']}", "e": address})

    assert await neo4j_provider.get_people_by_emails([address, "nobody@x.test"], i["org"]) == {address: [i["own"]]}
    assert await neo4j_provider.get_people_by_emails([], i["org"]) == {}
    with pytest.raises(MissingOrgContext):
        await neo4j_provider.get_people_by_emails([address], "")


async def test_neo4j_the_users_a_connector_links_are_named_as_its_drive_grants_name_them(neo4j_provider) -> None:  # noqa: F811
    """The restore asks whether a linked account holds its drive: the ids of the links and of the grant holders must agree."""
    i = _ids()
    q = neo4j_provider.client.execute_query
    await q("CREATE (:App {id: $a})", parameters={"a": i["app"]})
    await q("CREATE (:User {id: $id, orgId: $org, email: 'own@x.test'})", parameters={"id": i["own"], "org": i["org"]})
    await q("MATCH (u:User {id: $u}), (a:App {id: $a}) CREATE (u)-[:USER_APP_RELATION {sourceUserId: $s}]->(a)",
            parameters={"u": i["own"], "a": i["app"], "s": i["box"]})
    await q("CREATE (:RecordGroup {id: $id, connectorId: $c, externalGroupId: $e})", parameters={"id": i["drive"], "c": i["app"], "e": i["box"]})
    await q("MATCH (u:User {id: $u}), (g:RecordGroup {id: $g}) CREATE (u)-[:PERMISSION {role: 'OWNER', type: 'USER'}]->(g)",
            parameters={"u": i["own"], "g": i["drive"]})

    links = await neo4j_provider.get_app_user_links(i["org"], i["app"])
    grantees = await neo4j_provider.get_record_group_grantees(i["app"], [i["box"]])

    assert [link["sourceUserId"] for link in links] == [i["box"]]
    assert {link["id"] for link in links} == set(grantees[i["box"]])


async def _neo4j_plan_operators(p, call: Callable[[], Awaitable[object]]) -> list[str]:
    """The operators of the plan of the last statement ``call`` sends, from Neo4j's EXPLAIN."""
    from neo4j import AsyncGraphDatabase

    sent: list[tuple[str, dict]] = []
    original = p.client.execute_query

    async def capture(query: str, parameters: dict | None = None, **kw: object):  # noqa: ANN202
        sent.append((query, dict(parameters or {})))
        return await original(query, parameters=parameters, **kw)

    p.client.execute_query = capture
    try:
        await call()
    finally:
        p.client.execute_query = original
    query, parameters = sent[-1]
    # The fixture's resolved endpoint and credentials, not the raw environment.
    client = p.client
    driver = AsyncGraphDatabase.driver(client.uri, auth=(client.username, client.password))
    try:
        async with driver.session(database=client.database) as session:
            plan = (await (await session.run("EXPLAIN " + query, parameters)).consume()).plan
    finally:
        await driver.close()

    def walk(node: dict) -> list[str]:
        return [node.get("operatorType", "")] + [op for child in node.get("children", []) for op in walk(child)]

    return walk(plan)


async def test_neo4j_every_lookup_starts_at_an_index(neo4j_provider) -> None:  # noqa: F811
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    for statement in (Neo4jProvider._generate_unique_id_constraints(neo4j_provider)
                      + Neo4jProvider._generate_business_key_constraints(neo4j_provider)
                      + Neo4jProvider._generate_performance_indexes(neo4j_provider)):
        try:
            await neo4j_provider.client.execute_query(statement)
        except Exception:
            continue  # an equivalent index already there, or another test's data a constraint refuses
    calls = {
        "people": lambda: neo4j_provider.get_people_by_emails(["a@x.test", "b@x.test"], "org-plan"),
        "remove": lambda: neo4j_provider.remove_grants_on_records_owned_by("app-plan", ["nobody-1"], ["box-1"]),
        "records": lambda: neo4j_provider.get_records_owned_by("app-plan", ["nobody-1"], ["box-1"]),
        "grantees": lambda: neo4j_provider.get_record_group_grantees("app-plan", ["box-1", "box-2"]),
    }
    scans = {}
    for name, call in calls.items():
        found = [op for op in await _neo4j_plan_operators(neo4j_provider, call) if op.startswith(("AllNodesScan", "NodeByLabelScan"))]
        if found:
            scans[name] = found
    assert scans == {}


async def test_arango_trashed_records_found_either_way_lose_their_grants_but_are_not_read_again(arango_provider) -> None:  # noqa: F811
    i = _ids()
    await _ensure_arango_collections(arango_provider)
    q = arango_provider.http_client.execute_aql
    await _lock_documents(arango_provider, i["org"], i["app"])
    for user in (i["own"], i["seer"]):
        await q("INSERT {_key: @k, orgId: @o} INTO users", bind_vars={"k": user, "o": i["org"]})
    await q("INSERT {_key: @k, connectorId: @c, externalGroupId: @e} INTO recordGroups", bind_vars={"k": i["drive"], "c": i["app"], "e": i["drive_ext"]})
    for record, deleted in ((i["live"], False), (i["trashed"], True), (i["dlive"], False), (i["dtrashed"], True)):
        await q("INSERT {_key: @k, connectorId: @c, isDeleted: @d, externalRecordId: @k, mimeType: 'text/plain'} INTO records",
                bind_vars={"k": record, "c": i["app"], "d": deleted})
        await q("INSERT {_from: CONCAT('users/', @h), _to: CONCAT('records/', @r), role: 'READER'} INTO permission", bind_vars={"h": i["seer"], "r": record})
    for record in (i["live"], i["trashed"]):
        await q("INSERT {_from: CONCAT('records/', @r), _to: CONCAT('users/', @o), edgeType: 'OWNED_BY'} INTO entityRelations",
                bind_vars={"r": record, "o": i["own"]})
    for record in (i["dlive"], i["dtrashed"]):
        await q("INSERT {_from: CONCAT('records/', @r), _to: CONCAT('recordGroups/', @g)} INTO belongsTo", bind_vars={"r": record, "g": i["drive"]})

    assert await arango_provider.remove_grants_on_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]]) == 4

    for record in (i["live"], i["trashed"], i["dlive"], i["dtrashed"]):
        assert await _arango_grants_into(arango_provider, f"records/{record}") == set()
    live = await arango_provider.get_records_owned_by(i["app"], [i["own"]], [i["drive_ext"]])
    assert sorted(r["externalRecordId"] for r in live) == sorted([i["live"], i["dlive"]])


async def test_arango_people_are_read_by_email_in_their_org_only(arango_provider) -> None:  # noqa: F811
    i = _ids()
    await _ensure_arango_collections(arango_provider)
    q = arango_provider.http_client.execute_aql
    address = f"{i['own']}@x.test"
    await q("INSERT {_key: @k, orgId: @o, email: @e} INTO person", bind_vars={"k": i["own"], "o": i["org"], "e": address})
    await q("INSERT {_key: @k, orgId: @o, email: @e} INTO person", bind_vars={"k": i["seer"], "o": f"other-{i['org']}", "e": address})

    assert await arango_provider.get_people_by_emails([address, "nobody@x.test"], i["org"]) == {address: [i["own"]]}
    assert await arango_provider.get_people_by_emails([], i["org"]) == {}
    with pytest.raises(MissingOrgContext):
        await arango_provider.get_people_by_emails([address], "")


async def test_arango_the_users_a_connector_links_are_named_as_its_drive_grants_name_them(arango_provider) -> None:  # noqa: F811
    import aiohttp

    i = _ids()
    await _ensure_arango_collections(arango_provider)
    client = arango_provider.http_client
    async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("root", client.password)) as s:
        for name, kind in (("apps", 2), ("userAppRelation", 3)):
            async with s.post(f"{client.base_url}/_db/{client.database}/_api/collection", json={"name": name, "type": kind}) as r:
                assert r.status in (200, 201, 409), r.status
    q = client.execute_aql
    await q("INSERT {_key: @k, orgId: @o, email: 'own@x.test'} INTO users", bind_vars={"k": i["own"], "o": i["org"]})
    await q("INSERT {_key: @a} INTO apps", bind_vars={"a": i["app"]})
    await q("INSERT {_from: CONCAT('users/', @u), _to: CONCAT('apps/', @a), sourceUserId: @s} INTO userAppRelation",
            bind_vars={"u": i["own"], "a": i["app"], "s": i["box"]})
    await q("INSERT {_key: @k, connectorId: @c, externalGroupId: @e} INTO recordGroups", bind_vars={"k": i["drive"], "c": i["app"], "e": i["box"]})
    await q("INSERT {_from: CONCAT('users/', @u), _to: CONCAT('recordGroups/', @g), role: 'OWNER', type: 'USER'} INTO permission",
            bind_vars={"u": i["own"], "g": i["drive"]})

    links = await arango_provider.get_app_user_links(i["org"], i["app"])
    grantees = await arango_provider.get_record_group_grantees(i["app"], [i["box"]])

    assert [link["sourceUserId"] for link in links] == [i["box"]]
    assert {link["id"] for link in links} == set(grantees[i["box"]])


async def test_arango_every_lookup_starts_at_an_index(arango_provider) -> None:  # noqa: F811
    import aiohttp

    await _ensure_arango_collections(arango_provider)
    await _lock_documents(arango_provider, "org-plan", "app-plan")
    client = arango_provider.http_client
    # The production indexes these lookups rely on (_ensure_indexes).
    await client.ensure_persistent_index("recordGroups", ["externalGroupId", "connectorId"])
    await client.ensure_persistent_index("person", ["orgId", "email"], unique=True, sparse=True)
    sent: list[tuple[str, dict]] = []
    original = client.execute_aql

    async def capture(query: str, bind_vars: dict | None = None, **kw: object):  # noqa: ANN202
        sent.append((query, dict(bind_vars or {})))
        return await original(query, bind_vars=bind_vars, **kw)

    calls = {
        "people": lambda: arango_provider.get_people_by_emails(["a@x.test", "b@x.test"], "org-plan"),
        "remove": lambda: arango_provider.remove_grants_on_records_owned_by("app-plan", ["nobody-1"], ["box-1"]),
        "records": lambda: arango_provider.get_records_owned_by("app-plan", ["nobody-1"], ["box-1"]),
        "grantees": lambda: arango_provider.get_record_group_grantees("app-plan", ["box-1"]),
    }
    scans = {}
    client.execute_aql = capture
    try:
        for name, call in calls.items():
            await call()
            query, bind_vars = sent[-1]
            async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("root", client.password)) as s:
                async with s.post(f"{client.base_url}/_db/{client.database}/_api/explain",
                                  json={"query": query, "bindVars": bind_vars}) as r:
                    body = await r.json()
            assert r.status == 200, body
            found = [n.get("collection") for n in body["plan"]["nodes"] if n["type"] == "EnumerateCollectionNode"]
            if found:
                scans[name] = found
    finally:
        client.execute_aql = original
    assert scans == {}


# ---------------------------------------------------------------- a drive stored twice


def _copies() -> dict[str, str]:
    t = uuid.uuid4().hex[:8]
    return {k: f"{k}-{t}" for k in ("app", "org", "own", "seer", "la", "lb", "drv_a", "drv_b", "ext")}


async def test_neo4j_every_copy_of_a_drive_stored_twice_is_found(neo4j_provider) -> None:  # noqa: F811
    """Two writes of one drive that raced stored it twice: each copy's records are the owner's content, and a grant on either
    copy is a grant on the drive."""
    i = _copies()
    q = neo4j_provider.client.execute_query
    for user in (i["own"], i["seer"]):
        await q("CREATE (:User {id: $id, orgId: $org})", parameters={"id": user, "org": i["org"]})
    for drive in (i["drv_a"], i["drv_b"]):
        await q("CREATE (:RecordGroup {id: $id, connectorId: $c, externalGroupId: $e})", parameters={"id": drive, "c": i["app"], "e": i["ext"]})
    for record, drive in ((i["la"], i["drv_a"]), (i["lb"], i["drv_b"])):
        await q("CREATE (:Record {id: $id, connectorId: $c, externalRecordId: $id, mimeType: 'text/plain'})", parameters={"id": record, "c": i["app"]})
        await q("MATCH (r:Record {id: $r}), (g:RecordGroup {id: $g}) CREATE (r)-[:BELONGS_TO]->(g)", parameters={"r": record, "g": drive})
        await q("MATCH (h:User {id: $h}), (r:Record {id: $r}) CREATE (h)-[:PERMISSION {role: 'READER'}]->(r)", parameters={"h": i["seer"], "r": record})
    await q("MATCH (u:User {id: $u}), (g:RecordGroup {id: $g}) CREATE (u)-[:PERMISSION {role: 'OWNER', type: 'USER'}]->(g)",
            parameters={"u": i["own"], "g": i["drv_b"]})

    read = sorted(r["externalRecordId"] for r in await neo4j_provider.get_records_owned_by(i["app"], [], [i["ext"]]))
    holders = await neo4j_provider.get_record_group_grantees(i["app"], [i["ext"]])
    removed = await neo4j_provider.remove_grants_on_records_owned_by(i["app"], [], [i["ext"]])
    rows = await q("MATCH ()-[p:PERMISSION]->(r:Record) WHERE r.id IN $ids RETURN count(p) AS n", parameters={"ids": [i["la"], i["lb"]]})

    assert (read, holders, removed, rows[0]["n"]) == (sorted([i["la"], i["lb"]]), {i["ext"]: [i["own"]]}, 2, 0)


async def test_arango_every_copy_of_a_drive_stored_twice_is_found(arango_provider) -> None:  # noqa: F811
    i = _copies()
    await _ensure_arango_collections(arango_provider)
    await _lock_documents(arango_provider, i["org"], i["app"])
    q = arango_provider.http_client.execute_aql
    for user in (i["own"], i["seer"]):
        await q("INSERT {_key: @k, orgId: @o} INTO users", bind_vars={"k": user, "o": i["org"]})
    for drive in (i["drv_a"], i["drv_b"]):
        await q("INSERT {_key: @k, connectorId: @c, externalGroupId: @e} INTO recordGroups", bind_vars={"k": drive, "c": i["app"], "e": i["ext"]})
    for record, drive in ((i["la"], i["drv_a"]), (i["lb"], i["drv_b"])):
        await q("INSERT {_key: @k, connectorId: @c, externalRecordId: @k, mimeType: 'text/plain'} INTO records", bind_vars={"k": record, "c": i["app"]})
        await q("INSERT {_from: CONCAT('records/', @r), _to: CONCAT('recordGroups/', @g)} INTO belongsTo", bind_vars={"r": record, "g": drive})
        await q("INSERT {_from: CONCAT('users/', @h), _to: CONCAT('records/', @r), role: 'READER'} INTO permission",
                bind_vars={"h": i["seer"], "r": record})
    await q("INSERT {_from: CONCAT('users/', @u), _to: CONCAT('recordGroups/', @g), role: 'OWNER'} INTO permission",
            bind_vars={"u": i["own"], "g": i["drv_b"]})

    read = sorted(r["externalRecordId"] for r in await arango_provider.get_records_owned_by(i["app"], [], [i["ext"]]))
    holders = await arango_provider.get_record_group_grantees(i["app"], [i["ext"]])
    removed = await arango_provider.remove_grants_on_records_owned_by(i["app"], [], [i["ext"]])
    left = await q("FOR e IN permission FILTER e._to IN @to RETURN 1", bind_vars={"to": [f"records/{i['la']}", f"records/{i['lb']}"]})

    assert (read, holders, removed, len(left or [])) == (sorted([i["la"], i["lb"]]), {i["ext"]: [i["own"]]}, 2, 0)
