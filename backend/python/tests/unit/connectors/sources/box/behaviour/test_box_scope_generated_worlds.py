"""Generated Box enterprises under random folder and owner filters: nothing out of scope is stored or read, and inside
the scope every PipesHub user reads in PipesHub what Box lets them read.

Each world (users in and out of PipesHub, an owner the app cannot act as, folder trees, collaborations of every role)
is synced once with no filter. Then a filter is set: one or two excluded folders, an owner left out, or the owners
kept. The next walk applies it, removing what it leaves out. Then changes Box logs no event for, a walk after each, and
a platform full sync. ``box_reads`` is the oracle for access, and the scope is worked out here from the fake's own
tree, independently of the connector. (Include by folder is not available; a world that draws it excludes the folder it
drew, so every seed keeps the world it had.) Events, incremental runs, filter changes and a reindex are in
``test_box_scope_event_worlds``.

Allowed differences, each checked by kind:
- the walk's own (``test_box_walk_generated_worlds``): access-only discovery, and an owner the app cannot act as
  after a change with no event, until the platform full sync;
- **an owner the app cannot act as, placed where a PipesHub user sees it**: an item of theirs shared on its own with a
  PipesHub user is seen at that user's root, with a path that stops there, and nobody the app can act as sees more (the
  walk's declared limit: it keeps its stored place, or the top). Under an exclusion it and what is in it are kept until
  a walk lists it in the excluded folder;
- **an owner the In filter names that is not found** (the owner outside the enterprise, when no walk meets their
  content): nothing is removed while one is missing (so what was stored before stays, kept up to date), and only access
  is checked. A full sync's coverage is incomplete meanwhile, so no platform unlink follows it: a record of an owner the
  app cannot act as, changed with no event, keeps its stored grants until the owner is found (the walk's own limit
  above, which only that unlink ends).

``BOX_SCOPE_SEEDS`` (comma-separated) picks the seeds; the default is a fixed set, and the nightly job passes fresh
ones. A failure names its seed.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

import pytest
from box_behaviour_fakes import FakeBoxApi, FakeBoxRecordsDb, ready_connector
from box_walk_worlds import box_reads, platform_full_sync
from test_box_walk_generated_worlds import (
    ROLES,
    EarlierReaders,
    change,
    no_full_sync_retry_owed,  # noqa: F401 - the module's autouse fixture: no test starts owing a full sync retry
    only_by_access_only,
)
from test_box_walk_generated_worlds import seeds as seeds_from

if TYPE_CHECKING:
    from box_behaviour_fakes import FakeCheckpointStore

class ScopeEarlierReaders(EarlierReaders):
    """``EarlierReaders`` for this file's users and addresses (``mail``)."""

    def _reads_with(self, groups: dict[str, list[str]], user_id: str) -> set[str]:
        current = self.db.group_members
        self.db.group_members = groups
        try:
            return self.db.readable(mail(user_id))
        finally:
            self.db.group_members = current

    def stale_allowed(self, user_id: str, box_readable: set[str] = frozenset()) -> set[str]:
        have = self.db.readable(mail(user_id))
        joined = have - self._reads_with(self.groups, user_id)
        through_folder = self._under_a_folder_it_reads(have - box_readable, box_readable)
        return (self.read.get(user_id, set()) | joined | through_folder) - self.written()

    def note(self, api: FakeBoxApi) -> None:
        for user_id in api.users:
            if mail(user_id) in self.db.app_users:
                self.read[user_id] = self.db.readable(mail(user_id))
        self.groups = {k: list(v) for k, v in self.db.group_members.items()}


def unreadable_for_the_app(api: FakeBoxApi, db: FakeBoxRecordsDb, item_id: str) -> bool:
    """Whether the stored item's owner is one the app cannot act as (not an account of the enterprise)."""
    record = db.records.get(item_id)
    owner = next((o.source_id for o in (record.owners if record else None) or []), None)
    return owner is not None and owner not in api.users


EXTERNAL = "99"                                   # not in the enterprise's user list: the app cannot act as it
# Fixed worlds for every run. 81155 found an owner found before forgotten; 81033, 82459, 81512 and 83593 found bugs and
# limits of include by folder, and run as exclusions now. Kept as regressions.
DEFAULT_SEEDS = "71001-71016,81033,81155,82459,81512,83593"


def seeds() -> list[int]:
    return seeds_from("BOX_SCOPE_SEEDS", DEFAULT_SEEDS)


def mail(user_id: str) -> str:
    return f"user{user_id}@acme.test"


def build(api: FakeBoxApi, db: FakeBoxRecordsDb, rng: random.Random) -> list[str]:
    """A world with Box-style numeric IDs; returns the PipesHub users."""
    users = [str(10 + n) for n in range(rng.randint(3, 6))]
    pipeshub = [u for u in users if rng.random() < 0.7] or users[:1]
    for user_id in users:
        api.add_user(user_id, mail(user_id), f"User {user_id}")
        if user_id in pipeshub:
            db.active_emails.add(mail(user_id))
    owners = [*users, EXTERNAL]
    items: list[str] = []
    for n in range(rng.randint(5, 16)):
        owner = rng.choice(owners)
        folders = [i for i in items if api.items[i]["type"] == "folder" and api.items[i]["owner"] == owner]
        parent = rng.choice(folders) if folders and rng.random() < 0.7 else "0"
        item_id = str(1000 + n)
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
        access_only = api.items[item_id]["type"] == "folder" and rng.random() < 0.1
        status = "pending" if rng.random() < 0.08 else "accepted"
        api.collaborate(item_id, grantee, role=rng.choice(ROLES), status=status, access_only=access_only)
    return pipeshub


def path_up(api: FakeBoxApi, item_id: str) -> list[str]:
    """The item and the folders above it, nearest first."""
    chain = []
    node: dict[str, Any] | None = api.items.get(item_id)
    while node is not None and len(chain) < 64:
        chain.append(node["id"])
        node = api.items.get(node["parent"])
    return chain


class Scope:
    """A filter drawn for a world, and the scope worked out from the fake's tree."""

    def __init__(self, api: FakeBoxApi, rng: random.Random) -> None:
        folders = sorted(i for i, it in api.items.items() if it["type"] == "folder")
        owners = sorted({it["owner"] for it in api.items.values()})
        kinds = ["exclude", "exclude", "owner_out", "owner_in"] + (["include"] if folders else [])
        self.kind = rng.choice(kinds if folders else ["owner_out", "owner_in"])
        if self.kind == "exclude":
            self.values = rng.sample(folders, k=min(len(folders), rng.randint(1, 2)))
            self.values = [f"https://app.box.com/folder/{v}" if rng.random() < 0.5 else v for v in self.values]
        elif self.kind == "include":
            # Not available: the folder drawn is excluded instead, with the same draws, so the seed's world is the same.
            self.kind, self.values = "exclude", [rng.choice(folders)]
        elif self.kind == "owner_out":
            self.values = [rng.choice(owners)]
        else:
            self.values = rng.sample(owners, k=rng.randint(1, len(owners)))
        if self.kind.startswith("owner"):
            self.values = [mail(v) if v != EXTERNAL and rng.random() < 0.5 else v for v in self.values]

    def ids(self) -> set[str]:
        return {v.rsplit("/", 1)[-1].removeprefix("user").removesuffix("@acme.test") for v in self.values}

    def filters(self) -> dict[str, Any]:
        key = "folder_ids" if self.kind == "exclude" else "owner_ids"
        operator = "not_in" if self.kind in ("exclude", "owner_out") else "in"
        return {"sync": {"values": {key: {"operator": operator, "type": "list", "value": self.values}}},
                "indexing": {"values": {}}}

    def keeps(self, api: FakeBoxApi, item_id: str) -> bool:
        item, chosen = api.items[item_id], self.ids()
        if self.kind == "exclude":
            return not set(path_up(api, item_id)) & chosen
        if self.kind == "owner_out":
            return item["owner"] not in chosen
        return item["owner"] in chosen

    def held(self, api: FakeBoxApi, connector: Any) -> bool:  # noqa: ANN401
        return bool(getattr(getattr(connector, "_scope", None), "held", False))

    def seer_placed(self, api: FakeBoxApi, item_id: str, pipeshub: list[str]) -> bool:
        """An item of an owner the app cannot act as, at or under one a PipesHub user sees at their root, below any
        chosen folder: placed where that user sees it (declared)."""
        if self.kind != "exclude" or api.items[item_id]["owner"] != EXTERNAL:
            return False
        chosen = self.ids()
        for node in path_up(api, item_id):
            if node in chosen:
                return False
            if any(c["accessible_by"]["id"] in pipeshub and c.get("status", "accepted") == "accepted"
                   and not c.get("is_access_only") for c in api.collaborations.get(node, [])):
                return True
        return False


def check(api: FakeBoxApi, db: FakeBoxRecordsDb, pipeshub: list[str], scope: Scope, connector: Any, stage: str,  # noqa: ANN401
          *, silent_changes: bool, earlier: EarlierReaders | None = None) -> list[str]:
    """``earlier`` (after a change, with the sweep that only rescues): a stale record may still be read
    by its earlier readers until a complete platform full sync (``EarlierReaders``)."""
    problems = []
    held = scope.held(api, connector)
    kept = {i for i in api.items if scope.keeps(api, i)}
    declared = {i for i in api.items if i not in kept and scope.seer_placed(api, i, pipeshub)}
    if not held:
        out = {i for i in db.records if db.live(i) and i not in kept and i not in declared and i in api.items
               and not (silent_changes and unreadable_for_the_app(api, db, i))}
        if out:
            problems.append(f"{stage}: stored out of scope {sorted(out)}")
    for user_id in pipeshub:
        have, allowed = db.readable(mail(user_id)), box_reads(api, user_id)
        stale = earlier.stale_allowed(user_id, allowed) if earlier is not None else set()
        extra = {i for i in have - allowed - stale
                 if not ((silent_changes or held) and unreadable_for_the_app(api, db, i))}
        if extra:
            problems.append(f"{stage}: {user_id} over-shared {sorted(extra)}")
        if held:
            continue
        # What Box deleted is not out of scope; the walk's own limit holds out of scope as inside it.
        outside = {i for i in have - kept - declared
                   if i in api.items and not (silent_changes and unreadable_for_the_app(api, db, i))}
        if outside:
            problems.append(f"{stage}: {user_id} reads out of scope {sorted(outside)}")
        missing = {i for i in (allowed & kept) - have if not only_by_access_only(api, user_id, i)}
        if missing:
            problems.append(f"{stage}: {user_id} missing {sorted(missing)}")
    return problems


@pytest.mark.parametrize("seed", seeds())
async def test_generated_world_under_a_filter(box_api, db, checkpoints: FakeCheckpointStore, seed: int) -> None:
    box_api.reports_has_collaborations = True
    rng = random.Random(seed)
    pipeshub = build(box_api, db, rng)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    scope = Scope(box_api, rng)
    connector.config_service.config["filters"] = scope.filters()
    stored_before = set(db.records)

    checkpoints.sync_points.clear()                                  # the full sync a filter change asks for
    await connector.run_sync()
    problems = check(box_api, db, pipeshub, scope, connector, f"{scope.kind} {scope.values}", silent_changes=False)
    if scope.held(box_api, connector) and stored_before - set(db.records):
        problems.append(f"held: removed {sorted(stored_before - set(db.records))}")
    earlier = ScopeEarlierReaders(db)
    earlier.note(box_api)

    for _ in range(2):
        what = change(box_api, rng)
        checkpoints.sync_points.clear()                              # a walk in an ordinary run (no unlink)
        earlier.run_started()
        await connector.run_sync()
        problems += check(box_api, db, pipeshub, scope, connector, f"after {what}", silent_changes=True,
                          earlier=earlier)
        earlier.note(box_api)

    await platform_full_sync(connector, checkpoints, db)
    problems += check(box_api, db, pipeshub, scope, connector, "after a platform full sync", silent_changes=False)
    assert problems == [], f"seed {seed} ({scope.kind} {scope.values}): {problems}"
