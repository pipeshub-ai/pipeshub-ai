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
    return [r for r in records if readable(r, asker)]


# --- conditions: a tree of all_of / any_of / not over atoms ----------------------------------------------------------

def random_tree(rng: random.Random, depth: int = 3) -> dict[str, Any]:
    if depth == 0 or rng.random() < 0.4:
        kind = rng.choice(("status", "priority", "labels", "points_missing"))
        if kind == "status":
            return {"field": "status", "in": rng.sample(STATUSES, rng.randint(1, 2))}
        if kind == "priority":
            return {"field": "priority", "in": rng.sample(PRIORITIES, rng.randint(1, 2))}
        if kind == "labels":
            return {"field": "labels", "in": rng.sample(LABELS, rng.randint(1, 2))}
        return {"field": "points", "missing": rng.random() < 0.5}
    op = rng.choice(("all_of", "any_of", "not"))
    if op == "not":
        return {"not": random_tree(rng, depth - 1)}
    return {op: [random_tree(rng, depth - 1) for _ in range(rng.randint(1, 3))]}


def holds(tree: dict[str, Any], record: Record) -> bool:
    """Every atom here is decided by a stored value, so the reference is two-valued."""
    if "all_of" in tree:
        return all(holds(t, record) for t in tree["all_of"])
    if "any_of" in tree:
        return any(holds(t, record) for t in tree["any_of"])
    if "not" in tree:
        return not holds(tree["not"], record)
    name = tree["field"]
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


def expected(records: list[Record], tree: dict[str, Any], asker: str) -> Expected:
    matched = [r for r in records if readable(r, asker) and holds(tree, r)]
    by_status: dict[str, int] = {}
    for r in matched:
        by_status[r.status] = by_status.get(r.status, 0) + 1
    return Expected(len(matched), frozenset(r.id for r in matched), by_status)
