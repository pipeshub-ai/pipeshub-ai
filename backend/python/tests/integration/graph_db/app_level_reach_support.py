"""The world and the expectations of the app-level reach tests: an app that opens every record (APP_LEVEL) read whole admits a non-member the
walk down the hierarchy from the app reaches as one set, and asks the access check of every other non-member. Run on each store by
``test_app_level_reach_set_real_backends.py`` (Neo4j, ArangoDB) and ``postgres/test_app_level_reach_set_pg.py``.

The read must equal what ``check_access`` admits, record by record, before and after an edge is removed and a record is deleted; the records
the walk reaches must never be handed to the check; and the check still decides every other non-member."""

from __future__ import annotations

from tests.permissions.model import Gate, Grant, Node, Parent, Principal, World

VIEWER = "u"
DEPTH = 50      # the access check's walk from the app goes this many hierarchy hops

# Reached by the walk from A: under a group, under a group under it, as an attachment of a record, DEPTH hops down.
REACHED = ("inS", "f", "att", "rev", "gone", f"x{DEPTH}")
# No hierarchy parent and no record group: only a grant on it admits it. ``gorph`` is granted to the viewer, ``orph`` is not.
GRANTED_ALONE = "gorph"
# Never admitted: no edge at all, under a group that is not under A, under a deleted group, deleted, a placeholder, only a hierarchy child of a
# declared group, one hop past DEPTH, of another org; ``gph`` is a placeholder under S the viewer holds a grant on.
DENIED = ("orph", "sib", "underdel", "delrec", "ph", "gph", "inG", f"x{DEPTH + 1}", "foreign")
# Removed from under S (``rev``) and deleted (``gone``) between the two reads: admitted by the first only.
CHANGED = ("rev", "gone")
# A group deleted at the source (kept for the trash): set after the load, the world model has no such field. Whether the walk goes through it is
# each store's access check's to say; the read must agree with it.
DELETED_AT_SOURCE = "Dsg"


def world() -> World:
    chain = [Node(f"C{i}", "group", connector="A", parents=(Parent(f"C{i - 1}" if i > 1 else "A"),)) for i in range(1, DEPTH + 1)]
    return World(principals=(Principal(VIEWER),), gates=(Gate(VIEWER, "A"),), grants=(Grant(VIEWER, GRANTED_ALONE), Grant(VIEWER, "gph")), nodes=(
        Node("A", "app", model="APP_LEVEL"),
        Node("m", "record", connector="A", rule="RESTRICTED", belongs=("A",)),
        Node("S", "group", connector="A", rule="RESTRICTED", parents=(Parent("A"),), belongs=("A",)),
        Node("inS", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),)),
        Node("T", "group", connector="A", rule="RESTRICTED", parents=(Parent("S"),)),
        Node("f", "record", connector="A", rule="RESTRICTED", parents=(Parent("T"),)),
        Node("att", "record", connector="A", rule="RESTRICTED", parents=(Parent("f", "ATTACHMENT"),)),
        Node("rev", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),)),
        Node("gone", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),)),
        *chain,
        Node(f"x{DEPTH}", "record", connector="A", rule="RESTRICTED", parents=(Parent(f"C{DEPTH - 1}"),)),
        Node(f"x{DEPTH + 1}", "record", connector="A", rule="RESTRICTED", parents=(Parent(f"C{DEPTH}"),)),
        Node("orph", "record", connector="A", rule="RESTRICTED"),
        Node(GRANTED_ALONE, "record", connector="A"),
        # an inheritance edge to A and nothing else (no hierarchy parent, no membership): whatever check_access says of it, the read says
        Node("inh", "record", connector="A", inherits=("A",)),
        Node("Z", "group", connector="A", rule="RESTRICTED"),
        Node("sib", "record", connector="A", rule="RESTRICTED", parents=(Parent("Z"),)),
        Node("Dg", "group", connector="A", rule="RESTRICTED", parents=(Parent("A"),), deleted=True),
        Node("underdel", "record", connector="A", rule="RESTRICTED", parents=(Parent("Dg"),)),
        Node("delrec", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),), deleted=True),
        Node("ph", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),), placeholder=True),
        Node("gph", "record", connector="A", parents=(Parent("S"),), placeholder=True),
        Node("G", "group", connector="A", model="RECORD_GROUP_LEVEL", rule="RESTRICTED", parents=(Parent("A"),)),
        Node("inG", "record", connector="A", rule="RESTRICTED", parents=(Parent("G"),)),
        Node("inGb", "record", connector="A", rule="RESTRICTED", parents=(Parent("G"),), belongs=("G",)),
        Node("Dsg", "group", connector="A", rule="RESTRICTED", parents=(Parent("A"),)),
        Node("underdsg", "record", connector="A", rule="RESTRICTED", parents=(Parent("Dsg"),)),
        Node("foreign", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),), org="X"),
    ))


def records(w: World) -> list[str]:
    return [n.id for n in w.nodes if n.kind == "record"]


def findings(read: dict[str, str], admitted: set[str], handed: list[str], *, changed: bool, asks_ungranted: bool = False) -> list[str]:
    """What is wrong with one read: ``read`` the ``{vrid: record}`` it answered, ``admitted`` the records check_access admits, ``handed``
    the records the read asked check_access about (local ids). ``asks_ungranted``: the store asks check_access even of a record only a grant
    the user does not hold could admit (PostgreSQL); otherwise it must not."""
    out: list[str] = []
    want = {f"v-{r}": r for r in admitted}
    if read != want:
        out.append(f"read {sorted(read.values())} != check_access {sorted(want.values())}")
    reached = set(REACHED) - (set(CHANGED) if changed else set())
    if missing := reached - admitted:
        out.append(f"the walk from the app reaches {sorted(missing)}, but check_access does not admit them")
    if over := (set(DENIED) | (set(CHANGED) if changed else set())) & (admitted | set(read.values())):
        out.append(f"admitted although nothing places them under the app: {sorted(over)}")
    if asked := (reached | {"m"}) & set(handed):
        out.append(f"asked check_access about records the read admits as a set: {sorted(asked)}")
    if GRANTED_ALONE not in admitted:
        out.append(f"check_access does not admit {GRANTED_ALONE}, which only its grant places under the app")
    if missed := {"sib", GRANTED_ALONE} - set(handed):
        out.append(f"not asked of check_access although only it decides them: {sorted(missed)}")
    if not asks_ungranted and "orph" in handed:
        out.append("asked check_access about a record only a grant the user does not hold could admit")
    return out
