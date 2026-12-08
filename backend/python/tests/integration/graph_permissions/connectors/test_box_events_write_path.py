"""The event reconciler, written by the real processor into Neo4j and ArangoDB and read by the real access check; Box
is the behaviour tests' fake API. The PostgreSQL case of the new primitive is in
``graph_db/postgres/test_remove_principal_grant.py``.

- A live removal takes the grantee's own grant away when its page is read (``remove_principal_grant``),
  for a user and for a group, and it stands while the item's collaborators cannot be read; a person's grant goes the
  same way when asked.
- A folder moved across owners has what is under it regrouped into the new owner's drive
  with its stored owner (OWNED_BY) rewritten, so the old owner reads nothing, the destination's collaborators read
  everything, and the inactive-account hide step follows the new owner.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.box import events as box_events
from app.connectors.sources.box import governor
from app.sources.client.box import box as box_client

from ..write_path_support import ORG, TS, _seed_app, _suffix
from .test_box_walk_write_path import (  # noqa: F401
    Enterprise,
    FakeBoxApi,
    VirtualClock,
    move_across_owners,
    no_full_sync_retry_owed,
)

pytestmark = pytest.mark.integration


@pytest.fixture
async def box(backend: Any, monkeypatch: pytest.MonkeyPatch) -> Enterprise:  # noqa: ANN401
    """As ``test_box_walk_write_path``'s: the fake Box API mounted, and a Box app seeded in ``backend``."""
    api = FakeBoxApi()
    monkeypatch.setattr(box_client, "HTTPAdapter", lambda **_pool: api)
    clock = VirtualClock()
    monkeypatch.setattr(governor, "default_clock", lambda: clock)
    connector_id = f"box-{_suffix()}"
    await _seed_app(backend, connector_id, name="Box", app_type=Connectors.BOX.value, app_group="Box")
    return Enterprise(backend, api, connector_id, clock)


def collab_event(box: Enterprise, event_type: str, item_id: str, *, user: str | None = None,
                 group: str | None = None, role: str | None = None) -> None:
    """A collaboration event in its live shape."""
    api = box.api
    item = api.items[item_id]
    owner = api.users[item["owner"]]
    source: dict[str, Any] = {f"{item['type']}_id": item_id, f"{item['type']}_name": item["name"],
                              "owned_by": {"type": "user", "id": owner["id"], "login": owner["login"]}}
    if user:
        source.update(user_id=user, user_name=api.users[user]["name"])
    if group:
        source.update(group_id=group, group_name=api.groups[group]["name"])
    details: dict[str, Any] = {"collab_id": "c-1"}
    if role:
        details["role"] = role
    api.add_event(event_type, source, additional_details=details)


def uncollaborate(box: Enterprise, item_id: str, who: str) -> None:
    box.api.collaborations[item_id] = [c for c in box.api.collaborations.get(item_id, []) if c["accessible_by"]["id"] != who]


async def team(box: Enterprise, *names: str) -> None:
    api = box.api
    api.resolves_groups = True
    for name in ("ann", *names):
        await box.account(name)
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_folder("fold-s", "Sub", "u-ann", parent="fold-t")
    api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
    api.add_file("deep", "deep.txt", "u-ann", parent="fold-s")


TREE = ["fold-t", "fold-s", "doc", "deep"]


@pytest.mark.parametrize("grantee", ["user", "group"])
async def test_a_removal_is_applied_when_its_page_is_read_and_holds_while_the_read_fails(box: Enterprise, grantee: str) -> None:
    """J5 (a group's share removed) and its user twin: the collaborators of Team cannot be read after the change, yet
    neither bob nor the group's member cat reads Team or what it holds after one run."""
    await team(box, "bob", "cat")
    box.api.add_group("g-eng", "Engineering", ("u-cat",))
    who, reader = ("u-bob", "bob") if grantee == "user" else ("g-eng", "cat")
    box.api.collaborate("fold-t", who, kind="group" if grantee == "group" else "user")
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads(reader, TREE) == set(TREE)
    uncollaborate(box, "fold-t", who)
    collab_event(box, "COLLABORATION_REMOVE", "fold-t", **({"user": who} if grantee == "user" else {"group": who}))
    box.api.fail("GET", "/2.0/folders/fold-t/collaborations", 503, times=10_000)

    await box.sync(connector)

    assert await box.reads(reader, TREE) == set()
    box.api.faults.clear()
    await box.sync(connector)
    assert await box.differences(["ann", "bob", "cat"], TREE) == {}


async def test_a_role_changed_to_uploader_takes_read_away(box: Enterprise) -> None:
    """J4b: Box logs "Uploader"; after one run bob reads neither Team nor what it holds."""
    await team(box, "bob")
    box.api.collaborate("fold-t", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    for c in box.api.collaborations["fold-t"]:
        c["role"] = "uploader"
    collab_event(box, "COLLABORATION_ROLE_CHANGE", "fold-t", user="u-bob", role="Uploader")

    await box.sync(connector)

    assert await box.reads("bob", TREE) == set() and await box.differences(["ann", "bob"], TREE) == {}


async def test_a_removal_box_does_not_confirm_is_restored_by_the_read(box: Enterprise) -> None:
    """The event names bob, but Box still lists him: the read writes Box's state, so he reads Team again."""
    await team(box, "bob")
    box.api.collaborate("fold-t", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    collab_event(box, "COLLABORATION_REMOVE", "fold-t", user="u-bob")

    await box.sync(connector)

    assert await box.reads("bob", TREE) == set(TREE)


async def test_a_persons_grant_is_removed_by_the_primitive(box: Enterprise) -> None:
    """A collaborator outside the org holds a grant from their person node. The connector leaves their removal to the
    read; the primitive takes a person's grant like any other when asked, and nobody else's."""
    from app.config.constants.arangodb import CollectionNames
    from app.models.entities import Person

    await team(box, "bob")
    box.api.collaborate("doc", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    provider = box.backend.provider
    record_id = await box.record_id("doc")
    person_id = await provider.upsert_person_by_email(Person(email="out@elsewhere.test", org_id=ORG))
    await provider.batch_create_edges([{
        "from_id": person_id, "from_collection": CollectionNames.PEOPLE.value, "to_id": record_id,
        "to_collection": CollectionNames.RECORDS.value, "type": "USER", "role": "READER",
        "createdAtTimestamp": TS, "updatedAtTimestamp": TS,
    }], collection=CollectionNames.PERMISSION.value)

    def holders(edges: list[dict]) -> set[tuple[str, str]]:
        out = set()
        for edge in edges:
            if edge.get("from_collection"):
                out.add((edge["from_collection"], edge["from_id"]))
            else:
                collection, _, key = edge["_from"].partition("/")
                out.add((collection, key))
        return out

    node = f"{CollectionNames.RECORDS.value}/{record_id}"
    before = holders(await provider.get_edges_to_node(node, CollectionNames.PERMISSION.value))
    assert (CollectionNames.PEOPLE.value, person_id) in before

    removed = await connector.data_entities_processor.remove_principal_grant(connector.connector_id, "doc", "PERSON", person_id)

    after = holders(await provider.get_edges_to_node(node, CollectionNames.PERMISSION.value))
    assert removed == 1 and (CollectionNames.PEOPLE.value, person_id) not in after
    # bob's grant stays, held by bob's user or, with the connector's accounts in the graph, by his source account
    assert after == before - {(CollectionNames.PEOPLE.value, person_id)} and after


async def moved_into_dee(box: Enterprise, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    await team(box, "bob", "cat", "dee")
    box.api.collaborate("fold-t", "u-bob")
    box.api.add_folder("fold-d", "Dest", "u-dee")
    box.api.collaborate("fold-d", "u-cat")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-t", "fold-d")
    box.api.add_event("MOVE", {"item_type": "folder", "item_id": "fold-t", "item_name": "Team",
                               "owned_by": {"type": "user", "id": "u-dee", "login": box.api.users["u-dee"]["login"]}})
    monkeypatch.setattr(box_events, "REWRITE_BATCH", 1)
    return connector


async def test_a_folder_moved_across_owners_is_regrouped_with_its_owner(box: Enterprise, monkeypatch: pytest.MonkeyPatch) -> None:
    """On the stores: ann loses the tree, dee and cat (Dest's collaborator) gain it, bob keeps it. Between writes only
    ann over-reads, only what is not rewritten yet, less each time; at the end the stored owner of each record is dee."""
    connector = await moved_into_dee(box, monkeypatch)
    processor = connector.data_entities_processor
    write = processor.on_new_records
    extras: list[dict[str, set[str]]] = []

    async def checked(batch: list, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        out = await write(batch, *args, **kwargs)
        extras.append(await box.extra(["ann", "bob", "cat", "dee"], TREE))
        return out

    monkeypatch.setattr(processor, "on_new_records", checked)

    await box.sync(connector)

    assert await box.differences(["ann", "bob", "cat", "dee"], TREE) == {}
    assert all(set(e) <= {"ann"} for e in extras), extras
    sizes = [len(e.get("ann", ())) for e in extras]
    assert sizes == sorted(sizes, reverse=True) and sizes[-1] == 0, sizes
    owned = {r.get("externalRecordId") or r.get("external_record_id")
             for r in await box.backend.provider.get_records_owned_by(connector.connector_id, [box.members["dee"]])}
    assert set(TREE) <= owned
    assert not set(TREE) & {r.get("externalRecordId") or r.get("external_record_id")
                            for r in await box.backend.provider.get_records_owned_by(connector.connector_id, [box.members["ann"]])}


@pytest.mark.parametrize("who", ["new owner", "old owner"])
async def test_the_hide_step_follows_the_regrouped_owner(box: Enterprise, monkeypatch: pytest.MonkeyPatch, who: str) -> None:
    """The new owner made inactive (content not kept available) hides the moved tree from its collaborators:
    nobody over-reads it. The old owner made inactive instead hides nothing of it: nobody misses it."""
    connector = await moved_into_dee(box, monkeypatch)
    await box.sync(connector)
    box.api.set_status("u-dee" if who == "new owner" else "u-ann", "inactive")

    await box.sync(connector)

    if who == "new owner":
        assert await box.extra(["ann", "bob", "cat"], TREE) == {}
    else:
        assert await box.missing(["bob", "cat", "dee"], TREE) == {}


async def test_a_stale_record_under_a_folder_moved_across_owners_is_not_handed_over(
    box: Enterprise, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the stores (seed 142515): stale.txt left Box with no event, so it is still stored under Sub. The
    move's listing does not return it, so neither dee nor cat reads it; the tree they do read."""
    await team(box, "bob", "cat", "dee")
    box.api.add_file("stale", "stale.txt", "u-ann", parent="fold-s")
    box.api.add_folder("fold-d", "Dest", "u-dee")
    box.api.collaborate("fold-d", "u-cat")
    connector = await box.connector()
    await box.sync(connector)
    box.api.items.pop("stale")
    move_across_owners(box.api, "fold-t", "fold-d")
    box.api.add_event("MOVE", {"item_type": "folder", "item_id": "fold-t", "item_name": "Team",
                               "owned_by": {"type": "user", "id": "u-dee", "login": box.api.users["u-dee"]["login"]}})

    await box.sync(connector)

    assert await box.reads("dee", ["stale"]) == set() and await box.reads("cat", ["stale"]) == set()
    assert await box.differences(["bob", "cat", "dee"], TREE) == {}


async def test_a_shared_item_stored_without_the_folders_between_is_reached(box: Enterprise) -> None:
    """On the stores (seed 141885): zed (no PipesHub user) owns Top > Mid > x.txt, shared with bob alone.
    Top moves into dee's Dest: dee and cat read Top, Mid, x.txt and y.txt after one run."""
    await team(box, "bob", "cat", "dee")
    await box.account("zed", member=False)
    box.api.add_folder("fold-d", "Dest", "u-dee")
    box.api.collaborate("fold-d", "u-cat")
    box.api.add_folder("fold-top", "Top", "u-zed")
    box.api.add_folder("fold-mid", "Mid", "u-zed", parent="fold-top")
    box.api.add_file("x", "x.txt", "u-zed", parent="fold-mid")
    box.api.collaborate("x", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    box.api.add_file("y", "y.txt", "u-zed", parent="fold-top")
    box.api.add_event("UPLOAD", {"item_type": "file", "item_id": "y", "item_name": "y.txt",
                                 "owned_by": {"type": "user", "id": "u-zed", "login": box.api.users["u-zed"]["login"]}})
    await box.sync(connector)
    # The fakes leave Mid unstored here (the regression, ``test_box_reconciler_behaviour.py``); the real write path
    # stores x.txt's folders, so on the stores this checks the outcome of the move's listing.
    assert await box.record_id("x") is not None
    move_across_owners(box.api, "fold-top", "fold-d")
    box.api.add_event("MOVE", {"item_type": "folder", "item_id": "fold-top", "item_name": "Top",
                               "owned_by": {"type": "user", "id": "u-dee", "login": box.api.users["u-dee"]["login"]}})

    await box.sync(connector)

    moved = ["fold-top", "fold-mid", "x", "y"]
    assert await box.reads("dee", moved) == set(moved) and await box.reads("cat", moved) == set(moved)
    assert await box.differences(["bob", "cat", "dee"], moved) == {}


@pytest.mark.parametrize("after_folder", [False, True], ids=["in the bottom-up pass", "after the folder is written"])
async def test_a_regroup_write_that_fails_partway_leaves_each_record_with_one_owner_and_the_retry_finishes_it(
    box: Enterprise, monkeypatch: pytest.MonkeyPatch, after_folder: bool,
) -> None:
    """The regroup's writes go one record a batch; one fails part way. Every stored record of the tree is then read by
    exactly one of ann and dee (never by neither, never by both); the change stays pending; the retry ends where an
    uninterrupted run ends, and a second retry changes nothing."""
    connector = await moved_into_dee(box, monkeypatch)
    box.api.add_file("new-1", "new.txt", "u-dee", parent="fold-s")
    processor = connector.data_entities_processor
    write = processor.on_new_records
    state = {"calls": 0, "folder": False, "failed": False}

    async def failing(batch: list, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        state["calls"] += 1
        due = state["folder"] if after_folder else state["calls"] == 2
        if due and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("database unavailable")
        out = await write(batch, *args, **kwargs)
        state["folder"] = state["folder"] or any(r.external_record_id == "fold-t" for r, _ in batch)
        return out

    monkeypatch.setattr(processor, "on_new_records", failing)
    await box.sync(connector)
    monkeypatch.setattr(processor, "on_new_records", write)

    assert state["failed"]
    for item_id in TREE:
        readers = {n for n in ("ann", "dee") if await box.reads(n, [item_id])}
        assert len(readers) == 1, (item_id, readers)

    await box.sync(connector)
    everything = [*TREE, "new-1"]
    assert await box.differences(["ann", "bob", "cat", "dee"], everything) == {}
    settled = {e: (r.external_record_group_id, r.parent_external_record_id)
               for e in everything if (r := await box.backend.provider.get_record_by_external_id(connector.connector_id, e))}
    box.api.add_event("MOVE", {"item_type": "folder", "item_id": "fold-t", "item_name": "Team",
                               "owned_by": {"type": "user", "id": "u-dee", "login": box.api.users["u-dee"]["login"]}})
    await box.sync(connector)
    again = {e: (r.external_record_group_id, r.parent_external_record_id)
             for e in everything if (r := await box.backend.provider.get_record_by_external_id(connector.connector_id, e))}
    assert again == settled and await box.differences(["ann", "bob", "cat", "dee"], everything) == {}


async def test_the_repair_marker_survives_the_platform_full_syncs_prep(box: Enterprise) -> None:
    """``walk_engine`` is stored with ``keepOnFullSync`` (as ``sweep_asks`` is): the real prep keeps it, so the run after a
    platform full sync does not walk again for the repair."""
    await team(box, "bob")
    connector = await box.connector()
    await box.sync(connector)

    await box.backend.provider.delete_sync_points_by_connector_id(connector_id=connector.connector_id)

    assert await connector._walk_state.repair_done() is True
