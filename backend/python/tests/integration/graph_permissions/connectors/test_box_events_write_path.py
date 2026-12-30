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
    BoxWorld,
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


# ---- An item moved into the folder of an owner the app cannot act as ----------------------------------------------

MOVERS = ["ann", "bob", "cat", "dee", "erin", "frank"]
MOVED = ["fold-q", "file-r", "file-top", "fold-sub", "file-s1", "fold-deep", "file-s2", "fold-board", "fold-contracts"]


def moved_event(api: FakeBoxApi, item_id: str, by: str) -> None:
    """The MOVE Box logs: the moved item only, owned by its owner after the move, with the folder it is now in."""
    item = api.items[item_id]
    owner = api.users[item["owner"]]
    api.add_event(
        "MOVE",
        {"item_type": item["type"], "item_id": item_id, "item_name": item["name"],
         "owned_by": {"type": "user", "id": owner["id"], "login": owner["login"]},
         "parent": {"type": "folder", "id": item["parent"] or "0"}},
        created_by={"type": "user", "id": by, "login": api.users[by]["login"]},
    )


async def inactive_owners_world(box: BoxWorld, *, keep: bool, active: bool = False) -> None:
    """ann's Q4 (bob and erin read it) holds report.pdf and Drafts (a.txt, Old > b.txt), and plan.pdf sits at her root;
    dee's Board (cat edits it) holds Contracts. dee is inactive, with his content kept available or not (``active``: not
    yet, the caller makes him inactive after the full sync)."""
    api = box.api
    for name in MOVERS:
        await box.account(name)
    if not active:
        api.set_status("u-dee", "inactive", keep_available=keep)
    api.add_folder("fold-q", "Q4", "u-ann")
    api.collaborate("fold-q", "u-bob")
    api.collaborate("fold-q", "u-erin")
    api.add_file("file-r", "report.pdf", "u-ann", parent="fold-q")
    api.add_file("file-top", "plan.pdf", "u-ann")
    api.add_folder("fold-sub", "Drafts", "u-ann", parent="fold-q")
    api.add_file("file-s1", "a.txt", "u-ann", parent="fold-sub")
    api.add_folder("fold-deep", "Old", "u-ann", parent="fold-sub")
    api.add_file("file-s2", "b.txt", "u-ann", parent="fold-deep")
    api.add_folder("fold-board", "Board", "u-dee")
    api.add_folder("fold-contracts", "Contracts", "u-dee", parent="fold-board")
    api.collaborate("fold-board", "u-cat", role="editor")


@pytest.mark.parametrize("keep", [True, False], ids=["kept", "hidden"])
async def test_a_file_moved_from_its_owners_root_into_an_inactive_owners_folder_leaves_her_drive(
    box: BoxWorld, keep: bool,
) -> None:
    """plan.pdf, at ann's root, has its access from her drive. Moved into dee's Contracts, ann reads it no more in Box,
    and nobody the run can act as reads it: it is stored out of her drive, and nobody reads it through that drive. With
    dee's content kept, cat's walk stored Contracts, and plan.pdf is stored under it, where its move put it."""
    await inactive_owners_world(box, keep=keep)
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("ann", ["file-top"]) == {"file-top"}
    move_across_owners(box.api, "file-top", "fold-contracts")
    moved_event(box.api, "file-top", "u-ann")

    await box.sync(connector)

    assert await box.extra(MOVERS, MOVED) == {}
    record = await box.backend.provider.get_record_by_external_id(box.connector_id, "file-top")
    assert record is not None and record.parent_external_record_id == ("fold-contracts" if keep else None)


async def test_a_kept_file_read_by_its_own_collaborator_keeps_no_old_access(box: BoxWorld) -> None:
    """bob collaborates on report.pdf itself. Moved into dee's kept Contracts, Box shows it to bob and cat only; the run
    writes it from bob's read, and a complete full sync gives it to cat."""
    await inactive_owners_world(box, keep=True)
    box.api.collaborate("file-r", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("erin", ["file-r"]) == {"file-r"}
    move_across_owners(box.api, "file-r", "fold-contracts")
    moved_event(box.api, "file-r", "u-ann")

    await box.sync(connector)

    assert await box.extra(MOVERS, MOVED) == {}
    assert await box.reads("bob", ["file-r"]) == {"file-r"}
    await box.complete_full_sync(connector)
    assert await box.differences(MOVERS, MOVED) == {}


@pytest.mark.parametrize("keep", [True, False], ids=["kept", "hidden"])
async def test_a_folder_moved_into_an_inactive_owners_tree_keeps_a_child_for_its_own_collaborator_only_if_kept(
    box: BoxWorld, keep: bool,
) -> None:
    """frank collaborates on a.txt alone, inside Drafts. Drafts moves into dee's Board: with dee's content kept, Box still
    shows a.txt to frank; hidden, to nobody. Nobody else reads anything of Drafts through Q4 or ann's drive."""
    await inactive_owners_world(box, keep=keep)
    box.api.collaborate("file-s1", "u-frank")
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("frank", ["file-s1"]) == {"file-s1"}
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")

    await box.sync(connector)

    assert await box.extra(MOVERS, MOVED) == {}
    assert await box.reads("frank", ["file-s1"]) == ({"file-s1"} if keep else set())
    for external_id in ("fold-sub", "file-s1", "fold-deep", "file-s2"):
        assert await box.backend.provider.get_record_by_external_id(box.connector_id, external_id) is not None


async def test_a_folder_moved_into_the_stored_drive_of_an_owner_made_inactive_takes_what_is_under_it_along(
    box: BoxWorld,
) -> None:
    """dee is active at the full sync, so his drive is stored; then he is made inactive, his content kept. Drafts moves
    into his Board: what is stored under it goes to his drive with it, and ann, bob and erin read none of it."""
    await inactive_owners_world(box, keep=True, active=True)
    box.api.collaborate("file-s1", "u-frank")
    connector = await box.connector()
    await box.sync(connector)
    box.api.set_status("u-dee", "inactive", keep_available=True)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")

    await box.sync(connector)

    assert await box.extra(MOVERS, MOVED) == {}
    assert await box.reads("frank", ["file-s1"]) == {"file-s1"}


async def test_a_child_of_a_folder_moved_into_a_kept_owners_tree_is_hidden_with_the_rest_of_his_content(
    box: BoxWorld,
) -> None:
    """frank collaborates on a.txt alone. Drafts moves into dee's Board while his content is kept available, and nobody the
    run can act as reads it, so frank keeps a.txt. Then dee's content is no longer kept available (Box logs no event):
    Box shows a.txt to nobody, and the next run takes it from frank with the rest of dee's content."""
    await inactive_owners_world(box, keep=True)
    box.api.collaborate("file-s1", "u-frank")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    await box.sync(connector)
    assert await box.reads("frank", ["file-s1"]) == {"file-s1"}

    box.api.set_status("u-dee", "inactive", keep_available=False)
    await box.sync(connector)

    assert await box.extra(MOVERS, MOVED) == {}


async def test_a_hidden_detach_whose_grant_strip_fails_is_finished_by_a_later_run(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dee's content is hidden. Drafts moves into his Board, and the graph refuses the strip of its grants once: Box shows
    a.txt to nobody, so a later run still takes it from frank."""
    await inactive_owners_world(box, keep=False)
    box.api.collaborate("file-s1", "u-frank")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    processor = connector.data_entities_processor
    real, target, refused = processor.remove_grants_from_records, await box.record_id("fold-sub"), []

    async def refuse_once(record_ids: list[str], connector_id: str) -> int:
        if target in record_ids and not refused:
            refused.append(target)
            raise RuntimeError("store unavailable")
        return await real(record_ids, connector_id)

    monkeypatch.setattr(processor, "remove_grants_from_records", refuse_once)
    await box.sync(connector)
    assert refused
    await box.sync(connector)

    assert await box.extra(MOVERS, MOVED) == {}


async def test_a_folder_detach_cut_short_after_its_own_write_leaves_nothing_under_it_to_the_old_owner(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dee's drive is stored (active at the full sync), then he is made inactive, his content kept. Drafts moves into his
    Board, and the graph refuses the first write of its children after Drafts itself is written: a later run sees Drafts
    in dee's drive and does not detach it again, so nothing under it may be left in ann's drive."""
    await inactive_owners_world(box, keep=True, active=True)
    connector = await box.connector()
    await box.sync(connector)
    box.api.set_status("u-dee", "inactive", keep_available=True)
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    processor = connector.data_entities_processor
    real, state = processor.on_new_records, {"folder": False, "refused": False}

    async def refuse_after_the_folder(batch: list[Any], *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if state["folder"] and not state["refused"] and {r.external_record_id for r, _ in batch} & {"file-s1", "fold-deep"}:
            state["refused"] = True
            raise RuntimeError("store unavailable")
        await real(batch, *args, **kwargs)
        state["folder"] = state["folder"] or any(
            r.external_record_id == "fold-sub" and r.external_record_group_id == "u-dee" for r, _ in batch)

    monkeypatch.setattr(processor, "on_new_records", refuse_after_the_folder)
    await box.sync(connector)
    assert state["refused"]
    monkeypatch.setattr(processor, "on_new_records", real)
    await box.sync(connector)

    assert await box.extra(MOVERS, MOVED) == {}


async def test_a_hidden_detach_cut_short_after_its_own_write_leaves_no_grant_that_run(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dee's content is hidden. Drafts moves into his Board (frank collaborates on a.txt in it), and the graph refuses
    the first write of its children after Drafts itself is written. Box shows Drafts to nobody: its grants go before any
    write, so at the end of that run nobody reads any of it, not only after the next run."""
    await inactive_owners_world(box, keep=False)
    box.api.collaborate("file-s1", "u-frank")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    processor = connector.data_entities_processor
    real, state = processor.on_new_records, {"folder": False, "refused": False}

    async def refuse_after_the_folder(batch: list[Any], *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if state["folder"] and not state["refused"] and {r.external_record_id for r, _ in batch} & {"file-s1", "fold-deep"}:
            state["refused"] = True
            raise RuntimeError("store unavailable")
        await real(batch, *args, **kwargs)
        state["folder"] = state["folder"] or any(
            r.external_record_id == "fold-sub" and r.external_record_group_id == "u-dee" for r, _ in batch)

    monkeypatch.setattr(processor, "on_new_records", refuse_after_the_folder)
    await box.sync(connector)
    assert state["refused"]
    assert await box.extra(MOVERS, MOVED) == {}

    monkeypatch.setattr(processor, "on_new_records", real)
    await box.sync(connector)
    assert await box.extra(MOVERS, MOVED) == {}


async def test_a_folder_hidden_by_its_move_comes_back_whole_when_its_owner_returns(box: BoxWorld) -> None:
    """Drafts is moved into hidden dee's Board, out of Q4, and its grants are taken. dee is made active again: cat reads
    all of Drafts through Board, and frank reads a.txt again, each as the same record."""
    await inactive_owners_world(box, keep=False)
    box.api.collaborate("file-s1", "u-frank")
    connector = await box.connector()
    await box.sync(connector)
    ids = await box.record_ids(["fold-sub", "file-s1", "fold-deep", "file-s2"])
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    assert await box.extra(MOVERS, MOVED) == {}
    drafts = await box.backend.provider.get_record_by_external_id(box.connector_id, "fold-sub")
    assert drafts is not None and drafts.parent_external_record_id is None

    box.api.set_status("u-dee", "active")
    user = box.api.users["u-dee"]
    box.api.add_event("EDIT_USER", {"type": "user", "id": "u-dee", "login": user["login"], "name": user["name"]})
    await box.sync(connector)
    await box.sync(connector)

    assert await box.record_ids(["fold-sub", "file-s1", "fold-deep", "file-s2"]) == ids
    assert await box.differences(MOVERS, MOVED) == {}


async def test_a_folder_moved_back_out_of_a_hidden_owners_folder_gives_a_childs_own_collaborator_back(
    box: BoxWorld,
) -> None:
    """Drafts is moved into hidden dee's Board, and frank's grant on a.txt is taken with the rest. ann moves Drafts back
    into Q4: in Box bob and erin read all of Drafts again, and frank a.txt."""
    await inactive_owners_world(box, keep=False)
    box.api.collaborate("file-s1", "u-frank")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    assert await box.reads("frank", ["file-s1"]) == set()
    move_across_owners(box.api, "fold-sub", "fold-q")
    moved_event(box.api, "fold-sub", "u-ann")

    await box.sync(connector)

    assert await box.differences(MOVERS, MOVED) == {}


@pytest.mark.parametrize("came,then", [("COPY", "a file is moved into it"), ("UPLOAD", "a share in it is taken away")], ids=["a copy", "handed over"])
async def test_a_folder_that_comes_with_all_that_is_in_it_arrives_whole_whatever_is_read_first(box: BoxWorld, came: str, then: str) -> None:
    """Whole is copied into ann's Team, which bob reads, or comes to the top of her files, handed over by an admin. cat has a share on a file in
    it. Box logs one event for all of it. What may take access away is read before that, and stores Whole alone."""
    await team(box, "bob", "cat")
    api = box.api
    api.collaborate("fold-t", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    for folder, parent in (("whole", "fold-t" if came == "COPY" else "0"), ("w-in", "whole")):
        api.add_folder(folder, folder, "u-ann", parent=parent)
    api.add_file("w-1", "one.txt", "u-ann", parent="whole")
    api.add_file("w-2", "two.txt", "u-ann", parent="w-in")
    api.collaborate("w-1", "u-cat")
    owner = {"type": "user", "id": "u-ann", "login": api.users["u-ann"]["login"]}
    api.add_event(came, {"item_type": "folder", "item_id": "whole", "item_name": "whole", "owned_by": owner,
                         "parent": {"type": "folder", "id": api.items["whole"]["parent"]}}, created_by=owner)
    if then == "a file is moved into it":
        api.items["doc"]["parent"] = "whole"
        moved_event(api, "doc", "u-ann")
    else:
        collab_event(box, "COLLABORATION_REMOVE", "w-2", user="u-bob")

    await box.sync(connector)

    assert await box.differences(["ann", "bob", "cat"], [*TREE, "whole", "w-in", "w-1", "w-2"]) == {}
