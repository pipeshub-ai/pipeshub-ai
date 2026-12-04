"""Grants, teams and the knowledge-hub reads on PostgreSQL, against a real database, with the rules of ``Neo4jProvider``.

Every method that grants, revokes, checks or lists access is asked both ways: nobody gets access they were not given (another org, another user, a
revoked grant, a removed team member) and nobody loses access they were given (through a group, a team, an inherited grant). A read that fails
closed is asked again once the cause is gone.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import OrgContext, bind, pop, push
from app.services.graph_db.interface.graph_db_provider import (
    PermissionVerificationUnavailableError,
)
from app.services.graph_db.postgres.kg.drainer import drain_org

from .test_access import APP, World, _org, rec
from .test_access import w as w
from .test_kg_read import KG_TABLES, _admin, _decide, flip

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.integration


@contextlib.contextmanager
def in_org(org: str) -> Iterator[None]:
    token = push(None)
    try:
        with bind(OrgContext(org, None, "job", "job:test", "t")):
            yield
    finally:
        pop(token)


async def grant(w: World, who: str, coll: str, key: str, role: str = "READER", from_coll: str = "users", type_: str = "USER") -> None:
    await w.edge("permission", (from_coll, who), (coll, key), type=type_, role=role)


def ext(key: str, ext_id: str, **kw: object) -> dict:
    """A record ``get_record_by_external_id`` can build."""
    return rec(key, externalRecordId=ext_id, recordType="FILE", origin="CONNECTOR", version=0, createdAtTimestamp=1, updatedAtTimestamp=1,
               sourceCreatedAtTimestamp=1, sourceLastModifiedTimestamp=1, connectorName="SLACK", **kw)


async def failing(*a: object, **k: object) -> None:
    raise RuntimeError("store down")


def keys(users: list) -> set[str]:
    return {u.id for u in users}


# ---- who holds a grant on a node -----------------------------------------------------------------------------------------------------------

async def test_users_with_a_grant_on_a_node_are_those_holding_it_directly_or_on_an_ancestor_it_inherits_from(w: World) -> None:
    await w.nodes("users", {"_key": "direct"}, {"_key": "viaGroup"}, {"_key": "unrelated"}, {"_key": "notInherited"})
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP}, {"_key": "loose", "connectorId": APP})
    await w.nodes("records", rec("r"), rec("other"))
    await w.child(("recordGroups", "g"), ("records", "r"))
    await w.child(("recordGroups", "loose"), ("records", "r"), inherits=False)
    await grant(w, "direct", "records", "r")
    await grant(w, "viaGroup", "recordGroups", "g")
    await grant(w, "notInherited", "recordGroups", "loose")        # r hangs under it but does not inherit from it
    await grant(w, "unrelated", "records", "other")
    assert keys(await w.p.get_users_with_permission_to_node("r", "records")) == {"direct", "viaGroup"}
    assert keys(await w.p.get_users_with_permission_to_node("records/r", "records")) == {"direct", "viaGroup"}       # the collection prefix is dropped
    assert keys(await w.p.get_users_with_permission_to_node("missing", "records")) == set()
    assert (await w.p.get_first_user_with_permission_to_node("r", "records")).id == "direct"                          # the nearest grant first
    assert await w.p.get_first_user_with_permission_to_node("missing", "records") is None


async def test_the_walk_to_an_inherited_grant_stops_after_eight_hops(w: World) -> None:
    await w.nodes("users", {"_key": "top8"}, {"_key": "top9"})
    await w.nodes("recordGroups", *({"_key": f"c{i}", "connectorId": APP} for i in range(10)))
    for i in range(9):
        await w.edge("inheritPermissions", ("recordGroups", f"c{i}"), ("recordGroups", f"c{i + 1}"))
    await grant(w, "top8", "recordGroups", "c8")
    await grant(w, "top9", "recordGroups", "c9")
    assert keys(await w.p.get_users_with_permission_to_node("c0", "records")) == {"top8"}


async def test_a_grant_that_is_taken_away_or_belongs_to_another_org_is_not_listed(w: World) -> None:
    await w.nodes("users", {"_key": "keep"}, {"_key": "gone"})
    await w.nodes("records", ext("r", "ext"))
    await grant(w, "keep", "records", "r")
    await grant(w, "gone", "records", "r")
    other = _org()
    with in_org(other):
        ow = World(w.p, other)
        await ow.nodes("users", {"_key": "foreign"})
        await ow.nodes("records", rec("r"))
        await grant(ow, "foreign", "records", "r")
    assert keys(await w.p.get_users_with_permission_to_node("r", "records")) == {"keep", "gone"}
    await w.p.remove_user_access_to_record(APP, "ext", "gone")
    assert keys(await w.p.get_users_with_permission_to_node("r", "records")) == {"keep"}
    with in_org(other):
        assert keys(await w.p.get_users_with_permission_to_node("r", "records")) == {"foreign"}


async def test_groups_with_a_grant_are_the_synced_ones_holding_it_on_the_node_itself(w: World) -> None:
    await w.nodes("groups", {"_key": "synced", "name": "G", "externalGroupId": "e1", "connectorName": "SLACK", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "sourceCreatedAtTimestamp": 1, "sourceLastModifiedTimestamp": 1, "groupName": "G", "connectorId": APP}, {"_key": "local", "name": "L"})
    await w.nodes("roles", {"_key": "role", "externalGroupId": "e2"})
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("r"))
    await w.child(("recordGroups", "g"), ("records", "r"))
    for who, coll in (("synced", "groups"), ("local", "groups"), ("role", "roles")):
        await grant(w, who, "records", "r", from_coll=coll, type_=coll[:-1].upper())
    await grant(w, "synced", "recordGroups", "g", from_coll="groups", type_="GROUP")
    assert [g.id for g in await w.p.get_groups_with_permission_to_node("r", "records")] == ["synced"]
    assert [g.id for g in await w.p.get_groups_with_permission_to_node("g", "records")] == ["synced"]
    assert await w.p.get_groups_with_permission_to_node("missing", "records") == []
    with in_org(_org()):
        assert await w.p.get_groups_with_permission_to_node("r", "records") == []


async def test_a_failed_read_of_who_holds_a_grant_answers_nobody_unless_asked_to_raise_and_recovers(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.nodes("users", {"_key": "a"})
    await w.nodes("records", rec("r"))
    await grant(w, "a", "records", "r")
    real = w.p._q

    monkeypatch.setattr(w.p, "_q", failing)
    assert await w.p.get_users_with_permission_to_node("r", "records") == []
    assert await w.p.get_groups_with_permission_to_node("r", "records") == []
    assert await w.p.get_first_user_with_permission_to_node("r", "records") is None
    with pytest.raises(RuntimeError):
        await w.p.get_users_with_permission_to_node("r", "records", raise_on_error=True)
    monkeypatch.setattr(w.p, "_q", real)
    assert keys(await w.p.get_users_with_permission_to_node("r", "records")) == {"a"}


# ---- writing and taking away grants --------------------------------------------------------------------------------------------------------

async def test_a_record_opens_for_the_user_it_was_granted_to_and_shuts_again_when_the_grant_is_taken_away(w: World) -> None:
    await w.nodes("records", ext("r", "ext"), ext("r2", "ext2"))
    await w.nodes("users", {"_key": "v"})
    await grant(w, "v", "apps", APP)                                  # v passes the connector gate as u does
    assert await w.allowed("u", "r") == set()
    await w.p.batch_upsert_record_permissions("r", [
        {"from_id": "u", "from_collection": "users", "to_id": "ignored", "to_collection": "ignored", "type": "USER", "role": "READER"},
        {"from_id": "v", "from_collection": "users", "type": "USER", "role": "WRITER"}])
    assert await w.allowed("u", "r", "r2") == {"r"} and await w.allowed("v", "r", "r2") == {"r"}        # each edge points at the record given
    await w.p.batch_upsert_record_permissions("r", [])                                                  # nothing to write
    await w.p.remove_user_access_to_record(APP, "ext", "u")
    assert await w.allowed("u", "r") == set()                      # no access that was taken away
    assert await w.allowed("v", "r") == {"r"}                      # and nobody else's went with it
    await w.p.remove_user_access_to_record(APP, "no-such-record", "v")
    await w.p.remove_user_access_to_record("another-app", "ext", "v")
    assert await w.allowed("v", "r") == {"r"}                  # a record that is not there, or of another connector, changes nothing


async def test_a_trashed_record_loses_the_users_grant_too(w: World) -> None:
    await w.nodes("records", ext("t", "ext", isDeleted=True))
    await grant(w, "u", "records", "t")
    await w.p.remove_user_access_to_record(APP, "ext", "u")
    assert not await w.p.get_users_with_permission_to_node("t", "records")


OTHER_APP = "app2"


async def suspended_world(w: World) -> None:
    """``u`` holds its own grants on the connector, a membership of one of its groups, and grants through a team, the organization, a group of
    another connector and on another connector; ``other`` holds a grant of its own on the same record."""
    await w.nodes("apps", {"_key": OTHER_APP, "type": "CONNECTOR", "isActive": True})
    await w.edge("permission", ("users", "u"), ("apps", OTHER_APP), type="USER", role="READER")
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("groups", {"_key": "grp", "connectorId": APP}, {"_key": "grp2", "connectorId": OTHER_APP})
    await w.nodes("teams", {"_key": "tm"})
    await w.nodes("organizations", {"_key": "o1"})
    await w.nodes("records", rec("direct"), rec("in_g"), rec("via_grp"), rec("both"), rec("via_org"), rec("via_grp2", connectorId=OTHER_APP),
                  rec("elsewhere", connectorId=OTHER_APP))
    await w.child(("recordGroups", "g"), ("records", "in_g"))
    for key in ("direct", "both"):
        await grant(w, "u", "records", key)
    await grant(w, "u", "recordGroups", "g")
    await grant(w, "u", "records", "elsewhere")
    await grant(w, "other", "records", "direct")
    await w.member("u", "grp")
    await w.member("u", "grp2")
    await w.member("u", "tm", "teams")
    await w.edge("belongsTo", ("users", "u"), ("organizations", "o1"), entityType="ORGANIZATION")
    await grant(w, "grp", "records", "via_grp", from_coll="groups", type_="GROUP")
    await grant(w, "grp2", "records", "via_grp2", from_coll="groups", type_="GROUP")
    await grant(w, "tm", "records", "both", from_coll="teams", type_="TEAM")
    await grant(w, "o1", "records", "via_org", from_coll="organizations", type_="ORG")


ALL = ("direct", "in_g", "via_grp", "both", "via_org", "via_grp2", "elsewhere")


async def test_a_user_the_source_no_longer_lets_in_loses_only_their_own_grants_on_the_connector(w: World) -> None:
    """A suspended account: its own grants on the connector's records and record groups and its membership of the connector's groups go;
    what a team, the organization or another connector's group grants it stays, and so does every other user's grant and every other org's."""
    await suspended_world(w)
    other = _org()
    with in_org(other):
        ow = World(w.p, other)
        await ow.nodes("users", {"_key": "u"})
        await ow.nodes("records", rec("direct"))
        await grant(ow, "u", "records", "direct")
    assert await w.allowed("u", *ALL) == set(ALL)
    assert await w.p.remove_user_access_to_connector(APP, "u") == 4          # direct, both, the record group g and the membership of grp
    assert await w.allowed("u", *ALL) == {"both", "via_org", "via_grp2", "elsewhere"}
    assert keys(await w.p.get_users_with_permission_to_node("direct", "records")) == {"other"}          # another user's grant on the record stays
    assert keys(await w.p.get_users_with_permission_to_node("both", "records")) == set()      # the team's grant is left, the user's own is gone
    assert await w.p.remove_user_access_to_connector(APP, "u") == 0          # a repeat finds nothing
    assert await w.p.remove_user_access_to_connector(APP, "nobody") == 0
    assert await w.p.remove_user_access_to_connector("", "u") == 0
    with in_org(other):
        assert keys(await w.p.get_users_with_permission_to_node("direct", "records")) == {"u"}     # another org's same keys are untouched


async def test_the_grants_of_users_the_connector_does_not_link_go_and_a_linked_users_stay(w: World) -> None:
    """Before the org's All team passes the gate: every user's own grants on the connector go unless the user holds a link to it,
    checked in the same statement (a user linked meanwhile, as a verified email taking over a stub, keeps them); other connectors'
    grants and what a team, a group of another connector or the organization grants stay."""
    await suspended_world(w)
    await w.edge("userAppRelation", ("users", "other"), ("apps", APP))
    assert await w.p.remove_unlinked_user_access_to_connector(APP) == 4          # u's direct, both, the record group g and grp
    assert await w.allowed("u", *ALL) == {"both", "via_org", "via_grp2", "elsewhere"}
    assert keys(await w.p.get_users_with_permission_to_node("direct", "records")) == {"other"}          # the linked user keeps theirs
    assert await w.p.remove_unlinked_user_access_to_connector(APP) == 0          # a repeat finds nothing


async def test_every_grant_on_the_records_an_owner_holds_goes_whoever_holds_it(w: World) -> None:
    """Content the source shows to no one now (an owner it hides): every grant on the connector's records whose stored owner, an
    OWNED_BY entity relation, is that member or person goes, a user's, a group's and the organization's alike, so ``u`` reads none
    of them; another owner's record and the same owner's record of another connector keep theirs, and so does the membership."""
    await w.nodes("apps", {"_key": OTHER_APP, "type": "CONNECTOR", "isActive": True})
    await w.edge("permission", ("users", "u"), ("apps", OTHER_APP), type="USER", role="READER")
    await w.nodes("users", {"_key": "own"})
    await w.nodes("person", {"_key": "p-own"})
    await w.nodes("organizations", {"_key": "o1"})
    await w.edge("belongsTo", ("users", "u"), ("organizations", "o1"), entityType="ORGANIZATION")
    await w.nodes("groups", {"_key": "grp", "connectorId": APP})
    await w.member("u", "grp")
    await w.nodes("records", rec("mine1"), rec("mine2"), rec("pmine"), rec("theirs"), rec("elsewhere", connectorId=OTHER_APP))
    for key, owner in (("mine1", ("users", "own")), ("mine2", ("users", "own")), ("pmine", ("person", "p-own")),
                       ("theirs", ("users", "other")), ("elsewhere", ("users", "own"))):
        await w.edge("entityRelations", ("records", key), owner, edgeType="OWNED_BY")
    for edge_type in ("AUTHORED_BY", "LAST_MODIFIED_BY"):            # own only created and changed theirs: not its content
        await w.edge("entityRelations", ("records", "theirs"), ("users", "own"), edgeType=edge_type)
    await grant(w, "u", "records", "mine1")
    await grant(w, "o1", "records", "mine1", from_coll="organizations", type_="ORG")
    await grant(w, "grp", "records", "mine2", from_coll="groups", type_="GROUP")
    await grant(w, "u", "records", "pmine")
    for key in ("theirs", "elsewhere"):
        await grant(w, "u", "records", key)
    owned = ("mine1", "mine2", "pmine", "theirs", "elsewhere")
    assert await w.allowed("u", *owned) == set(owned)

    assert await w.p.remove_grants_on_records_owned_by(APP, ["own", "p-own"]) == 4

    assert await w.allowed("u", *owned) == {"theirs", "elsewhere"}
    assert keys(await w.p.get_users_with_permission_to_node("grp", "groups")) == {"u"}            # a membership is not a record grant
    assert await w.p.remove_grants_on_records_owned_by(APP, ["own", "p-own"]) == 0          # a repeat finds nothing
    assert await w.p.remove_grants_on_records_owned_by(APP, []) == 0


async def _drives(w: World) -> None:
    """An owner's drive (external id ``box-own``) holding a record it is the stored owner of (``mine1``), one written before owners
    were stored (``legacy``) and one in the trash; another connector's drive with the same external id; ``u`` reads all four records."""
    await w.nodes("apps", {"_key": OTHER_APP, "type": "CONNECTOR", "isActive": True})
    await w.edge("permission", ("users", "u"), ("apps", OTHER_APP), type="USER", role="READER")
    await w.nodes("users", {"_key": "own"})
    await w.nodes("person", {"_key": "p-own"})
    await w.nodes("recordGroups", {"_key": "drv", "connectorId": APP, "externalGroupId": "box-own"},
                  {"_key": "drv2", "connectorId": OTHER_APP, "externalGroupId": "box-own"})
    await w.nodes("records", rec("mine1", externalRecordId="x-mine1", mimeType="text/plain"),
                  rec("folder", externalRecordId="x-folder", mimeType="application/vnd.folder"),
                  rec("legacy", externalRecordId="x-legacy", mimeType="text/plain"),
                  rec("trashed", externalRecordId="x-trashed", mimeType="text/plain", isDeleted=True),
                  rec("other", externalRecordId="x-other", mimeType="text/plain", connectorId=OTHER_APP))
    for key in ("mine1", "folder"):
        await w.edge("entityRelations", ("records", key), ("users", "own"), edgeType="OWNED_BY")
    await w.nodes("records", rec("authored", externalRecordId="x-authored", mimeType="text/plain"))
    for edge_type in ("AUTHORED_BY", "LAST_MODIFIED_BY"):            # own only created and changed it: not its content
        await w.edge("entityRelations", ("records", "authored"), ("users", "own"), edgeType=edge_type)
    await grant(w, "u", "records", "authored")
    for key, group in (("mine1", "drv"), ("legacy", "drv"), ("trashed", "drv"), ("other", "drv2")):
        await w.edge("belongsTo", ("records", key), ("recordGroups", group))
    for key in ("mine1", "folder", "legacy", "trashed", "other"):
        await grant(w, "u", "records", key)
    await grant(w, "own", "recordGroups", "drv", role="OWNER")
    await grant(w, "p-own", "recordGroups", "drv", from_coll="person", type_="USER")
    await grant(w, "u", "recordGroups", "drv2", role="OWNER")


async def test_the_records_in_an_owners_drive_lose_their_grants_too(w: World) -> None:
    """A record in the owner's drive is the owner's content even with no OWNED_BY (written before owners were stored): its grants go too,
    each record once however it was found, and another connector's drive with the same external id keeps its records' grants."""
    await _drives(w)
    assert await w.allowed("u", "mine1", "folder", "legacy", "other") == {"mine1", "folder", "legacy", "other"}

    assert await w.p.remove_grants_on_records_owned_by(APP, ["own"], ["box-own"]) == 4      # mine1 found both ways, counted once

    assert await w.allowed("u", "mine1", "folder", "legacy", "other", "authored") == {"other", "authored"}
    assert keys(await w.p.get_users_with_permission_to_node("drv", "recordGroups")) == {"own"}   # the drive's own grants stay
    assert await w.p.remove_grants_on_records_owned_by(APP, [], ["box-own"]) == 0


async def test_an_owners_live_records_are_found_by_stored_owner_and_by_drive(w: World) -> None:
    await _drives(w)

    got = await w.p.get_records_owned_by(APP, ["own"], ["box-own"])

    assert sorted(got, key=lambda r: r["externalRecordId"]) == [
        {"externalRecordId": "x-folder", "mimeType": "application/vnd.folder"},
        {"externalRecordId": "x-legacy", "mimeType": "text/plain"},
        {"externalRecordId": "x-mine1", "mimeType": "text/plain"},
    ]
    assert await w.p.get_records_owned_by(APP, ["p-own"]) == []
    assert await w.p.get_records_owned_by(APP, [], []) == []


async def test_the_users_holding_a_grant_on_each_record_group(w: World) -> None:
    await _drives(w)

    assert await w.p.get_record_group_grantees(APP, ["box-own", "missing"]) == {"box-own": ["own"]}   # a person is not a user
    await w.p.remove_user_access_to_connector(APP, "own")
    assert await w.p.get_record_group_grantees(APP, ["box-own"]) == {}
    assert await w.p.get_record_group_grantees(APP, []) == {}


async def _two_copies_of_one_drive(w: World) -> None:
    """One drive stored twice (two writes of it that raced): each copy holds a record with no stored owner, and only the second holds the
    owner's grant."""
    await w.nodes("users", {"_key": "own", "email": "own@x.test"})
    await w.nodes("recordGroups", {"_key": "drv-a", "connectorId": APP, "externalGroupId": "box-own"},
                  {"_key": "drv-b", "connectorId": APP, "externalGroupId": "box-own"})
    await w.nodes("records", rec("la", externalRecordId="x-la", mimeType="text/plain"),
                  rec("lb", externalRecordId="x-lb", mimeType="text/plain"))
    await w.edge("belongsTo", ("records", "la"), ("recordGroups", "drv-a"))
    await w.edge("belongsTo", ("records", "lb"), ("recordGroups", "drv-b"))
    for key in ("la", "lb"):
        await grant(w, "u", "records", key)
    await grant(w, "own", "recordGroups", "drv-b", role="OWNER")


async def test_every_copy_of_a_drive_stored_twice_loses_its_records_grants(w: World) -> None:
    await _two_copies_of_one_drive(w)
    assert await w.allowed("u", "la", "lb") == {"la", "lb"}

    assert await w.p.remove_grants_on_records_owned_by(APP, [], ["box-own"]) == 2

    assert await w.allowed("u", "la", "lb") == set()


async def test_every_copy_of_a_drive_stored_twice_is_read_again_and_its_holders_seen(w: World) -> None:
    await _two_copies_of_one_drive(w)

    got = sorted(r["externalRecordId"] for r in await w.p.get_records_owned_by(APP, [], ["box-own"]))

    assert got == ["x-la", "x-lb"]
    assert await w.p.get_record_group_grantees(APP, ["box-own"]) == {"box-own": ["own"]}


async def test_a_trashed_record_found_by_its_stored_owner_loses_its_grant_but_is_not_read_again(w: World) -> None:
    await w.nodes("users", {"_key": "own"})
    await w.nodes("records", rec("live", externalRecordId="x-live", mimeType="text/plain"),
                  rec("gone", externalRecordId="x-gone", mimeType="text/plain", isDeleted=True))
    for key in ("live", "gone"):
        await w.edge("entityRelations", ("records", key), ("users", "own"), edgeType="OWNED_BY")
        await grant(w, "u", "records", key)

    assert [r["externalRecordId"] for r in await w.p.get_records_owned_by(APP, ["own"])] == ["x-live"]
    assert await w.p.remove_grants_on_records_owned_by(APP, ["own"]) == 2
    assert keys(await w.p.get_users_with_permission_to_node("gone", "records")) == set()


async def test_people_are_read_by_email_in_the_bound_org(w: World) -> None:
    await w.nodes("person", {"_key": "p-ana", "email": "ana@x.test", "fullName": "Ana"}, {"_key": "p-bo", "email": "bo@x.test", "fullName": "Bo"})

    assert await w.p.get_people_by_emails(["ana@x.test", "bo@x.test", "nobody@x.test"], w.org) == {"ana@x.test": ["p-ana"], "bo@x.test": ["p-bo"]}
    await w.nodes("person", {"_key": "p-bo-2", "email": "bo@x.test", "fullName": "Bo"})       # two people can share an address
    assert await w.p.get_people_by_emails(["bo@x.test"], w.org) == {"bo@x.test": ["p-bo", "p-bo-2"]}
    assert await w.p.get_people_by_emails(["ana@x.test"], "another-org") == {}                     # another org reads nothing
    assert await w.p.get_people_by_emails([], w.org) == {}


async def test_the_users_a_connector_links_are_named_as_its_drive_grants_name_them(w: World) -> None:
    """The restore asks whether a linked account holds its drive: the ids of the links and of the grant holders must agree."""
    await w.nodes("users", {"_key": "own", "email": "own@x.test"})
    await w.edge("userAppRelation", ("users", "own"), ("apps", APP), sourceUserId="box-own", syncState="NOT_STARTED")
    await w.nodes("recordGroups", {"_key": "drv", "connectorId": APP, "externalGroupId": "box-own"})
    await grant(w, "own", "recordGroups", "drv", role="OWNER")

    links = await w.p.get_app_user_links(w.org, APP)
    grantees = await w.p.get_record_group_grantees(APP, ["box-own"])

    assert [link["sourceUserId"] for link in links] == ["box-own"]
    assert {link["id"] for link in links} == set(grantees["box-own"])


def _statement(name: str) -> str:
    import inspect

    from app.services.graph_db.postgres import permissions

    source = inspect.getsource(permissions)
    start = source.index(f"pipeshub:graph.{name} */")
    return source[source.rindex('"""', 0, start) + 3: source.index('"""', start)]


@pytest.mark.parametrize(("name", "args"), [
    ("get_record_group_grantees", lambda org: [org, APP, ["box-1", "box-2"]]),
    ("get_records_owned_by", lambda org: [org, ["nobody"], APP, ["box-1"]]),
    ("remove_grants_on_records_owned_by", lambda org: [org, ["nobody"], APP, ["box-1"]]),
])
async def test_the_record_group_lookups_go_through_the_vetted_read_as_the_services_run_them(w: World, pg_db, name, args) -> None:
    """Row security keeps a plain statement from nodes_group_external (`->>` is not leakproof), so the drives are found by
    graph.record_groups_by_external, which reads it; nodes are reached only by their primary key, never scanned, even with sequential scans off."""
    import json

    await w.nodes("recordGroups", *({"_key": f"g{n}", "connectorId": APP, "externalGroupId": f"box-{n}"} for n in range(300)))

    async def explain(tx) -> list:
        await tx.execute("SET LOCAL enable_seqscan = off")
        return await tx.fetch("EXPLAIN (FORMAT JSON) " + _statement(name), *args(w.org))

    plan = json.loads((await pg_db.run(explain))[0][0])

    def nodes_of(node: dict) -> list[dict]:
        return [node, *(n for child in node.get("Plans", []) for n in nodes_of(child))]

    steps = nodes_of(plan[0]["Plan"])
    assert any(s.get("Node Type") == "Function Scan" and s.get("Function Name") == "record_groups_by_external" for s in steps), steps
    assert [s for s in steps if s.get("Node Type") == "Seq Scan" and s.get("Relation Name") in ("nodes", "edges")] == []


@pytest.mark.parametrize("call", ["remove_grants_on_records_owned_by", "get_records_owned_by", "get_record_group_grantees"])
async def test_an_owners_grants_and_records_with_no_org_bound_fail(pg_provider, call: str) -> None:
    """A call with no org bound is a bug in its caller: it raises rather than run in no org or in every org."""
    from app.core.org_context import MissingOrgContext

    with pytest.raises(MissingOrgContext):
        await getattr(pg_provider, call)(APP, ["own"])


async def test_people_by_email_with_no_org_bound_fail(pg_provider) -> None:
    from app.core.org_context import MissingOrgContext

    with pytest.raises(MissingOrgContext):
        await pg_provider.get_people_by_emails(["ana@x.test"], "org-1")


async def test_a_suspended_users_grants_leave_the_typed_graph_once_drained_and_a_team_grant_still_admits(w: World, pg_db) -> None:
    """The removal reaches the typed graph through the change capture: until the drain the connector is answered by the walk, and after it
    kg itself denies what the user held alone and still admits what the team grants."""
    await suspended_world(w)
    try:
        assert await flip(pg_db, w.org) == (2, 2)
        access = await w.p.get_knowledge_hub_access_v3("u", w.org)
        assert {"direct", "both"} <= set((await _decide(pg_db, w.org, ["direct", "both"], access)).admit)
        await w.p.remove_user_access_to_connector(APP, "u")
        access = await w.p.get_knowledge_hub_access_v3("u", w.org)
        waiting = await _decide(pg_db, w.org, ["direct", "both"], access)
        assert not waiting.admit and set(waiting.walk) == {"direct", "both"}            # behind the log: the walk answers
        assert await w.allowed("u", "direct", "both") == {"both"}
        await drain_org(pg_db, w.org)
        drained = await _decide(pg_db, w.org, ["direct", "both"], access)
        assert set(drained.admit) == {"both"} and not drained.walk and drained.denied == 1
        assert await w.allowed("u", "direct", "both") == {"both"}
    finally:
        for t in KG_TABLES:
            await _admin(f"DELETE FROM kg.{t} WHERE org_id = $1", w.org)


async def test_the_grants_of_unlinked_users_leave_the_typed_graph_once_drained(w: World, pg_db) -> None:
    """The org gate's cleanup reaches the typed graph through the change capture (the statement trigger on graph.edges logs the deleted
    rows): until the drain the walk answers, and after it kg itself denies what the unlinked user held alone and still admits what a team grants.
    If the delete were not captured, kg would keep admitting the removed grant after the drain."""
    await suspended_world(w)
    try:
        assert await flip(pg_db, w.org) == (2, 2)
        access = await w.p.get_knowledge_hub_access_v3("u", w.org)
        assert {"direct", "both"} <= set((await _decide(pg_db, w.org, ["direct", "both"], access)).admit)
        assert await w.p.remove_unlinked_user_access_to_connector(APP) >= 4
        access = await w.p.get_knowledge_hub_access_v3("u", w.org)
        waiting = await _decide(pg_db, w.org, ["direct", "both"], access)
        assert not waiting.admit and set(waiting.walk) == {"direct", "both"}            # behind the log: the walk answers
        await drain_org(pg_db, w.org)
        drained = await _decide(pg_db, w.org, ["direct", "both"], access)
        assert set(drained.admit) == {"both"} and not drained.walk and drained.denied == 1
        assert await w.allowed("u", "direct", "both") == {"both"}
    finally:
        for t in KG_TABLES:
            await _admin(f"DELETE FROM kg.{t} WHERE org_id = $1", w.org)


async def test_a_record_inherits_its_groups_grants_only_once_the_inherit_edge_is_written(w: World) -> None:
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("r"))
    await w.edge("nodeRelations", ("recordGroups", "g"), ("records", "r"), relationshipType="PARENT_CHILD")
    await grant(w, "u", "recordGroups", "g")
    assert "r" not in await w.allowed("u", "r")
    await w.p.create_inherit_permissions_relation_record_group("r", "g")
    await w.p.create_inherit_permissions_relation_record_group("r", "g")                      # one edge per pair
    assert await w.allowed("u", "r") == {"r"}
    assert await w.allowed("other", "r") == set()
    assert len(await w.p.get_edges_from_node("records/r", "inheritPermissions")) == 1
    other = _org()
    with in_org(other):
        await World(w.p, other).nodes("recordGroups", {"_key": "g2"})
        await w.p.create_inherit_permissions_relation_record_group("r2", "g2")
    assert await w.p.get_edges_from_node("records/r2", "inheritPermissions") == []             # written in the ambient org only


# ---- teams ---------------------------------------------------------------------------------------------------------------------------------

async def team(w: World) -> None:
    await w.nodes("users", {"_key": "boss"}, {"_key": "m1"}, {"_key": "m2"}, {"_key": "outsider"})
    await w.nodes("teams", {"_key": "t1", "name": "T1"}, {"_key": "t2", "name": "T2"})
    await w.nodes("apps", {"_key": "kb", "type": "KB"})
    await w.edge("permission", ("teams", "t1"), ("apps", "kb"), type="TEAM")        # a grant without a role: the member's team role applies
    for u, role in (("boss", "OWNER"), ("m1", "READER"), ("m2", "READER")):
        await grant(w, u, "teams", "t1", role)
    await grant(w, "m1", "teams", "t2", "READER")


async def test_team_roles_change_for_the_listed_members_of_that_team_and_the_team_grant_follows(w: World) -> None:
    await team(w)
    assert await w.p.get_user_kb_permission("kb", "m1") == "READER"
    got = await w.p.batch_update_team_member_roles("t1", [{"userId": "m1", "role": "WRITER"}, {"userId": "nobody", "role": "OWNER"},
                                                         {"userId": "m2", "role": "OWNER"}, {"userId": "m2", "role": "WRITER"}], 99)
    assert {(e["from_id"], e["role"]) for e in got} == {("m1", "WRITER"), ("m2", "WRITER")}
    assert {(e["_from"], e["_to"], e["updatedAtTimestamp"]) for e in got} == {("users/m1", "teams/t1", 99), ("users/m2", "teams/t1", 99)}
    assert await w.p.get_user_kb_permission("kb", "m1") == "WRITER"            # access through the team follows the new role (nothing missing)
    assert await w.p.get_user_kb_permission("kb", "boss") == "WRITER"          # a member left out is as before (a team never makes an owner)
    assert (await w.p.get_team_permissions_and_owner_count("t2", ["m1"]))["permissions"] == {"m1": "READER"}      # another team's edge of the same user is untouched
    assert await w.p.batch_update_team_member_roles("t1", [], 1) == []
    assert await w.p.get_user_kb_permission("kb", "outsider") is None          # a user who is no member is not one after an update naming them
    assert await w.p.batch_update_team_member_roles("t1", [{"userId": "outsider", "role": "OWNER"}], 1) == []
    assert await w.p.get_user_kb_permission("kb", "outsider") is None
    other = _org()
    with in_org(other):
        assert await w.p.batch_update_team_member_roles("t1", [{"userId": "m1", "role": "OWNER"}], 1) == []        # the same ids in another org are nothing
    assert (await w.p.get_team_permissions_and_owner_count("t1", ["m1"]))["permissions"] == {"m1": "WRITER"}


async def test_the_team_the_roles_and_the_owner_count(w: World) -> None:
    await team(w)
    got = await w.p.get_team_permissions_and_owner_count("t1", ["boss", "m1", "outsider"])
    assert got["team"]["name"] == "T1" and got["permissions"] == {"boss": "OWNER", "m1": "READER"} and got["owner_count"] == 1
    assert await w.p.get_team_permissions_and_owner_count("t1", []) == {"team": got["team"], "permissions": {}, "owner_count": 1}
    gone = await w.p.get_team_permissions_and_owner_count("nope", ["boss"])
    assert gone == {"team": None, "permissions": {}, "owner_count": 0}
    with in_org(_org()):
        assert (await w.p.get_team_permissions_and_owner_count("t1", ["boss"]))["team"] is None


async def test_deleting_a_teams_permissions_removes_its_members_access_and_leaves_the_rest(w: World) -> None:
    await team(w)
    await w.nodes("records", rec("r", origin="UPLOAD"))
    await grant(w, "m1", "records", "r")
    assert await w.p.get_user_kb_permission("kb", "m1") == "READER"
    await w.p.delete_all_team_permissions("t1")
    assert await w.p.get_user_kb_permission("kb", "m1") is None               # no access through a team the user left
    assert await w.p.get_user_kb_permission("kb", "boss") is None
    assert (await w.p.get_team_permissions_and_owner_count("t2", ["m1"]))["permissions"] == {"m1": "READER"}      # another team keeps its members
    assert len(await w.p.get_edges_from_node("teams/t1", "permission")) == 1                                       # the team's own grant to the app stays
    assert await w.allowed("u", APP) == {APP}
    await w.p.delete_all_team_permissions("no-such-team")
    assert keys(await w.p.get_users_with_permission_to_node("r", "records")) == {"m1"}   # a user's direct grants are not a team's
    other = _org()
    with in_org(other):
        await w.p.delete_all_team_permissions("t2")
    assert (await w.p.get_team_permissions_and_owner_count("t2", ["m1"]))["permissions"] == {"m1": "READER"}      # another org's call reaches nothing here


# ---- agents --------------------------------------------------------------------------------------------------------------------------------

async def test_an_agent_is_reached_by_the_users_own_grant_else_the_organizations_and_by_nobody_else(w: World) -> None:
    await w.nodes("organizations", {"_key": w.org})
    await w.nodes("agentInstances", {"_key": "a1"}, {"_key": "gone", "isDeleted": True}, {"_key": "a2"}, {"_key": "a3"})
    await grant(w, "other", "agentInstances", "a3", "OWNER", type_="TEAM")
    await grant(w, "u", "agentInstances", "a1", "WRITER")
    await grant(w, w.org, "agentInstances", "a1", "READER", from_coll="organizations", type_="ORG")
    await grant(w, w.org, "agentInstances", "a2", "OWNER", from_coll="organizations", type_="ORG")
    await grant(w, "u", "agentInstances", "gone", "OWNER")
    await grant(w, "other", "agentInstances", "a2", "READER", type_="TEAM")           # a grant of another type is not the user's own
    p = w.p
    own = await p.check_agent_permission("a1", "u", w.org)
    assert own == {"access_type": "INDIVIDUAL", "user_role": "WRITER", "can_edit": True, "can_delete": False, "can_share": False, "can_view": True}
    assert (await p.check_agent_permission("a1", "other", w.org))["access_type"] == "ORG"       # the organization's grant: every user of the org
    org_grant = await p.check_agent_permission("a2", "u", w.org)
    assert org_grant["access_type"] == "ORG" and org_grant["can_delete"] and org_grant["can_share"]
    assert {k: (await p.check_agent_permission("a2", "other", w.org))[k] for k in ("access_type", "user_role")} == {"access_type": "ORG", "user_role": "OWNER"}       # an edge of another type is not the user's own grant
    assert await p.check_agent_permission("a3", "other", w.org) is None                          # only an edge of another type: no access
    assert await p.check_agent_permission("gone", "u", w.org) is None                            # deleted
    assert await p.check_agent_permission("a1", "nobody", w.org) is None                         # an id that names no user of the org gets no organization grant
    assert await p.check_agent_permission("a1", w.org, w.org) is None                            # nor does the organization's own id
    assert await p.check_agent_permission("missing", "u", w.org) is None
    assert await p.check_agent_permission("a1", "u", _org()) is None                             # another org asked of this one
    await w.p.delete_edge("u", "users", "a1", "agentInstances", "permission")
    assert (await p.check_agent_permission("a1", "u", w.org))["user_role"] == "READER"          # the grant taken away: the organization's remains
    await w.p.delete_edge(w.org, "organizations", "a1", "agentInstances", "permission")
    assert await p.check_agent_permission("a1", "u", w.org) is None


async def test_an_agent_check_that_fails_denies_and_answers_again_when_the_store_is_back(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.nodes("agentInstances", {"_key": "a1"})
    await grant(w, "u", "agentInstances", "a1", "OWNER")
    real = w.p._q

    monkeypatch.setattr(w.p, "_q", failing)
    assert await w.p.check_agent_permission("a1", "u", w.org) is None
    monkeypatch.setattr(w.p, "_q", real)
    assert (await w.p.check_agent_permission("a1", "u", w.org))["user_role"] == "OWNER"


# ---- the knowledge hub ---------------------------------------------------------------------------------------------------------------------

async def test_the_apps_a_user_holds_through_a_grant_or_a_team_and_no_other(w: World) -> None:
    await team(w)
    await w.nodes("apps", {"_key": "direct", "type": "KB"}, {"_key": "hidden", "type": "KB", "isHidden": True}, {"_key": "foreign", "type": "KB"},
                  {"_key": "viaTeam", "type": "KB"}, {"_key": "viaOtherTeam", "type": "KB"}, {"_key": "typed", "type": "KB"})
    await w.nodes("apps", {"_key": "foreign", "type": "KB", "orgId": "elsewhere"})
    await grant(w, "m1", "apps", "direct")
    await grant(w, "m1", "apps", "hidden")
    await grant(w, "m1", "apps", "foreign")
    await grant(w, "m1", "apps", "typed", type_="GROUP")                         # a direct edge of another type is not a USER grant
    await w.edge("permission", ("teams", "t1"), ("apps", "viaTeam"), type="TEAM")
    await w.edge("permission", ("teams", "t2"), ("apps", "viaOtherTeam"), type="TEAM")
    await grant(w, "outsider", "teams", "t2", type_="GROUP")                     # an edge of another type is not membership
    await w.edge("permission", ("teams", "t2"), ("apps", "viaTeam"), type="GROUP")      # nor is a team edge of another type a team grant
    got = await w.p.get_user_permission_app_ids("m1", w.org)
    assert sorted(got) == ["direct", "kb", "viaOtherTeam", "viaTeam"]
    assert await w.p.get_user_permission_app_ids("outsider", w.org) == []
    assert await w.p.get_user_permission_app_ids("m1", _org()) == []
    await w.p.delete_team_member_edges("t1", ["m1"])
    assert sorted(await w.p.get_user_permission_app_ids("m1", w.org)) == ["direct", "viaOtherTeam"]        # a removed member loses the team's apps, not their own


async def test_the_gate_and_the_connector_types_come_from_the_apps_a_user_passes_and_widen_when_unreadable(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.nodes("users", {"_key": "u", "userId": "uid-u"}, {"_key": "other", "userId": "uid-other"})
    await w.nodes("apps", {"_key": "slack", "type": "SLACK", "orgId": w.org}, {"_key": "jira", "type": "JIRA", "orgId": w.org})
    await w.nodes("groups", {"_key": "grp"})
    await grant(w, "u", "apps", "slack")
    await w.member("u", "grp")
    await w.edge("permission", ("groups", "grp"), ("apps", "jira"), type="GROUP", role="READER")
    p = w.p
    ctx = await p.get_knowledge_hub_access_context_v2("u", w.org)
    assert set(ctx) == {"grantee_ids", "gated_app_ids"} and {"u", "grp"} <= set(ctx["grantee_ids"]) and {APP, "slack", "jira"} <= set(ctx["gated_app_ids"])
    for who in ("u", "other", "nobody"):          # v2 is the gate part of v3 and cannot drift from it
        v3 = await p.get_knowledge_hub_access_v3(who, w.org)
        assert await p.get_knowledge_hub_access_context_v2(who, w.org) == {"grantee_ids": v3["grantee_ids"], "gated_app_ids": v3["gated_app_ids"]}
    assert await p.get_knowledge_hub_access_context_v2("other", w.org) == {"grantee_ids": ["other"], "gated_app_ids": []}
    assert await p.get_knowledge_hub_access_context_v2("u", _org()) == {"grantee_ids": [], "gated_app_ids": []}
    assert {a["_key"] for a in await p.get_gated_apps("u", w.org)} == {APP, "slack", "jira"}
    assert await p.get_gated_apps("u", _org()) == []
    assert set(await p.get_accessible_connector_types("uid-u", w.org)) == {"CONNECTOR", "SLACK", "JIRA"}
    assert await p.get_accessible_connector_types("uid-other", w.org) == []              # a user who passes no gate
    assert await p.get_accessible_connector_types("uid-nobody", w.org) == []
    await p.delete_edge("groups/grp".split("/")[1], "groups", "jira", "apps", "permission")
    assert set(await p.get_accessible_connector_types("uid-u", w.org)) == {"CONNECTOR", "SLACK"}      # the group's grant taken away
    real = p.get_user_by_user_id

    monkeypatch.setattr(p, "get_user_by_user_id", failing)
    assert await p.get_accessible_connector_types("uid-u", w.org) == []
    monkeypatch.setattr(p, "get_user_by_user_id", real)
    assert set(await p.get_accessible_connector_types("uid-u", w.org)) == {"CONNECTOR", "SLACK"}


async def test_a_node_is_handed_out_with_its_metadata_only_to_a_user_who_may_open_it(w: World) -> None:
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP, "groupName": "Group", "connectorName": "SLACK", "groupType": "SPACE", "orgId": w.org})
    await w.nodes("records", rec("r", orgId=w.org, recordType="FILE", mimeType="text/plain", connectorName="SLACK", indexingStatus="COMPLETED", webUrl="http://x"),
                  rec("dir", orgId=w.org, mimeType="folder"), rec("foreignDoc", orgId="elsewhere"), rec("shut", orgId=w.org, accessRule="RESTRICTED"))
    await w.child(("apps", APP), ("recordGroups", "g"))
    for k in ("r", "dir", "foreignDoc", "shut"):
        await w.child(("recordGroups", "g"), ("records", k))
    p, folders = w.p, ["folder"]
    r = await p.get_knowledge_hub_node_access("r", "u", w.org, folders)
    assert r == {"id": "r", "name": "r", "nodeType": "record", "subType": "FILE", "connector": "SLACK", "webUrl": "http://x", "recordType": "FILE",
                 "indexingStatus": "COMPLETED", "isPlaceholder": False, "userRole": None}
    assert (await p.get_knowledge_hub_node_access("dir", "u", w.org, folders))["nodeType"] == "folder"
    g = await p.get_knowledge_hub_node_access("g", "u", w.org, folders)
    assert (g["nodeType"], g["name"], g["subType"], g["connector"]) == ("recordGroup", "Group", "SPACE", "SLACK")
    assert (await p.get_knowledge_hub_node_access(APP, "u", w.org, folders))["nodeType"] == "app"
    for node, who, org in (("r", "other", w.org), ("r", "u", _org()), ("missing", "u", w.org), ("foreignDoc", "u", w.org), ("shut", "u", w.org)):
        assert await p.get_knowledge_hub_node_access(node, who, org, folders) is None          # missing and refused look the same


async def test_a_node_in_a_collection_carries_the_users_role_and_loses_it_with_the_grant(w: World) -> None:
    await w.nodes("apps", {"_key": "kb1", "type": "KB", "orgId": w.org, "name": "KB"})
    await w.nodes("records", {"_key": "kr", "connectorId": "kb1", "orgId": w.org, "connectorName": "KB", "recordName": "kr", "origin": "UPLOAD"})
    await w.edge("nodeRelations", ("apps", "kb1"), ("records", "kr"), relationshipType="PARENT_CHILD")
    await grant(w, "u", "apps", "kb1", "WRITER")
    got = await w.p.get_knowledge_hub_node_access("kr", "u", w.org, [])
    assert got is not None and got["userRole"] == "WRITER"
    assert await w.p.get_knowledge_hub_node_access("kr", "other", w.org, []) is None
    await w.p.delete_edge("u", "users", "kb1", "apps", "permission")
    assert await w.p.get_knowledge_hub_node_access("kr", "u", w.org, []) is None


async def test_a_node_read_fails_closed_unless_the_check_could_not_answer_and_recovers(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.nodes("records", rec("r", orgId=w.org))
    await w.child(("apps", APP), ("records", "r"))
    real = w.p._q

    monkeypatch.setattr(w.p, "_q", failing)
    with pytest.raises(PermissionVerificationUnavailableError):      # the check never says "nothing" for a graph that could not answer
        await w.p.get_knowledge_hub_node_access("r", "u", w.org, [])
    monkeypatch.setattr(w.p, "_q", real)
    assert (await w.p.get_knowledge_hub_node_access("r", "u", w.org, []))["id"] == "r"


async def test_a_user_the_source_no_longer_lets_in_also_leaves_the_connectors_roles(w: World) -> None:
    """A role membership is the user's own access too: it goes with the rest, and another connector's role stays."""
    await w.nodes("apps", {"_key": OTHER_APP, "type": "CONNECTOR", "isActive": True})
    await w.nodes("roles", {"_key": "r1", "connectorId": APP}, {"_key": "r2", "connectorId": OTHER_APP})
    await w.member("u", "r1", "roles")
    await w.member("u", "r2", "roles")
    assert await w.p.remove_user_access_to_connector(APP, "u") == 1
    assert {e["_to"] for e in await w.p.get_edges_from_node("users/u", "permission") if e["_to"].startswith("roles/")} == {"roles/r2"}
