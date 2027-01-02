"""``tests/support/trash_store.py`` behaves as a graph store with the trash on, so a connector test built on it can fail."""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EntityOrigin,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.models.entities import AppUser, FileRecord, RecordGroupType, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.conditions import EdgeSpec
from tests.support.trash_store import LIVE, TRASH, VALUES_READ_OUT, TrashWorld

BOB = "bob@example.com"
CAROL = "carol@example.com"


def a_file(external_id: str, *, parent: str | None = None, revision: str = "rev-1", **fields: object) -> FileRecord:
    return FileRecord(
        record_name=f"{external_id}.txt", record_type=RecordType.FILE, external_record_id=external_id,
        external_revision_id=revision, version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE,
        connector_id="conn-1", mime_type=MimeTypes.PLAIN_TEXT.value, is_file=True, extension="txt",
        record_group_type=RecordGroupType.DRIVE, external_record_group_id="drive-1", parent_external_record_id=parent,
        parent_record_type=RecordType.FILE if parent else None, **fields,
    )


def read(email: str) -> Permission:
    return Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER)


async def test_a_deleted_record_stays_stored_with_its_edges() -> None:
    trash = TrashWorld()
    trash.add_user(BOB)
    await trash.processor.on_new_records([(a_file("folder"), []), (a_file("file", parent="folder"), [read(BOB)])])
    row = trash.snapshot("folder")

    await trash.processor.on_records_deleted_cascade([row["_key"]], "conn-1")

    assert [trash.where(x) for x in ("folder", "file")] == [TRASH, TRASH]
    assert trash.readers("file") == {BOB}
    assert trash.inherits_from("file") == {"folder"}
    found = await trash.processor.get_record_by_external_id("conn-1", "file")
    assert found.is_deleted and found.delete_source.value == "CONNECTOR"
    assert await trash.processor.get_records_by_parent("conn-1", "folder") == []      # the listings answer live ones only


async def test_only_a_new_write_of_what_the_connector_deleted_restores_it() -> None:
    trash = TrashWorld()
    await trash.processor.on_new_records([(a_file("file"), [])])
    trash.settle()
    before = trash.snapshot("file")
    await trash.processor.on_record_deleted(before["_key"])

    await trash.processor.on_record_metadata_update(a_file("file"))
    assert trash.where("file") == TRASH      # neither the upsert nor the metadata path clears the mark

    await trash.processor.on_new_records([(a_file("file"), [])])
    assert trash.where("file") == LIVE
    assert (trash.row("file")["_key"], trash.row("file")["version"]) == (before["_key"], before["version"])
    assert trash.indexed_again("file")


async def test_what_a_person_deleted_stays() -> None:
    trash = TrashWorld()
    await trash.processor.on_new_records([(a_file("file"), [])])
    await trash.processor.on_record_deleted(trash.row("file")["_key"])
    trash.deleted_by_user("file")

    await trash.processor.on_new_records([(a_file("file"), [])])

    assert trash.where("file") == TRASH


async def test_a_record_group_keeps_its_grants_until_they_are_written_again() -> None:
    trash = TrashWorld()
    await trash.processor.on_new_records([(a_file("file"), [])])
    drive = await trash.processor.get_record_group_by_external_id("conn-1", "drive-1")
    trash.grant_on_group("drive-1", BOB)

    await trash.processor.on_new_record_groups([(drive, None)])      # its grants could not be read
    assert trash.group_readers("drive-1") == {BOB}

    await trash.processor.on_new_record_groups([(drive, [])])
    assert trash.group_readers("drive-1") == set()


async def test_a_deleted_record_group_is_kept_and_marked_while_its_records_are_in_the_trash() -> None:
    trash = TrashWorld()
    await trash.processor.on_new_records([(a_file("file"), [])])

    assert await trash.processor.on_record_group_deleted("drive-1", "conn-1")

    assert trash.where("file") == TRASH
    groups = trash.graph.collections[CollectionNames.RECORD_GROUPS.value].values()
    assert [(g["externalGroupId"], g["isDeletedAtSource"]) for g in groups] == [("drive-1", True)]


async def test_an_unchanged_live_record_is_not_indexed_again() -> None:
    trash = TrashWorld()
    await trash.processor.on_new_records([(a_file("file"), [])])
    assert trash.indexed_again("file")
    trash.settle()

    await trash.processor.on_new_records([(a_file("file"), [])])

    assert trash.row("file")["indexingStatus"] == ProgressStatus.COMPLETED.value
    assert (trash.written, trash.events) == (["file"], [])


async def test_outside_a_full_sync_a_write_of_a_live_record_adds_grants() -> None:
    trash = TrashWorld()
    for email in (BOB, CAROL):
        trash.add_user(email)
    await trash.processor.on_new_records([(a_file("file"), [read(BOB)])])

    await trash.processor.on_new_records([(a_file("file"), [read(CAROL)])])

    assert trash.readers("file") == {BOB, CAROL}


@pytest.mark.parametrize("keep", [True, False])
async def test_a_link_found_by_an_address_is_deleted_only_when_it_is_not_to_be_kept(keep: bool) -> None:
    trash = TrashWorld()
    from_row = {"from_id": "a", "from_collection": "records", "to_collection": "records", "relationshipType": "LINKED_TO"}
    async with trash.provider.transaction() as tx:
        await tx.batch_create_edges([{**from_row, "to_id": "said"}, {**from_row, "to_id": "found", "matchedBy": "address"}], "nodeRelations")
        gone = await tx.delete_edges_by_relationship_types("a", "records", "nodeRelations", ["LINKED_TO"], keep_address_matched=keep)

    left = [e["_to"] for e in trash.graph.get_edges_from_node("records/a", "nodeRelations")]
    assert (gone, left) == ((1, ["records/found"]) if keep else (2, []))


async def test_which_records_have_an_edge_of_a_kind() -> None:
    trash = TrashWorld()
    trash.add_user(BOB)
    await trash.processor.on_new_records([
        (a_file("folder"), []), (a_file("open", parent="folder"), []),
        (a_file("closed", parent="folder", inherit_permissions=False), [read(BOB)]),
    ])
    ids = {trash.row(name)["_key"]: name for name in ("folder", "open", "closed")}

    async def having(*match: EdgeSpec, ignore: tuple[EdgeSpec, ...] = ()) -> set[str]:
        found = await trash.provider.graph_provider.keys_with_edges("records", [*ids, "unknown"], match=match, ignore=ignore)
        return {ids[key] for key in found}

    assert await having(EdgeSpec("permission", "in")) == {"closed"}
    assert await having(EdgeSpec("permission", "out")) == set()
    assert await having(EdgeSpec("inheritPermissions", "out")) == {"folder", "open"}
    assert await having(EdgeSpec("inheritPermissions", "out", "records")) == {"open"}
    assert await having(EdgeSpec()) == {"folder", "open", "closed"}
    assert await having(EdgeSpec("permission"), EdgeSpec("inheritPermissions"), ignore=(EdgeSpec("permission"),)) == {"folder", "open"}

    async def others(match: EdgeSpec) -> dict[str, list[str]]:
        found = await trash.provider.graph_provider.edge_neighbors("records", [*ids, "unknown"], match=match)
        return {ids[key]: [ids.get(other.partition("/")[2], other) for other in those] for key, those in found.items()}

    assert await others(EdgeSpec("permission", "in")) == {"closed": [f"users/user-{BOB}"]}
    assert await others(EdgeSpec("permission", "out")) == {}
    assert await others(EdgeSpec("inheritPermissions", "any", "records")) == {"folder": ["open"], "open": ["folder"]}


async def test_somebody_a_connector_links_is_active_only_with_an_account() -> None:
    trash = TrashWorld()
    trash.add_user(BOB)
    people = [
        AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="conn-1", source_user_id=email, org_id="org-1", email=email,
                full_name=email)
        for email in (BOB, CAROL)
    ]
    async with trash.provider.transaction() as tx_store:
        await tx_store.batch_upsert_app_users(people, "org-1")

    linked = await trash.processor.get_all_app_users("conn-1")

    assert {person.email: person.is_active for person in linked} == {BOB: True, CAROL: False}


async def test_a_checkpoint_says_when_it_was_written_and_a_none_clears_a_value() -> None:
    trash = TrashWorld()
    async with trash.provider.transaction() as tx_store:
        await tx_store.update_sync_point("key", {"cursor": "a", "left": ["x"]})
        await tx_store.update_sync_point("key", {"left": None})
        point = await tx_store.get_sync_point("key")

    assert point.pop("updatedAtTimestamp") > 1_700_000_000_000
    assert point == {"cursor": "a"}


async def test_what_indexing_read_out_of_a_text_goes_from_the_records_it_is_dropped_for() -> None:
    trash = TrashWorld()
    topics, entities = CollectionNames.BELONGS_TO_TOPIC.value, CollectionNames.ENTITY_RELATIONS.value
    read_out, said = {"origin": EntityOrigin.EXTRACTED.value}, {"origin": EntityOrigin.INFERRED.value}
    for record in ("a", "b"):
        trash.graph.add_edge(topics, {"_from": f"records/{record}", "_to": "topics/pumps"})
        trash.graph.add_edge(entities, {"_from": f"records/{record}", "_to": "people/found", **read_out})
        trash.graph.add_edge(entities, {"_from": f"records/{record}", "_to": "people/owner", **said})
    async with trash.provider.transaction() as tx_store:
        await tx_store.replace_named_entity_values("a", [{"amount": 12}])
        await tx_store.replace_named_entity_values("b", [{"amount": 12}])
        await tx_store.drop_derived_data(["a"])

    left = {(edge["_from"], edge["_to"]) for edge in [*trash.graph.edges[topics], *trash.graph.edges[entities]]}
    assert left == {
        ("records/a", "people/owner"), ("records/b", "topics/pumps"), ("records/b", "people/found"), ("records/b", "people/owner")}
    assert trash.graph.collections[VALUES_READ_OUT] == {"a": [], "b": [{"amount": 12}]}
