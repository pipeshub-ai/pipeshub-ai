"""A seeded world of records with grants, the readable set each asker has, and a
naive evaluator of the conditions this suite generates.

Written from the record query's documented semantics, not from its code: this
module imports nothing from the record query, the access check or a graph
provider, so a bug there cannot hide in the reference too. See
``docs/record-query.md`` (Permissions).
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

# A string no generated value contains, put in every field of a record the
# restricted asker cannot read; it must never reach that asker's answer.
SENTINEL = "zz-hidden-canary-7f3a"

ORG = "org-1"
RECORD_LEVEL_APP = "app-rec"  # records grant access one by one
APP_LEVEL_APP = "app-all"  # reaching the app grants every record it syncs
STATUSES = ("OPEN", "IN_PROGRESS", "DONE", "BLOCKED")
PRIORITIES = ("HIGH", "MEDIUM", "LOW")
LABELS = ("alpha", "beta", "gamma")

ADMIN, RESTRICTED, NO_ACCESS = "u-admin", "u-restricted", "u-none"
ASKERS = (ADMIN, RESTRICTED, NO_ACCESS)
# Nested groups: the restricted asker is in the child group, the child group in the parent.
MEMBER_OF = {RESTRICTED: ("g-child",), "g-child": ("g-parent",), ADMIN: ("g-admins",)}
# Who reaches the app-level connector at all.
APP_GRANTS = {ADMIN: frozenset({APP_LEVEL_APP}), RESTRICTED: frozenset(), NO_ACCESS: frozenset()}


@dataclass(frozen=True)
class Container:
    id: str
    parent: str | None
    grants: frozenset[str]
    inherits: bool = True  # False: an inheritance break, the parent's grants stop here


# A readable tree, a break under it, and a hidden container above one the restricted asker can read.
CONTAINERS = {c.id: c for c in (
    Container("c-team", None, frozenset({"g-parent", "g-admins"})),
    Container("c-break", "c-team", frozenset({"g-admins"}), inherits=False),
    Container(f"c-{SENTINEL}", None, frozenset({"g-admins"})),
    Container("c-under-hidden", f"c-{SENTINEL}", frozenset({RESTRICTED, "g-admins"}), inherits=False),
    Container("c-app", None, frozenset()),
)}


@dataclass
class Record:
    id: str
    app: str
    container: str
    status: str
    priority: str
    labels: tuple[str, ...]
    points: float | None
    updated: int
    direct: frozenset[str] = frozenset()
    inherits: bool = True
    name: str = ""
    people: list[dict[str, str]] = field(default_factory=list)
    # The record directly above this one in its source's hierarchy (an epic above a story), always an earlier record.
    parent: str | None = None


def principals(user: str) -> frozenset[str]:
    """The user and every group they are in, nested groups included."""
    seen, todo = {user}, [user]
    while todo:
        for group in MEMBER_OF.get(todo.pop(), ()):
            if group not in seen:
                seen.add(group)
                todo.append(group)
    return frozenset(seen)


def _container_grants(container_id: str) -> frozenset[str]:
    container = CONTAINERS[container_id]
    inherited = _container_grants(container.parent) if container.inherits and container.parent else frozenset()
    return container.grants | inherited


def readable(record: Record, user: str) -> bool:
    if record.app == APP_LEVEL_APP:
        return APP_LEVEL_APP in APP_GRANTS[user]
    acl = record.direct | (_container_grants(record.container) if record.inherits else frozenset())
    return bool(acl & principals(user))


def readable_ids(records: list[Record], user: str) -> frozenset[str]:
    return frozenset(r.id for r in records if readable(r, user))


def generate(seed: int, size: int = 40) -> list[Record]:
    rng = random.Random(seed)
    records = []
    for i in range(size):
        app = APP_LEVEL_APP if rng.random() < 0.15 else RECORD_LEVEL_APP
        container = "c-app" if app == APP_LEVEL_APP else rng.choice(
            [c for c in CONTAINERS if c != "c-app"])
        records.append(Record(
            id=f"r{seed}-{i:03d}", app=app, container=container, status=rng.choice(STATUSES),
            priority=rng.choice(PRIORITIES), labels=tuple(sorted(rng.sample(LABELS, rng.randint(0, 2)))),
            points=None if rng.random() < 0.3 else float(rng.randint(1, 8)), updated=1_000_000 + rng.randint(0, 10**6),
            direct=frozenset({RESTRICTED}) if rng.random() < 0.15 else frozenset(),
            inherits=rng.random() >= 0.15, name=f"Item {i}",
            parent=records[rng.randrange(i)].id if i and rng.random() < 0.6 else None,
        ))
    return records


def with_canaries(records: list[Record], asker: str) -> list[Record]:
    """``records`` with the sentinel in every free-text field of each record ``asker`` cannot read."""
    out = []
    for r in records:
        if readable(r, asker):
            out.append(r)
            continue
        out.append(Record(**{**r.__dict__, "name": f"{SENTINEL} name", "labels": (*r.labels, SENTINEL),
                             "people": [{"role": "ASSIGNED_TO", "id": f"p-{SENTINEL}", "name": SENTINEL}]}))
    return out


def without_unreadable(records: list[Record], asker: str) -> list[Record]:
    """The hidden twin: the world as it would be if ``asker``'s unreadable records did not exist."""
    kept = readable_ids(records, asker)
    return [Record(**{**r.__dict__, "parent": r.parent if r.parent in kept else None}) for r in records if r.id in kept]


# --- hierarchy: what the asker can reach -----------------------------------------------------------------------------

def readable_parent(records: list[Record], record: Record, asker: str) -> str | None:
    """A record's parent as the asker sees it: one they cannot open reads as none."""
    by_id = {r.id: r for r in records}
    parent = by_id.get(record.parent) if record.parent else None
    return parent.id if parent is not None and readable(parent, asker) else None


def within(records: list[Record], root: str, depth: int, asker: str) -> frozenset[str]:
    """The records below ``root``, ``depth`` levels down, reached only through records the asker can open; nothing
    when they cannot open the root."""
    by_id = {r.id: r for r in records}
    if root not in by_id or not readable(by_id[root], asker):
        return frozenset()
    found: set[str] = set()
    frontier = {root}
    for _ in range(depth):
        frontier = {r.id for r in records if r.parent in frontier and readable(r, asker)} - found
        found |= frontier
    return frozenset(found)


def random_hierarchy(rng: random.Random, records: list[Record]) -> dict[str, Any] | None:
    """A top-level hierarchy condition over ``records``, or None: inside a record, or parent in some records."""
    roll = rng.random()
    if roll < 0.2:
        return {"inside": {"id": rng.choice(records).id, "depth": rng.choice((1, 2, 8))}}
    if roll < 0.35:
        return {"field": "parent", "in": [r.id for r in rng.sample(records, rng.randint(1, 3))]}
    return None


def hierarchy_members(records: list[Record], cond: dict[str, Any] | None, asker: str) -> frozenset[str] | None:
    """The records a hierarchy condition keeps; None when there is none."""
    if cond is None:
        return None
    if "inside" in cond:
        return within(records, cond["inside"]["id"], cond["inside"]["depth"], asker)
    return frozenset().union(*(within(records, root, 1, asker) for root in cond["in"]))


# --- conditions: a tree of all_of / any_of / not over atoms ----------------------------------------------------------

def random_tree(rng: random.Random, depth: int = 3) -> dict[str, Any]:
    if depth == 0 or rng.random() < 0.4:
        kind = rng.choice(("status", "priority", "labels", "points_missing", "parent_missing"))
        if kind == "status":
            return {"field": "status", "in": rng.sample(STATUSES, rng.randint(1, 2))}
        if kind == "priority":
            return {"field": "priority", "in": rng.sample(PRIORITIES, rng.randint(1, 2))}
        if kind == "labels":
            return {"field": "labels", "in": rng.sample(LABELS, rng.randint(1, 2))}
        if kind == "parent_missing":
            return {"field": "parent", "missing": rng.random() < 0.5}
        return {"field": "points", "missing": rng.random() < 0.5}
    op = rng.choice(("all_of", "any_of", "not"))
    if op == "not":
        return {"not": random_tree(rng, depth - 1)}
    return {op: [random_tree(rng, depth - 1) for _ in range(rng.randint(1, 3))]}


def holds(tree: dict[str, Any], record: Record, parent: str | None = None) -> bool:
    """Every atom here is decided by a stored value, so the reference is two-valued. ``parent`` is the record's parent
    as the asker sees it."""
    if "all_of" in tree:
        return all(holds(t, record, parent) for t in tree["all_of"])
    if "any_of" in tree:
        return any(holds(t, record, parent) for t in tree["any_of"])
    if "not" in tree:
        return not holds(tree["not"], record, parent)
    name = tree["field"]
    if name == "parent":
        return (parent is None) is tree["missing"]
    if name == "points":
        return (record.points is None) is tree["missing"]
    wanted = {v.upper() for v in tree["in"]}
    if name == "labels":
        return bool({v.upper() for v in record.labels} & wanted)
    return getattr(record, name).upper() in wanted


@dataclass(frozen=True)
class Expected:
    total: int
    ids: frozenset[str]
    by_status: dict[str, int]
    # Matched records by the parent the asker sees; None holds those with no parent they can open.
    by_parent: dict[str | None, int]
    # An inside or parent-in walk from a root the asker can open that reached no record they can open: the source
    # has not declared how it holds sub-items, so its zero is not a confirmed one. A root they cannot open names
    # nothing, so says nothing.
    unconfirmed_zero: bool = False


def expected(
    records: list[Record], tree: dict[str, Any], asker: str, hierarchy: dict[str, Any] | None = None,
) -> Expected:
    members = hierarchy_members(records, hierarchy, asker)
    matched = [r for r in records if readable(r, asker) and (members is None or r.id in members)
               and holds(tree, r, readable_parent(records, r, asker))]
    by_status: dict[str, int] = {}
    by_parent: dict[str | None, int] = {}
    for r in matched:
        by_status[r.status] = by_status.get(r.status, 0) + 1
        key = readable_parent(records, r, asker)
        by_parent[key] = by_parent.get(key, 0) + 1
    roots = [] if hierarchy is None else [hierarchy["inside"]["id"]] if "inside" in hierarchy else hierarchy["in"]
    any_root = any(r.id in roots and readable(r, asker) for r in records)
    return Expected(len(matched), frozenset(r.id for r in matched), by_status, by_parent,
                    unconfirmed_zero=members is not None and not members and any_root)
