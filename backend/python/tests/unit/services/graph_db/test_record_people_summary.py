"""The Author and Last modified by pick every store shares (TS-PRV-02, TS-PRV-05, TS-RF-03, TS-ISO-05)."""
from __future__ import annotations

import itertools

import pytest

from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    LAST_MODIFIED_FACET_ROLES,
    edge_types_for,
)
from app.services.graph_db.common.record_people_summary import (
    RECORDS_PEOPLE_SUMMARY_MAX_IDS,
    check_people_summary_args,
    display_name,
    pick_people_summary,
)

AUTHOR = edge_types_for(AUTHOR_FACET_ROLES)
EDITOR = edge_types_for(LAST_MODIFIED_FACET_ROLES)


def _row(rid: str, edge: str, node: str, *, coll: str = "users", name: str | None = "Name", ts: object = None,
         first: str | None = None, last: str | None = None) -> dict:
    return {"recordId": rid, "edgeType": edge, "id": node, "collection": coll, "fullName": name,
            "firstName": first, "lastName": last, "sourceTimestamp": ts}


def test_author_pick_is_earliest_then_id() -> None:
    rows = [
        _row("r1", "AUTHORED_BY", "u-b", name="Bea", ts=200),
        _row("r1", "AUTHORED_BY", "u-a", name="Ann", ts=200),
        _row("r1", "AUTHORED_BY", "u-c", name="Cid", ts=100),
        _row("r1", "AUTHORED_BY", "u-0", name="Zed", ts=None),
        _row("r2", "AUTHORED_BY", "u-b", name="Bea", ts=50),
        _row("r2", "AUTHORED_BY", "u-a", name="Ann", ts=50),
    ]
    # The answer does not depend on the order the store returned the rows in.
    for perm in itertools.permutations(rows):
        out = pick_people_summary(perm, AUTHOR, EDITOR)
        assert out["r1"]["author"] == {"id": "u-c", "collection": "users", "name": "Cid"}
        assert out["r2"]["author"] == {"id": "u-a", "collection": "users", "name": "Ann"}


def test_undated_edges_tie_break_on_id_then_collection() -> None:
    out = pick_people_summary(
        [_row("r", "AUTHORED_BY", "k", coll="users", name="User K"),
         _row("r", "AUTHORED_BY", "k", coll="person", name="Person K")], AUTHOR, EDITOR)
    assert out["r"]["author"]["collection"] == "person"


def test_creator_is_never_author() -> None:
    out = pick_people_summary([_row("r1", "CREATED_BY", "u-a", name="Ann"),
                               _row("r1", "OWNED_BY", "u-b", name="Bea")], AUTHOR, EDITOR)
    assert out == {}


def test_last_modified_by_from_its_own_edge() -> None:
    out = pick_people_summary([_row("r1", "LAST_MODIFIED_BY", "u-a", name="Ann"),
                               _row("r1", "CREATED_BY", "u-b", name="Bea")], AUTHOR, EDITOR)
    assert out == {"r1": {"author": None, "lastModifiedBy": {"id": "u-a", "collection": "users", "name": "Ann"}}}


def test_nameless_person_omitted_and_email_never_a_name() -> None:
    rows = [_row("r1", "AUTHORED_BY", "u-a", name=None, ts=1), _row("r1", "AUTHORED_BY", "u-b", name="  ", ts=2),
            _row("r1", "AUTHORED_BY", "u-c", name="Cid", ts=3), _row("r2", "AUTHORED_BY", "u-d", name=None)]
    out = pick_people_summary(rows, AUTHOR, EDITOR)
    assert out["r1"]["author"]["id"] == "u-c"
    assert "r2" not in out


def test_first_and_last_name_when_no_full_name() -> None:
    assert display_name(None, "Mei", "Tan") == "Mei Tan"
    assert display_name("", "Mei", None) == "Mei"
    assert display_name(None, None, None) is None


def test_rows_of_other_collections_are_ignored() -> None:
    assert pick_people_summary([_row("r1", "AUTHORED_BY", "o-1", coll="organizations", name="Acme")], AUTHOR, EDITOR) == {}


def test_empty_org_raises_before_any_query() -> None:
    with pytest.raises(ValueError):
        check_people_summary_args(["r1"], "", AUTHOR, EDITOR)


def test_unknown_edge_type_and_over_cap_raise() -> None:
    with pytest.raises(ValueError):
        check_people_summary_args(["r1"], "org", ["AUTHORED_BY) OR (1=1"], EDITOR)
    with pytest.raises(ValueError):
        check_people_summary_args([f"r{i}" for i in range(RECORDS_PEOPLE_SUMMARY_MAX_IDS + 1)], "org", AUTHOR, EDITOR)
    ids, edges = check_people_summary_args(["r1", "r1", "", "r2"], "org", AUTHOR, EDITOR)
    assert ids == ["r1", "r2"] and edges == ["AUTHORED_BY", "LAST_MODIFIED_BY"]


def _nameless(node: str = "u-x", coll: str = "users", email: object = "x@acme.test", **kw: object) -> dict:
    return {**_row("r1", "AUTHORED_BY", node, coll=coll, name=None, **kw), "email": email}


def test_a_nameless_member_is_dropped_by_default() -> None:
    assert pick_people_summary([_nameless()], AUTHOR, EDITOR) == {}


def test_a_nameless_member_is_named_by_its_email_when_asked() -> None:
    got = pick_people_summary([_nameless(email="  x@acme.test ")], AUTHOR, EDITOR, name_from_email=True)
    assert got == {"r1": {"author": {"id": "u-x", "collection": "users", "name": "x@acme.test"}, "lastModifiedBy": None}}


def test_the_email_is_never_used_when_the_node_has_a_name() -> None:
    row = {**_row("r1", "AUTHORED_BY", "u-x", name="Xena"), "email": "x@acme.test"}
    for flag in (False, True):
        got = pick_people_summary([row], AUTHOR, EDITOR, name_from_email=flag)
        assert got["r1"]["author"]["name"] == "Xena"


@pytest.mark.parametrize("email", [None, "", "   ", 5])
def test_a_nameless_member_without_a_usable_email_is_still_dropped(email: object) -> None:
    assert pick_people_summary([_nameless(email=email)], AUTHOR, EDITOR, name_from_email=True) == {}


def test_a_nameless_outsider_is_never_named_by_its_email() -> None:
    assert pick_people_summary([_nameless(node="p-x", coll="person")], AUTHOR, EDITOR, name_from_email=True) == {}


def test_a_kept_nameless_member_takes_part_in_the_earliest_pick() -> None:
    rows = [_nameless(ts=1), _row("r1", "AUTHORED_BY", "u-b", name="Bea", ts=5)]
    assert pick_people_summary(rows, AUTHOR, EDITOR)["r1"]["author"]["id"] == "u-b"
    assert pick_people_summary(rows, AUTHOR, EDITOR, name_from_email=True)["r1"]["author"]["id"] == "u-x"
