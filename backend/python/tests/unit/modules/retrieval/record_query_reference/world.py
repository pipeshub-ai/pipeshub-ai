"""A seeded world of records with grants, the readable set each asker has, and a
naive evaluator of the conditions this suite generates.

Written from the record query's documented semantics, not from its code: this
module imports nothing from the record query, the access check or a graph
provider, so a bug there cannot hide in the reference too. See
``docs/record-query.md`` (Permissions).
"""

from __future__ import annotations

import datetime as dt
import random
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

# A string no generated value contains, put in every field of a record the
# restricted asker cannot read; it must never reach that asker's answer.
SENTINEL = "zz-hidden-canary-7f3a"

ORG = "org-1"
RECORD_LEVEL_APP = "app-rec"  # records grant access one by one
APP_LEVEL_APP = "app-all"  # reaching the app grants every record it syncs
DEMO_APP = "app-demo"  # sample data every member reaches, until it is switched off
APP_LEVEL_APPS = frozenset({APP_LEVEL_APP, DEMO_APP})
STATUSES = ("OPEN", "IN_PROGRESS", "DONE", "BLOCKED")
# The state category sync stores for each status; a status it cannot map stores none.
CATEGORY_OF = {"OPEN": "open", "IN_PROGRESS": "in_progress", "BLOCKED": "in_progress", "DONE": "done"}
UNMAPPED_STATUS = "PARKED_BY_VENDOR"
# What is not kept for a kind, whatever its source has. The labels of a mail and the resolution of a comment are kept, not read.
NOT_KEPT = {"FILE": ("labels", "state_category"), "MAIL": ("state_category",), "COMMENT": ("labels",)}
OUTSIDE = "outside"  # what a condition on such a field says of the record: no match, also when it is negated
CATEGORIES = ("not_started", "in_progress", "open", "done")
PRIORITIES = ("HIGH", "MEDIUM", "LOW")
LABELS = ("alpha", "beta", "gamma")

ADMIN, RESTRICTED, NO_ACCESS = "u-admin", "u-restricted", "u-none"
ASKERS = (ADMIN, RESTRICTED, NO_ACCESS)
COLLEAGUE = "u-colleague"
# Accounts by id. Two accounts with one email, whatever its case, are one person.
EMAILS = {ADMIN: "admin@org.test", RESTRICTED: "restricted@org.test", "u-restricted-2": "Restricted@Org.test",
          NO_ACCESS: "none@org.test", COLLEAGUE: "colleague@org.test"}
ASSIGNEE, REPORTER = "ASSIGNED_TO", "REPORTED_BY"

# One instant at which the calendar date is not the same everywhere: 14 June in Los Angeles, 15 June in the others.
NOW = dt.datetime(2026, 6, 15, 5, 30, tzinfo=dt.UTC)
ZONES = ("UTC", "America/Los_Angeles", "Pacific/Auckland")
# Nested groups: the restricted asker is in the child group, the child group in the parent.
MEMBER_OF = {RESTRICTED: ("g-child",), "g-child": ("g-parent",), ADMIN: ("g-admins",)}
# Who reaches the app-level connector at all.
APP_GRANTS = {ADMIN: frozenset({APP_LEVEL_APP, DEMO_APP}), RESTRICTED: frozenset({DEMO_APP}),
              NO_ACCESS: frozenset({DEMO_APP})}


@dataclass(frozen=True)
class Container:
    id: str
    parent: str | None
    grants: frozenset[str]
    inherits: bool = True  # False: an inheritance break, the parent's grants stop here


# A readable tree, a break under it, and a hidden container above one the restricted asker can read.
_CONTAINERS = (
    Container("c-team", None, frozenset({"g-parent", "g-admins"})),
    Container("c-break", "c-team", frozenset({"g-admins"}), inherits=False),
    Container(f"c-{SENTINEL}", None, frozenset({"g-admins"})),
    Container("c-under-hidden", f"c-{SENTINEL}", frozenset({RESTRICTED, "g-admins"}), inherits=False),
    Container("c-app", None, frozenset()),
    Container("c-demo", None, frozenset()),
)
# Containers below those: most hold no grants of their own, only what comes from above, or from two above. Only ``generate_work`` puts records
# in them: ``generate`` draws from the ones above, so a seed keeps the world its answers were measured on.
NESTED = (
    Container("c-team-sub", "c-team", frozenset()),
    Container("c-below-break", "c-break", frozenset()),
    Container("c-shared-sub", f"c-{SENTINEL}", frozenset({NO_ACCESS, "g-child"})),
    Container("c-shared-deep", "c-shared-sub", frozenset()),
)
CONTAINERS = {c.id: c for c in (*_CONTAINERS, *NESTED)}
CONTAINER_APPS = {"c-app": APP_LEVEL_APP, "c-demo": DEMO_APP}  # every other container is the record-level app's


@dataclass
class Record:
    id: str
    app: str
    container: str
    status: str | None
    priority: str | None
    labels: tuple[str, ...]
    points: float | None
    updated: int
    direct: frozenset[str] = frozenset()
    inherits: bool = True
    name: str = ""
    people: list[dict[str, str]] = field(default_factory=list)
    # The record directly above this one in its source's hierarchy (an epic above a story), always an earlier record.
    parent: str | None = None
    # The due date, in UTC, and its time of day from a source that keeps one: without a time it is a calendar date.
    due: dt.date | None = None
    due_time: dt.time | None = None
    # A record of another kind has no status, priority, labels, points or due date, and no source says who holds a role on it.
    kind: str = "TICKET"  # or FILE, MAIL, COMMENT
    # The state category stored with the status; None: the source's status maps to none, so where it stands is unknown.
    category: str | None = None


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
    if record.app in APP_LEVEL_APPS:
        return record.app in APP_GRANTS[user]
    acl = record.direct | (_container_grants(record.container) if record.inherits else frozenset())
    return bool(acl & principals(user))


def reaches_container(container_id: str, user: str) -> bool:
    """Whether the user may be shown the container itself; a record shared with them alone does not open it."""
    if container_id not in CONTAINERS:
        return False
    app = CONTAINER_APPS.get(container_id)
    return app in APP_GRANTS[user] if app else bool(_container_grants(container_id) & principals(user))


def in_container(container_id: str, named: str) -> bool:
    """Whether the container is the named one or lies anywhere below it."""
    at: str | None = container_id
    while at is not None:
        if at == named:
            return True
        at = CONTAINERS[at].parent
    return False


def same_person(user: str) -> frozenset[str]:
    """Every account of the person this id names; an id that names no account stands for itself."""
    email = EMAILS.get(user, "").casefold()
    return frozenset({user, *(i for i, e in EMAILS.items() if email and e.casefold() == email)})


def readable_ids(records: list[Record], user: str) -> frozenset[str]:
    return frozenset(r.id for r in records if readable(r, user))


def generate(seed: int, size: int = 40) -> list[Record]:
    rng = random.Random(seed)
    records = []
    for i in range(size):
        app = APP_LEVEL_APP if rng.random() < 0.15 else RECORD_LEVEL_APP
        container = "c-app" if app == APP_LEVEL_APP else rng.choice(
            [c.id for c in _CONTAINERS if c.id not in CONTAINER_APPS])
        records.append(Record(
            id=f"r{seed}-{i:03d}", app=app, container=container, status=rng.choice(STATUSES),
            priority=rng.choice(PRIORITIES), labels=tuple(sorted(rng.sample(LABELS, rng.randint(0, 2)))),
            points=None if rng.random() < 0.3 else float(rng.randint(1, 8)), updated=1_000_000 + rng.randint(0, 10**6),
            direct=frozenset({RESTRICTED}) if rng.random() < 0.15 else frozenset(),
            inherits=rng.random() >= 0.15, name=f"Item {i}",
            parent=records[rng.randrange(i)].id if i and rng.random() < 0.6 else None,
        ))
        records[-1].category = CATEGORY_OF[records[-1].status]
    return records


def generate_work(seed: int, size: int = 40) -> list[Record]:
    """``generate``'s records with what work tiles read: due dates, people, statuses that map to no state category,
    some records of the demo app, access that comes from a container above, records shared with a group directly, due dates
    with a time of day, and some files. A record's parent is in its own source, as in every real one. Each stream after the
    first draws what was added later, so that a seed keeps what the earlier ones drew for it."""
    rng = random.Random(seed * 15_485_863 + 5)
    shares = random.Random(seed * 49_979_687 + 3)
    kinds = random.Random(seed * 86_028_121 + 9)
    others = random.Random(seed * 67_867_979 + 7)
    records: list[Record] = []
    by_id: dict[str, Record] = {}
    for base in generate(seed, size):
        demo = rng.random() < 0.15
        unmapped = rng.random() < 0.12
        due = None if rng.random() < 0.25 else NOW.date() + dt.timedelta(days=rng.randint(-45, 45))
        if rng.random() < 0.15:
            due = NOW.date() + dt.timedelta(days=rng.choice((-1, 0, 1)))
        held = [(role, person) for role, share in ((ASSIGNEE, 0.7), (REPORTER, 0.4)) if rng.random() < share
                for person in rng.sample(sorted(EMAILS), rng.choice((1, 1, 2)))]
        record = replace(
            base, app=DEMO_APP if demo else base.app, container="c-demo" if demo else base.container, due=due,
            status=UNMAPPED_STATUS if unmapped else base.status, category=None if unmapped else base.category,
            people=[person_on(role, person) for role, person in held],
        )
        if record.app == RECORD_LEVEL_APP:
            if shares.random() < 0.3:
                record.container = shares.choice(NESTED).id
            if shares.random() < 0.12:
                record.direct |= {shares.choice(("g-child", "g-parent", "g-admins"))}
        if record.due and kinds.random() < 0.2:
            record.due_time = kinds.choice(DUE_TIMES)
        if kinds.random() < 0.08:
            record = as_file(record, others.choice(("FILE", "FILE", "MAIL", "COMMENT")))
        parent = by_id.get(record.parent or "")
        record.parent = parent.id if parent is not None and parent.app == record.app and parent.kind == "TICKET" else None
        by_id[record.id] = record
        records.append(record)
    return records


# In UTC. The first is the day before in Los Angeles, the second the first instant of the next day in Auckland.
DUE_TIMES = (dt.time(3), dt.time(12), dt.time(23, 30))


def as_file(record: Record, kind: str = "FILE") -> Record:
    return replace(record, kind=kind, status=None, priority=None, labels=(), points=None, people=[], parent=None, due=None,
                   due_time=None, category=None)


def person_on(role: str, person: str) -> dict[str, str]:
    return {"role": role, "id": person, "name": person.removeprefix("u-").title(), "email": EMAILS[person]}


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
        # Below a file and a ticket at once is refused: the two keep what is below them in different ways.
        tickets = [r for r in records if r.kind == "TICKET"]
        return {"field": "parent", "in": [r.id for r in rng.sample(tickets, rng.randint(1, 3))]}
    return None


def hierarchy_members(records: list[Record], cond: dict[str, Any] | None, asker: str) -> frozenset[str] | None:
    """The records a hierarchy condition keeps; None when there is none."""
    if cond is None:
        return None
    if "inside" in cond:
        return within(records, cond["inside"]["id"], cond["inside"]["depth"], asker)
    return frozenset().union(*(within(records, root, 1, asker) for root in cond["in"]))


# --- conditions: a tree of all_of / any_of / not over atoms ----------------------------------------------------------

ATOMS = ("status", "priority", "labels", "points_missing", "parent_missing")
WORK_ATOMS = (*ATOMS, "state_category", "due", "due", "due_missing", "assignee")
DUE_RANGES = ({"to": "today-1d"}, {"from": "today"}, {"from": "today", "to": "today+7d"}, {"from": "today-2w"},
              {"to": "2026-06-15"})


def random_tree(rng: random.Random, depth: int = 3, atoms: tuple[str, ...] = ATOMS) -> dict[str, Any]:
    if depth == 0 or rng.random() < 0.4:
        kind = rng.choice(atoms)
        if kind == "state_category":
            return {"field": "state_category", "in": rng.sample(CATEGORIES, rng.randint(1, 3))}
        if kind == "due":
            return {"field": "due", **rng.choice(DUE_RANGES)}
        if kind == "due_missing":
            return {"field": "due", "missing": rng.random() < 0.5}
        if kind == "assignee":
            return {"person": {"role": "assignee", "ids": [rng.choice(("me", COLLEAGUE))]}}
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
        return {"not": random_tree(rng, depth - 1, atoms)}
    return {op: [random_tree(rng, depth - 1, atoms) for _ in range(rng.randint(1, 3))]}


def today_in(zone: str) -> dt.date:
    return NOW.astimezone(ZoneInfo(zone)).date()


def day_named(bound: str, today: dt.date) -> dt.date:
    """The calendar date a bound names: a written date, or today moved by whole days or weeks."""
    if not bound.startswith("today"):
        return dt.date.fromisoformat(bound)
    moved = bound.removeprefix("today")
    return today + int(moved[:-1]) * dt.timedelta(days={"d": 1, "w": 7}[moved[-1]]) if moved else today


_ROLE_OF = {ASSIGNEE: "assignee", REPORTER: "reporter"}


def _due_holds(cond: dict[str, Any], record: Record, zone: str) -> bool:
    """A due date without a time is a calendar date, compared with the day the bound names. One with a time is an instant,
    and the bound a whole day: the asker's own for today, a day in UTC for a written date."""
    if record.due is None:
        return False
    days = {side: day_named(cond[side], today_in(zone)) for side in ("from", "to") if side in cond}
    if record.due_time is None:
        return days.get("from", record.due) <= record.due <= days.get("to", record.due)
    at = dt.datetime.combine(record.due, record.due_time, tzinfo=dt.UTC)

    def begins(side: str, day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, dt.time(), tzinfo=ZoneInfo(zone) if cond[side].startswith("today") else dt.UTC)

    return ("from" not in days or begins("from", days["from"]) <= at) and (
        "to" not in days or at < begins("to", days["to"] + dt.timedelta(days=1)))


def holds(
    tree: dict[str, Any], record: Record, parent: str | None = None, *, asker: str = "", zone: str = "UTC",
) -> bool | str | None:
    """Whether the condition holds; None when the record does not say, OUTSIDE when it asks for what is not kept
    for the record's kind. Sync writes a ticket's values, so one without a value has none; only its state category and its due
    date can be unsaid. A record
    that is no ticket does not say who holds no role, nor what its source keeps of labels or a state and nobody reads.
    Beside others a condition the record is outside of counts for less than one that may still turn out either way:
    ``settled`` says when it decides. ``parent`` is the record's parent as the asker sees it, ``zone`` where their today is read.
    A condition this evaluator does not know is refused: it decides no answer by chance."""
    def part(t: dict[str, Any]) -> bool | str | None:
        return holds(t, record, parent, asker=asker, zone=zone)

    def says_in(value: str | None) -> bool:
        return value is not None and value.upper() in {v.upper() for v in tree["in"]}

    if "all_of" in tree:
        found = [part(t) for t in tree["all_of"]]
        return False if False in found else None if None in found else OUTSIDE if OUTSIDE in found else True
    if "any_of" in tree:
        found = [part(t) for t in tree["any_of"]]
        return True if True in found else None if None in found else OUTSIDE if OUTSIDE in found else False
    if "not" in tree:
        inner = part(tree["not"])
        return inner if inner in (None, OUTSIDE) else not inner
    if "person" in tree:
        role = tree["person"].get("role")
        if "missing" in tree["person"]:
            held = any(role == _ROLE_OF[p["role"]] for p in record.people)
            return None if not held and record.kind != "TICKET" else held is not tree["person"]["missing"]
        wanted = frozenset().union(*(same_person(asker if i == "me" else i) for i in tree["person"]["ids"]))
        return any(p["id"] in wanted and role in (None, _ROLE_OF[p["role"]]) for p in record.people)
    asked = (tree.get("field"), "missing" if "missing" in tree else "in" if "in" in tree else "range")
    if asked[0] == "due" and record.kind == "TICKET" and record.due is None:
        # The world's source is not one known to store a due date on every ticket it writes: a ticket without one may
        # have one at its source, for "missing" and a range alike.
        return None
    if asked[1] == "missing" and asked[0] in ("due", "parent", "points"):
        return ({"due": record.due, "parent": parent, "points": record.points}[asked[0]] is None) is tree["missing"]
    if asked == ("due", "range"):
        return _due_holds(tree, record, zone)
    if asked == ("record_type", "in"):
        return says_in(record.kind)
    if asked[1] == "in" and asked[0] in NOT_KEPT.get(record.kind, ()):
        return OUTSIDE
    if asked == ("state_category", "in"):
        return None if record.category is None else says_in(record.category)
    if asked == ("labels", "in"):
        return any(map(says_in, record.labels)) if record.kind == "TICKET" else None
    if asked in (("status", "in"), ("priority", "in")):
        return says_in(record.status if asked[0] == "status" else record.priority)
    raise ValueError(f"not a condition the reference reads at this place: {tree}")


def settled(found: Iterable[bool | str | None]) -> bool | None:
    """What the conditions that must all hold say together. Outside one of them the record is no match, whatever is not
    known of the others."""
    found = list(found)
    return False if False in found or OUTSIDE in found else None if None in found else True


def that_must_hold(where: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """The conditions of ``where``, those of an all_of among them each on its own."""
    for cond in where:
        if "all_of" in cond:
            yield from that_must_hold(cond["all_of"])
        else:
            yield cond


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
               and holds(tree, r, readable_parent(records, r, asker)) is True]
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
