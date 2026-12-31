"""The roles a person can hold on a record, and the graph edge each one reads.

Every surface that takes a role (the request's people filter, the agent tools, the Node validators, the
OpenAPI contracts, the control-plane catalog) reads this list. The Node copy is
``backend/nodejs/apps/src/libs/validators/person-roles.ts``; a contract test pins the two together.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor.commenters import COMMENTER_WRITERS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# record_to_person: the edge runs from the record to the person. person_to_record: from the person to the record.
Direction = Literal["record_to_person", "person_to_record"]


@dataclass(frozen=True)
class PersonRole:
    name: str
    edge: str
    direction: Direction
    description: str
    # The few words a short role list puts after the name, where the name alone is unclear.
    hint: str | None = None


PERSON_ROLES: tuple[PersonRole, ...] = (
    PersonRole("assignee", EntityRelations.ASSIGNED_TO.value, "record_to_person", "is assigned the work"),
    PersonRole("reporter", EntityRelations.REPORTED_BY.value, "record_to_person", "reported the item"),
    PersonRole("creator", EntityRelations.CREATED_BY.value, "record_to_person", "created the record"),
    PersonRole("author", EntityRelations.AUTHORED_BY.value, "record_to_person",
               "wrote the content (a mail's sender, a comment's writer; on a chat record every writer, so a total counts records "
               "and a group by author counts a record under each of its writers)", "a mail's sender, a comment's writer"),
    PersonRole("owner", EntityRelations.OWNED_BY.value, "record_to_person", "owns the record"),
    PersonRole("editor", EntityRelations.LAST_MODIFIED_BY.value, "record_to_person",
               "last changed a file or page", "who last changed a file or page"),
    PersonRole("shared_with", EntityRelations.SHARED_WITH.value, "record_to_person", "a file's sharee",
               "a file's sharees"),
    PersonRole("reviewer", EntityRelations.REVIEWED_BY.value, "record_to_person", "reviews the record"),
    PersonRole("recipient", EntityRelations.ADDRESSED_TO.value, "record_to_person", "to or cc of a mail",
               "to/cc of a mail"),
    PersonRole("lead", EntityRelations.LEAD_BY.value, "record_to_person", "leads the project"),
    PersonRole("mentioned", EntityRelations.MENTIONED_IN.value, "person_to_record", "is mentioned in the record"),
    PersonRole("involved", EntityRelations.INVOLVED_IN.value, "person_to_record", "is involved in the record"),
    PersonRole("commenter", EntityRelations.COMMENTED_BY.value, "record_to_person",
               "wrote a comment on the record that everyone who can read it can see"),
)
ROLE_NAMES: tuple[str, ...] = tuple(r.name for r in PERSON_ROLES)
ROLE_EDGES: Mapping[str, str] = MappingProxyType({r.name: r.edge for r in PERSON_ROLES})

# Every role is taken wherever a role is (requests, dashboards, the record query). The agent is offered only the roles
# some connector writes: offered sooner, a role it can never match would cost a call on every question it fits.
_UNWRITTEN_EDGES = frozenset() if COMMENTER_WRITERS else frozenset({EntityRelations.COMMENTED_BY.value})
OFFERED_ROLES: tuple[PersonRole, ...] = tuple(r for r in PERSON_ROLES if r.edge not in _UNWRITTEN_EDGES)
OFFERED_ROLE_NAMES: tuple[str, ...] = tuple(r.name for r in OFFERED_ROLES)


def roles_with_hints(roles: Iterable[PersonRole] = OFFERED_ROLES) -> str:
    """``roles`` as a short list: each name, with its hint where it has one."""
    return ", ".join(f"{r.name} ({r.hint})" if r.hint else r.name for r in roles)

# The roles behind the Author and Last modified facets. Nothing else decides which roles those are.
AUTHOR_FACET_ROLES: tuple[str, ...] = ("author",)
LAST_MODIFIED_FACET_ROLES: tuple[str, ...] = ("editor",)


def edge_types_for(roles: Iterable[str]) -> list[str]:
    """The edge type of each role, in the order given. Raises ``ValueError`` naming every unknown role."""
    wanted = list(roles)
    unknown = [r for r in wanted if r not in ROLE_EDGES]
    if unknown:
        raise ValueError(f"Unknown role(s) {', '.join(unknown)}: expected any of {', '.join(ROLE_NAMES)}")
    return [ROLE_EDGES[r] for r in wanted]
