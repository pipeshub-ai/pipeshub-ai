"""Generated event sequences over generated company worlds. After every run, nobody reads in PipesHub what Box does not
let them read.

A seed builds ``box_world_generators.company_world`` (users in and out of PipesHub, groups, deep trees, shares of
every role by user and group, some access-only) and runs a full sync. Then each step makes a change Box logs an event
for, stages that event in its live shape, sometimes repeats or reorders the page, sometimes makes a read of the
changed item fail, and runs one incremental sync. Now and then the stream position is lost (a gap): changes made
meanwhile log events Box no longer serves, and the run walks. The changes: a share added (user or group, any role), a
share removed, a role changed (to uploader too), a member added to or removed from a group, an item moved within its
owner or into another account's folder (Box re-owns it), an item deleted.

After every run: **no extra** for anyone, but one declared window: a move or a link change whose item could not be read
back is kept as a mark and read again every run (flagged and retried, not removed on read), so until then the
item and what is under it keep their stored readers. Missing is allowed only where a declared limit says so: an item
only an access-only share opens (discovery, ``KNOWN``), and an item whose change could not be read yet (its mark is
kept and read next run; a removal on it was already applied when its event was read), and an item the graph never
stored: content no PipesHub user could see, which the walk leaves unwritten, and which a move (applied from the graph
with no listing) or a user joining a group can make readable; it waits for the next walk. When a user joins a group,
that also covers a stored item with a folder above it in Box that the graph never stored (the item was stored without
its folders, through a share of its own or a move): the group's share on a folder higher up has no stored chain down to
it until the next walk. A move within its owner, applied from the graph with no listing, leaves the same shape for
what is under the moved item; a move across owners gets no such allowance (below). Either allowance holds from that
step until a walk (a gap) stores the missing folder, or the item no longer has one. A mark keeps a move it merged a
later event into, so its window lasts as long as the move is owed, whatever event came last. Each world's last
check, after a complete platform full sync, allows only the access-only limit. While a walk is owed (a gap walk cut
short, resumed by the next run), the events after its anchor wait for it to settle, so an item a not yet read
event names may also be missing, until a run reads that event.

A move across owners is applied from a listing of the moved folders as the new owner, so neither a stale record
under the moved folder nor a stored item whose folders between the graph does not hold is allowed for: the two shapes
seeds 142515 and 141885 found in the earlier regroup from the graph fail the check if they come back.

After a gap, a change Box no longer serves the event for is read only by the walk. One the walk does not see (an item
deleted, or moved where no PipesHub user looks) is a stale record: the sweep leaves it to its earlier readers until the next
complete platform full sync, as on base. From a gap on, such a record may be read by its earlier readers, by the walk's own
oracle (``EarlierReaders``: never one the last run wrote). Every world ends with a complete platform
full sync, after which only the access-only limit may miss.

``BOX_EVENT_WORLD_SEEDS`` (comma-separated; ``a-b`` for a range) picks the seeds; the default is a fixed set.
"""

from __future__ import annotations

import random
from typing import Any

import pytest
from box_behaviour_fakes import CONNECTOR_ID, ROOT_ID, FakeBoxApi, ready_connector
from box_walk_worlds import box_reads, differences, platform_full_sync
from test_box_walk_generated_worlds import (
    EarlierReaders,
    load_company_world,
    move_across_owners,
    only_by_access_only,
    seeds,
    subtree,
)

from app.connectors.core.sync import sync_runner

# Fixed worlds for every run. 140009 a move whose read failed (the flagged window); 140017 a delete inside a gap
# (a stale record); 141232 a share of a folder holding content no PipesHub user saw (the grantee's root is read
# first); 141267 a user who joined a group (read in the same run); 141209 a move of such content; 141885 and 142515 the
# two shapes of the regroup from the graph that listing as the new owner replaced; 160832 and 161103 a gap walk cut short whose next run
# resumes it before the events after its anchor are read.
DEFAULT_SEEDS = "140001-140024,140009,140017,141209,141232,141267,141885,142515,160832,161103"
MARKS = f"/services/connectors/{CONNECTOR_ID}/box/marks"
STEPS = 6


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def mini(api: FakeBoxApi, user_id: str) -> dict[str, Any]:
    user = api.users.get(user_id, {"id": user_id, "name": user_id, "login": f"{user_id}@x.test"})
    return {"type": "user", "id": user_id, "name": user["name"], "login": user["login"]}


def collab_event(api: FakeBoxApi, event_type: str, item_id: str, kind: str, ref: str, role: str | None = None) -> None:
    item = api.items[item_id]
    source: dict[str, Any] = {f"{item['type']}_id": item_id, f"{item['type']}_name": item["name"],
                              "owned_by": mini(api, item["owner"]), "parent": {"type": "folder", "id": item["parent"]}}
    source.update({"group_id": ref, "group_name": ref} if kind == "group" else {"user_id": ref, "user_name": ref})
    details: dict[str, Any] = {"collab_id": f"c-{item_id}-{ref}"}
    if role:
        details["role"] = role.title()
    api.add_event(event_type, source, created_by=mini(api, item["owner"]), additional_details=details)


def item_event(api: FakeBoxApi, event_type: str, item_id: str) -> None:
    item = api.items.get(item_id) or api.trash_bin.get(item_id)
    api.add_event(event_type, {"item_type": item["type"], "item_id": item_id, "item_name": item["name"],
                               "parent": {"type": "folder", "id": item["parent"]}, "owned_by": mini(api, item["owner"])},
                  created_by=mini(api, item["owner"]))


def change(api: FakeBoxApi, rng: random.Random, users: list[str]) -> tuple[str, str | None]:
    """One change Box logs events for, with its events staged; returns what it was and the item it named."""
    live = [i for i in api.items if i in api.items]
    folders = [i for i in live if api.items[i]["type"] == "folder"]
    kind = rng.choice(["share", "share", "unshare", "unshare", "role", "member_out", "member_in", "move", "move_owner",
                       "delete"])
    if kind == "share" or (kind in ("unshare", "role") and not any(api.collaborations.get(i) for i in live)):
        item_id = rng.choice(live)
        owner = api.items[item_id]["owner"]
        if api.groups and rng.random() < 0.35:
            ref, who = rng.choice(sorted(api.groups)), "group"
        else:
            ref, who = rng.choice([u for u in users if u != owner]), "user"
        if any(c["accessible_by"]["id"] == ref for c in api.collaborations.get(item_id, [])):
            return "nothing", None
        role = rng.choice(["viewer", "editor", "previewer", "uploader", "co-owner"])
        api.collaborate(item_id, ref, role=role, kind=who)
        collab_event(api, "COLLABORATION_ACCEPT" if who == "group" else "COLLABORATION_INVITE", item_id, who, ref, role)
        return f"share {who} {role}", item_id
    if kind in ("unshare", "role"):
        item_id = rng.choice([i for i in live if api.collaborations.get(i)])
        collab = rng.choice(api.collaborations[item_id])
        who, ref = collab["accessible_by"]["type"], collab["accessible_by"]["id"]
        if kind == "unshare":
            api.collaborations[item_id].remove(collab)
            collab_event(api, "COLLABORATION_REMOVE", item_id, who, ref)
            return f"unshare {who}", item_id
        collab["role"] = rng.choice(["uploader", "uploader", "viewer", "editor", "previewer"])
        collab_event(api, "COLLABORATION_ROLE_CHANGE", item_id, who, ref, collab["role"])
        return f"role {collab['role']}", item_id
    if kind == "member_out":
        group = rng.choice(sorted(api.groups)) if api.groups else None
        if not group or not api.memberships[group]:
            return "nothing", None
        user = rng.choice(api.memberships[group])
        api.memberships[group].remove(user)
        api.add_event("GROUP_REMOVE_USER", mini(api, user), additional_details={"group_id": group, "group_name": group})
        return "member out", None
    if kind == "member_in":
        group = rng.choice(sorted(api.groups)) if api.groups else None
        outside = [u for u in users if group and u not in api.memberships[group]]
        if not outside:
            return "nothing", None
        user = rng.choice(outside)
        api.memberships[group].append(user)
        api.add_event("GROUP_ADD_USER", mini(api, user), additional_details={"group_id": group, "group_name": group})
        return "member in", None
    if kind in ("move", "move_owner"):
        item_id = rng.choice(live)
        targets = [f for f in folders if f not in subtree(api, item_id)
                   and (api.items[f]["owner"] == api.items[item_id]["owner"]) == (kind == "move")]
        if not targets:
            return "nothing", None
        target = rng.choice([*targets, ROOT_ID] if kind == "move" else targets)
        if target == ROOT_ID:
            api.items[item_id]["parent"] = ROOT_ID
        else:
            move_across_owners(api, item_id, target)
        item_event(api, "MOVE", item_id)
        return kind, item_id
    item_id = rng.choice(live)
    below = sorted(subtree(api, item_id))
    api.trash(item_id)
    for gone in below:
        # Box logs a DELETE for each item of a deleted tree (36 row 10).
        item_event(api, "DELETE", gone)
    return "delete", item_id


def position(checkpoints: Any) -> int:  # noqa: ANN401
    """Where the stream goes on from (v1's cursor, or v2's position or anchor while something is owed)."""
    v1 = checkpoints.cursor()
    if v1 and v1.get("cursor"):
        return int(v1["cursor"])
    v2 = next((v for k, v in checkpoints.sync_points.items() if k.endswith("/records/event_stream_cursor_v2")), {})
    return int(v2.get("position") or v2.get("anchor_cursor") or 0)


def unread_items(api: FakeBoxApi, checkpoints: Any) -> set[str]:  # noqa: ANN401
    """What the events the stream has not served yet name, and what is under it in Box."""
    named = set()
    for event in api.events[position(checkpoints):]:
        source = event.get("source") or {}
        for key in ("item_id", "folder_id", "file_id"):
            if source.get(key) in api.items:
                named |= subtree(api, source[key])
    return named


def kept_items(checkpoints: Any, *, flagged_only: bool = False) -> set[str]:  # noqa: ANN401
    marks = (checkpoints.kv.get(MARKS) or {}).get("marks") or []
    return {m["id"] for m in marks if not flagged_only or m.get("event_type") in FLAGGED or m.get("moved") is True}


# Changes the reconciler flags and retries instead of applying on read.
FLAGGED = {"MOVE", "UNSHARE", "ITEM_SHARED_UPDATE"}


def stored_under(db: Any, item_ids: set[str]) -> set[str]:  # noqa: ANN401
    below, grew = set(item_ids), True
    while grew:
        more = {k for k, r in db.records.items() if r.parent_external_record_id in below} - below
        below |= more
        grew = bool(more)
    return below


def check(api: FakeBoxApi, db: Any, people: list[str], seed: int, step: str, kept: set[str],  # noqa: ANN401
          flagged: set[str] = frozenset(), *, earlier: EarlierReaders | None = None, moved: str | None = None,
          joined: bool = False, strict: bool = False, unread: set[str] = frozenset(),
          waiting: set[str] = frozenset()) -> set[str]:
    """No extra but under a flagged change not read back yet (or, after a gap, stale records); missing only by
    the declared limits. Returns the stored items missing because a folder above them was never stored, allowed at
    this step (``waiting``, carried until a walk, holds the ones allowed at earlier steps)."""
    allowed: set[str] = set()
    window = stored_under(db, set(flagged))
    for user_id, d in differences(api, db, people).items():
        stale = earlier.stale_allowed(user_id, box_reads(api, user_id)) if earlier is not None else set()
        over = d["extra"] - window - stale
        assert not over, f"seed {seed} {step}: {user_id} over-reads {sorted(over)}"
        never_stored = set() if strict else set(api.items) - set(db.records)
        orphaned = {i for i in d["missing"] if set(_above(api, i)) & never_stored
                    and (joined or i in waiting or (moved is not None and moved in {i} | set(_above(api, i))))}
        allowed |= orphaned
        unexplained = {i for i in d["missing"] if not only_by_access_only(api, user_id, i)
                       and not ({i} | set(_above(api, i))) & kept and i not in never_stored and i not in unread
                       and i not in orphaned}
        assert not unexplained, f"seed {seed} {step}: {user_id} misses {sorted(unexplained)}"
    return allowed


def _above(api: FakeBoxApi, item_id: str) -> list[str]:
    out, node = [], api.items.get(item_id)
    while node is not None and node["parent"] in api.items:
        out.append(node["parent"])
        node = api.items[node["parent"]]
    return out


@pytest.mark.parametrize("seed", seeds("BOX_EVENT_WORLD_SEEDS", DEFAULT_SEEDS))
async def test_event_sequences_never_over_share(box_api, db, checkpoints, seed: int) -> None:
    await event_world(box_api, db, checkpoints, seed)


# A share of a stored folder holding content no PipesHub user saw: the grantee's root is read before the grant is
# written, so that content is stored in the same run (checked with no allowance for content never stored).
@pytest.mark.parametrize("seed", [141232])
async def test_a_share_opens_content_nobody_saw_in_the_same_run(box_api, db, checkpoints, seed: int) -> None:
    await event_world(box_api, db, checkpoints, seed, strict=True, steps=6)


async def event_world(box_api: FakeBoxApi, db: Any, checkpoints: Any, seed: int, *, strict: bool = False,  # noqa: ANN401
                      steps: int = STEPS) -> None:
    api = box_api
    api.reports_has_collaborations = True
    api.resolves_groups = True
    people = load_company_world(api, db, seed)
    users = sorted(api.users)
    rng = random.Random(seed * 13 + 5)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    check(api, db, people, seed, "first walk", set())
    earlier, gapped = EarlierReaders(db), False
    waiting: set[str] = set()
    earlier.note(api)
    for n in range(steps):
        gap = rng.random() < 0.12
        position = (checkpoints.cursor() or {}).get("cursor")
        start = len(api.events)
        what, item_id = change(api, rng, users)
        # Box may send this step's events again, or out of order (never before a position it already served).
        new = api.events[start:]
        if new and rng.random() < 0.25:
            new = new + [dict(e) for e in new[-rng.randint(1, 3):]]
        if rng.random() < 0.3:
            rng.shuffle(new)
        api.events[start:] = new
        if item_id and rng.random() < 0.15 and item_id in api.items:
            path = f"/2.0/{api.items[item_id]['type']}s/{item_id}"
            api.fail("GET", path, 503, times=5)
        if gap and position:
            api.rejected_positions.add(position)
            gapped = True
        earlier.run_started()

        await connector.run_sync()

        if gap and position:
            waiting = set()  # this run walked
        waiting = check(api, db, people, seed, f"step {n} ({what}{', gap' if gap else ''})", kept_items(checkpoints),
                        kept_items(checkpoints, flagged_only=True), earlier=earlier if gapped else None,
                        moved=item_id if what == "move" else None, joined=what == "member in",
                        strict=strict and what.startswith("share"), unread=unread_items(api, checkpoints),
                        waiting=waiting)
        earlier.note(api)
    api.faults.clear()
    await connector.run_sync()
    for _ in range(3):
        await platform_full_sync(connector, checkpoints, db)
        if connector.full_sync_coverage().complete:
            break
    for user_id, d in differences(api, db, people).items():
        assert not d["extra"], f"seed {seed} end: {user_id} over-reads {sorted(d['extra'])}"
        assert all(only_by_access_only(api, user_id, i) for i in d["missing"]), f"seed {seed} end: {user_id} misses"
