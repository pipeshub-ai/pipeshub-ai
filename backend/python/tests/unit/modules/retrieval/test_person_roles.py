"""The person-role registry: the one list of roles a person lookup takes and the graph edge each reads."""

import importlib
from collections.abc import Iterator
from types import MappingProxyType

import pytest

from app.config.constants.arangodb import EntityRelations
from app.modules.retrieval import filter_schema, person_roles
from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    LAST_MODIFIED_FACET_ROLES,
    OFFERED_ROLE_NAMES,
    PERSON_ROLES,
    ROLE_EDGES,
    ROLE_NAMES,
    edge_types_for,
    roles_with_hints,
)
from app.services.graph_db.common.utils import (
    PERSON_EDGES_FROM_USER,
    PERSON_EDGES_TO_USER,
)


def test_role_names_and_order() -> None:
    assert ROLE_NAMES == (
        "assignee", "reporter", "creator", "author", "owner", "editor",
        "shared_with", "reviewer", "recipient", "lead", "mentioned", "involved", "commenter",
    )
    assert tuple(ROLE_EDGES) == ROLE_NAMES
    assert tuple(r.name for r in PERSON_ROLES) == ROLE_NAMES


def test_each_edge_is_an_entity_relation() -> None:
    relations = {r.value for r in EntityRelations}
    assert all(edge in relations for edge in ROLE_EDGES.values())
    assert len(set(ROLE_EDGES.values())) == len(ROLE_EDGES)


def test_direction_matches_graph_utils() -> None:
    from_user = {r.edge for r in PERSON_ROLES if r.direction == "person_to_record"}
    to_user = {r.edge for r in PERSON_ROLES if r.direction == "record_to_person"}

    assert from_user == set(PERSON_EDGES_FROM_USER)
    assert to_user == set(PERSON_EDGES_TO_USER)


def test_author_facet_pinned() -> None:
    assert AUTHOR_FACET_ROLES == ("author",)
    assert LAST_MODIFIED_FACET_ROLES == ("editor",)
    assert set(AUTHOR_FACET_ROLES + LAST_MODIFIED_FACET_ROLES) <= set(ROLE_NAMES)


def test_commenter_reads_its_own_edge_and_says_who_can_see_the_comment() -> None:
    role = next(r for r in PERSON_ROLES if r.name == "commenter")
    assert (role.edge, role.direction) == (EntityRelations.COMMENTED_BY.value, "record_to_person")
    assert role.description == "wrote a comment on the record that everyone who can read it can see"


def test_the_agent_is_offered_every_role_but_one_no_connector_writes() -> None:
    # No connector writes commenters yet: offered now, the role could never match.
    assert OFFERED_ROLE_NAMES == tuple(n for n in ROLE_NAMES if n != "commenter")
    assert roles_with_hints() == (
        "assignee, reporter, creator, author (a mail's sender, a comment's writer), owner, editor (who last changed a "
        "file or page), shared_with (a file's sharees), reviewer, recipient (to/cc of a mail), lead, mentioned, involved"
    )


def test_every_role_has_a_one_line_description() -> None:
    for role in PERSON_ROLES:
        assert role.description and "\n" not in role.description


def test_edge_types_for_keeps_order_given() -> None:
    assert edge_types_for(["editor", "author"]) == [
        EntityRelations.LAST_MODIFIED_BY.value, EntityRelations.AUTHORED_BY.value,
    ]


def test_unknown_role_raises_naming_it() -> None:
    with pytest.raises(ValueError, match="pilot") as raised:
        edge_types_for(["author", "pilot"])
    assert "author" not in str(raised.value).split("pilot")[0].split("Unknown")[-1]


def test_registry_module_exports() -> None:
    assert hasattr(person_roles, "Direction")


@pytest.fixture
def registry_with_approver(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The registry with one more role, as a change to ``PERSON_ROLES`` alone would leave it."""
    roles = (*PERSON_ROLES, person_roles.PersonRole("approver", "APPROVED_BY", "record_to_person", "approved it"))
    monkeypatch.setattr(person_roles, "PERSON_ROLES", roles)
    monkeypatch.setattr(person_roles, "ROLE_NAMES", tuple(r.name for r in roles))
    monkeypatch.setattr(person_roles, "ROLE_EDGES", MappingProxyType({r.name: r.edge for r in roles}))
    # The request validator reads the registry when it is imported, as it would after the edit.
    importlib.reload(filter_schema)
    yield
    monkeypatch.undo()
    importlib.reload(filter_schema)


@pytest.mark.usefixtures("registry_with_approver")
def test_a_role_added_to_the_registry_alone_is_taken_everywhere() -> None:
    assert filter_schema.validate_people_clauses([{"roles": ["Approver", "author"], "ids": ["p1"]}]) == [
        {"roles": ["approver", "author"], "ids": ["p1"]},
    ]
    assert person_roles.edge_types_for(["approver"]) == ["APPROVED_BY"]


def test_the_test_role_is_gone_afterwards() -> None:
    with pytest.raises(ValueError, match=r"roles\[0\]"):
        filter_schema.validate_people_clauses([{"roles": ["approver"], "self": True}])
    with pytest.raises(ValueError, match="approver"):
        edge_types_for(["approver"])
