"""Generated Box enterprises under random folder and owner filters, with events, incremental runs, filter changes and a
reindex: an oracle written apart from the connector's code and from ``test_box_scope_generated_worlds``.

Each world (users in and out of PipesHub, an owner outside the enterprise the app cannot act as, folder trees,
collaborations of every role, some access-only) is synced with no filter; then a filter is drawn: one or two excluded
folders (IDs or links), an owner left out, owners kept (by ID or login), a folder and an owner filter together, and
each with a typo. A platform full sync applies it. Then three changes with their events, each read by an incremental
run (share, unshare, move, new item, trash), and a reindex in a process that never synced, through the shared reindex
check. Then two changes with no event, each followed by a walk. Then the filter is widened, narrowed, switched or
cleared, with a platform full sync, one more event and a reindex.

The oracle: Not in drops a folder's subtree; an owner filter keeps or drops by owner ID or login; both filters must
keep an item; while an owner the In filter names is not found, that filter removes nothing.

Checked at every stage, under the fakes' access model and under the graph's rule (a record inherits from its parent only
inside one record group): nobody reads what Box does not let them read (extra), nothing out of scope is stored or read,
and outside a held filter nobody misses what Box lets them read. Allowed, each by its own predicate:
- the walk's limit for an owner the app cannot act as: after a change with no event, what is stored of theirs may stay
  as it was, in every stage until a platform full sync unlinks what no walk saw;
- content of that owner at or under an item of theirs a PipesHub user sees at their root, which no read places beyond
  what that user sees;
- while the owner filter is held, a share that owner's content lost with no event (a full sync's coverage is
  incomplete, so no platform unlink takes it): counted apart, as declared;
- a node the platform's unlink took every edge of, which nobody reads and no store can match to its owner any more:
  stored out of scope, counted apart as declared;
- what the same world shows with no filter at all: each world is also run with no filter, and a problem it shows too
  (same stage, user and model, the same items or more) belongs to the event path, not to the filters.

``BOX_SCOPE_EVENT_SEEDS`` (comma-separated; ``a-b`` for a range) picks the seeds; the nightly job passes fresh ones.
``BOX_SCOPE_EVENT_NOFILTER=1`` runs each world with no filter and reports every problem it shows: a regression suite for
the event path itself. ``BOX_SCOPE_EVENT_LOG=<file>`` appends, per seed, the problems allowed as declared or as the
event path's own. A failure names its seed.
"""

from __future__ import annotations

import os
import random
from typing import Any, NamedTuple

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from box_walk_worlds import box_reads, platform_full_sync
from test_box_walk_generated_worlds import no_full_sync_retry_owed, only_by_access_only  # noqa: F401 - autouse fixture
from test_box_walk_generated_worlds import seeds as seeds_from

from app.connectors.core.registry.filters import FilterCollection
from app.sources.client.box import box as box_client

EXTERNAL = "99"
ROLES = ["viewer", "viewer", "editor", "previewer", "uploader", "co-owner"]
# Fixed worlds for every run. 9500212, 9500245 and 9500782 found a held owner filter that did not read a move of an
# owner it leaves out; 9500787 an owner named by Box ID whose records with no drive were put outside and removed.
DEFAULT_SEEDS = "9100001-9100008,9500212,9500245,9500782,9500787"


def seeds() -> list[int]:
    return seeds_from("BOX_SCOPE_EVENT_SEEDS", DEFAULT_SEEDS)


def no_filter() -> bool:
    return bool(os.environ.get("BOX_SCOPE_EVENT_NOFILTER"))


def mail(user_id: str) -> str:
    return f"q{user_id}@acme.test"


def below(api: FakeBoxApi, item_id: str) -> set[str]:
    out = {item_id}
    grew = True
    while grew:
        more = {i for i, it in api.items.items() if it["parent"] in out} - out
        out |= more
        grew = bool(more)
    return out


def chain(api: FakeBoxApi, item_id: str) -> list[str]:
    out, node = [], api.items.get(item_id)
    while node is not None and len(out) < 64:
        out.append(node["id"])
        node = api.items.get(node["parent"])
    return out


class Problem(NamedTuple):
    stage: int
    label: str
    kind: str                   # extra, missing, out-of-scope, stored-out, held-removed, held-mismatch, reindex
    user: str = ""
    model: str = ""
    items: frozenset[str] = frozenset()
    declared: bool = False

    def __str__(self) -> str:
        who = f" {self.user}" if self.user else ""
        model = f"[{self.model}]" if self.model else ""
        return f"{self.label}:{who} {self.kind}{model} {sorted(self.items)}"


def explained(problem: Problem, replay: list[Problem]) -> bool:
    """A problem the same world shows with no filter: the event path's, not the filters'."""
    return problem.kind in ("extra", "missing") and any(
        q.stage == problem.stage and q.kind == problem.kind and q.user == problem.user and q.model == problem.model
        and problem.items <= q.items for q in replay
    )


class World:
    def __init__(self, api: FakeBoxApi, db: FakeBoxRecordsDb, rng: random.Random) -> None:
        self.api, self.db, self.rng = api, db, rng
        self.users = [str(20 + n) for n in range(rng.randint(3, 6))]
        self.pipeshub = [u for u in self.users if rng.random() < 0.75] or self.users[:1]
        for u in self.users:
            api.add_user(u, mail(u), f"U{u}")
            if u in self.pipeshub:
                db.active_emails.add(mail(u))
        self.next_id = 5000
        self.last_unseen = False
        for _ in range(rng.randint(6, 18)):
            self.new_item()
        for _ in range(rng.randint(2, 9)):
            self.share(event=False)

    def owners(self) -> list[str]:
        return [*self.users, EXTERNAL]

    def new_item(self, *, event: bool = False) -> str:
        rng, api = self.rng, self.api
        owner = rng.choice(self.owners()) if not event else rng.choice(self.users)
        folders = [i for i, it in api.items.items() if it["type"] == "folder" and it["owner"] == owner]
        parent = rng.choice(folders) if folders and rng.random() < 0.7 else "0"
        item_id = str(self.next_id)
        self.next_id += 1
        folder = rng.random() < 0.5
        if folder:
            api.add_folder(item_id, f"F{item_id}", owner, parent=parent)
        else:
            api.add_file(item_id, f"f{item_id}.txt", owner, parent=parent)
        if event:
            api.add_event("UPLOAD",
                          {"item_type": "folder" if folder else "file", "item_id": item_id, "item_name": f"n{item_id}",
                           "owned_by": {"type": "user", "id": owner}},
                          created_by={"type": "user", "id": owner, "login": mail(owner)})
        return item_id

    def share(self, *, event: bool) -> str:
        rng, api = self.rng, self.api
        item_id = rng.choice(sorted(api.items))
        owner = api.items[item_id]["owner"]
        grantee = rng.choice([u for u in self.users if u != owner] or self.users)
        if grantee == owner or any(c["accessible_by"]["id"] == grantee for c in api.collaborations.get(item_id, [])):
            return "share skipped"
        role = rng.choice(ROLES)
        access_only = api.items[item_id]["type"] == "folder" and rng.random() < 0.1
        collab = api.collaborate(item_id, grantee, role=role, access_only=access_only)
        if event and owner != EXTERNAL:
            api.add_event("COLLABORATION_INVITE",
                          {"type": "collaboration", "id": collab, "role": role,
                           "item": {"type": api.items[item_id]["type"], "id": item_id},
                           "accessible_by": {"type": "user", "id": grantee, "login": mail(grantee)}},
                          created_by={"type": "user", "id": owner, "login": mail(owner)})
        return f"share {item_id} with {grantee}"

    def unshare(self, *, event: bool) -> str:
        shared = sorted(i for i, c in self.api.collaborations.items() if c)
        if not shared:
            return "unshare skipped"
        item_id = self.rng.choice(shared)
        c = self.api.collaborations[item_id].pop(self.rng.randrange(len(self.api.collaborations[item_id])))
        if event and self.api.items[item_id]["owner"] != EXTERNAL:
            self.api.add_event("COLLABORATION_REMOVE",
                               {"type": "collaboration", "id": c["id"],
                                "item": {"type": self.api.items[item_id]["type"], "id": item_id},
                                "accessible_by": {"type": "user", "id": c["accessible_by"]["id"],
                                                  "login": c["accessible_by"].get("login")}},
                               created_by={"type": "user", "id": self.api.items[item_id]["owner"]})
        return f"unshare {item_id}"

    def move(self, *, event: bool) -> str:
        rng, api = self.rng, self.api
        item_id = rng.choice(sorted(api.items))
        item = api.items[item_id]
        targets = [i for i, it in api.items.items()
                   if it["type"] == "folder" and it["owner"] == item["owner"] and i not in below(api, item_id)]
        item["parent"] = rng.choice([*targets, "0"])
        if event and item["owner"] != EXTERNAL:
            api.add_event("MOVE", {"item_type": item["type"], "item_id": item_id, "item_name": item["name"],
                                        "owned_by": {"type": "user", "id": item["owner"]}},
                          created_by={"type": "user", "id": item["owner"], "login": mail(item["owner"])})
        return f"move {item_id} to {item['parent']}"

    def trash(self, *, event: bool) -> str:
        item_id = self.rng.choice(sorted(self.api.items))
        owner = self.api.items[item_id]["owner"]
        kind = self.api.items[item_id]["type"]
        for i in below(self.api, item_id):
            self.api.items.pop(i)
            self.api.collaborations.pop(i, None)
        if event and owner != EXTERNAL:
            self.api.add_event("DELETE", {"item_type": kind, "item_id": item_id, "owned_by": {"type": "user", "id": owner}},
                               created_by={"type": "user", "id": owner, "login": mail(owner)})
        return f"trash {item_id}"

    def change(self, *, event: bool) -> str:
        if not self.api.items:
            self.last_unseen = False
            return "nothing"
        before = len(self.api.events)
        kind = self.rng.choice(["share", "unshare", "move", "move", "new", "trash"])
        what = f"new {self.new_item(event=event)}" if kind == "new" else getattr(self, kind)(event=event)
        self.last_unseen = event and len(self.api.events) == before and "skipped" not in what
        return what


class Filter:
    """A filter drawn from the world, and the oracle's own reading of what it keeps."""

    def __init__(self, world: World, rng: random.Random, *, applied: bool = True) -> None:
        api = world.api
        self.applied = applied and not no_filter()
        folders = sorted(i for i, it in api.items.items() if it["type"] == "folder")
        self.folder_op = self.owner_op = None
        self.folder_values: list[str] = []
        self.owner_values: list[str] = []
        kind = rng.choice(["fx", "fx", "fi", "ox", "oi", "fx+oi", "fi+ox", "fx-typo", "fi-typo", "oi-typo"])
        # Include by folder is not available: its draws exclude the folders drawn, so each seed keeps its world.
        kind = "fx" + kind[2:] if kind.startswith("fi") else kind
        if kind.startswith("fx") and folders:
            self.folder_op = "not_in"
            self.folder_values = rng.sample(folders, k=min(len(folders), rng.randint(1, 2)))
        if "ox" in kind:
            self.owner_op = "not_in"
            self.owner_values = [rng.choice(world.owners())]
        if "oi" in kind:
            self.owner_op = "in"
            self.owner_values = rng.sample(world.owners(), k=rng.randint(1, len(world.owners())))
        if kind.endswith("typo"):
            if self.folder_op:
                self.folder_values.append("31415926")
            elif self.owner_op:
                self.owner_values.append("nobody@acme.test")
        self.kind = kind
        self.folder_written = [f"https://app.box.com/folder/{v}" if rng.random() < 0.4 else v for v in self.folder_values]
        self.owner_written = [mail(v) if v != EXTERNAL and v.isdigit() and rng.random() < 0.5 else v for v in self.owner_values]

    @classmethod
    def everything(cls) -> Filter:
        f = cls.__new__(cls)
        f.applied, f.folder_op, f.owner_op, f.kind = False, None, None, "cleared"
        f.folder_values, f.owner_values, f.folder_written, f.owner_written = [], [], [], []
        return f

    def describe(self) -> str:
        if not self.applied:
            return f"{self.kind}, not applied"
        return f"{self.kind} folders={self.folder_op}:{self.folder_values} owners={self.owner_op}:{self.owner_values}"

    def values(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if not self.applied:
            return out
        if self.folder_op:
            out["folder_ids"] = {"operator": self.folder_op, "type": "list", "value": self.folder_written}
        if self.owner_op:
            out["owner_ids"] = {"operator": self.owner_op, "type": "list", "value": self.owner_written}
        return out

    def owners_held(self, api: FakeBoxApi) -> bool | None:
        """Whether the owner filter is held; None: not known here (an In owner outside the enterprise is found only
        while a walk meets their content)."""
        if not self.applied or self.owner_op != "in":
            return False
        if any(v not in api.users and v not in {mail(u) for u in api.users} and v != EXTERNAL for v in self.owner_values):
            return True
        return None if EXTERNAL in self.owner_values else False

    def out_by(self, api: FakeBoxApi, item_id: str, part: str) -> bool:
        """Whether this part alone leaves the item out."""
        if not self.applied:
            return False
        item = api.items[item_id]
        if part == "folders":
            return self.folder_op == "not_in" and bool(set(chain(api, item_id)) & set(self.folder_values))
        if self.owner_op:
            return (item["owner"] in self.owner_values) != (self.owner_op == "in")
        return False

    def keeps(self, api: FakeBoxApi, item_id: str) -> bool:
        return not (self.out_by(api, item_id, "folders") or self.out_by(api, item_id, "owners"))


def graph_readable(db: FakeBoxRecordsDb, email: str) -> set[str]:
    """``FakeBoxRecordsDb.readable`` under the graph's rule: a record inherits from its parent only when both are in one
    record group; otherwise from its own group; and a record written to inherit nothing reads by its own grants alone."""
    email = email.lower()
    if email not in db.app_users:
        return set()
    groups = {gid for gid, members in db.group_members.items() if email in [m.lower() for m in members]}

    def granted(permissions: list[Any]) -> bool:
        return any(
            (p.entity_type.value == "USER" and (p.email or "").lower() == email)
            or (p.entity_type.value == "GROUP" and p.external_id in groups)
            or p.entity_type.value == "ORG"
            for p in permissions
        )

    def reads(record: Any, depth: int = 0) -> bool:  # noqa: ANN401
        if granted(list(db.permissions.get(record.external_record_id, {}).values())):
            return True
        if not record.inherit_permissions:
            # No edge to its parent or its drive: what the sweep cuts off, say.
            return False
        parent = db.records.get(record.parent_external_record_id or "")
        if parent is not None and parent.external_record_group_id == record.external_record_group_id:
            return depth < 64 and reads(parent, depth + 1)
        return granted(db.record_group_permissions.get(record.external_record_group_id or "", []))

    return {e for e, r in db.records.items() if reads(r)}


def external_at_a_root(api: FakeBoxApi, item_id: str, pipeshub: list[str]) -> bool:
    """Content of the owner the app cannot act as, at or under an item of theirs a PipesHub user sees at their root
    (shared with them): no read places it beyond what that user sees."""
    if item_id not in api.items or api.items[item_id]["owner"] != EXTERNAL:
        return False
    return any(
        c["accessible_by"]["id"] in pipeshub and c.get("status", "accepted") == "accepted" and not c.get("is_access_only")
        for node in chain(api, item_id) for c in api.collaborations.get(node, [])
    )


def owner_unreadable(api: FakeBoxApi, db: FakeBoxRecordsDb, item_id: str) -> bool:
    record = db.records.get(item_id)
    owner = next((o.source_id for o in (record.owners if record else None) or []), None)
    return owner is not None and owner not in api.users


class Stages:
    def __init__(self, world: World) -> None:
        self.w = world
        self.n = 0
        self.problems: list[Problem] = []
        # A change with no event happened since the last platform full sync: content of an owner the app cannot act as
        # may be stored as it was (the walk's limit), until that full sync's unlink.
        self.stale = False

    def platform_full_sync_ran(self) -> None:
        self.stale = False

    def check(self, f: Filter, label: str, *, silent: bool, held_before: set[str] | None = None,
              connector: Any = None, unseen: bool = False) -> None:  # noqa: ANN401
        """``unseen``: the stage's change had no event (an owner the app cannot act as), so no incremental run sees it."""
        api, db, stage = self.w.api, self.w.db, self.n
        self.n += 1
        out: list[Problem] = []
        scope = getattr(connector, "_scope", None)
        says = bool(scope.owners.missing) if scope is not None else None
        mine = f.owners_held(api)
        held = says if mine is None else mine
        if mine is not None and says is not None and says != mine:
            out.append(Problem(stage, label, "held-mismatch", items=frozenset({f"connector={says}", f"oracle={mine}"})))
        held = bool(held)
        self.stale = self.stale or silent or unseen
        silent = self.stale

        def out_by_settled(i: str) -> bool:
            return f.out_by(api, i, "folders") or (not held and f.out_by(api, i, "owners"))

        for u in self.w.pipeshub:
            allowed = box_reads(api, u)
            for model, have in (("fake", db.readable(mail(u))), ("graph", graph_readable(db, mail(u)))):
                extra = {i for i in have - allowed if not (silent and owner_unreadable(api, db, i))}
                declared = {i for i in extra if held and owner_unreadable(api, db, i)}
                if extra - declared:
                    out.append(Problem(stage, label, "extra", u, model, frozenset(extra - declared)))
                if declared:
                    out.append(Problem(stage, label, "extra", u, model, frozenset(declared), declared=True))
            have = db.readable(mail(u))
            outside = {i for i in have if i in api.items and out_by_settled(i)
                       and not external_at_a_root(api, i, self.w.pipeshub) and not (silent and owner_unreadable(api, db, i))}
            if outside:
                out.append(Problem(stage, label, "out-of-scope", u, items=frozenset(outside)))
            if not held and not unseen:
                missing = {i for i in allowed - have if f.keeps(api, i) and not only_by_access_only(api, u, i)}
                if missing:
                    out.append(Problem(stage, label, "missing", u, "fake", frozenset(missing)))
        stored_out = {i for i in db.records if i in api.items and out_by_settled(i)
                      and not external_at_a_root(api, i, self.w.pipeshub) and not (silent and owner_unreadable(api, db, i))}
        # A node the platform's unlink took every edge of (its stored owner among them) cannot be placed or matched to
        # an owner by any store without a read of its owner, which the app cannot make for an owner outside the
        # enterprise; nobody reads it. It is counted apart, as declared (stored, readable by no one).
        orphans = {i for i in stored_out if i in db.unlinked
                   and not any(i in db.readable(mail(u)) for u in self.w.pipeshub)}
        if stored_out - orphans:
            out.append(Problem(stage, label, "stored-out", items=frozenset(stored_out - orphans)))
        if orphans:
            out.append(Problem(stage, label, "stored-out", items=frozenset(orphans), declared=True))
        if held and held_before is not None:
            lost = {i for i in held_before - set(db.records) if i in api.items and not out_by_settled(i)}
            if lost:
                out.append(Problem(stage, label, "held-removed", items=frozenset(lost)))
        self.problems += out

    async def reindex(self, f: Filter, connector: Any, checkpoints: FakeCheckpointStore, label: str) -> None:  # noqa: ANN401
        """A reindex in a process that never synced: the hook never puts an in-scope record outside, nor anything while
        the owner filter is held that the folder filter keeps, and Box writes or publishes nothing out of scope."""
        api, db, stage = self.w.api, self.w.db, self.n
        self.n += 1
        if not f.applied:
            return
        records = [r for r in [await db.get_record_by_external_id(CONNECTOR_ID, e) for e in sorted(db.records)] if r]
        if not records:
            return
        mine = f.owners_held(api)
        held = bool(connector._scope.owners.missing) if mine is None else mine

        def out_by_settled(i: str) -> bool:
            return f.out_by(api, i, "folders") or (not held and f.out_by(api, i, "owners"))

        fresh = await ready_connector(db, checkpoints, config_service=connector.config_service)
        check = await fresh.records_outside_sync_filters(records, FilterCollection.from_dict(f.values()))
        by_id = {r.id: r.external_record_id for r in records}
        wrongly_out = {by_id[i] for i in check.outside if by_id[i] in api.items and f.keeps(api, by_id[i])}
        if wrongly_out:
            self.problems.append(Problem(stage, label, "reindex: in-scope records put outside", items=frozenset(wrongly_out)))
        held_out = {by_id[i] for i in check.outside if by_id[i] in api.items and not out_by_settled(by_id[i])}
        if held and held_out:
            self.problems.append(Problem(stage, label, "reindex: put outside while held", items=frozenset(held_out)))
        batches = len(db.record_batches)
        await fresh.reindex_records([r for r in records if r.id not in check.outside and r.id not in check.unsure])
        written = {r.external_record_id for batch in db.record_batches[batches:] for r in batch}
        published = {r.external_record_id for r in db.reindexed}
        leaked = {i for i in written | published if i in api.items and out_by_settled(i)
                  and not external_at_a_root(api, i, self.w.pipeshub) and not (self.stale and owner_unreadable(api, db, i))}
        if leaked:
            self.problems.append(Problem(stage, label, "reindex: wrote or published out of scope", items=frozenset(leaked)))
        db.reindexed.clear()


async def run_world(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, seed: int, *,
                    filtered: bool) -> list[Problem]:
    api.reports_has_collaborations = True
    rng = random.Random(seed)
    w = World(api, db, rng)
    stages = Stages(w)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    f = Filter(w, rng, applied=filtered)
    connector.config_service.config["filters"] = {"sync": {"values": f.values()}, "indexing": {"values": {}}}
    before = set(db.records)

    await platform_full_sync(connector, checkpoints, db)
    stages.platform_full_sync_ran()
    stages.check(f, f"filter set ({f.describe()})", silent=False, held_before=before, connector=connector)

    for n in range(3):
        what = w.change(event=True)
        stage_before = set(db.records)
        await connector.run_sync()
        stages.check(f, f"event {n} {what}", silent=False, held_before=stage_before, connector=connector,
                     unseen=w.last_unseen)
    await stages.reindex(f, connector, checkpoints, "reindex after events")

    for _ in range(2):
        what = w.change(event=False)
        checkpoints.sync_points.clear()
        await connector.run_sync()
        stages.check(f, f"walk after silent {what}", silent=True, connector=connector)

    # The filter changes: widened, narrowed, switched or cleared.
    g = Filter(w, rng, applied=filtered) if rng.random() < 0.7 else None
    if g is None:
        connector.config_service.config["filters"] = {"sync": {"values": {}}, "indexing": {"values": {}}}
        await platform_full_sync(connector, checkpoints, db)
        stages.platform_full_sync_ran()
        stages.check(Filter.everything(), "filter cleared", silent=False)
    else:
        before = set(db.records)
        connector.config_service.config["filters"] = {"sync": {"values": g.values()}, "indexing": {"values": {}}}
        await platform_full_sync(connector, checkpoints, db)
        stages.platform_full_sync_ran()
        stages.check(g, f"filter changed to ({g.describe()})", silent=False, held_before=before, connector=connector)
        what = w.change(event=True)
        await connector.run_sync()
        stages.check(g, f"event after change {what}", silent=False, connector=connector, unseen=w.last_unseen)
        await stages.reindex(g, connector, checkpoints, "reindex after the change")
    return stages.problems


@pytest.mark.parametrize("seed", seeds())
async def test_generated_world_with_events_under_a_filter(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
    seed: int,
) -> None:
    if no_filter():
        problems = [p for p in await run_world(box_api, db, checkpoints, seed, filtered=False) if not p.declared]
        assert problems == [], f"seed {seed} with no filter: {[str(p) for p in problems]}"
        return
    problems = await run_world(box_api, db, checkpoints, seed, filtered=True)

    # The same world with no filter, on a fake of its own.
    replay_api = FakeBoxApi()
    monkeypatch.setattr(box_client, "HTTPAdapter", lambda **_pool: replay_api)
    replay = await run_world(replay_api, FakeBoxRecordsDb(), FakeCheckpointStore(), seed, filtered=False)

    unexplained = [p for p in problems if not p.declared and not explained(p, replay)]
    allowed = [p for p in problems if p not in unexplained]
    if allowed and os.environ.get("BOX_SCOPE_EVENT_LOG"):
        with open(os.environ["BOX_SCOPE_EVENT_LOG"], "a") as log:
            for p in allowed:
                log.write(f"{seed}\t{'declared' if p.declared else 'no-filter too'}\t{p}\n")
    assert unexplained == [], f"seed {seed}: {[str(p) for p in unexplained]}"
