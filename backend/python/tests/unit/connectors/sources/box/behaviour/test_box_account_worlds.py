"""Generated Box worlds: accounts are deactivated, kept available, hidden and made active again, join and leave PipesHub,
come back with a fault on one of their stored items that lasts across runs, and Box deletes items with no event. After
every run, an active PipesHub user reads nothing Box does not let them read, outside the windows the connector declares:

- a record whose read keeps failing stays as stored, readable as it was, while the fault lasts: the failing item and what
  the store held under it when the fault began. Box answers the fault for it, so if Box deleted it meanwhile, a platform
  full run's unlink cannot take it until the fault is over;
- a deletion Box made with no event stays readable until a platform full run's unlink has run since: a full sync that
  wrote nothing at all leaves every link in place (the platform's guard), so it does not count;
- what Box moved with no event keeps its stored place, and what is read through it stays readable, until a platform full
  run's unlink has run since the move, or, when a lasting fault covered the move, since the fault ended: the stale
  place an incremental run or a connector full sync leaves a record Box moved.

Neither the fault's window nor the stale place covers a read through a grant on the record itself, unless it is the
failing item: the re-read applies a record's whole own list even where what it inherits is unknown. A second generator brings an owner back with a lasting
fault after Box removed and added shares, toggled company links and moved items while the owner was away, and checks
that no record whose own list Box gave in full keeps a grant Box does not list.

Driven over the behaviour fakes like the other behaviour tests. The default seeds are worlds that once found a defect;
``BOX_WORLD_SEEDS=<first>-<last>`` and ``BOX_RETURN_WORLD_SEEDS=<first>-<last>`` run others.
"""

from __future__ import annotations

import logging
import os
import random
from typing import Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)

from app.config.constants.arangodb import AppStatus
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task

SIGN_IN = {"active", "cannot_delete_edit", "cannot_delete_edit_upload"}
MARKER = f"/services/connectors/{CONNECTOR_ID}/box_owner_edges_complete"
# A deleted record kept from the unlink by a re-read cut short elsewhere (the record that keeps failing a file, a folder,
# and an owner no PipesHub user shares with); a file moved while away into a folder whose read keeps failing, kept at its
# old place; a folder moved while its own read was failing, at its old place after the fault until a platform run; a
# file moved while its own read was failing, read at the move by one whose grant the return gave back; a folder moved
# while the reader of its old place was away, read through that place once it is back.
REGRESSIONS = [92159, 92160, 92221, 92289, 94054, 96093, 99110, 105316]


def seeds() -> list[int]:
    chosen = os.environ.get("BOX_WORLD_SEEDS")
    if not chosen:
        return REGRESSIONS
    first, last = (int(x) for x in chosen.split("-"))
    return list(range(first, last + 1))


# Returns whose re-read kept a grant Box removed while the owner was away (on a record whose own list it read in full);
# a walked owner whose walk writes a moved file under the folder whose list fails.
RETURN_REGRESSIONS = [71046, 71203, 78607]


def return_seeds() -> list[int]:
    chosen = os.environ.get("BOX_RETURN_WORLD_SEEDS")
    if not chosen:
        return RETURN_REGRESSIONS
    first, last = (int(x) for x in chosen.split("-"))
    return list(range(first, last + 1))


def email(user_id: str) -> str:
    return f"{user_id}@worlds.test"


def add(api: FakeBoxApi, db: FakeBoxRecordsDb, user_id: str, status: str = "active", pipeshub: bool = True) -> None:
    api.add_user(user_id, email(user_id), user_id.removeprefix("u-").title(), status=status)
    if pipeshub:
        db.active_emails.add(email(user_id))


def box_reads(api: FakeBoxApi, user_id: str) -> set[str]:
    """What Box lets this account read: nothing once it cannot sign in or is gone; otherwise its own items and every item
    under a collaboration that reaches it, directly or through a group it is in, except an inactive owner's content that
    is not kept available."""
    user = api.users.get(user_id)
    if user is None or user["status"] not in SIGN_IN:
        return set()
    groups = {g for g, members in api.memberships.items() if user_id in members}

    def reaches(node_id: str) -> bool:
        return any(c["accessible_by"]["id"] == user_id or (c["accessible_by"]["type"] == "group" and c["accessible_by"]["id"] in groups)
                   for c in api.collaborations.get(node_id, []))

    def visible(item_id: str) -> bool:
        item = api.items[item_id]
        if item["owner"] != user_id and api._hidden(item):
            return False
        node = item
        while node is not None:
            if node["owner"] == user_id or reaches(node["id"]):
                return True
            node = api.items.get(node["parent"])
        return False

    return {item_id for item_id in api.items if visible(item_id)}


def over(api: FakeBoxApi, db: FakeBoxRecordsDb, users: list[str]) -> dict[str, list[str]]:
    """What each account reads in PipesHub that Box does not let it read; a company link opens a file to everyone in the
    enterprise unless its owner is hidden."""
    company = {item_id for item_id, item in api.items.items() if item.get("shared_link_access") == "company"}
    out = {}
    for user_id in users:
        allowed = box_reads(api, user_id)
        user = api.users.get(user_id)
        if user is not None and user["status"] in SIGN_IN:
            allowed |= {item_id for item_id in company if not api._hidden(api.items[item_id])}
        extra = db.readable(email(user_id)) - allowed
        if extra:
            out[user_id] = sorted(extra)
    return out


def build(rng: random.Random, api: FakeBoxApi, db: FakeBoxRecordsDb) -> list[str]:
    users = [f"u-{c}" for c in "abcdefgh"[: rng.randint(4, 8)]]
    for user_id in users:
        add(api, db, user_id, status=rng.choice(["active"] * 5 + ["cannot_delete_edit"]), pipeshub=rng.random() < 0.85)
    groups = []
    for g in range(rng.randint(0, 2)):
        group_id = f"g-{g}"
        api.add_group(group_id, f"Group {g}", tuple(rng.sample(users, rng.randint(1, min(3, len(users))))))
        groups.append(group_id)
    folders: list[str] = []
    for n in range(rng.randint(3, 9)):
        owner = rng.choice(users)
        own_folders = [f for f in folders if api.items[f]["owner"] == owner]
        parent = rng.choice(own_folders) if own_folders and rng.random() < 0.5 else "0"
        if rng.random() < 0.55:
            item_id = f"f-{n}"
            api.add_folder(item_id, f"F{n}", owner, parent=parent)
            folders.append(item_id)
        else:
            item_id = f"x-{n}"
            api.add_file(item_id, f"x{n}.txt", owner, parent=parent, shared_link_access="company" if rng.random() < 0.1 else None)
        for _ in range(rng.choice([0, 0, 1, 1, 2])):
            if groups and rng.random() < 0.3:
                api.collaborate(item_id, rng.choice(groups), role=rng.choice(["viewer", "editor"]), kind="group")
            else:
                other = rng.choice([u for u in users if u != owner])
                api.collaborate(item_id, other, role=rng.choice(["viewer", "editor"]))
    return users


def arm_deactivation(api: FakeBoxApi, user_id: str, folder: str) -> None:
    """The account is deactivated (not kept available) just before Box answers its listing of this folder."""
    original = type(api).send.__get__(api)

    def send(request: Any, **kw: Any) -> Any:  # noqa: ANN401
        if request.headers.get("As-User") == user_id and request.url.split("?")[0].endswith(f"/2.0/folders/{folder}/items"):
            api.users[user_id]["status"] = "inactive"
            api.users[user_id]["is_collaborated_content_available_when_owner_inactive"] = False
        return original(request, **kw)

    api.send = send


def disarm(api: FakeBoxApi) -> None:
    api.__dict__.pop("send", None)


def replacing_writes(db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write of a record whose collaborators were read in full replaces its grants, as the processor's does."""
    original = db.on_new_records

    async def on_new_records(records_with_permissions: list[tuple[Any, list[Any]]]) -> None:
        if not any(rec.external_record_id in db.fail_write_for for rec, _ in records_with_permissions):
            for record, _ in records_with_permissions:
                if getattr(record, "rewrite_permissions", False):
                    db.permissions[record.external_record_id] = {}
        await original(records_with_permissions)

    monkeypatch.setattr(db, "on_new_records", on_new_records)


def reads_directly(db: FakeBoxRecordsDb, user_id: str, item_id: str) -> bool:
    """Whether a grant on the stored record itself reaches the account: to it, to a group it is in, or the organization."""
    address = email(user_id)
    groups = {g for g, members in db.group_members.items() if address in [m.lower() for m in members]}
    return any((p.entity_type.value == "USER" and (p.email or "").lower() == address)
               or (p.entity_type.value == "GROUP" and p.external_id in groups) or p.entity_type.value == "ORG"
               for p in db.permissions.get(item_id, {}).values())


def readers_of(api: FakeBoxApi, users: list[str], item_id: str) -> set[str]:
    return {u for u in users if u in api.users and item_id in box_reads(api, u)}


def subtree(api: FakeBoxApi, item_id: str) -> set[str]:
    out, todo = {item_id}, [item_id]
    while todo:
        node = todo.pop()
        for child, item in api.items.items():
            if item["parent"] == node and child not in out:
                out.add(child)
                todo.append(child)
    return out


def stored_under(db: FakeBoxRecordsDb, root: str) -> set[str]:
    out, todo = {root}, [root]
    while todo:
        node = todo.pop()
        for ext, record in db.records.items():
            if record.parent_external_record_id == node and ext not in out:
                out.add(ext)
                todo.append(ext)
    return out


async def platform_full_sync(connector: Any, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> bool:  # noqa: ANN401
    """A full sync as the platform runs one: sync points deleted first, then run_sync_task, whose unlink strips the records
    the run did not see. Whether the unlink ran."""
    checkpoints.sync_points.clear()

    async def unlink(connector_id: str, by_collection: dict[str, set[str]], **_: object) -> tuple[int, bool]:
        seen = by_collection.get("records", set())
        gone = [e for e, r in db.records.items() if r.id not in seen]
        for ext in gone:
            db.records.pop(ext)
            db.permissions.pop(ext, None)
        return len(gone), True

    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": CONNECTOR_ID, "status": AppStatus.FULL_SYNCING.value})
    graph.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=unlink)
    await run_sync_task(connector, CONNECTOR_ID, graph, logging.getLogger("test.box.worlds"), start_status=AppStatus.FULL_SYNCING.value)
    return graph.unlink_nodes_missed_by_full_sync.await_count > 0


@pytest.mark.parametrize("seed", seeds())
async def test_a_generated_world_never_lets_anyone_read_what_box_does_not(seed, box_api, db, checkpoints, monkeypatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    replacing_writes(db, monkeypatch)
    rng = random.Random(seed)
    users = build(rng, box_api, db)
    connector = await ready_connector(db, checkpoints)
    connector.notify = AsyncMock()
    box_api.max_page = rng.choice([1000, 3])
    log: list[Any] = []
    await platform_full_sync(connector, checkpoints, db)
    assert over(box_api, db, users) == {}, ("initial full", seed)
    lasting: list[dict[str, Any]] = []                                   # faults that last across steps
    deleted: dict[str, bool] = {}                                        # item -> a complete platform run has run since
    stale: list[dict[str, Any]] = []                                     # moved with no event, not yet unlinked
    n_new = 0

    def at_stale_place(item_id: str) -> bool:
        """Whether the stored record sits, itself or through a folder above it, at the stored place of a record Box moved."""
        pending = {s["item"] for s in stale}
        node = db.records.get(item_id)
        for _ in range(64):
            if node is None:
                return False
            ext = node.external_record_id
            if ext in pending and ext in box_api.items and (node.parent_external_record_id or "0") != (box_api.items[ext]["parent"] or "0"):
                return True
            node = db.records.get(node.parent_external_record_id or "")
        return False

    for step in range(rng.randint(7, 12)):
        for fault in [f for f in lasting if f["until"] <= step]:
            lasting.remove(fault)
        live = [u for u in users if u in box_api.users]
        action = rng.choice(["deactivate", "deactivate", "keep_away", "reactivate", "keep_toggle", "list_fails", "listing_fails",
                             "nothing", "marker_gone", "new_content", "new_then_mid_walk", "pipeshub_leave", "pipeshub_join",
                             "share_removed_unheard", "moved_while_away", "return_with_a_lasting_fault",
                             "return_with_a_lasting_fault", "return_with_a_lasting_fault", "deleted_unheard", "deleted_unheard"])
        detail: Any = None
        full = rng.random() < 0.35
        force_platform = False
        walkable = [u for u in live if box_api.users[u]["status"] != "inactive" and email(u) in db.active_emails]
        away = [u for u in live if box_api.users[u]["status"] == "inactive" and email(u) not in db.app_users
                and box_api.users[u].get("is_collaborated_content_available_when_owner_inactive")]
        withdrawn = [u for u in live if box_api.users[u]["status"] == "inactive" and email(u) not in db.app_users]
        if action == "deactivate" and (cands := [u for u in live if box_api.users[u]["status"] != "inactive"]):
            detail = rng.choice(cands)
            box_api.set_status(detail, "inactive", keep_available=rng.random() < 0.5)
        elif action == "keep_away" and (cands := [u for u in live if box_api.users[u]["status"] != "inactive"]):
            detail = rng.choice(cands)
            box_api.set_status(detail, "inactive", keep_available=True)
        elif action == "keep_toggle" and (cands := [u for u in live if box_api.users[u]["status"] == "inactive"]):
            detail = rng.choice(cands)
            box_api.users[detail]["is_collaborated_content_available_when_owner_inactive"] = \
                not box_api.users[detail]["is_collaborated_content_available_when_owner_inactive"]
        elif action == "reactivate" and (cands := [u for u in live if box_api.users[u]["status"] == "inactive"]):
            detail = rng.choice(cands)
            box_api.set_status(detail, rng.choice(["active", "active", "cannot_delete_edit"]))
        elif action == "share_removed_unheard" and (cands := [
            (u, iid) for u in away for iid, item in box_api.items.items() if item["owner"] == u and box_api.collaborations.get(iid)
        ]):
            owner, iid = rng.choice(cands)
            gone = box_api.collaborations[iid].pop(rng.randrange(len(box_api.collaborations[iid])))
            box_api.set_status(owner, "active")
            detail = (owner, iid, gone["accessible_by"]["id"])
        elif action == "moved_while_away" and (cands := [
            (u, iid) for u in away for iid, item in box_api.items.items() if item["owner"] == u
        ] or [(f["as_user"], iid) for f in lasting for iid, item in box_api.items.items() if item["owner"] == f["as_user"]]):
            owner, iid = rng.choice(cands)
            inside = subtree(box_api, iid)
            targets = ["0", *(f for f, i in box_api.items.items() if i["type"] == "folder" and i["owner"] == owner and f not in inside)]
            target = rng.choice([t for t in targets if t != box_api.items[iid]["parent"]] or targets)
            before = {x: readers_of(box_api, users, x) for x in inside}
            stale.append({"item": iid, "faults": [f for f in lasting if iid in f["tolerated"]]})
            box_api.items[iid]["parent"] = target
            box_api.set_status(owner, "active")
            after = {x: readers_of(box_api, users, x) for x in inside}
            force_platform = any(before[x] - after[x] for x in inside)
            detail = (owner, iid, target, force_platform)
        elif action == "return_with_a_lasting_fault" and (cands := [
            (u, ext) for u in withdrawn for ext in db.records if ext in box_api.items and box_api.items[ext]["owner"] == u
        ]):
            owner, ext = rng.choice(cands)
            if rng.random() < 0.7:
                db.active_emails.discard(email(owner))                   # outside PipesHub: read again, not walked
            box_api.set_status(owner, "active")
            folder = box_api.items[ext]["type"] == "folder"
            path = f"/2.0/folders/{ext}" if folder else rng.choice([f"/2.0/files/{ext}", f"/2.0/files/{ext}/collaborations"])
            under = stored_under(db, ext)
            lasting.append({"path": path, "as_user": owner, "until": step + rng.randint(2, 5), "item": ext,
                            "tolerated": under, "readers": {u: db.readable(email(u)) & under for u in users}})
            detail = (owner, path)
            full = rng.random() < 0.7
        elif action == "deleted_unheard" and (cands := [iid for iid, item in box_api.items.items() if item["type"] == "file"]):
            faulting = {f["as_user"] for f in lasting}
            near = [iid for iid in cands if box_api.items[iid]["owner"] in faulting and iid in db.records]
            detail = rng.choice(near if near and rng.random() < 0.7 else cands)       # often the failing account's own
            box_api.items.pop(detail)
            box_api.collaborations.pop(detail, None)
            deleted[detail] = False
        elif action in ("new_content", "new_then_mid_walk") and walkable and len(live) > 1:
            owner = rng.choice(walkable)
            n_new += 1
            folder_id, file_id, later = f"f-new{n_new}", f"x-new{n_new}", f"f-later{n_new}"
            box_api.add_folder(folder_id, f"New{n_new}", owner)
            box_api.add_file(file_id, f"new{n_new}.txt", owner, parent=folder_id,
                             shared_link_access="company" if rng.random() < 0.15 else None)
            other = rng.choice([u for u in live if u != owner])
            box_api.collaborate(folder_id, other, role=rng.choice(["viewer", "editor"]))
            detail = (owner, folder_id, other)
            if action == "new_then_mid_walk":
                box_api.add_folder(later, f"Later{n_new}", owner)
                arm_deactivation(box_api, owner, later)
                full = True
        elif action == "list_fails":
            box_api.fail("GET", "/2.0/users", 503, times=50, query={"marker": "3"} if box_api.max_page == 3 else None)
        elif action == "listing_fails" and (fs := [i for i in box_api.items if i.startswith("f-")]):
            detail = rng.choice(fs)
            box_api.fail("GET", f"/2.0/folders/{detail}/items", 503, times=50)
        elif action == "marker_gone":
            checkpoints.kv.pop(MARKER, None)
        elif action == "pipeshub_leave" and (cands := [u for u in live if email(u) in db.active_emails]):
            detail = rng.choice(cands)
            db.active_emails.discard(email(detail))
        elif action == "pipeshub_join" and (cands := [u for u in live if email(u) not in db.active_emails]):
            detail = rng.choice(cands)
            db.active_emails.add(email(detail))
        for fault in lasting:
            box_api.fail("GET", fault["path"], 500, times=10**6, as_user=fault["as_user"])
        if force_platform or (full and rng.random() < 0.5):
            unlinked = await platform_full_sync(connector, checkpoints, db)
            kind = "platform"
            if unlinked and connector.full_sync_coverage().complete:
                failing = {f["item"] for f in lasting}
                deleted = {item_id: done or item_id not in failing for item_id, done in deleted.items()}
                stale = [s for s in stale if any(f is g for f in s["faults"] for g in lasting)]
        elif full:
            checkpoints.sync_points.clear()
            await connector.run_sync()
            kind = "full"
        else:
            await connector.run_sync()
            kind = "run"
        box_api.faults.clear()
        disarm(box_api)
        log.append((step, action, detail, kind))
        found = over(box_api, db, users)
        tolerated: dict[str, list[str]] = {}
        for user_id, extra in list(found.items()):
            left = []
            for item_id in extra:
                # Through what it inherits at its stored place only: the re-read applies a whole own list.
                inherited = not reads_directly(db, user_id, item_id)
                kept = any(item_id in f["tolerated"] and item_id in f["readers"].get(user_id, set())
                           and (inherited or item_id == f["item"]) for f in lasting) or (inherited and at_stale_place(item_id))
                unheard = item_id in deleted and not deleted[item_id]
                (tolerated.setdefault(user_id, []) if kept or unheard else left).append(item_id)
            if left:
                found[user_id] = left
            else:
                found.pop(user_id)
        assert found == {}, {"seed": seed, "steps": log, "extra": found, "tolerated": tolerated}


def own_grant_keys(api: FakeBoxApi, db: FakeBoxRecordsDb, item_id: str) -> set[str]:
    """The grants Box lists on the item itself, keyed as ``stored_grant_keys`` keys them."""
    keys = set()
    for c in api.collaborations.get(item_id, []):
        by = c["accessible_by"]
        keys.add(f"GROUP:{by['id']}" if by["type"] == "group" else by["login"].lower())
    if api.items[item_id].get("shared_link_access") == "company":
        keys.add(f"ORG:{db.org_id}")
    return keys


def stored_grant_keys(db: FakeBoxRecordsDb, item_id: str) -> set[str]:
    return {(p.email or "").lower() if p.entity_type.value == "USER" else key for key, p in db.permissions.get(item_id, {}).items()}


@pytest.mark.parametrize("seed", return_seeds())
async def test_a_generated_return_with_a_lasting_fault_keeps_no_grant_box_removed(seed, box_api, db, checkpoints, monkeypatch) -> None:
    """zed's random tree is shared with four accounts (walked, inactive in PipesHub, or outside it) and a group. While zed
    is away, Box removes and adds shares, toggles company links and moves items, with no event; zed comes back, read again
    or walked, with a fault on one item's read or collaborator list for a few runs of any kind. Every run while zed is read
    again: a record of zed's whose own list Box gave in full keeps no grant Box does not list. Every run: an extra read
    was readable at the return or before the away, and not through a grant on the record itself unless it is the failing
    item; or it is through the stored place of a record Box moved; or, for a walked owner, under the failing item, whose
    stored grants its walk keeps. After the fault, an incremental run and a platform full run: nothing extra at all."""
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    replacing_writes(db, monkeypatch)
    rng = random.Random(seed)
    people, zed = ["u-alice", "u-bob", "u-carol", "u-dan"], "u-zed"
    mode = {u: rng.choice(["walked", "walked", "inactive", "outside"]) for u in people}
    for u in people:
        add(box_api, db, u, pipeshub=mode[u] != "outside")
    add(box_api, db, zed)
    box_api.add_group("g-1", "Team", tuple(rng.sample(people, rng.randint(1, 3))))
    folders: list[str] = []
    items: list[str] = []
    for n in range(rng.randint(3, 8)):
        parent = rng.choice(folders) if folders and rng.random() < 0.6 else "0"
        if rng.random() < 0.5:
            box_api.add_folder(f"f-{n}", f"F{n}", zed, parent=parent)
            folders.append(f"f-{n}")
            items.append(f"f-{n}")
        else:
            box_api.add_file(f"x-{n}", f"x{n}.txt", zed, parent=parent, shared_link_access="company" if rng.random() < 0.15 else None)
            items.append(f"x-{n}")
    for item_id in items:
        for _ in range(rng.choice([0, 1, 1, 2])):
            if rng.random() < 0.25:
                box_api.collaborate(item_id, "g-1", kind="group")
            else:
                box_api.collaborate(item_id, rng.choice(people))
    connector = await ready_connector(db, checkpoints)
    connector.notify = AsyncMock()
    box_api.max_page = rng.choice([1000, 3])
    await platform_full_sync(connector, checkpoints, db)
    for u in people:
        if mode[u] == "inactive":
            db.active_emails.discard(email(u))
    users = [*people, zed]
    log: list[Any] = [("mode", mode)]
    assert over(box_api, db, users) == {}, ("initial", seed)
    before_away = {u: db.readable(email(u)) for u in users}
    db.active_emails.discard(email(zed))
    box_api.set_status(zed, "inactive", keep_available=rng.random() < 0.8)
    await connector.run_sync()
    for _ in range(rng.randint(1, 4)):
        what = rng.choice(["unshare", "unshare", "share", "link", "move", "move"])
        target = rng.choice(items)
        if what == "unshare" and box_api.collaborations.get(target):
            gone = box_api.collaborations[target].pop(rng.randrange(len(box_api.collaborations[target])))
            log.append(("unshare", target, gone["accessible_by"]["id"]))
        elif what == "share":
            who = rng.choice([*people, "g-1"])
            box_api.collaborate(target, who, kind="group" if who == "g-1" else "user")
            log.append(("share", target, who))
        elif what == "link" and box_api.items[target]["type"] == "file":
            now = box_api.items[target].get("shared_link_access")
            box_api.items[target]["shared_link_access"] = None if now == "company" else "company"
            log.append(("link", target, box_api.items[target]["shared_link_access"]))
        elif what == "move":
            inside = subtree(box_api, target)
            dest = rng.choice(["0", *(f for f in folders if f not in inside and f != box_api.items[target]["parent"])])
            box_api.items[target]["parent"] = dest
            log.append(("move", target, dest))
    walked_owner = rng.random() < 0.25
    if walked_owner:
        db.active_emails.add(email(zed))
    box_api.set_status(zed, "active")
    fault_item = rng.choice(items)
    kind_of = "folders" if box_api.items[fault_item]["type"] == "folder" else "files"
    path = rng.choice([f"/2.0/{kind_of}/{fault_item}", f"/2.0/{kind_of}/{fault_item}/collaborations"])
    at_return = {u: db.readable(email(u)) for u in users}
    log.append(("return", "walked" if walked_owner else "read again", path))
    frozen = (subtree(box_api, fault_item) | stored_under(db, fault_item)) if walked_owner else set()

    def check(stage: str, strict: bool) -> None:
        bad: dict[str, list[str]] = {}
        for u, extra in over(box_api, db, users).items():
            for ext in extra:
                was = ext in at_return.get(u, set()) or ext in before_away.get(u, set())
                own_ok = ext == fault_item or not reads_directly(db, u, ext)
                chain, node = [], db.records.get(ext)
                while node is not None and len(chain) < 64:
                    chain.append(node.external_record_id)
                    node = db.records.get(node.parent_external_record_id or "")
                moved = [x for x in chain if x in box_api.items
                         and (db.records[x].parent_external_record_id or "0") != (box_api.items[x]["parent"] or "0")]
                stale_place = bool(moved) and not reads_directly(db, u, ext)
                # A walked owner's failing item keeps its stored grants, and the walk writes what Box has under it there.
                walked_kept = ext in frozen and not reads_directly(db, u, ext)
                if strict or not ((was and own_ok) or stale_place or walked_kept):
                    bad.setdefault(u, []).append(ext)
        kept = {}
        if not walked_owner and not strict:
            mine = [ext for ext in db.records if ext in box_api.items and box_api.items[ext]["owner"] == zed and ext != fault_item]
            kept = {ext: sorted(stale) for ext in mine
                    if (stale := stored_grant_keys(db, ext) - own_grant_keys(box_api, db, ext) - {email(zed)})}
        assert not bad and not kept, {"seed": seed, "stage": stage, "extra": bad, "grants_box_removed": kept, "log": log}

    for step in range(rng.randint(1, 3)):
        box_api.fail("GET", path, 500, times=10**6, as_user=zed)
        run = rng.choice(["incremental", "incremental", "connector full", "platform full"])
        if run == "platform full":
            await platform_full_sync(connector, checkpoints, db)
        else:
            if run == "connector full":
                checkpoints.sync_points.clear()
            await connector.run_sync()
        box_api.faults.clear()
        log.append(("run", step, run))
        check(f"fault {step} {run}", strict=False)
    await connector.run_sync()
    check("after the fault, incremental", strict=False)
    await platform_full_sync(connector, checkpoints, db)
    check("after the fault, platform full", strict=True)
