"""Generated Box enterprises: after a walk, every PipesHub user reads in PipesHub exactly what Box lets them read.

Each world is built from a seed: users in and out of PipesHub, an external owner the app cannot act as, folder trees,
and collaborations of every role (viewer, editor, previewer, uploader, co-owner), some pending and some access-only.
A full sync runs; then changes Box logs no event for (a share added or removed, an item moved, deleted) and another
walk. ``box_reads`` (``box_walk_worlds``) is the oracle.

Allowed differences, each checked by kind so another fault cannot hide behind them:
- **missing, access-only discovery**: an access-only collaboration is not in its grantee's All Files, so an item it
  alone opens is found only when some other walk reaches it (a declared limit of discovery).
- **extra, a stale record its earlier readers keep, until a complete platform full sync**: a record Box no longer shows
  that nobody the sweep asks sees (deleted, moved where no PipesHub user looks, unshared from an owner the app cannot
  act as) is left as it is, as on base. Such an extra is allowed only to an account that read the record at the check
  before, or that reads it now only through a group it joined since (its stale group grant admits the group's new
  members, as on base), and only on a record the last run did not write: what a run writes, it writes as Box shows it
  (``EarlierReaders``; seeds 42243, 64672 and 64776).
- **extra, after a platform full sync whose coverage is incomplete** (an item kept with no known place, a walk resumed
  past finished roots): its unlink does not run, so a stale record it did not write may still be read by its earlier
  readers. Each world with such a full sync runs platform full syncs until one is complete (at most two more).

Every world ends with a complete platform full sync, after which nothing extra is allowed, and nothing Box shows to a
PipesHub user may be missing but what access-only discovery leaves out: the unlink takes no record still in Box.

Two more generators run the same way:
- **groups and accounts** (``test_world_with_groups_and_account_changes``): group shares resolved for members as Box
  does, moves across owners, deletes, and account changes (joining and leaving groups, deactivation with and without
  keep-available, reactivation, a Box user who becomes a PipesHub user), each followed by the run meant to see it, with
  the GROUP_ADD_USER mark raised as the event path raises it. After an incremental run, content of an inactive owner
  kept available may also be missing (the next walk brings it back), and an extra is allowed only for an owner the app
  cannot act as.
- **company worlds** (``test_company_world``, ``box_world_generators.company_world``): a few deep trees with
  collaborations by user and group on folders and files, and direct file shares to users who already read the folder.

``BOX_WALK_SEEDS``, ``BOX_WALK_GROUP_SEEDS`` and ``BOX_WALK_COMPANY_SEEDS`` (comma-separated; ``a-b`` for a range) pick
the seeds; the default is a fixed set for every run, and the nightly job passes fresh ones. A failure names its seed.
"""

from __future__ import annotations

import copy
import os
import random
from typing import TYPE_CHECKING, Any

import pytest
from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    ready_connector,
)
from box_walk_worlds import add, box_reads, mail, platform_full_sync
from box_world_generators import company_world

from app.connectors.core.sync import sync_runner

if TYPE_CHECKING:
    from box_behaviour_fakes import FakeCheckpointStore

ROLES = ["viewer", "viewer", "editor", "previewer", "uploader", "co-owner"]
# Fixed worlds for every run; 52004 and 62178 found the two moved-out cases (kept here as regressions); 98056, 98141
# and 98180, a platform full sync left incomplete, with stale records its unlink would have taken; 31178 a stale record
# read through a folder shared after it was deleted (the oracle's ancestor case).
DEFAULT_SEEDS = "52001,52002,52003,52004,52005,52006,52007,52008,52009,52010,31149,93004,47001,47002,47003,62178,98056,98141,98180,31178"


# 71401 found a folder moved across owners deleted by its old owner's 404; 93272 a record moved into an account that
# then became a PipesHub user, which did not get it; 99270 a platform full sync left incomplete; 93134 and 93444 a stale
# record whose owner, or an account the sweep asked, was deactivated; 99268 an item whose stored folder a full sync
# unlinked; 42243 a stale group grant read by a member who joined the group after; 9830236 a returning account's
# folder that an earlier hold check, later in the same run, moved out of the folder the account's restore walk had
# just placed it in; 32205 a seer-mark walk that moved an outside owner's stored file out of its folder.
GROUP_SEEDS = "71001-71015,71401,93272,99270,93134,93444,99268,42243,9830236,32205"
# 82011, 82033, 82080, 82114 and 82202 found a mass deletion with no event; 82032, 82046, 82156 and 82174 a moved folder
# deleted; 82096 a moved item kept under its old folder; 84091 a moved tree still read by its former owner; 33069 a
# stale record read through an ancestor shared after it moved out (the oracle's ancestor case).
COMPANY_SEEDS = "82001-82010,82011,82032,82033,82046,82080,82096,82114,82156,82174,82202,84091,33069"


def seeds(var: str = "BOX_WALK_SEEDS", default: str = DEFAULT_SEEDS) -> list[int]:
    out: list[int] = []
    for raw in os.environ.get(var, default).split(","):
        part = raw.strip()
        if "-" in part:
            first, last = part.split("-")
            out.extend(range(int(first), int(last) + 1))
        elif part:
            out.append(int(part))
    return out


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def build(api: FakeBoxApi, db: FakeBoxRecordsDb, rng: random.Random) -> list[str]:
    """A world; returns the PipesHub users."""
    users = [f"u-{n}" for n in range(rng.randint(3, 6))]
    pipeshub = [u for u in users if rng.random() < 0.7] or users[:1]
    for user_id in users:
        add(api, db, user_id, pipeshub=user_id in pipeshub)
    owners = [*users, "u-ext"]                                          # u-ext: not in the enterprise's user list
    items: list[str] = []
    for n in range(rng.randint(4, 14)):
        owner = rng.choice(owners)
        folders = [i for i in items if api.items[i]["type"] == "folder" and api.items[i]["owner"] == owner]
        parent = rng.choice(folders) if folders and rng.random() < 0.65 else "0"
        item_id = f"i-{n:02d}"
        if rng.random() < 0.55:
            api.add_folder(item_id, f"Folder {n}", owner, parent=parent)
        else:
            api.add_file(item_id, f"file-{n}.txt", owner, parent=parent)
        items.append(item_id)
    for _ in range(rng.randint(2, 10)):
        item_id = rng.choice(items)
        grantee = rng.choice([u for u in users if u != api.items[item_id]["owner"]] or users)
        if any(c["accessible_by"]["id"] == grantee for c in api.collaborations.get(item_id, [])):
            continue
        role = rng.choice(ROLES)
        access_only = api.items[item_id]["type"] == "folder" and rng.random() < 0.1
        status = "pending" if rng.random() < 0.08 else "accepted"
        api.collaborate(item_id, grantee, role=role, status=status, access_only=access_only)
    return pipeshub


def change(api: FakeBoxApi, rng: random.Random) -> str:
    """One change Box would log an event for, applied with none: the next walk must find it on its own."""
    items = sorted(api.items)
    kind = rng.choice(["unshare", "share", "move", "delete"])
    if kind == "unshare" and any(api.collaborations.values()):
        item_id = rng.choice(sorted(i for i, c in api.collaborations.items() if c))
        api.collaborations[item_id].pop(rng.randrange(len(api.collaborations[item_id])))
        return f"unshare {item_id}"
    if kind == "move":
        item_id = rng.choice(items)
        item = api.items[item_id]
        below = {item_id}
        grew = True
        while grew:
            more = {i for i, it in api.items.items() if it["parent"] in below} - below
            below |= more
            grew = bool(more)
        targets = [i for i, it in api.items.items() if it["type"] == "folder" and it["owner"] == item["owner"] and i not in below]
        item["parent"] = rng.choice([*targets, "0"])
        return f"move {item_id} to {item['parent']}"
    if kind == "delete":
        item_id = rng.choice(items)
        doomed = {item_id}
        grew = True
        while grew:
            more = {i for i, it in api.items.items() if it["parent"] in doomed} - doomed
            doomed |= more
            grew = bool(more)
        for i in doomed:
            api.items.pop(i)
            api.collaborations.pop(i, None)
        return f"delete {item_id}"
    item_id = rng.choice(items)
    grantee = rng.choice(sorted(api.users))
    if grantee != api.items[item_id]["owner"]:
        api.collaborate(item_id, grantee, role=rng.choice(ROLES))
    return f"share {item_id} with {grantee}"


def only_by_access_only(api: FakeBoxApi, user_id: str, item_id: str) -> bool:
    """Whether every collaboration that lets the user read the item (directly or through a group) is access-only."""
    node: dict[str, Any] | None = api.items.get(item_id)
    groups = {g for g, members in api.memberships.items() if user_id in members}
    found = False
    while node is not None:
        if node["owner"] == user_id:
            return False
        for c in api.collaborations.get(node["id"], []):
            who = c["accessible_by"]
            mine = who["id"] == user_id or (who["type"] == "group" and who["id"] in groups)
            if mine and c.get("status", "accepted") == "accepted" and c["role"] != "uploader":
                if not c.get("is_access_only"):
                    return False
                found = True
        node = api.items.get(node["parent"])
    return found


class EarlierReaders:
    """What each linked account read in PipesHub at the last check (kept while it is not linked), the group lists then,
    and what the last run wrote. A stale record may stay readable to an account that read it before, or that reads it
    now only through a group it joined since (a stale group grant admits the group's new members, as on base), or that
    Box now lets read a stored folder above it (a folder shared with it, or moved under one it reads, admits it to the
    stale records stored under that folder, as on base), if the last run did not write it. Each lasts until the next
    complete platform full sync."""

    def __init__(self, db: FakeBoxRecordsDb) -> None:
        self.db = db
        self.read: dict[str, set[str]] = {}
        self.groups: dict[str, list[str]] = {}
        self.batches = 0

    def run_started(self) -> None:
        self.batches = len(self.db.record_batches)

    def written(self) -> set[str]:
        return {r.external_record_id for batch in self.db.record_batches[self.batches:] for r in batch}

    def _reads_with(self, groups: dict[str, list[str]], user_id: str) -> set[str]:
        current = self.db.group_members
        self.db.group_members = groups
        try:
            return self.db.readable(mail(user_id))
        finally:
            self.db.group_members = current

    def _under_a_folder_it_reads(self, record_ids: set[str], box_readable: set[str]) -> set[str]:
        found = set()
        for record_id in record_ids:
            seen, parent = {record_id}, self.db.records[record_id].parent_external_record_id
            while parent in self.db.records and parent not in seen:
                if parent in box_readable:
                    found.add(record_id)
                    break
                seen.add(parent)
                parent = self.db.records[parent].parent_external_record_id
        return found

    def stale_allowed(self, user_id: str, box_readable: set[str] = frozenset()) -> set[str]:
        have = self.db.readable(mail(user_id))
        joined = have - self._reads_with(self.groups, user_id)
        through_folder = self._under_a_folder_it_reads(have - box_readable, box_readable)
        return (self.read.get(user_id, set()) | joined | through_folder) - self.written()

    def note(self, api: FakeBoxApi) -> None:
        for user_id in api.users:
            if mail(user_id) in self.db.app_users:
                self.read[user_id] = self.db.readable(mail(user_id))
        self.groups = copy.deepcopy(self.db.group_members)


async def full_sync_deferring(connector: Any, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> set[str]:  # noqa: ANN401
    """A platform full sync, and what it leaves to a later one: when its coverage is incomplete its unlink does not run,
    so the records it did not write stay."""
    before = len(db.record_batches)
    await platform_full_sync(connector, checkpoints, db)
    if connector.full_sync_coverage().complete:
        return set()
    written = {r.external_record_id for batch in db.record_batches[before:] for r in batch}
    return set(db.records) - written


async def until_complete(connector: Any, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> list[str]:  # noqa: ANN401
    """After an incomplete platform full sync: platform full syncs until one is complete, at most two more (one that
    resumes a walk past its finished roots, then one that places an item whose stored folder it could not confirm)."""
    for _ in range(2):
        await platform_full_sync(connector, checkpoints, db)
        if connector.full_sync_coverage().complete:
            return []
    return ["no platform full sync was complete"]


def check(
    api: FakeBoxApi, db: FakeBoxRecordsDb, pipeshub: list[str], stage: str, *, earlier: EarlierReaders, stale: bool,
    deferred: set[str] = frozenset(),
) -> list[str]:
    """``stale``: a stale record may still be read by its earlier readers (``EarlierReaders``); ``deferred``: so may
    one an incomplete full sync did not write."""
    problems = []
    for user_id in pipeshub:
        have, want = db.readable(mail(user_id)), box_reads(api, user_id)
        allowed = earlier.stale_allowed(user_id, want) if stale else earlier.read.get(user_id, set()) & deferred
        if unexplained_extra := have - want - allowed:
            problems.append(f"{stage}: {user_id} extra {sorted(unexplained_extra)}")
        unexplained = {i for i in want - have if not only_by_access_only(api, user_id, i)}
        if unexplained:
            problems.append(f"{stage}: {user_id} missing {sorted(unexplained)}")
    earlier.note(api)
    return problems


@pytest.mark.parametrize("seed", seeds())
async def test_generated_world_reads_what_box_allows(box_api, db, checkpoints: FakeCheckpointStore, seed: int) -> None:
    box_api.reports_has_collaborations = True
    rng = random.Random(seed)
    pipeshub = build(box_api, db, rng)
    connector = await ready_connector(db, checkpoints)

    earlier = EarlierReaders(db)
    await connector.run_sync()
    problems = check(box_api, db, pipeshub, "first walk", earlier=earlier, stale=False)

    for _ in range(2):
        what = change(box_api, rng)
        checkpoints.sync_points.clear()                                  # a walk in an ordinary run (no unlink)
        earlier.run_started()
        await connector.run_sync()
        problems += check(box_api, db, pipeshub, f"after {what}", earlier=earlier, stale=True)

    deferred = await full_sync_deferring(connector, checkpoints, db)
    problems += check(box_api, db, pipeshub, "after a platform full sync", earlier=earlier, stale=False, deferred=deferred)
    if deferred:
        problems += await until_complete(connector, checkpoints, db)
        problems += check(box_api, db, pipeshub, "after a complete platform full sync", earlier=earlier, stale=False)
    assert problems == [], f"seed {seed}: {problems}"


# ---- groups and account changes ----------------------------------------------------------------------------------------

def subtree(api: FakeBoxApi, item_id: str) -> set[str]:
    below, grew = {item_id}, True
    while grew:
        more = {i for i, it in api.items.items() if it["parent"] in below} - below
        below |= more
        grew = bool(more)
    return below


def move_across_owners(api: FakeBoxApi, item_id: str, folder_id: str) -> None:
    """Box re-owns a subtree moved into another account's folder."""
    owner = api.items[folder_id]["owner"]
    for i in subtree(api, item_id):
        api.items[i]["owner"] = owner
    api.items[item_id]["parent"] = folder_id


def build_with_groups(api: FakeBoxApi, db: FakeBoxRecordsDb, rng: random.Random) -> tuple[list[str], list[str]]:
    """(the accounts, the PipesHub users)."""
    users = [f"u-{n}" for n in range(rng.randint(4, 7))]
    pipeshub = [u for u in users if rng.random() < 0.6] or users[:1]
    for user_id in users:
        add(api, db, user_id, pipeshub=user_id in pipeshub)
    for g in range(rng.randint(0, 2)):
        api.add_group(f"g-{g}", f"Group {g}", tuple(u for u in users if rng.random() < 0.4))
    owners = [*users, "u-ext"]
    items: list[str] = []
    for n in range(rng.randint(6, 16)):
        owner = rng.choice(owners)
        folders = [i for i in items if api.items[i]["type"] == "folder" and api.items[i]["owner"] == owner]
        parent = rng.choice(folders) if folders and rng.random() < 0.65 else "0"
        item_id = f"i-{n:02d}"
        if rng.random() < 0.55:
            api.add_folder(item_id, f"Folder {n}", owner, parent=parent)
        else:
            api.add_file(item_id, f"file-{n}.txt", owner, parent=parent)
        items.append(item_id)
    for _ in range(rng.randint(3, 12)):
        share(api, rng, items, users)
    return users, pipeshub


def share(api: FakeBoxApi, rng: random.Random, items: list[str], users: list[str]) -> str:
    item_id = rng.choice(items)
    if api.groups and rng.random() < 0.3:
        grantee, kind = rng.choice(sorted(api.groups)), "group"
    else:
        grantee, kind = rng.choice([u for u in users if u != api.items[item_id]["owner"]] or users), "user"
    if any(c["accessible_by"]["id"] == grantee for c in api.collaborations.get(item_id, [])):
        return "share (none)"
    access_only = api.items[item_id]["type"] == "folder" and rng.random() < 0.1
    status = "pending" if rng.random() < 0.08 else "accepted"
    api.collaborate(item_id, grantee, role=rng.choice(ROLES), kind=kind, status=status, access_only=access_only)
    return f"share {item_id} with {grantee}"


def content_change(api: FakeBoxApi, rng: random.Random, users: list[str]) -> str:
    items = sorted(api.items)
    if not items:
        return "none"
    kind = rng.choice(["unshare", "share", "move", "move-across", "delete"])
    if kind == "unshare" and any(api.collaborations.values()):
        item_id = rng.choice(sorted(i for i, c in api.collaborations.items() if c))
        api.collaborations[item_id].pop(rng.randrange(len(api.collaborations[item_id])))
        return f"unshare {item_id}"
    if kind in ("move", "move-across"):
        item_id = rng.choice(items)
        below = subtree(api, item_id)
        owner = api.items[item_id]["owner"]
        same = kind == "move"
        targets = [i for i, it in api.items.items() if it["type"] == "folder" and i not in below
                   and ((it["owner"] == owner) == same)]
        if not targets:
            return "move (none)"
        target = rng.choice(targets if not same else [*targets, "0"])
        if target == "0" or same:
            api.items[item_id]["parent"] = target
        else:
            move_across_owners(api, item_id, target)
        return f"{kind} {item_id} to {target}"
    if kind == "delete":
        item_id = rng.choice(items)
        for i in subtree(api, item_id):
            api.items.pop(i)
            api.collaborations.pop(i, None)
        return f"delete {item_id}"
    return share(api, rng, items, users)


def account_change(
    api: FakeBoxApi, db: FakeBoxRecordsDb, rng: random.Random, users: list[str], pipeshub: list[str],
) -> tuple[str, list[str]]:
    """(what changed, the users to raise a GROUP_ADD_USER mark for)."""
    kind = rng.choice(["join", "leave", "deactivate", "keep", "reactivate", "becomes-pipeshub"])
    if kind == "join" and api.groups:
        g = rng.choice(sorted(api.groups))
        candidates = [u for u in users if u not in api.memberships[g]]
        if candidates:
            u = rng.choice(candidates)
            api.memberships[g].append(u)
            return f"{u} joins {g}", [u]
    if kind == "leave" and any(api.memberships.values()):
        g = rng.choice(sorted(g for g, m in api.memberships.items() if m))
        u = rng.choice(api.memberships[g])
        api.memberships[g].remove(u)
        return f"{u} leaves {g}", []
    if kind == "deactivate":
        u = rng.choice(users)
        api.set_status(u, "inactive", keep_available=rng.random() < 0.5)
        return f"{u} deactivated (kept={api.users[u]['is_collaborated_content_available_when_owner_inactive']})", []
    if kind == "keep":
        inactive = [u for u in users if api.users[u]["status"] == "inactive"]
        if inactive:
            u = rng.choice(inactive)
            flag = "is_collaborated_content_available_when_owner_inactive"
            api.users[u][flag] = not api.users[u][flag]
            return f"{u} keep-available flipped", []
    if kind == "reactivate":
        inactive = [u for u in users if api.users[u]["status"] == "inactive"]
        if inactive:
            u = rng.choice(inactive)
            api.set_status(u, "active")
            return f"{u} reactivated", []
    if kind == "becomes-pipeshub":
        others = [u for u in users if u not in pipeshub]
        if others:
            u = rng.choice(others)
            db.active_emails.add(mail(u))
            pipeshub.append(u)
            return f"{u} becomes a PipesHub user", []
    return "none", []


def check_accounts(
    api: FakeBoxApi, db: FakeBoxRecordsDb, pipeshub: list[str], stage: str, *, earlier: EarlierReaders, stale: bool,
    after: str, deferred: set[str] = frozenset(),
) -> list[str]:
    problems = []
    for user_id in pipeshub:
        have, want = db.readable(mail(user_id)), box_reads(api, user_id)
        allowed = earlier.stale_allowed(user_id, want) if stale else earlier.read.get(user_id, set()) & deferred
        if bad_extra := have - want - allowed:
            problems.append(f"{stage}: {user_id} extra {sorted(bad_extra)}")
        kept_owner = {i for i in want - have if after == "incremental" and api.items[i]["owner"] in api.users
                      and api.users[api.items[i]["owner"]]["status"] == "inactive"}
        bad_missing = {i for i in want - have if not only_by_access_only(api, user_id, i)} - kept_owner
        if bad_missing:
            problems.append(f"{stage}: {user_id} missing {sorted(bad_missing)}")
    earlier.note(api)
    return problems


@pytest.mark.parametrize("seed", seeds("BOX_WALK_GROUP_SEEDS", GROUP_SEEDS))
async def test_world_with_groups_and_account_changes(box_api, db, checkpoints: FakeCheckpointStore, seed: int) -> None:
    api = box_api
    api.reports_has_collaborations = True
    api.resolves_groups = True
    rng = random.Random(seed)
    users, pipeshub = build_with_groups(api, db, rng)
    connector = await ready_connector(db, checkpoints)
    earlier = EarlierReaders(db)
    await connector.run_sync()
    problems = check_accounts(api, db, pipeshub, "first walk", earlier=earlier, stale=False, after="walk")
    for _ in range(3):
        earlier.run_started()
        if rng.random() < 0.5:
            what = content_change(api, rng, users)
            checkpoints.sync_points.clear()                               # an ordinary run's walk (no unlink)
            await connector.run_sync()
            problems += check_accounts(api, db, pipeshub, f"walk after {what}", earlier=earlier, stale=True, after="walk")
        else:
            what, marks = account_change(api, db, rng, users, pipeshub)
            if marks:
                await connector.raise_seer_marks(marks, "group_add_user")
            await connector.run_sync()                                    # the incremental run (no events)
            problems += check_accounts(
                api, db, pipeshub, f"incremental after {what}", earlier=earlier, stale=True, after="incremental",
            )
    deferred = await full_sync_deferring(connector, checkpoints, db)
    problems += check_accounts(
        api, db, pipeshub, "after a platform full sync", earlier=earlier, stale=False, after="walk", deferred=deferred,
    )
    if deferred:
        problems += await until_complete(connector, checkpoints, db)
        problems += check_accounts(api, db, pipeshub, "after a complete platform full sync", earlier=earlier, stale=False, after="walk")
    assert problems == [], f"seed {seed}: {problems}"


# ---- company worlds ---------------------------------------------------------------------------------------------------

def load_company_world(api: FakeBoxApi, db: FakeBoxRecordsDb, seed: int) -> list[str]:
    """``company_world(seed)`` in the fake Box API; returns the PipesHub users."""
    world = company_world(seed)
    ids = {u: f"u-{u.removeprefix('u')}" for u in world.users}
    for u in world.users:
        add(api, db, ids[u], pipeshub=u in world.pipeshub)
    for g, members in world.groups.items():
        api.add_group(f"g-{g}", g, tuple(ids[m] for m in sorted(members)))
    for item_id in sorted(world.items, key=lambda s: int(s[1:])):
        item = world.items[item_id]
        parent = item["parent"] or "0"
        if item["type"] == "folder":
            api.add_folder(item_id, f"F {item_id}", ids[item["owner"]], parent=parent)
        else:
            api.add_file(item_id, f"{item_id}.txt", ids[item["owner"]], parent=parent)
    for c in world.collabs:
        who = ids[c["ref"]] if c["kind"] == "user" else f"g-{c['ref']}"
        api.collaborate(c["item"], who, role=c["role"], kind=c["kind"], status=c["status"], access_only=c["access_only"])
    return [ids[u] for u in sorted(world.pipeshub)]


@pytest.mark.parametrize("seed", seeds("BOX_WALK_COMPANY_SEEDS", COMPANY_SEEDS))
async def test_company_world(box_api, db, checkpoints: FakeCheckpointStore, seed: int) -> None:
    api = box_api
    api.reports_has_collaborations = True
    api.resolves_groups = True
    pipeshub = load_company_world(api, db, seed)
    users = sorted(api.users)
    rng = random.Random(seed * 7 + 1)
    connector = await ready_connector(db, checkpoints)
    earlier = EarlierReaders(db)
    await connector.run_sync()
    problems = check_accounts(api, db, pipeshub, "first walk", earlier=earlier, stale=False, after="walk")
    for _ in range(2):
        what = content_change(api, rng, users)
        checkpoints.sync_points.clear()
        earlier.run_started()
        await connector.run_sync()
        problems += check_accounts(api, db, pipeshub, f"walk after {what}", earlier=earlier, stale=True, after="walk")
    deferred = await full_sync_deferring(connector, checkpoints, db)
    problems += check_accounts(
        api, db, pipeshub, "after a platform full sync", earlier=earlier, stale=False, after="walk", deferred=deferred,
    )
    if deferred:
        problems += await until_complete(connector, checkpoints, db)
        problems += check_accounts(api, db, pipeshub, "after a complete platform full sync", earlier=earlier, stale=False, after="walk")
    assert problems == [], f"seed {seed}: {problems}"
