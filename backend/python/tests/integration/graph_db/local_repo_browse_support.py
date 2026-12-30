"""One world and its assertions for the local repository browse migration, shared by the real-backend suites (Neo4j, ArangoDB, PostgreSQL).

A repository connector whose repository group still lists beside the root group (written before the sync marked it as carrying access
only), with a code file that has no folder above it, one that has, a deleted one, a nested repository, and a group of another connector
whose id ends the same way.
"""
from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.migrations.local_repo_browse_migration import migrate_org

CONN = "rb-conn"
ROOT, REPO, NESTED, OTHER = "rb-root", "rb-repo", "rb-nested-repo", "rb-other"
TOP, UNDER, GONE, NESTED_TOP, OTHER_TOP = "rb-top", "rb-under", "rb-gone", "rb-nested-top", "rb-other-top"
RECORDS, GROUPS, APPS = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value
HIERARCHY, MEMBER = CollectionNames.NODE_RELATIONS.value, CollectionNames.BELONGS_TO.value


def group(key: str, external: str, connector_name: str = Connectors.LOCAL_REPO.value) -> dict[str, Any]:
    return {"_key": key, "groupName": key, "connectorId": CONN, "connectorName": connector_name, "externalGroupId": external,
            "groupType": "DRIVE", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "accessRule": "OPEN", "isInternal": False,
            "hideChildren": False}


def record(key: str, group_key: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"_key": key, "recordName": key, "externalRecordId": f"ext-{key}", "recordType": "CODE_FILE", "origin": "CONNECTOR",
            "connectorId": CONN, "connectorName": Connectors.LOCAL_REPO.value, "recordGroupId": group_key, "indexingStatus": "COMPLETED",
            "version": 0, "virtualRecordId": f"vr-{key}", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "isDeleted": False, "isPlaceholder": False, "isInternal": False,
            "accessRule": "OPEN", **extra}


async def purge(provider: Any) -> None:  # noqa: ANN401
    """The world's nodes and their edges, so a run starts from nothing whatever an earlier one left."""
    await provider.delete_nodes_and_edges([TOP, UNDER, GONE, NESTED_TOP, OTHER_TOP], RECORDS)
    await provider.delete_nodes_and_edges([ROOT, REPO, NESTED, OTHER], GROUPS)
    await provider.delete_nodes_and_edges([CONN], APPS)


async def seed(provider: Any, org: str) -> None:  # noqa: ANN401
    await purge(provider)
    def in_org(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**d, "orgId": org} for d in docs]

    await provider.batch_upsert_nodes(in_org([{
        "_key": CONN, "name": "Repositories", "type": Connectors.LOCAL_REPO.value, "appGroup": "Local", "scope": "team", "isActive": True,
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1}]), APPS)
    await provider.batch_upsert_nodes(in_org([
        group(ROOT, "folder:c1"), group(REPO, "folder:c1:.-code-repository"), group(NESTED, "folder:c1:sub-code-repository"),
        group(OTHER, "gh:7-code-repository", Connectors.GITHUB.value),
    ]), GROUPS)
    await provider.batch_upsert_nodes(in_org([
        record(TOP, REPO), record(UNDER, REPO, externalParentId="folder-x"), record(GONE, REPO, isDeleted=True),
        record(NESTED_TOP, NESTED), record(OTHER_TOP, OTHER),
    ]), RECORDS)
    # what a sync before the change wrote: each file belongs to its repository group and hangs off it
    edges = [(r, g) for r, g in ((TOP, REPO), (UNDER, REPO), (NESTED_TOP, NESTED), (OTHER_TOP, OTHER))]
    await provider.batch_create_edges(
        [{"from_collection": RECORDS, "from_id": r, "to_collection": GROUPS, "to_id": g} for r, g in edges], MEMBER)
    await provider.batch_create_edges(
        [{"from_collection": GROUPS, "from_id": g, "to_collection": RECORDS, "to_id": r, "relationshipType": "PARENT_CHILD"} for r, g in edges],
        HIERARCHY)


async def _groups_of(provider: Any, record_key: str) -> set[str]:  # noqa: ANN401
    edges = await provider.get_edges_to_node(f"{GROUPS}/{ROOT}", MEMBER, raise_on_error=True)
    return {record_key} if any(record_key in str(e) for e in edges) else set()


async def hangs_off_root(provider: Any, record_key: str) -> tuple[bool, bool]:  # noqa: ANN401
    """(a member of the root group, listed under it) for one record."""
    members = await provider.get_edges_to_node(f"{GROUPS}/{ROOT}", MEMBER, raise_on_error=True)
    children = await provider.get_edges_from_node(f"{GROUPS}/{ROOT}", HIERARCHY, raise_on_error=True)
    return (any(record_key in str(e) for e in members), any(record_key in str(e) for e in children))


async def flag_of(provider: Any, key: str) -> bool:  # noqa: ANN401
    return bool((await provider.get_document(key, GROUPS) or {}).get("accessOnly"))


class Published:
    """The membership refreshes the migration asked for, in the order it asked."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.fail = False

    async def __call__(self, events: list[dict[str, Any]]) -> None:
        if self.fail:
            raise RuntimeError("broker down")
        self.events += events

    def vrids(self) -> list[str]:
        return sorted(e["payload"]["virtualRecordId"] for e in self.events)


async def assert_migration(provider: Any, org: str, logger: Any, *, synced_first: bool = False, **kwargs: Any) -> None:  # noqa: ANN401
    """Run the org's migration twice and check what it wrote, what it published and what it left.

    ``synced_first``: a sync of today's connector has already flagged the repository groups (it does so at its start) and left the
    unchanged files as they were, so the groups are flagged and the top-level files are listed nowhere. The migration must list them anyway."""
    if synced_first:
        async with GraphDataStore(logger, provider).transaction() as tx:
            await tx.batch_update_nodes([{"id": REPO, "accessOnly": True}, {"id": NESTED, "accessOnly": True}], GROUPS)
    assert await hangs_off_root(provider, TOP) == (False, False)
    assert [await flag_of(provider, g) for g in (REPO, NESTED)] == [synced_first, synced_first]
    published = Published()
    published.fail = True
    with pytest.raises(RuntimeError):
        await migrate_org(provider, org, logger, publish=published, **kwargs)
    # a refresh that could not be published stops the run before the group is flagged: nothing is lost, the next run finds it again
    assert [await flag_of(provider, g) for g in (REPO, NESTED)] == [synced_first, synced_first]
    published.fail = False

    assert await flag_of(provider, OTHER) is False

    first = await migrate_org(provider, org, logger, publish=published, **kwargs)

    assert first == {"groups": 2, "listed": 2}
    # both repository groups are no browse row now; the other connector's group is as it was
    assert [await flag_of(provider, g) for g in (REPO, NESTED, OTHER, ROOT)] == [True, True, False, False]
    # a file with no folder above it is listed under the root group (the nested repository's too: its root group is the same)
    assert await hangs_off_root(provider, TOP) == (True, True)
    assert await hangs_off_root(provider, NESTED_TOP) == (True, True)
    # one that has a folder, one deleted, and one of another connector's group are not touched
    for key in (UNDER, GONE, OTHER_TOP):
        assert await hangs_off_root(provider, key) == (False, False), key
    # each listed file has its vector membership refreshed (the event the sync path consumes), and only those
    assert published.vrids() == [f"vr-{NESTED_TOP}", f"vr-{TOP}"]
    assert {e["eventType"] for e in published.events} == {"syncVectorMembership"}
    assert {e["payload"]["orgId"] for e in published.events} == {org}
    # no record was rewritten
    assert (await provider.get_document(TOP, RECORDS)).get("indexingStatus") == "COMPLETED"

    # a second run (the next start after a step that did not finish) changes no edge: one membership and one hierarchy edge each
    again = await migrate_org(provider, org, logger, publish=published, **kwargs)
    assert again == first
    members = await provider.get_edges_to_node(f"{GROUPS}/{ROOT}", MEMBER, raise_on_error=True)
    children = await provider.get_edges_from_node(f"{GROUPS}/{ROOT}", HIERARCHY, raise_on_error=True)
    for key in (TOP, NESTED_TOP):
        assert [sum(key in str(e) for e in edges) for edges in (members, children)] == [1, 1], key
    assert await hangs_off_root(provider, TOP) == (True, True)
