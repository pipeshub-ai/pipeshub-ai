"""One logical work world, built as a Jira-shaped and a Linear-shaped graph.

The two sources record the same plan differently: a Jira epic holds its
stories over PARENT_CHILD (written from the parent field or, on older sites,
the epic-link field), and a Linear project holds its issues over a record
link that points from the issue to the project. Both hold sub-items over
PARENT_CHILD and sprint or cycle membership as a property of each issue. Each
builder returns the graph, the declaration its connector would make, and the
map from logical names to record ids, so a question asked of both worlds can
be compared by logical name.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.modules.retrieval.record_query.membership import (
    ConnectorDeclaration,
    DeclaredMembership,
    LinkDirection,
    Membership,
)
from app.modules.retrieval.record_types import MembershipKind
from tests.unit.modules.retrieval.record_query_conformance.graph import Node, WorkGraph

JIRA, LINEAR = "jira-site", "linear-workspace"
PROJECT_RELATION = "IN_PROJECT"


@dataclass(frozen=True)
class Item:
    name: str
    state: str = "open"
    # The logical container (Jira epic, Linear project) or the item above this one.
    under: str | None = None
    sprint: str | None = None
    readable: bool = True
    # Joined to its epic by the epic-link field rather than the parent field (Jira only; the graph edge is the same).
    epic_link: bool = False


@dataclass(frozen=True)
class Plan:
    containers: tuple[str, ...]
    sprints: tuple[str, ...]
    items: tuple[Item, ...]


@dataclass
class World:
    graph: WorkGraph
    connector_id: str
    declaration: ConnectorDeclaration
    ids: dict[str, str] = field(default_factory=dict)  # logical name -> record id

    def names(self, record_ids: set[str]) -> set[str]:
        back = {v: k for k, v in self.ids.items()}
        return {back[i] for i in record_ids}


def jira(plan: Plan) -> World:
    g, ids = WorkGraph(), {}
    for c in plan.containers:
        ids[c] = g.add(Node(f"J-{c}", c, item_type="EPIC", connector_id=JIRA, connector_name="JIRA")).id
    for s in plan.sprints:
        ids[s] = g.add(Node(f"J-{s}", s, record_type="ITERATION", connector_id=JIRA, connector_name="JIRA",
                            external_id=f"sprint-{s}")).id
    for item in plan.items:
        node = Node(f"J-{item.name}", item.name, item_type="EPIC_CHILD" if item.under in plan.containers else "SUBTASK",
                    state=item.state, connector_id=JIRA, connector_name="JIRA",
                    iteration_ids=[f"sprint-{item.sprint}"] if item.sprint else [])
        ids[item.name] = g.add(node, ids[item.under] if item.under else None, readable=item.readable).id
    declaration = ConnectorDeclaration(JIRA, {
        "TICKET": DeclaredMembership(Membership(MembershipKind.PARENT_CHILD)),
        "ITERATION": DeclaredMembership(Membership.parse("property:iteration_id")),
    })
    return World(g, JIRA, declaration, ids)


def linear(plan: Plan) -> World:
    g, ids = WorkGraph(), {}
    for c in plan.containers:
        ids[c] = g.add(Node(f"L-{c}", c, record_type="PROJECT", connector_id=LINEAR, connector_name="LINEAR")).id
    for s in plan.sprints:
        ids[s] = g.add(Node(f"L-{s}", s, record_type="ITERATION", connector_id=LINEAR, connector_name="LINEAR",
                            external_id=f"cycle-{s}")).id
    for item in plan.items:
        in_project = item.under in plan.containers
        node = Node(f"L-{item.name}", item.name, item_type="ISSUE", state=item.state, connector_id=LINEAR,
                    connector_name="LINEAR", iteration_ids=[f"cycle-{item.sprint}"] if item.sprint else [])
        ids[item.name] = g.add(node, None if in_project or not item.under else ids[item.under],
                               readable=item.readable).id
        if in_project:
            g.links.append((ids[item.name], ids[item.under], PROJECT_RELATION))
    declaration = ConnectorDeclaration(LINEAR, {
        "PROJECT": DeclaredMembership(Membership(MembershipKind.LINK, relation=PROJECT_RELATION,
                                                 direction=LinkDirection.IN)),
        "TICKET": DeclaredMembership(Membership(MembershipKind.PARENT_CHILD)),
        "ITERATION": DeclaredMembership(Membership.parse("property:iteration_id")),
    })
    return World(g, LINEAR, declaration, ids)


# Two containers, one with items joined by the epic-link field; sub-items two deep; an item the asker cannot open
# with a sub-item of its own; sprints across containers; an empty container.
PLAN = Plan(
    containers=("Checkout", "Search", "Empty"),
    sprints=("S9", "S10"),
    items=(
        Item("cart", "open", "Checkout", sprint="S9"),
        Item("pay", "in_progress", "Checkout", sprint="S9"),
        Item("receipt", "done", "Checkout"),
        Item("legacy", "open", "Checkout", epic_link=True, sprint="S10"),
        Item("hidden", "open", "Checkout", readable=False, sprint="S9"),
        Item("cart-ui", "open", "cart", sprint="S9"),
        Item("cart-api", "done", "cart"),
        Item("cart-api-test", "open", "cart-api"),
        Item("hidden-sub", "open", "hidden", sprint="S9"),
        Item("index", "open", "Search", sprint="S10", epic_link=True),
        Item("rank", "done", "Search"),
        Item("loose", "open"),
    ),
)

__all__ = ["JIRA", "LINEAR", "PLAN", "Item", "Plan", "World", "jira", "linear"]
