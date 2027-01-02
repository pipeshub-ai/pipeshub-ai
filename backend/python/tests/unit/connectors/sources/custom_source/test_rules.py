"""The promises of the push API, one table at a time, checked against the pure rules."""

from __future__ import annotations

import uuid
from dataclasses import fields, replace
from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.custom_source import rules
from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    Body,
    Change,
    Content,
    Decision,
    DeleteTarget,
    Facts,
    Grant,
    LedgerRow,
)
from tests.unit.connectors.sources.custom_source.memory_writer import (
    CONNECTOR,
    EVERYONE,
    NOW,
    ORG,
    MemoryWriter,
    access,
    content,
    group,
    text,
    user,
)

if TYPE_CHECKING:
    from collections.abc import Callable

ANN, BOB, CAT = user("ann@x.io"), user("bob@x.io"), user("cat@x.io")
DAY = 86_400_000


@pytest.fixture
def w() -> MemoryWriter:
    writer = MemoryWriter()
    writer.accounts = {name + "@x.io": name for name in ("ann", "bob", "cat")}
    for id_ in ("c1", "c2"):
        saved(writer.push(box(id_, 1, access(1, "none", ANN))))
    return writer


def item(id_: str, version: int, title: str = "t", body: str = "b", **more: object) -> Change:
    return Change("item", id_, version=version, content=content(title, body), **more)


def box(id_: str, version: int, acc: object = UNSET, name: str = "n", **more: object) -> Change:
    return Change("container", id_, version=version, content=Content(title=name), access=acc, **more)


def team(id_: str, version: int, *members: Grant, name: str = "g", **more: object) -> Change:
    acc = access(version, "none", *members)
    return Change("group", id_, version=version, content=Content(title=name), access=acc, **more)


def saved(decision: Decision) -> Decision:
    assert decision.error is None, decision.error
    return decision


def refused(decision: Decision, code: str) -> Decision:
    assert decision.error is not None, decision
    assert decision.error.code == code, decision.error
    return decision


def access_conflicts(decision: Decision, version: int) -> None:
    """The same access version with another list. Either conflict code will do; it must name the stored version."""
    assert code(decision) in ("version_conflict", "access_conflict")
    assert decision.error.details["currentAccessVersion"] == version
    assert decision.access == "conflict"


def code(decision: Decision) -> str | None:
    return decision.error.code if decision.error else None


def nothing_changed(w: MemoryWriter, act: object, *allowed: str) -> Decision:
    """`act` may move the row's seen marker and last error, never what is stored or who can read."""
    keep = lambda: (  # noqa: E731
        {k: vars(v).copy() for k, v in w.links.items()},
        {
            k: (r.state, r.version, r.access_version, r.delete_version, r.content_digest, r.access_digest, r.combine)
            for k, r in w.rows.items()
            if r.state != "undefined"
        },
        w.all_readers(),
    )
    before = keep()
    decision = act()
    after = keep()
    assert after[0] == {**after[0], **before[0]}
    assert after[1:] == before[1:]
    if decision.writes:
        assert not decision.writes.content and not decision.writes.body and decision.writes.access is None
    if allowed:
        assert code(decision) in allowed
    return decision


def put(w: MemoryWriter, version: int = 10, acc: Access | None = None, id_: str = "i", **more: object) -> None:
    more.setdefault("container", "c1")
    more.setdefault("parent", None)
    saved(w.push(item(id_, version, access=acc or access(10, "none", ANN), **more)))


# -- versions of a live entry ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("version", [1, 9, 10, 11, 500])
def test_same_content_any_version_is_unchanged(w: MemoryWriter, version: int) -> None:
    put(w)
    decision = saved(w.push(item("i", version, container="c1", parent=None)))
    assert decision.content == "unchanged"
    assert w.rows[("item", "i")].version == max(10, version)
    assert not decision.writes or not (decision.writes.content or decision.writes.body)


def test_a_remembered_higher_version_orders_what_comes_next(w: MemoryWriter) -> None:
    put(w)
    w.push(item("i", 50))
    refused(nothing_changed(w, lambda: w.push(item("i", 30, "other"))), "stale_version")


def test_higher_version_other_content_is_applied(w: MemoryWriter) -> None:
    put(w)
    decision = saved(w.push(item("i", 11, "new title")))
    assert decision.content == "applied"
    assert decision.writes.content
    assert w.links[("item", "i")].title == "new title"


def test_a_change_of_title_alone_is_not_indexed_again_and_a_new_body_is(w: MemoryWriter) -> None:
    put(w)
    assert not saved(w.push(item("i", 11, "new title"))).writes.body
    assert saved(w.push(item("i", 12, "new title", "new body"))).writes.body


def test_equal_version_other_content_is_conflict_and_nothing_is_written(w: MemoryWriter) -> None:
    put(w)
    acc = access(99, "none", BOB)
    decision = nothing_changed(w, lambda: w.push(item("i", 10, "other", container="c1", parent=None, access=acc)))
    assert (decision.content, decision.access) == ("conflict", "conflict")
    refused(decision, "version_conflict")
    assert decision.error.details["currentVersion"] == 10


def test_equal_access_version_other_list_is_conflict_and_the_content_is_not_written_either(w: MemoryWriter) -> None:
    put(w)
    acc = access(10, "none", ANN, BOB)
    decision = nothing_changed(w, lambda: w.push(item("i", 99, "other", container="c1", parent=None, access=acc)))
    assert (decision.content, decision.access) == ("conflict", "conflict")
    access_conflicts(decision, 10)


def test_lower_version_other_content_is_stale_and_names_the_stored_version(w: MemoryWriter) -> None:
    put(w)
    decision = refused(nothing_changed(w, lambda: w.push(item("i", 9, "other"))), "stale_version")
    assert decision.content == "stale"
    assert decision.error.details["currentVersion"] == 10
    assert not decision.error.retryable


def test_stale_access_still_lets_newer_content_in(w: MemoryWriter) -> None:
    put(w)
    decision = refused(w.push(item("i", 11, "new", access=access(9, "none", BOB))), "stale_access_version")
    assert (decision.content, decision.access) == ("applied", "stale")
    assert decision.error.details["currentAccessVersion"] == 10
    assert w.links[("item", "i")].title == "new"
    assert w.readers("item", "i") == {"ann"}


def test_same_list_with_any_version_is_unchanged_and_the_higher_one_is_remembered(w: MemoryWriter) -> None:
    put(w)
    for version, stored in ((5, 10), (10, 10), (20, 20)):
        again = Grant("user", email="ANN@X.IO")
        decision = saved(w.push(Change("item", "i", access=access(version, "none", again))))
        assert decision.access == "unchanged"
        assert w.rows[("item", "i")].access_version == stored


def test_order_and_repeats_in_a_list_do_not_make_it_another_list(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, group("g"), BOB))
    same = access(10, "none", BOB, ANN, group("g"), ANN)
    assert saved(w.push(Change("item", "i", access=same))).access == "unchanged"


def test_a_move_with_stale_access_follows_the_new_place(w: MemoryWriter) -> None:
    """The stored list stays, and what it inherits from is the container the item is in now, not the one it left."""
    saved(w.push(box("c2", 2, access(2, "none", CAT))))
    put(w, acc=access(10, "container", BOB))
    assert w.readers("item", "i") == {"ann", "bob"}
    moved = item("i", 11, "t", "b", container="c2", parent=None, access=access(9, "none", ANN))
    decision = refused(w.push(moved), "stale_access_version")
    assert (decision.content, decision.access) == ("applied", "stale")
    assert w.links[("item", "i")].follows == ("container", "c2")
    assert w.readers("item", "i") == {"bob", "cat"}


# -- place and permissions belong together -----------------------------------------------------------------------------


def test_stale_content_with_other_place_never_applies_access(w: MemoryWriter) -> None:
    put(w)
    wide = access(99, "container", BOB)
    old = item("i", 9, "other", container="c2", parent=None, access=wide)
    decision = refused(nothing_changed(w, lambda: w.push(old)), "access_conflict")
    assert decision.content == "stale"
    assert decision.error.details["container"] == "c1"


@pytest.mark.parametrize("named", [{}, {"container": "c1"}, {"parent": None}])
def test_stale_content_that_does_not_name_its_place_is_access_conflict(w: MemoryWriter, named: dict) -> None:
    put(w)
    old = item("i", 9, "other", access=access(99, "none", BOB), **named)
    refused(nothing_changed(w, lambda: w.push(old)), "access_conflict")


def test_stale_content_that_names_the_same_place_applies_its_access(w: MemoryWriter) -> None:
    put(w)
    old = item("i", 9, "other", container="c1", parent=None, access=access(99, "none", BOB))
    decision = refused(w.push(old), "stale_version")
    assert (decision.content, decision.access) == ("stale", "applied")
    assert w.links[("item", "i")].title == "t"
    assert w.readers("item", "i") == {"bob"}


def test_stale_container_content_must_name_its_parent(w: MemoryWriter) -> None:
    saved(w.push(box("c3", 10, access(10, "none", ANN), parent="c1")))
    old = box("c3", 9, access(99, "none", BOB), name="other")
    refused(nothing_changed(w, lambda: w.push(old)), "access_conflict")
    refused(w.push(replace(old, parent="c1")), "stale_version")
    assert w.readers("container", "c3") == {"bob"}


def test_container_left_out_and_parent_null_are_different_things(w: MemoryWriter) -> None:
    put(w, id_="top")
    put(w, parent="top", acc=access(10, "parent"))
    saved(w.push(item("i", 11, "second title")))
    links = w.links[("item", "i")]
    assert (links.container, links.parent) == ("c1", "top")
    saved(w.push(item("i", 12, "second title", parent=None, access=access(12, "container"))))
    links = w.links[("item", "i")]
    assert (links.container, links.parent) == ("c1", None)
    saved(w.push(item("i", 13, "second title", container=None, access=access(13, "none", BOB))))
    assert w.links[("item", "i")].container is None


def test_leaving_the_place_out_gives_the_same_digest_as_sending_it(w: MemoryWriter) -> None:
    put(w)
    assert saved(w.push(item("i", 10))).content == "unchanged"
    assert saved(w.push(item("i", 10, container="c1", parent=None))).content == "unchanged"


def test_leaving_the_body_out_keeps_it(w: MemoryWriter) -> None:
    put(w)
    decision = saved(w.push(Change("item", "i", version=11, content=Content(title="t2"))))
    assert decision.content == "applied"
    assert not decision.writes.body
    assert saved(w.push(item("i", 11, "t2", "b"))).content == "unchanged"


# -- narrow access stays narrow ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "acc",
    [access(10, "none", BOB), access(10, "container", BOB, combine="all"), access(10, "container", combine="all")],
)
def test_title_change_without_access_keeps_inherit_none(w: MemoryWriter, acc: Access) -> None:
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB))))
    put(w, acc=acc)
    before = w.readers("item", "i")
    saved(w.push(item("i", 11, "other title", "other body")))
    row, links = w.rows[("item", "i")], w.links[("item", "i")]
    assert (row.inherit_from, row.combine) == (acc.inherit_from, acc.combine)
    assert links.combine == acc.combine
    assert (links.follows is None) == (acc.inherit_from == "none")
    assert w.readers("item", "i") == before


def test_combine_all_reads_only_who_is_on_both_lists(w: MemoryWriter) -> None:
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB))))
    put(w, acc=access(10, "container", BOB, CAT, combine="all"))
    assert w.readers("item", "i") == {"bob"}


def test_combine_all_with_empty_list_reads_nobody(w: MemoryWriter) -> None:
    put(w, acc=access(10, "container", combine="all"))
    assert w.readers("item", "i") == set()


def test_combine_all_with_inherit_none_is_refused(w: MemoryWriter) -> None:
    new = item("i", 10, container="c1", access=access(10, "none", ANN, combine="all"))
    refused(nothing_changed(w, lambda: w.push(new)), "invalid_entry")
    put(w)
    change = Change("item", "i", access=access(11, "none", ANN, combine="all"))
    refused(nothing_changed(w, lambda: w.push(change)), "invalid_entry")


def test_combine_is_part_of_the_list(w: MemoryWriter) -> None:
    put(w, acc=access(10, "container", ANN))
    narrow = Change("item", "i", access=access(10, "container", ANN, combine="all"))
    access_conflicts(w.push(narrow), 10)
    assert saved(w.push(replace(narrow, access=replace(narrow.access, version=11)))).access == "applied"


def test_combine_all_is_refused_where_a_store_cannot_do_it() -> None:
    w = MemoryWriter(combine_all_supported=False)
    saved(w.push(box("c1", 1, access(1, "none", ANN))))
    decision = w.push(item("i", 1, container="c1", access=access(1, "container", ANN, combine="all")))
    refused(decision, "not_supported_yet")
    assert w.state("item", "i") in (None, "undefined")


def _all_no_longer_supported(w: MemoryWriter, **more: object) -> None:
    """An entry under "all" that Ann and Bob read, where "all" can no longer be asked for."""
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB, CAT))))
    saved(w.push(box("c2", 2, access(2, "none", ANN, BOB, CAT))))
    put(w, acc=access(10, "container", ANN, BOB, combine="all"), **more)
    assert w.readers("item", "i") == {"ann", "bob"}
    w.capabilities["combine_all_supported"] = False


def _whole(version: int, *grants: Grant, inherit: str = "container", title: str = "t", **more: object) -> Change:
    more.setdefault("container", "c1")
    return item("i", version, title, parent=None, access=access(version, inherit, *grants, combine="all"), **more)


@pytest.mark.parametrize("title", ["t", "new title"])
def test_a_whole_entry_under_all_that_only_takes_a_reader_away_is_taken_where_all_is_not_supported(
    w: MemoryWriter, title: str,
) -> None:
    _all_no_longer_supported(w)
    assert saved(w.push(_whole(11, ANN, title=title))).access == "applied"
    assert w.readers("item", "i") == {"ann"}
    assert (w.rows[("item", "i")].combine, w.links[("item", "i")].title) == ("all", title)
    assert saved(w.push(_whole(12, ANN, title=title))).access == "unchanged"
    assert saved(w.push(_whole(13, title=title))).access == "applied"
    assert w.readers("item", "i") == set()


def test_an_addition_under_all_is_refused_where_all_is_not_supported(w: MemoryWriter) -> None:
    _all_no_longer_supported(w)
    for grants in ((ANN, BOB, CAT), (ANN, CAT)):  # the second also takes Bob away
        refused(nothing_changed(w, lambda g=grants: w.push(_whole(11, *g))), "not_supported_yet")
    assert w.readers("item", "i") == {"ann", "bob"}


def test_a_move_under_all_is_refused_where_all_is_not_supported(w: MemoryWriter) -> None:
    """The new place has readers of its own: who was on the list alone could get in there."""
    _all_no_longer_supported(w)
    saved(w.push(box("c1", 3, access(3, "none", ANN))))
    assert w.readers("item", "i") == {"ann"}
    for grants in ((ANN, BOB), (BOB,)):
        refused(nothing_changed(w, lambda g=grants: w.push(_whole(11, *g, container="c2"))), "not_supported_yet")
    put(w, id_="p", acc=access(10, "none", ANN, BOB))
    refused(nothing_changed(w, lambda: w.push(
        item("i", 11, container="c1", parent="p", access=access(11, "parent", ANN, combine="all")))), "not_supported_yet")


def test_another_link_under_all_is_refused_where_all_is_not_supported(w: MemoryWriter) -> None:
    put(w, id_="p", acc=access(10, "none", ANN))
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB))))
    put(w, parent="p", acc=access(10, "parent", ANN, BOB, combine="all"))
    assert w.readers("item", "i") == {"ann"}
    w.capabilities["combine_all_supported"] = False
    wider = Change("item", "i", access=access(11, "container", ANN, BOB, combine="all"))
    refused(nothing_changed(w, lambda: w.push(wider)), "not_supported_yet")


@pytest.mark.parametrize("sent_as", ["a list file", "a list a job writes"])
def test_a_removal_that_a_job_would_write_is_an_error_that_names_the_way_where_all_is_not_supported(
    w: MemoryWriter, monkeypatch: pytest.MonkeyPatch, sent_as: str,
) -> None:
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB, CAT))))
    saved(w.push(box("low", 1, access(1, "parent", ANN, BOB, combine="all"), parent="c1")))
    w.capabilities["combine_all_supported"] = False
    if sent_as == "a list file":
        shorter = Access(2, "parent", "all", list_ref=w.give_list("shorter", (ANN,)))
    else:
        monkeypatch.setattr(rules, "MAX_INLINE_GRANTS", 1)
        shorter = access(2, "parent", ANN, combine="all")
    decision = refused(nothing_changed(w, lambda: w.push(box("low", 2, shorter, parent="c1"))), "not_supported_yet")
    assert (decision.content, decision.access, decision.result) == (None, None, None)
    assert decision.error.details == {"field": "access.combine", "message": rules.ALL_ONLY_LOSES}
    # The way it names works.
    saved(w.change(AccessChange("container", "low", 2, 1, remove=(BOB,))))
    assert w.readers("container", "low") == {"ann"}


def test_any_may_become_all_where_all_is_not_supported_only_if_nobody_is_added(w: MemoryWriter) -> None:
    saved(w.push(box("c1", 2, access(2, "none", ANN, CAT))))
    put(w, acc=access(10, "container", ANN, BOB))
    assert w.readers("item", "i") == {"ann", "bob", "cat"}
    w.capabilities["combine_all_supported"] = False
    refused(nothing_changed(w, lambda: w.push(_whole(11, ANN, BOB, CAT))), "not_supported_yet")
    saved(w.push(_whole(11, ANN, BOB)))
    assert w.readers("item", "i") == {"ann"}


def test_combine_all_with_inherit_none_is_invalid_wherever_it_is_sent() -> None:
    w = MemoryWriter(combine_all_supported=False)
    saved(w.push(box("c1", 1, access(1, "none", ANN))))
    decision = w.push(item("i", 1, container="c1", access=access(1, "none", ANN, combine="all")))
    refused(decision, "invalid_entry")


@pytest.mark.parametrize("combine", ["any", "all"])
def test_inherit_from_a_parent_that_is_not_named_is_refused(w: MemoryWriter, combine: str) -> None:
    new = item("i", 10, container="c1", access=access(10, "parent", ANN, combine=combine))
    refused(nothing_changed(w, lambda: w.push(new)), "invalid_entry")


def test_clearing_the_parent_of_an_item_that_inherits_from_it_is_refused(w: MemoryWriter) -> None:
    put(w, id_="top")
    put(w, parent="top", acc=access(10, "parent", BOB))
    cleared = item("i", 11, parent=None)
    refused(nothing_changed(w, lambda: w.push(cleared)), "access_required")
    for version in (10, 11):  # the same access again, and another one that still follows a parent
        change = replace(cleared, access=access(version, "parent", BOB))
        refused(nothing_changed(w, lambda change=change: w.push(change)), "invalid_entry")


def test_a_container_cannot_inherit_from_a_container(w: MemoryWriter) -> None:
    decision = w.push(box("c9", 1, access(1, "container", ANN), parent="c1"))
    refused(decision, "invalid_entry")


# -- what an entry must bring ------------------------------------------------------------------------------------------


def test_a_new_entry_without_access_is_refused(w: MemoryWriter) -> None:
    refused(nothing_changed(w, lambda: w.push(item("new", 1, container="c1"))), "access_required")
    refused(nothing_changed(w, lambda: w.push(box("new", 1))), "access_required")
    assert w.state("item", "new") in (None, "undefined")


def test_leaving_access_out_keeps_it_and_an_empty_list_clears_it(w: MemoryWriter) -> None:
    put(w)
    saved(w.push(item("i", 11, "x")))
    assert w.readers("item", "i") == {"ann"}
    saved(w.push(Change("item", "i", access=access(11, "none"))))
    assert w.readers("item", "i") == set()


def test_access_of_an_unknown_item_creates_nothing(w: MemoryWriter) -> None:
    decision = nothing_changed(w, lambda: w.push(Change("item", "nope", access=access(1, "none", ANN))))
    assert decision.error is not None
    assert w.state("item", "nope") in (None, "undefined")


def test_another_kind_is_refused_and_an_omitted_one_is_kept(w: MemoryWriter) -> None:
    put(w, kind="ticket")
    refused(nothing_changed(w, lambda: w.push(item("i", 11, "x", kind="page"))), "kind_conflict")
    saved(w.push(item("i", 11, "x")))
    assert w.rows[("item", "i")].kind == "ticket"


def test_an_omitted_kind_means_item_or_container(w: MemoryWriter) -> None:
    put(w)
    assert w.rows[("item", "i")].kind == "item"
    assert w.rows[("container", "c1")].kind == "container"
    refused(w.push(item("i", 11, "x", kind="page")), "kind_conflict")


def test_an_item_holds_at_most_1000_grants_of_its_own(w: MemoryWriter) -> None:
    many = [user(f"p{n}@x.io") for n in range(1_001)]
    refused(w.push(item("i", 1, container="c1", access=access(1, "none", *many))), "too_many_grants")
    put(w, acc=access(1, "none", *many[:1_000]))
    over = AccessChange("item", "i", 2, 1, add=(many[1_000],))
    refused(nothing_changed(w, lambda: w.change(over)), "too_many_grants")


# -- editions ----------------------------------------------------------------------------------------------------------


def test_groups_are_refused_and_nothing_is_stored_where_they_are_not_supported() -> None:
    w = MemoryWriter(groups_supported=False)
    saved(w.push(box("c1", 1, access(1, "none", ANN))))
    refused(w.push(team("g", 1, ANN)), "groups_not_supported")
    refused(w.push(item("i", 1, container="c1", access=access(1, "none", ANN, group("g")))), "groups_not_supported")
    assert w.state("item", "i") in (None, "undefined")
    saved(w.push(item("i", 1, container="c1", access=access(1, "none", ANN))))
    refused(w.change(AccessChange("item", "i", 2, 1, add=(group("g"),))), "groups_not_supported")


def test_org_grants_are_refused_and_nothing_is_stored_where_they_are_not_supported() -> None:
    w = MemoryWriter(org_grants_supported=False, org_grants_allowed=False)
    saved(w.push(box("c1", 1, access(1, "none", ANN))))
    refused(w.push(item("i", 1, container="c1", access=access(1, "none", ANN, EVERYONE))), "org_grants_not_supported")
    assert w.state("item", "i") in (None, "undefined")


def test_an_org_grant_that_is_switched_off_is_left_out_and_the_removal_beside_it_counts(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    w.capabilities["org_grants_allowed"] = False
    change = Change("item", "i", access=access(11, "none", ANN, EVERYONE))
    refused(w.push(change), "org_grant_not_allowed")
    assert w.links[("item", "i")].grants == {ANN}
    assert w.rows[("item", "i")].access_state == "unresolved"
    refused(w.push(change), "org_grant_not_allowed")
    refused(w.push(item("i", 10, access=change.access)), "org_grant_not_allowed")
    w.capabilities["org_grants_allowed"] = True
    saved(w.push(change))
    assert w.links[("item", "i")].grants == {ANN, EVERYONE}
    assert w.rows[("item", "i")].access_state == "ok"


def test_an_org_grant_left_out_is_still_owed_after_a_change_call(w: MemoryWriter) -> None:
    w.capabilities["org_grants_allowed"] = False
    refused(w.push(item("i", 10, container="c1", access=access(10, "none", ANN, EVERYONE))), "org_grant_not_allowed")
    saved(w.change(edit(11, 10, [BOB])))
    w.capabilities["org_grants_allowed"] = True
    saved(w.push(Change("item", "i", access=access(11, "none", ANN, BOB, EVERYONE))))
    assert w.links[("item", "i")].grants == {ANN, BOB, EVERYONE}


def test_an_org_grant_left_out_is_still_owed_after_a_pass_that_only_takes_away(w: MemoryWriter) -> None:
    put(w)
    w.capabilities["org_grants_allowed"] = False
    full = item("i", 10, container="c1", parent=None, access=access(11, "none", EVERYONE))
    w.push(replace(full, mode="remove_only"))
    refused(w.push(full), "org_grant_not_allowed")
    w.capabilities["org_grants_allowed"] = True
    saved(w.push(full))
    assert w.links[("item", "i")].grants == {EVERYONE}


@pytest.mark.parametrize(("named", "readers"), [({"container": "c1"}, {"ann"}), ({"container": "c2"}, set()), ({"parent": None}, set())])
def test_a_removal_pass_after_one_that_cut_the_place_tells_the_place_it_has_from_another(
    w: MemoryWriter, named: dict[str, object], readers: set[str]
) -> None:
    """The source moves the item to c2 and back to c1, and the last pass names c1, c2 or only a parent."""
    saved(w.push(item("i", 1, container="c1", access=access(1, "container", BOB))))
    saved(w.push(item("i", 2, container="c2", access=access(2, "container", BOB), mode="remove_only")))
    assert not w.rows[("item", "i")].content_digest and w.readers("item", "i") == {"bob"}
    saved(w.push(Change("item", "i", access=access(3, "container", BOB))))
    assert w.readers("item", "i") == {"ann", "bob"}
    saved(w.push(item("i", 4, **named, access=access(4, "container"), mode="remove_only")))
    assert w.readers("item", "i") == readers


# -- references that have not arrived ----------------------------------------------------------------------------------


def test_a_missing_container_refuses_the_item_until_it_is_sent(w: MemoryWriter) -> None:
    new = item("i", 1, container="later", access=access(1, "container"))
    assert not refused(w.push(new), "container_not_found").error.retryable
    assert w.state("item", "i") in (None, "undefined")
    saved(w.push(box("later", 1, access(1, "none", BOB))))
    saved(w.push(new))
    assert w.readers("item", "i") == {"bob"}


def test_a_missing_parent_container_is_refused_not_guessed(w: MemoryWriter) -> None:
    decision = w.push(box("c3", 1, access(1, "parent", ANN), parent="later"))
    assert not refused(decision, "container_not_found").error.retryable


@pytest.mark.parametrize("gone", ["deleting", "deleted", "swept"])
def test_a_container_on_its_way_out_takes_no_new_items(w: MemoryWriter, gone: str) -> None:
    w.rows[("container", "c1")] = replace(w.rows[("container", "c1")], state=gone)
    decision = w.push(item("i", 1, container="c1", access=access(1, "container", ANN)))
    assert code(decision) in ("container_not_found", "entity_deleting")
    assert decision.error.retryable is (code(decision) == "entity_deleting")
    assert w.state("item", "i") in (None, "undefined")


def test_a_missing_group_gives_nobody_access_until_its_members_arrive(w: MemoryWriter) -> None:
    decision = saved(w.push(item("i", 1, container="c1", access=access(1, "none", group("g")))))
    assert [(x.code, x.ref) for x in decision.warnings] == [("group_not_defined", "g")]
    assert w.state("group", "g") == "undefined"
    assert w.readers("item", "i") == set()
    saved(w.push(team("g", 0, BOB)))
    assert w.readers("item", "i") == {"bob"}


def test_a_missing_parent_never_falls_back_to_the_container(w: MemoryWriter) -> None:
    decision = saved(w.push(item("i", 1, container="c1", parent="later", access=access(1, "parent", BOB))))
    assert [(x.code, x.ref) for x in decision.warnings] == [("parent_not_defined", "later")]
    assert w.readers("item", "i") == {"bob"}
    assert w.links[("item", "i")].follows in (None, ("item", "later"))
    assert w.rows[("item", "i")].inherit_from == "parent"


def test_a_child_is_open_to_the_readers_of_its_late_parent_without_another_push(w: MemoryWriter) -> None:
    saved(w.push(item("i", 1, container="c1", parent="later", access=access(1, "parent", BOB))))
    put(w, id_="later", acc=access(1, "none", CAT))
    assert w.readers("item", "i") == {"bob", "cat"}


@pytest.mark.parametrize("gone", [None, "undefined", "deleting", "deleted", "swept"])
@pytest.mark.parametrize(("combine", "left"), [("any", {"bob"}), ("all", set())])
def test_a_parent_that_is_not_there_leaves_only_the_own_list(
    w: MemoryWriter, gone: str | None, combine: str, left: set
) -> None:
    if gone:
        put(w, id_="top")
        w.rows[("item", "top")] = replace(w.rows[("item", "top")], state=gone)
        w.links[("item", "top")].grants = frozenset()  # access goes first
    acc = access(1, "parent", BOB, combine=combine)
    decision = saved(w.push(item("i", 1, container="c1", parent="top", access=acc)))
    assert "parent_not_defined" in [x.code for x in decision.warnings]
    assert w.readers("item", "i") == left
    if gone in ("deleting", "deleted", "swept"):
        assert w.rows[("item", "i")].access_state == "unresolved"
        assert w.links[("item", "i")].follows is None


def lose_parent(w: MemoryWriter, parent: Change, child: Change) -> None:
    """A full sync takes the parent away and a later one brings it back; nobody has sent the child again."""
    saved(w.push(parent))
    saved(w.push(child))
    w.open_sync("without")
    for change in (child, box("c1", 1), box("c2", 1)):
        w.push(change)
    assert w.sweep("without") == {("item", parent.external_id)}
    assert w.rows[("item", child.external_id)].access_state == "unresolved"
    w.open_sync("with")
    saved(w.push(replace(parent, session="with")))
    assert w.links[("item", child.external_id)].follows is None


def test_an_unchanged_push_repairs_access_once_the_parent_is_there(w: MemoryWriter) -> None:
    child = item("i", 1, container="c1", parent="top", access=access(1, "parent", BOB, combine="all"))
    top = item("top", 1, container="c1", access=access(1, "none", ANN, BOB))
    lose_parent(w, top, child)
    assert w.readers("item", "i") == set()
    decision = saved(w.push(child))
    assert decision.content == "unchanged"
    assert w.readers("item", "i") == {"bob"}
    assert w.rows[("item", "i")].access_state == "ok"


def test_a_parent_in_another_container_is_refused(w: MemoryWriter) -> None:
    put(w, id_="top", container="c2")
    new = item("i", 1, container="c1", parent="top", access=access(1, "parent"))
    assert not refused(w.push(new), "parent_in_other_container").error.retryable
    put(w)
    moved = item("i", 11, parent="top", access=access(11, "none", ANN))
    refused(nothing_changed(w, lambda: w.push(moved)), "parent_in_other_container")


@pytest.mark.parametrize("version", [0, 1])
def test_any_version_of_the_real_entry_replaces_a_stand_in(w: MemoryWriter, version: int) -> None:
    saved(w.push(item("i", 5, container="c1", parent="top", access=access(5, "parent"))))
    assert w.state("item", "top") == "undefined"
    decision = saved(w.push(item("top", version, container="c1", access=access(version, "none", BOB))))
    assert (decision.content, decision.access) == ("applied", "applied")


# -- loops and depth ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("entity", ["item", "container"])
def test_a_loop_is_refused(w: MemoryWriter, entity: str) -> None:
    def child(id_: str, parent: str | None, version: int) -> Change:
        place = {"container": "c1"} if entity == "item" else {}
        acc = access(version, "none", ANN)
        return Change(entity, id_, version=version, content=content("t", "b" if place else None), parent=parent, access=acc, **place)

    saved(w.push(child("a", None, 1)))
    saved(w.push(child("b", "a", 1)))
    saved(w.push(child("c", "b", 1)))
    for parent in ("a", "b", "c"):
        assert not refused(w.push(child("a", parent, 2)), "parent_cycle").error.retryable
    assert w.links[(entity, "a")].parent is None


@pytest.mark.parametrize(("entity", "parents"), [("item", 20), ("container", 19)])
def test_depth_counts_what_sits_under_the_thing_that_moves(w: MemoryWriter, entity: str, parents: int) -> None:
    def child(id_: str, parent: str | None, version: int = 1) -> Change:
        place = {"container": "c1"} if entity == "item" else {}
        acc = access(1, "none", ANN)
        return Change(entity, id_, version=version, content=content("t", "b" if place else None), parent=parent, access=acc, **place)

    for n in range(parents + 1):
        saved(w.push(child(f"n{n}", f"n{n - 1}" if n else None)))
    assert refused(w.push(child("deeper", f"n{parents}")), "too_deep").error.retryable is False
    saved(w.push(child("root", None)))
    refused(w.push(child("n0", "root", 2)), "too_deep")
    saved(w.push(child("n1", "root", 2)))


# -- deletes -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("version", [10, 11, 99])
def test_delete_of_a_live_entry_at_or_above_its_version_is_applied(w: MemoryWriter, version: int) -> None:
    put(w)
    assert saved(w.delete("item", "i", version)).result == "applied"
    row = w.rows[("item", "i")]
    assert (row.state, row.delete_version) == ("deleted", version)
    assert row.expires_at == NOW + 90 * DAY
    assert w.readers("item", "i") == set()


def test_delete_below_the_version_is_stale_and_says_which_number_was_in_the_way(w: MemoryWriter) -> None:
    put(w)
    decision = refused(nothing_changed(w, lambda: w.delete("item", "i", 9)), "stale_version")
    assert decision.result == "stale"
    assert decision.error.details["currentVersion"] == 10


def test_delete_not_above_the_last_delete_of_a_live_entry_is_conflict_never_unchanged(w: MemoryWriter) -> None:
    put(w)
    saved(w.delete("item", "i", 50))
    saved(w.push(item("i", 11, container="c1", access=access(11, "none", ANN), restore_of=50)))
    for version in (11, 49, 50):
        decision = nothing_changed(w, lambda v=version: w.delete("item", "i", v))
        assert decision.result == "conflict"
        assert decision.error.details["deleteVersion"] == 50
    assert saved(w.delete("item", "i", 51)).result == "applied"


def test_delete_of_an_entry_being_deleted_keeps_the_highest_and_starts_nothing(w: MemoryWriter) -> None:
    put(w)
    w.rows[("item", "i")] = replace(w.rows[("item", "i")], state="deleting", delete_version=20)
    for version, highest in ((5, 20), (30, 30), (25, 30)):
        decision = saved(w._delete(DeleteTarget("item", "i", version)))
        assert decision.result == "applying"
        assert not decision.writes or not (decision.writes.needs_job or decision.writes.remove)
        assert w.rows[("item", "i")].delete_version == highest
        assert w.state("item", "i") == "deleting"


def test_delete_of_a_deleted_entry_is_unchanged_and_keeps_the_highest(w: MemoryWriter) -> None:
    put(w)
    w.delete("item", "i", 20)
    for version, highest in ((5, 20), (30, 30), (25, 30)):
        assert saved(w.delete("item", "i", version)).result == "unchanged"
        assert w.rows[("item", "i")].delete_version == highest


@pytest.mark.parametrize("entity", ["item", "container", "group"])
def test_delete_of_an_id_never_seen_leaves_a_tombstone_for_its_late_first_push(w: MemoryWriter, entity: str) -> None:
    saved(w.delete(entity, "ghost", 20))
    assert w.state(entity, "ghost") == "deleted"
    late = Change(entity, "ghost", version=30, content=content(), access=access(30, "none", ANN))
    decision = refused(w.push(late), "group_id_retired" if entity == "group" else "item_deleted")
    assert entity == "group" or decision.error.details["deleteVersion"] == 20


def test_delete_of_a_stand_in_leaves_a_tombstone(w: MemoryWriter) -> None:
    saved(w.push(item("i", 5, container="c1", parent="top", access=access(5, "parent", BOB))))
    saved(w.delete("item", "top", 1))
    assert w.state("item", "top") == "deleted"
    refused(w.push(item("top", 9, container="c1", access=access(9, "none", ANN))), "item_deleted")


def test_delete_with_children_needs_cascade(w: MemoryWriter) -> None:
    put(w)
    assert not refused(nothing_changed(w, lambda: w.delete("container", "c1", 99)), "has_children").error.retryable
    decision = saved(w.delete("container", "c1", 99, cascade=True))
    assert (decision.result, decision.writes.row.state) == ("applying", "deleting")
    w.finish_jobs()
    assert (w.state("item", "i"), w.state("container", "c1")) == ("deleted", "deleted")


def test_a_deleted_group_keeps_its_name_in_grants_and_gives_nobody_access(w: MemoryWriter) -> None:
    """Which is why its id is never free again: whoever came back under it would get those grants."""
    saved(w.push(team("g", 1, BOB)))
    put(w, acc=access(10, "none", group("g")))
    assert w.readers("item", "i") == {"bob"}
    saved(w.delete("group", "g", 5))
    assert w.readers("item", "i") == set()
    assert group("g") in w.links[("item", "i")].grants
    refused(w.push(team("g", 6, CAT, restore_of=5)), "group_id_retired")
    assert w.readers("item", "i") == set()


def test_nothing_is_written_to_an_entry_that_is_being_deleted(w: MemoryWriter) -> None:
    put(w)
    w.rows[("item", "i")] = replace(w.rows[("item", "i")], state="deleting", delete_version=20)
    again = item("i", 99, "x", container="c1", access=access(99, "none", BOB))
    for change in (again, replace(again, restore_of=20), Change("item", "i", access=access(99, "none", BOB))):
        assert refused(nothing_changed(w, lambda c=change: w.push(c)), "entity_deleting").error.retryable
    assert w.change(AccessChange("item", "i", 99, 10, add=(BOB,))).error is not None
    assert w.links[("item", "i")].grants == {ANN}


@pytest.fixture
def half_deleted(w: MemoryWriter) -> MemoryWriter:
    """``top`` with a reader, ``mid`` and ``low`` in it; ``top`` is on its way out and still has its reader."""
    saved(w.push(box("top", 1, access(1, "none", BOB))))
    saved(w.push(box("mid", 1, access(1, "parent"), parent="top")))
    saved(w.push(box("low", 1, access(1, "none", ANN), parent="mid")))
    put(w, id_="in", acc=access(10, "none", ANN), container="mid")
    put(w, id_="both", acc=access(10, "container", ANN, combine="all"), container="mid")
    put(w, id_="out", acc=access(10, "container"))
    assert saved(w.delete("container", "top", 20, cascade=True)).writes.row.state == "deleting"
    assert w.readers("container", "mid") == {"bob"}, "the delete has not got to it yet"
    return w


@pytest.mark.parametrize("change", [
    item("new", 30, container="mid", parent=None, access=access(30, "container")),
    box("new", 30, access(30, "parent"), parent="mid"),
    item("new", 30, container="mid", parent="in", access=access(30, "container", CAT)),
    Change("item", "in", access=access(30, "container")),
    Change("item", "both", access=access(30, "container", ANN)),
    Change("item", "both", access=access(30, "container", BOB, combine="all")),
    box("low", 30, access(30, "parent", ANN), parent="mid"),
    item("out", 30, container="mid", parent=None, access=access(30, "container")),
], ids=["new-item", "new-container", "new-item-under-an-item", "inherits-again", "all-to-any", "named-under-all", "a-container", "moves-in"])
def test_nobody_gets_in_through_what_is_being_deleted(half_deleted: MemoryWriter, change: Change) -> None:
    w = half_deleted
    assert refused(nothing_changed(w, lambda: w.push(change)), "entity_deleting").error.retryable
    assert "bob" not in w.readers(change.entity, change.external_id)
    w.finish_jobs()
    assert w.state("container", "mid") == "deleted"


def test_a_change_call_lets_nobody_in_through_what_is_being_deleted(half_deleted: MemoryWriter) -> None:
    w = half_deleted
    decision = nothing_changed(w, lambda: w.change(AccessChange("item", "both", 30, 10, add=(BOB,))))
    assert refused(decision, "entity_deleting").error.retryable


def test_a_list_that_takes_away_and_adds_is_refused_as_a_whole_and_the_removal_alone_goes_through(
    half_deleted: MemoryWriter,
) -> None:
    """The client is told, never answered "applied" with a removal left out."""
    w, key = half_deleted, ("item", "both")
    mixed = Change(*key, access=access(30, "container", BOB, combine="all"))
    for call in (lambda: w.push(mixed), lambda: w.change(AccessChange(*key, 30, 10, add=(BOB,), remove=(ANN,)))):
        decision = refused(nothing_changed(w, call), "entity_deleting")
        assert (decision.error.retryable, decision.access) == (True, None)
        assert w.links[key].grants == {ANN}
    saved(w.change(AccessChange(*key, 31, 10, remove=(ANN,))))
    assert w.links[key].grants == set()


def test_a_whole_list_without_the_inherited_readers_takes_away_and_adds(half_deleted: MemoryWriter) -> None:
    w = half_deleted
    assert saved(w.push(Change("item", "in", access=access(30, "none", CAT)))).access == "applied"
    assert w.readers("item", "in") == {"cat"}, "ann is gone, nothing comes from above"


def test_a_removal_only_push_takes_away_under_a_delete(half_deleted: MemoryWriter) -> None:
    w = half_deleted
    w.push(Change("item", "both", access=access(30, "container", BOB), mode="remove_only"))
    assert w.links[("item", "both")].grants == set()
    assert w.readers("item", "both") == set()


def test_when_the_delete_is_through_the_answer_is_final(half_deleted: MemoryWriter) -> None:
    """What was refused for now is not refused for ever, and what is outside is taken again."""
    w = half_deleted
    late = item("new", 30, container="mid", parent=None, access=access(30, "container"))
    assert refused(w.push(late), "entity_deleting").error.retryable
    assert refused(w.push(Change("item", "in", access=access(30, "container"))), "entity_deleting").error.retryable
    w.finish_jobs()
    assert not refused(w.push(late), "container_not_found").error.retryable
    assert not refused(w.push(Change("item", "in", access=access(30, "container"))), "item_deleted").error.retryable
    saved(w.push(replace(late, container="c1")))
    assert w.readers("item", "new") == {"ann"}


def test_under_a_delete_removals_content_and_readers_of_its_own_go_on(half_deleted: MemoryWriter) -> None:
    w = half_deleted
    assert saved(w.push(item("in", 30, "renamed"))).content == "applied"
    saved(w.push(Change("item", "in", access=access(31, "none", CAT))))
    assert w.readers("item", "in") == {"cat"}
    saved(w.push(Change("item", "both", access=access(32, "none"))))
    assert w.readers("item", "both") == set()
    saved(w.push(item("in", 33, container="c1", parent=None, access=access(33, "container"))))
    assert w.readers("item", "in") == {"ann"}, "out of there it inherits as ever"


# -- bringing an entry back --------------------------------------------------------------------------------------------


@pytest.fixture
def gone(w: MemoryWriter) -> MemoryWriter:
    put(w)
    saved(w.delete("item", "i", 50))
    return w


def back(version: int = 10, acc: object = None, restore_of: int | None = 50, **more: object) -> Change:
    acc = access(10, "none", ANN) if acc is None else acc
    return item("i", version, container="c1", parent=None, access=acc, restore_of=restore_of, **more)


@pytest.mark.parametrize("restore_of", [None, 49, 51])
def test_a_deleted_entry_needs_the_number_of_its_delete(gone: MemoryWriter, restore_of: int | None) -> None:
    decision = refused(nothing_changed(gone, lambda: gone.push(back(99, restore_of=restore_of))), "item_deleted")
    assert decision.error.details["deleteVersion"] == 50
    assert not decision.error.retryable


@pytest.mark.parametrize("left_out", [{"access": UNSET}, {"content": UNSET}, {"content": None}])
def test_a_restore_must_carry_content_and_access(gone: MemoryWriter, left_out: dict) -> None:
    refused(nothing_changed(gone, lambda: gone.push(replace(back(), **left_out))), "restore_incomplete")


@pytest.mark.parametrize("version", [1, 10, 60])
def test_a_restore_applies_whatever_its_content_version_and_is_indexed_again(gone: MemoryWriter, version: int) -> None:
    decision = saved(gone.push(back(version)))
    assert (decision.content, decision.access) == ("applied", "applied")
    assert decision.writes.content and decision.writes.body
    row = gone.rows[("item", "i")]
    assert (row.state, row.version, row.access_version) == ("live", max(10, version), 10)
    assert gone.readers("item", "i") == {"ann"}
    assert not row.expires_at


@pytest.mark.parametrize(("version", "ok"), [(9, False), (10, False), (11, True)])
def test_a_restore_with_other_readers_needs_a_higher_access_version(
    gone: MemoryWriter, version: int, ok: bool
) -> None:
    change = back(acc=access(version, "none", BOB))
    if ok:
        saved(gone.push(change))
        assert gone.readers("item", "i") == {"bob"}
    else:
        assert nothing_changed(gone, lambda: gone.push(change)).error.code in (
            "stale_access_version",
            "access_conflict",
            "version_conflict",
        )


def test_a_late_retry_cannot_win_after_a_restore(gone: MemoryWriter) -> None:
    saved(gone.push(back(1, title="from the backup")))
    refused(nothing_changed(gone, lambda: gone.push(item("i", 9, "old"))), "stale_version")


def test_after_a_restore_from_an_older_copy_the_next_content_needs_a_version_above_the_stored_one(gone: MemoryWriter) -> None:
    saved(gone.push(back(1, title="from the backup")))
    assert gone.rows[("item", "i")].version == 10
    refused(nothing_changed(gone, lambda: gone.push(item("i", 10, "newer"))), "version_conflict")
    saved(gone.push(item("i", 11, "newer")))
    assert gone.links[("item", "i")].title == "newer"


def test_a_late_restore_cannot_undo_a_newer_delete(gone: MemoryWriter) -> None:
    restore = back()
    saved(gone.push(restore))
    saved(gone.delete("item", "i", 60))
    assert refused(gone.push(restore), "item_deleted").error.details["deleteVersion"] == 60
    saved(gone.push(replace(restore, restore_of=60)))


def test_a_deleted_twice_entry_is_restored_by_the_highest_number_only(gone: MemoryWriter) -> None:
    gone.delete("item", "i", 70)
    refused(gone.push(back()), "item_deleted")
    saved(gone.push(back(restore_of=70)))


def test_a_restore_after_a_change_call_may_repeat_the_stored_access_version(w: MemoryWriter) -> None:
    put(w)
    saved(w.change(edit(11, 10, [BOB])))
    saved(w.delete("item", "i", 50))
    saved(w.push(back(acc=access(11, "none", ANN, BOB))))
    assert w.readers("item", "i") == {"ann", "bob"}


def test_a_full_sync_brings_back_what_an_earlier_one_removed_also_after_a_change_call(w: MemoryWriter) -> None:
    """For what a full sync removed the stored versions are enough, or an unchanged entry could never return."""
    put(w)
    saved(w.change(edit(11, 10, [BOB])))
    w.open_sync("s1")
    for id_ in ("c1", "c2"):
        saved(w.push(box(id_, 1, session="s1")))
    assert w.sweep("s1") == {("item", "i")}
    w.open_sync("s2")
    saved(w.push(back(acc=access(11, "none", ANN, BOB), restore_of=None, session="s2")))
    assert w.readers("item", "i") == {"ann", "bob"}


@pytest.mark.parametrize("entity", ["container"])
def test_containers_are_restored_the_same_way(w: MemoryWriter, entity: str) -> None:
    first = Change(entity, "x", version=5, content=Content(title="n"), access=access(5, "none", BOB))
    saved(w.push(first))
    saved(w.delete(entity, "x", 7))
    refused(w.push(first), "item_deleted")
    refused(w.push(replace(first, access=UNSET, restore_of=7)), "restore_incomplete")
    saved(w.push(replace(first, restore_of=7)))
    assert w.state(entity, "x") == "live"


# -- rows a full sync removed ------------------------------------------------------------------------------------------


@pytest.fixture
def swept(w: MemoryWriter) -> MemoryWriter:
    put(w)
    w.open_sync("s1")
    for id_ in ("c1", "c2"):
        saved(w.push(box(id_, 1, access(1, "none", ANN), session="s1")))
    assert w.sweep("s1") == {("item", "i")}
    assert (w.state("item", "i"), w.rows[("item", "i")].swept_round) == ("swept", 1)
    return w


def test_a_swept_entry_is_readable_by_nobody(swept: MemoryWriter) -> None:
    assert swept.readers("item", "i") == set()


def test_a_later_full_sync_brings_a_swept_entry_back_with_its_stored_versions(swept: MemoryWriter) -> None:
    refused(swept.push(back(restore_of=None)), "item_deleted")
    refused(swept.push(back(restore_of=None, session="s1")), "item_deleted")
    swept.open_sync("s2")
    refused(swept.push(back(9, restore_of=None, session="s2")), "item_deleted")
    decision = saved(swept.push(back(restore_of=None, session="s2")))
    assert decision.writes.body
    assert swept.readers("item", "i") == {"ann"}


def test_a_higher_content_version_brings_a_swept_entry_back_without_a_full_sync(swept: MemoryWriter) -> None:
    refused(swept.push(replace(back(11, restore_of=None), access=UNSET)), "restore_incomplete")
    saved(swept.push(back(11, restore_of=None)))


def test_restore_of_works_for_a_swept_entry_whose_source_went_back(swept: MemoryWriter) -> None:
    named = refused(swept.push(back(3, restore_of=None)), "item_deleted").error.details["deleteVersion"]
    assert named is not None
    saved(swept.push(back(3, restore_of=named)))


def test_an_explicit_delete_of_a_swept_entry_counts_as_a_delete(swept: MemoryWriter) -> None:
    saved(swept.delete("item", "i", 90))
    swept.open_sync("s2")
    refused(swept.push(back(99, restore_of=None, session="s2")), "item_deleted")
    refused(swept.push(back(99, restore_of=None)), "item_deleted")


def test_a_sweep_takes_only_live_rows_of_an_earlier_round(w: MemoryWriter) -> None:
    put(w)
    w.open_sync("s1")
    saved(w.push(item("i", 10)))  # unchanged, outside the session, and still stamped with the round
    for id_ in ("c1", "c2"):
        saved(w.push(box(id_, 1, access(1, "none", ANN), session="s1")))
    refused(w.push(item("bad", 1, container="c1", session="s1")), "access_required")
    assert w.sweep("s1") == set()
    assert w.state("item", "bad") == "undefined"
    assert w.rows[("item", "bad")].round == 1


def test_a_refused_entry_is_still_marked_as_seen(w: MemoryWriter) -> None:
    put(w)
    w.open_sync("s1")
    refused(w.push(item("i", 9, "old", session="s1")), "stale_version")
    row = w.rows[("item", "i")]
    assert (row.round, row.session) == (1, "s1")
    saved(w.push(item("i", 10)))
    assert w.rows[("item", "i")].session == "s1"


def test_a_group_a_full_sync_did_not_name_loses_its_members(w: MemoryWriter) -> None:
    saved(w.push(team("g", 1, BOB)))
    put(w, acc=access(10, "none", group("g")))
    w.open_sync("s1")
    for change in (item("i", 10), box("c1", 1), box("c2", 1)):
        saved(w.push(change))
    assert w.sweep("s1") == {("group", "g")}
    assert w.readers("item", "i") == set()


def test_a_child_keeps_only_its_own_readers_when_its_parent_is_swept(w: MemoryWriter) -> None:
    put(w, id_="top")
    put(w, parent="top", acc=access(10, "parent", BOB))
    assert w.readers("item", "i") == {"ann", "bob"}
    w.open_sync("s1")
    for change in (item("i", 10), box("c1", 1), box("c2", 1)):
        saved(w.push(change))
    assert w.sweep("s1") == {("item", "top")}
    assert w.readers("item", "i") == {"bob"}
    assert w.rows[("item", "i")].access_state == "unresolved"


# -- numbers and names -------------------------------------------------------------------------------------------------


def test_version_in_microseconds_is_out_of_range() -> None:
    assert rules.version_allowed(NOW, NOW)
    assert not rules.version_allowed(NOW * 1_000, NOW)


@pytest.mark.parametrize(
    ("version", "ok"),
    [(-1, False), (0, True), (1, True), (NOW + 300_000, True), (NOW + 300_001, False), (2**53, False)],
)
def test_versions_run_from_zero_to_five_minutes_ahead(version: int, ok: bool) -> None:
    assert rules.version_allowed(version, NOW) is ok


@pytest.mark.parametrize("version", [True, False, 1.0, "5", None])
def test_a_version_is_a_whole_number(version: object) -> None:
    assert not rules.version_allowed(version, NOW)


def test_ids_differ_by_case_accent_form_and_inner_space() -> None:
    ids = ["note-1", "Note-1", "caf\u00e9", "cafe\u0301", "a b", "a  b", "ab", "a\u00a0b"]
    assert len({rules.internal_id(ORG, CONNECTOR, "item", id_) for id_ in ids}) == len(ids)
    assert rules.internal_id(ORG, CONNECTOR, "item", "x") == rules.internal_id(ORG, CONNECTOR, "item", "x")
    assert uuid.UUID(rules.internal_id(ORG, CONNECTOR, "item", "x")).version == 5


def test_ids_differ_by_org_source_and_entity_and_no_two_parts_can_be_confused() -> None:
    parts = [
        ("o", "c", "item", "x"),
        ("o2", "c", "item", "x"),
        ("o", "c2", "item", "x"),
        ("o", "c", "container", "x"),
        ("o", "c", "group", "x"),
        ("o:c", "item", "item", "x"),
        ("o", "c:item", "item", "x"),
        ("o", "c", "item", "item:x"),
        ("o/c", "c", "item", "x"),
        ("o", "c/c", "item", "x"),
        ("o\x00c", "c", "item", "x"),
        ("o", "c\x00c", "item", "x"),
        ('o","c', "c", "item", "x"),
        ("o", 'c","c', "item", "x"),
    ]
    assert len({rules.internal_id(*p) for p in parts}) == len(parts)


@pytest.mark.parametrize(
    ("id_", "ok"),
    [
        ("a", True),
        ("https://crm.example.com/n/1?a=b#c", True),
        ("a b", True),
        ("x" * 1_200, True),
        ("x" * 1_201, False),
        ("\u00e9" * 1_200, True),
        ("\u20ac" * 800, True),
        ("\u20ac" * 801, False),
        ("", False),
        (" a", False),
        ("a ", False),
        ("a\u00a0", False),
        ("a\nb", False),
        ("a\x00b", False),
        ("a\x7fb", False),
        ("a\x85b", False),
        ("a\ud800", False),
    ],
)
def test_which_ids_are_allowed(id_: str, ok: bool) -> None:
    assert rules.valid_external_id(id_) is ok


@pytest.mark.parametrize(
    ("kind", "ok"),
    [("note", True), ("a-b_9", True), ("a" * 64, True), ("a" * 65, False), ("", False), ("Note", False), ("é", False)],
)
def test_which_kinds_are_allowed(kind: str, ok: bool) -> None:
    assert rules.valid_kind(kind) is ok


def test_only_ascii_letters_are_lowered_in_addresses(w: MemoryWriter) -> None:
    assert rules.lower_address("DANA.K@ACME.COM") == "dana.k@acme.com"
    kelvin = "\u212aim@acme.com"
    assert rules.lower_address(kelvin) == kelvin
    assert rules.lower_address("\u0130\u00c9A@x.io") == "\u0130\u00c9a@x.io"
    put(w, acc=access(10, "none", user("kim@acme.com")))
    access_conflicts(w.push(Change("item", "i", access=access(10, "none", user(kelvin)))), 10)


# -- changes to a stored list ------------------------------------------------------------------------------------------


def edit(version: int, base: int, add: tuple = (), remove: tuple = (), id_: str = "i") -> AccessChange:
    return AccessChange("item", id_, version, base, tuple(add), tuple(remove))


def test_a_change_adds_and_removes_and_leaves_the_rest(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    decision = saved(w.change(edit(11, 10, [CAT], [user("ANN@x.io")])))
    assert decision.result == "applied"
    assert w.links[("item", "i")].grants == {BOB, CAT}
    row = w.rows[("item", "i")]
    assert (row.access_version, row.grant_count) == (11, 2)


@pytest.mark.parametrize("base", [9, 11])
def test_a_change_on_another_base_is_refused(w: MemoryWriter, base: int) -> None:
    put(w)
    decision = refused(nothing_changed(w, lambda: w.change(edit(12, base, [BOB]))), "base_version_mismatch")
    assert decision.result == "conflict"
    assert decision.error.details["currentAccessVersion"] == 10


def test_a_repeat_of_the_last_change_is_unchanged_only_while_it_is_the_last(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    first = edit(11, 10, [CAT], [ANN])
    saved(w.change(first))
    assert saved(nothing_changed(w, lambda: w.change(first))).result == "unchanged"
    saved(w.change(edit(12, 11, [ANN])))
    refused(nothing_changed(w, lambda: w.change(first)), "base_version_mismatch")


def test_the_same_change_under_another_number_is_not_a_repeat(w: MemoryWriter) -> None:
    put(w)
    saved(w.change(edit(11, 10, [BOB])))
    refused(nothing_changed(w, lambda: w.change(edit(12, 10, [BOB]))), "base_version_mismatch")


def test_a_repeat_of_the_last_change_after_a_whole_list_is_refused(w: MemoryWriter) -> None:
    put(w)
    first = edit(11, 10, [BOB])
    saved(w.change(first))
    saved(w.push(Change("item", "i", access=access(12, "none", ANN))))
    refused(nothing_changed(w, lambda: w.change(first)), "base_version_mismatch")


@pytest.mark.parametrize("version", [9, 10])
def test_a_change_must_raise_the_version(w: MemoryWriter, version: int) -> None:
    put(w)
    assert nothing_changed(w, lambda: w.change(edit(version, 10, [BOB]))).error is not None


def test_a_removal_that_finds_nobody_is_refused_as_a_whole(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN))
    refused(nothing_changed(w, lambda: w.change(edit(11, 10, [CAT], [BOB]))), "nothing_to_remove")


def test_a_change_of_an_entry_that_is_not_there_is_refused(w: MemoryWriter) -> None:
    assert w.change(edit(11, 10, [BOB], id_="never")).error is not None
    assert w.state("item", "never") in (None, "undefined")
    put(w)
    w.delete("item", "i", 99)
    assert w.change(edit(11, 10, [BOB])).error is not None
    assert w.readers("item", "i") == set()


def test_after_a_change_the_old_list_is_compared_for_real(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    saved(w.change(edit(11, 10, [], [BOB])))
    old = Change("item", "i", access=access(12, "none", ANN, BOB))
    assert saved(w.push(old)).access == "applied"
    assert w.readers("item", "i") == {"ann", "bob"}


def test_after_a_change_the_full_list_with_the_same_version_is_unchanged_or_conflict(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    saved(w.change(edit(11, 10, [CAT], [BOB])))
    access_conflicts(nothing_changed(w, lambda: w.push(Change("item", "i", access=access(11, "none", ANN)))), 11)
    full = Change("item", "i", access=access(11, "none", ANN, CAT))
    assert saved(w.push(full)).access == "unchanged"
    assert w.rows[("item", "i")].list_digest == rules.list_digest([ANN, CAT])
    assert saved(w.push(replace(full, access=replace(full.access, version=5)))).access == "unchanged"


def test_after_a_change_the_old_list_with_its_old_version_is_stale(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    saved(w.change(edit(11, 10, [], [BOB])))
    old = Change("item", "i", access=access(10, "none", ANN, BOB))
    refused(nothing_changed(w, lambda: w.push(old)), "stale_access_version")
    assert w.readers("item", "i") == {"ann"}


def test_a_change_never_touches_inheritance_or_combine(w: MemoryWriter) -> None:
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB))))
    put(w, acc=access(10, "container", BOB, combine="all"))
    saved(w.change(edit(11, 10, [CAT])))
    links = w.links[("item", "i")]
    assert (links.combine, links.follows) == ("all", ("container", "c1"))
    assert w.readers("item", "i") == {"bob"}


# -- long lists, removals first ----------------------------------------------------------------------------------------


def long_list(w: MemoryWriter, version: int, *grants: Grant, inherit: str = "none", combine: str = "any") -> Access:
    ref = w.give_list(f"file-{version}", grants)
    return Access(version=version, inherit_from=inherit, combine=combine, list_ref=ref)


@pytest.fixture
def leaving(w: MemoryWriter) -> MemoryWriter:
    """Ann is on her way out of container c2; the job has not reached her yet."""
    put(w)
    saved(w.push(team("known", 1, BOB)))
    saved(w.push(box("c1", 2, access(2, "none", ANN, group("known")))))
    decision = saved(w.push(Change("container", "c2", access=long_list(w, 2, BOB))))
    assert decision.result == "applying"
    assert w.rows[("container", "c2")].list_job == "removing"
    return w


def held(w: MemoryWriter, change: object) -> None:
    act = w.change if isinstance(change, AccessChange) else w.push
    decision = refused(nothing_changed(w, lambda: act(change)), "access_applying")
    assert decision.error.retryable
    assert decision.error.details["removalsLeft"] >= 0


@pytest.mark.parametrize(
    "change",
    [
        item("new", 1, container="c2", access=access(1, "container")),
        item("i", 11, "new title"),
        item("i", 11, "t", "b2"),
        item("i", 11, container="c2", access=access(11, "none", ANN)),
        box("c9", 1, access(1, "none", ANN)),
        box("c1", 3, access(3, "none", ANN, group("known")), parent="c2"),
        Change("item", "i", access=access(11, "none", ANN, group("known"))),
        Change("item", "i", access=access(11, "container", ANN)),
        edit(11, 10, [group("known")]),
    ],
)
def test_new_access_waits_while_somebody_is_being_removed(leaving: MemoryWriter, change: object) -> None:
    held(leaving, change)
    leaving.finish_jobs()
    act = leaving.change if isinstance(change, AccessChange) else leaving.push
    saved(act(change))


def test_from_all_to_any_waits_and_from_any_to_all_does_not(w: MemoryWriter) -> None:
    put(w, acc=access(10, "container", ANN, combine="all"))
    put(w, id_="j", acc=access(10, "container", ANN))
    saved(w.push(Change("container", "c2", access=long_list(w, 2, BOB))))
    held(w, Change("item", "i", access=access(11, "container", ANN)))
    saved(w.push(Change("item", "j", access=access(11, "container", ANN, combine="all"))))


def test_nobody_joins_a_group_whose_grant_is_on_its_way_out(w: MemoryWriter) -> None:
    """Cat is on neither the old nor the new list of c2, and must not get in while the job has yet to reach the group."""
    saved(w.push(team("g", 1, BOB)))
    saved(w.push(box("c2", 2, access(2, "none", group("g")))))
    saved(w.push(Change("container", "c2", access=long_list(w, 3, ANN))))
    w.push(team("g", 2, BOB, CAT))
    assert "cat" not in w.readers("container", "c2")
    w.change(AccessChange("group", "g", 3, w.rows[("group", "g")].access_version, add=(CAT,)))
    assert "cat" not in w.readers("container", "c2")


def test_naming_a_person_on_a_narrowed_item_waits_while_they_leave_its_container(w: MemoryWriter) -> None:
    """With combine "all" the name opens the item only through the container, which Bob is about to lose."""
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB))))
    put(w, acc=access(10, "container", ANN, combine="all"))
    saved(w.push(Change("container", "c1", access=long_list(w, 3, ANN))))
    w.push(Change("item", "i", access=access(11, "container", ANN, BOB, combine="all")))
    assert "bob" not in w.readers("item", "i")
    w.change(edit(12, w.rows[("item", "i")].access_version, [BOB]))
    assert "bob" not in w.readers("item", "i")


def test_what_repeats_stored_access_does_not_wait(leaving: MemoryWriter) -> None:
    w = leaving
    saved(w.push(Change("container", "c1", access=access(3, "none", group("known")))))
    assert w.links[("container", "c1")].grants == {group("known")}
    saved(w.push(Change("item", "i", access=access(11, "none", BOB))))  # a named person
    saved(w.change(edit(12, 11, [CAT], [BOB])))
    assert saved(w.push(item("i", 10))).content == "unchanged"
    saved(w.delete("item", "i", 99))


def test_a_missing_link_counts_as_access_not_given_yet(w: MemoryWriter) -> None:
    child = item("i", 1, container="c1", parent="top", access=access(1, "parent"))
    lose_parent(w, item("top", 1, container="c1", access=access(1, "none", ANN)), child)
    saved(w.push(Change("container", "c2", access=long_list(w, 2, BOB))))
    held(w, child)
    w.finish_jobs()
    saved(w.push(child))
    assert w.readers("item", "i") == {"ann"}


def test_wider_inheritance_of_a_long_list_waits_for_its_removals(w: MemoryWriter) -> None:
    saved(w.push(box("c3", 1, access(1, "none", BOB), parent="c1")))
    wider = Change("container", "c3", access=long_list(w, 2, CAT, inherit="parent"))
    saved(w.push(wider))
    row = w.rows[("container", "c3")]
    assert (row.pending_inherit_from, w.links[("container", "c3")].follows) == ("parent", None)
    w.finish_jobs()
    assert w.readers("container", "c3") == {"ann", "cat"}


def test_narrower_inheritance_of_a_long_list_takes_effect_at_once(w: MemoryWriter) -> None:
    saved(w.push(box("c3", 1, access(1, "parent", BOB), parent="c1")))
    saved(w.push(box("c4", 1, access(1, "parent", BOB), parent="c1")))
    saved(w.push(Change("container", "c3", access=long_list(w, 2, BOB, CAT))))
    assert w.links[("container", "c3")].follows is None
    saved(w.push(Change("container", "c4", access=long_list(w, 3, BOB, inherit="parent", combine="all"))))
    assert w.links[("container", "c4")].combine == "all"


def test_wider_combine_of_a_long_list_waits_for_its_removals(w: MemoryWriter) -> None:
    saved(w.push(box("c3", 1, access(1, "parent", BOB, combine="all"), parent="c1")))
    saved(w.push(Change("container", "c3", access=long_list(w, 2, CAT, inherit="parent"))))
    row = w.rows[("container", "c3")]
    assert (row.pending_combine, w.links[("container", "c3")].combine) == ("any", "all")
    w.finish_jobs()
    assert w.readers("container", "c3") == {"ann", "cat"}


@pytest.mark.parametrize("size", [1_000, 1_001])
def test_a_short_list_over_a_long_one_goes_through_the_job(w: MemoryWriter, size: int) -> None:
    people = [user(f"p{n}@x.io") for n in range(size)]
    saved(w.push(Change("container", "c1", access=long_list(w, 2, *people))))
    w.finish_jobs()
    decision = saved(w.push(Change("container", "c1", access=access(3, "none", BOB))))
    assert (decision.result == "applying") is (size > 1_000)
    assert (w.rows[("container", "c1")].list_job == "removing") is (size > 1_000)
    w.finish_jobs()
    assert w.links[("container", "c1")].grants == {BOB}


def test_deleting_a_long_list_is_a_job(w: MemoryWriter) -> None:
    saved(w.push(replace(team("g", 1, BOB), access=long_list(w, 1, *(user(f"p{n}@x.io") for n in range(1_001))))))
    w.finish_jobs()
    decision = rules.decide_delete(w.rows[("group", "g")], DeleteTarget("group", "g", 5), NOW, w.facts(Change("group", "g")))
    assert decision.result == "applying"
    row = decision.writes.row
    assert (row.state, row.list_job, row.job_target) == ("deleting", "removing", "empty")
    assert decision.writes.needs_job


def test_a_change_to_a_list_that_is_being_applied_waits_and_a_whole_list_replaces_it(leaving: MemoryWriter) -> None:
    w = leaving
    change = AccessChange("container", "c2", 3, 2, remove=(ANN,))
    refused(nothing_changed(w, lambda: w.change(change)), "access_applying")
    saved(w.push(Change("container", "c2", access=long_list(w, 4, CAT))))
    w.finish_jobs()
    assert w.readers("container", "c2") == {"cat"}


def test_the_same_long_list_again_keeps_the_job(leaving: MemoryWriter) -> None:
    w = leaving
    saved(w.push(Change("container", "c2", access=long_list(w, 5, BOB))))
    row = w.rows[("container", "c2")]
    assert (row.access_version, row.list_job, row.job_target) == (5, "removing", "list")


def test_a_list_file_after_a_change_is_only_compared(w: MemoryWriter) -> None:
    saved(w.change(AccessChange("container", "c1", 2, 1, add=(BOB,))))
    before = w.rows[("container", "c1")]
    decision = saved(w.push(Change("container", "c1", access=long_list(w, 2, ANN, CAT))))
    assert decision.result == "applying"
    row = w.rows[("container", "c1")]
    assert (row.list_job, row.job_target) == ("checking", "check")
    assert replace(row, list_job=None, job_target=None, updated_at=before.updated_at) == before
    assert not w.removing()
    assert w.links[("container", "c1")].grants == {ANN, BOB}


def test_diff_access_names_who_goes_who_comes_and_which_way_it_moves() -> None:
    def diff(old: Access, new: Access) -> tuple:
        found = rules.diff_access(old, new)
        return found.removals, found.additions, found.widens, found.narrows

    a, b = access(1, "none", ANN), access(2, "none", BOB)
    assert diff(a, replace(a, version=5)) == (frozenset(), frozenset(), False, False)
    assert diff(a, b) == ({ANN}, {BOB}, True, True)
    assert diff(a, access(2, "none")) == ({ANN}, frozenset(), False, True)
    assert diff(access(1, "none"), a) == (frozenset(), {ANN}, True, False)
    assert diff(a, access(2, "container", ANN))[2:] == (True, False)
    assert diff(access(2, "container", ANN), a)[2:] == (False, True)
    any_, all_ = access(1, "container", ANN), access(2, "container", ANN, combine="all")
    assert diff(any_, all_)[2:] == (False, True)
    assert diff(all_, any_)[2:] == (True, False)
    assert diff(access(1, "container", ANN), access(1, "parent", ANN))[2:] == (True, True)


# -- only take away ----------------------------------------------------------------------------------------------------


def take(id_: str, version: int, acc: Access, **more: object) -> Change:
    more.setdefault("container", "c1")
    more.setdefault("parent", None)
    return item(id_, version, access=acc, mode="remove_only", **more)


def test_taking_away_creates_nothing_and_adds_nobody(w: MemoryWriter) -> None:
    w.push(take("new", 5, access(5, "none", BOB)))
    assert w.state("item", "new") in (None, "undefined")
    put(w, acc=access(10, "none", ANN, BOB))
    w.push(take("i", 11, access(11, "container", BOB, CAT, group("g")), body="b2"))
    links = w.links[("item", "i")]
    assert (links.grants, links.follows, links.body) == ({BOB}, None, text("b"))


def test_what_was_only_taken_away_is_settled_by_the_next_whole_push(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    w.push(take("i", 11, access(11, "none", ANN, CAT)))
    row = w.rows[("item", "i")]
    assert row.adds_due
    whole = item("i", 11, container="c1", parent=None, access=access(11, "none", ANN, CAT))
    saved(w.push(whole))
    assert w.links[("item", "i")].grants == {ANN, CAT}
    assert not w.rows[("item", "i")].adds_due


def test_a_person_taken_away_and_added_again_gets_back_in(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, BOB))
    w.push(take("i", 11, access(11, "none", ANN)))
    assert w.readers("item", "i") == {"ann"}
    saved(w.push(item("i", 12, container="c1", parent=None, access=access(12, "none", ANN, BOB))))
    assert w.readers("item", "i") == {"ann", "bob"}


@pytest.mark.parametrize("place", [{"container": "c2"}, {"parent": "elsewhere"}])
def test_taking_away_cuts_the_inheritance_of_a_place_that_is_left(w: MemoryWriter, place: dict) -> None:
    put(w, id_="top", acc=access(1, "none", ANN))
    inherit = "container" if "container" in place else "parent"
    put(w, parent="top", acc=access(10, inherit, BOB))
    assert w.readers("item", "i") == {"ann", "bob"}
    kept = {"container": "c1", "parent": "top", **place}
    w.push(take("i", 11, access(11, inherit, BOB), **kept))
    assert w.readers("item", "i") == {"bob"}


def test_taking_away_goes_from_any_to_all_and_never_back(w: MemoryWriter) -> None:
    put(w, acc=access(10, "container", BOB))
    w.push(take("i", 11, access(11, "container", BOB, combine="all")))
    assert w.links[("item", "i")].combine == "all"
    assert w.readers("item", "i") == set()
    w.push(take("i", 12, access(12, "container", BOB)))
    assert w.links[("item", "i")].combine == "all"


def test_taking_away_ignores_an_older_list(w: MemoryWriter) -> None:
    put(w)
    w.push(take("i", 9, access(9, "none", BOB)))
    assert w.readers("item", "i") == {"ann"}


def test_taking_away_brings_nothing_back_from_a_tombstone(gone: MemoryWriter) -> None:
    gone.push(replace(back(99, access(99, "none", BOB)), mode="remove_only"))
    assert gone.state("item", "i") == "deleted"
    assert gone.readers("item", "i") == set()


def test_taking_away_does_not_wait_for_another_removal(leaving: MemoryWriter) -> None:
    leaving.push(take("i", 11, access(11, "none")))
    assert leaving.readers("item", "i") == set()


def test_taking_away_replaces_a_list_that_is_still_being_applied(leaving: MemoryWriter) -> None:
    """Nobody would work on that list any more, and a source with a list that never ends takes no new content."""
    w = leaving
    w.push(Change("container", "c2", access=access(3, "none", CAT), mode="remove_only"))
    w.finish_jobs()
    assert not w.removing()
    assert w.readers("container", "c2") == set()


def test_what_was_left_out_stays_owed_until_the_whole_entry_is_applied(w: MemoryWriter) -> None:
    """The entry was seen in another place; a list alone does not bring it there."""
    put(w)
    w.push(take("i", 11, access(11, "none", ANN), container="c2"))
    assert w.rows[("item", "i")].adds_due
    saved(w.push(Change("item", "i", access=access(12, "none", ANN, BOB))))
    assert w.rows[("item", "i")].adds_due
    saved(w.push(item("i", 13, container="c2", parent=None, access=access(12, "none", ANN, BOB))))
    assert w.links[("item", "i")].container == "c2"
    assert not w.rows[("item", "i")].adds_due


def test_taking_away_from_a_long_list_is_a_job(w: MemoryWriter) -> None:
    people = [user(f"p{n}@x.io") for n in range(1_001)]
    saved(w.push(Change("container", "c1", access=long_list(w, 2, *people))))
    w.finish_jobs()
    decision = w.push(Change("container", "c1", access=access(3, "none"), mode="remove_only"))
    assert decision.writes.needs_job
    assert w.rows[("container", "c1")].list_job == "removing"


def test_taking_away_remembers_the_version_of_a_list_that_did_not_change(w: MemoryWriter) -> None:
    """Version 12 was seen to say the same as version 10, so version 11 is old news and lets nobody in."""
    put(w)
    w.push(take("i", 10, access(12, "none", ANN)))
    w.push(item("i", 10, container="c1", parent=None, access=access(11, "none", ANN, BOB)))
    assert w.readers("item", "i") == {"ann"}


# -- holds of a full sync ----------------------------------------------------------------------------------------------


def counts(items: int = 0, containers: int = 0, groups: int = 0) -> dict[str, int]:
    return {"item": items, "container": containers, "group": groups}


@pytest.mark.parametrize(
    ("seen", "live", "unseen", "reason"),
    [
        (counts(100, 10, 10), counts(100, 10, 10), counts(), None),
        (counts(), counts(), counts(), None),
        # Nothing seen of one entity, and there are live ones: however few.
        (counts(0, 5, 5), counts(1, 5, 5), counts(1), "source_empty"),
        (counts(100, 0, 5), counts(100, 1, 5), counts(0, 1), "source_empty"),
        (counts(100, 5, 0), counts(100, 5, 1), counts(0, 0, 1), "source_empty"),
        # Items: more than 20% and more than 10.
        (counts(80, 5, 5), counts(100, 5, 5), counts(20), None),
        (counts(79, 5, 5), counts(100, 5, 5), counts(21), "too_many_deletes"),
        (counts(10, 5, 5), counts(20, 5, 5), counts(10), None),
        (counts(9, 5, 5), counts(20, 5, 5), counts(11), "too_many_deletes"),
        # Containers and groups: 20% alone.
        (counts(100, 4, 5), counts(100, 5, 5), counts(0, 1), None),
        (counts(100, 3, 5), counts(100, 4, 5), counts(0, 1), "too_many_deletes"),
        (counts(100, 5, 1), counts(100, 5, 2), counts(0, 0, 1), "too_many_deletes"),
        (counts(100, 5, 8), counts(100, 5, 10), counts(0, 0, 2), None),
    ],
)
def test_when_a_full_sync_waits_for_an_admin(seen: dict, live: dict, unseen: dict, reason: str | None) -> None:
    hold = rules.needs_hold(seen, live, unseen)
    assert (hold.reason if hold else None) == reason
    assert (rules.needs_hold(seen, live, unseen, declared=seen) is None) is (reason is None)


@pytest.mark.parametrize("entity", ["item", "container", "group"])
@pytest.mark.parametrize("off", [-1, 1])
def test_other_counts_than_the_client_meant_to_send_are_held(entity: str, off: int) -> None:
    seen = counts(100, 10, 10)
    declared = {**seen, entity: seen[entity] + off}
    assert rules.needs_hold(seen, seen, counts(), declared=declared).reason == "counts_mismatch"


# -- digests -----------------------------------------------------------------------------------------------------------


def test_the_body_digest_covers_the_body_alone_and_the_list_digest_the_list_alone() -> None:
    base = item("i", 1, container="c1", parent=None, access=access(1, "container", ANN))
    first = rules.digests(base)
    title = rules.digests(replace(base, content=content("other", "b")))
    assert (title.body, title.content != first.content) == (first.body, True)
    moved = rules.digests(replace(base, container="c2"))
    assert (moved.body, moved.content != first.content) == (first.body, True)
    narrow = rules.digests(replace(base, access=access(1, "none", ANN)))
    assert (narrow.list, narrow.access != first.access) == (first.list, True)
    both = rules.digests(replace(base, access=access(1, "container", ANN, combine="all")))
    assert (both.list, both.access != first.access) == (first.list, True)
    assert rules.digests(replace(base, version=9, access=replace(base.access, version=9))) == first


def test_two_lists_never_share_a_digest_because_of_how_they_are_joined() -> None:
    lists = [
        [],
        [ANN],
        [ANN, BOB],
        [user("ann@x.io,bob@x.io")],
        [user("ann@x.io\nbob@x.io")],
        [group("ann@x.io")],
        [group("org")],
        [EVERYONE],
        [ANN, group("bob@x.io")],
        [group("G")],
        [group("g")],
    ]
    assert len({rules.list_digest(x) for x in lists}) == len(lists)


def test_a_row_of_the_store_is_never_changed_in_place(w: MemoryWriter) -> None:
    put(w)
    row = w.rows[("item", "i")]
    copy = replace(row)
    w.push(item("i", 11, "x", access=access(11, "none", BOB)))
    assert row == copy
    assert isinstance(row, LedgerRow)


# -- when a list, a pass that only takes away, a move or a delete meets another write ----------------------------------


@pytest.mark.parametrize("version", [5, 6])
@pytest.mark.parametrize("done", [False, True])
def test_a_whole_push_after_taking_away_with_the_same_list_file(w: MemoryWriter, version: int, done: bool) -> None:
    """The usual order of a feed. The whole push neither ends the removal nor counts the additions as made."""
    saved(w.push(box("c1", 2, access(2, "none", ANN, BOB))))
    saved(w.push(box("c1", 2, long_list(w, 5, ANN, CAT), parent=None, mode="remove_only")))
    if done:
        w.finish_jobs()
        assert w.readers("container", "c1") == {"ann"}
    saved(w.push(box("c1", 2, long_list(w, version, ANN, CAT), parent=None)))
    if not done:
        assert w.removing() == {("container", "c1")}
    w.finish_jobs()
    assert w.readers("container", "c1") == {"ann", "cat"}
    assert saved(w.push(box("c1", 2, long_list(w, version, ANN, CAT), parent=None))).result == "unchanged"


def test_taking_away_does_not_repair_what_has_lost_its_parent(w: MemoryWriter) -> None:
    child = item("i", 1, container="c1", parent="top", access=access(1, "parent", BOB, CAT))
    lose_parent(w, item("top", 1, container="c1", access=access(1, "none", ANN)), child)
    saved(w.push(Change("container", "c2", access=long_list(w, 2, BOB))))
    w.push(take("i", 1, access(2, "parent", BOB), parent="top"))
    assert w.links[("item", "i")].follows is None
    assert w.readers("item", "i") == {"bob"}
    w.finish_jobs()
    saved(w.push(item("i", 1, container="c1", parent="top", access=access(2, "parent", BOB))))
    assert w.readers("item", "i") == {"ann", "bob"}


def test_a_list_file_does_not_repair_a_lost_parent_before_the_removals(w: MemoryWriter) -> None:
    saved(w.push(box("top", 1, access(1, "none", ANN))))
    saved(w.push(box("low", 1, access(1, "parent", BOB), parent="top")))
    w.open_sync("without")
    for change in (box("low", 1), box("c1", 1), box("c2", 1)):
        saved(w.push(change))
    assert w.sweep("without") == {("container", "top")}
    w.open_sync("with")
    saved(w.push(box("top", 1, access(1, "none", ANN), session="with")))
    saved(w.push(Change("container", "c2", access=long_list(w, 2, BOB))))
    saved(w.push(Change("container", "low", access=long_list(w, 2, BOB, CAT, inherit="parent"))))
    assert w.readers("container", "low") <= {"ann", "bob", "cat"}
    w.finish_jobs()
    assert w.readers("container", "low") == {"ann", "bob", "cat"}


def test_a_list_file_and_a_move_at_once_open_the_new_place_only_after_the_removals(w: MemoryWriter) -> None:
    """Bob is on the old list and reads the new place, and may read by neither the old state nor the new one."""
    saved(w.push(box("c2", 2, access(2, "none", ANN, BOB))))
    saved(w.push(box("low", 1, access(1, "parent", ANN, BOB, combine="all"), parent="c1")))
    assert w.readers("container", "low") == {"ann"}
    saved(w.push(box("low", 2, long_list(w, 2, ANN, CAT, inherit="parent", combine="all"), parent="c2")))
    assert "bob" not in w.readers("container", "low")
    for _ in range(10):
        w.job_step(("container", "low"))
        assert "bob" not in w.readers("container", "low")
    w.finish_jobs()
    assert w.links[("container", "low")].parent == "c2"
    assert w.readers("container", "low") == {"ann"}


@pytest.fixture
def moving(w: MemoryWriter, monkeypatch: pytest.MonkeyPatch) -> MemoryWriter:
    """Folder "big", with too much below it for one transaction, is on its way from c1 (Ann) to c2 (Cat)."""
    saved(w.push(box("c2", 2, access(2, "none", CAT))))
    saved(w.push(box("c3", 1, access(1, "none", BOB))))
    saved(w.push(box("big", 1, access(1, "parent"), parent="c1")))
    put(w, container="big", acc=access(10, "container"))
    assert w.readers("item", "i") == {"ann"}
    monkeypatch.setattr(rules, "MAX_MOVE_IN_ONE_TRANSACTION", 0)
    decision = saved(w.push(box("big", 2, access(2, "parent"), parent="c2")))
    assert decision.content == "applying"
    assert decision.writes.needs_job
    return w


def test_a_large_move_leaves_the_old_place_at_once_and_opens_the_new_one_later(moving: MemoryWriter) -> None:
    w, big = moving, ("container", "big")
    assert w.rows[big].pending_parent == "c2"
    assert w.readers("container", "big") == w.readers("item", "i") == set()
    assert w.children(("container", "c1")) == []
    w.finish_jobs()
    assert (w.rows[big].pending_parent, w.links[big].parent) == (None, "c2")
    assert w.readers("container", "big") == w.readers("item", "i") == {"cat"}


def test_a_large_move_opens_nothing_while_somebody_is_being_removed(moving: MemoryWriter) -> None:
    w = moving
    saved(w.push(Change("container", "c2", access=long_list(w, 3, BOB))))
    assert not w.job_step(("container", "big"))
    assert w.readers("container", "big") == set()
    w.finish_jobs()
    assert w.readers("container", "big") == {"bob"}


@pytest.mark.parametrize("listed", [False, True])
def test_new_access_alone_does_not_open_a_place_that_is_still_pending(moving: MemoryWriter, listed: bool) -> None:
    w = moving
    acc = long_list(w, 3, BOB, inherit="parent") if listed else access(3, "parent", BOB)
    saved(w.push(Change("container", "big", access=acc)))
    assert w.links[("container", "big")].follows is None
    assert w.rows[("container", "big")].pending_parent == "c2"
    w.finish_jobs()
    assert w.readers("container", "big") == {"bob", "cat"}


def test_taking_away_does_not_open_a_place_that_is_still_pending(moving: MemoryWriter) -> None:
    w = moving
    w.push(box("big", 2, access(3, "parent"), parent="c2", mode="remove_only"))
    assert w.links[("container", "big")].follows is None
    assert w.readers("container", "big") == set()


def test_a_change_of_name_does_not_end_a_large_move(moving: MemoryWriter) -> None:
    w = moving
    saved(w.push(box("big", 3, name="other")))
    assert w.links[("container", "big")].follows is None
    w.finish_jobs()
    assert w.readers("container", "big") == {"cat"}


@pytest.mark.parametrize(("parent", "readers"), [("c3", {"bob"}), ("c1", {"ann"})])
@pytest.mark.parametrize("limit", [0, 10_000])
def test_the_last_of_two_moves_counts(
    moving: MemoryWriter, monkeypatch: pytest.MonkeyPatch, parent: str, readers: set, limit: int
) -> None:
    w = moving
    monkeypatch.setattr(rules, "MAX_MOVE_IN_ONE_TRANSACTION", limit)
    saved(w.push(box("big", 3, access(3, "parent"), parent=parent)))
    w.finish_jobs()
    assert w.links[("container", "big")].parent == parent
    assert w.readers("container", "big") == readers


@pytest.mark.parametrize("pending", [False, True])
def test_a_large_move_to_the_top_needs_nobody_to_finish_it(
    w: MemoryWriter, monkeypatch: pytest.MonkeyPatch, pending: bool
) -> None:
    saved(w.push(box("big", 1, access(1, "none", BOB), parent="c1")))
    put(w, container="big")
    monkeypatch.setattr(rules, "MAX_MOVE_IN_ONE_TRANSACTION", 0)
    if pending:
        saved(w.push(box("big", 2, access(2, "none", BOB), parent="c2")))
    decision = saved(w.push(box("big", 3, access(3, "none", BOB), parent=None)))
    assert (decision.content, decision.writes.needs_job) == ("applied", False)
    assert w.place(("container", "big")) == (None, None)
    w.check_jobs()
    assert w.readers("container", "big") == {"bob"}


def test_the_new_place_of_a_large_move_is_not_empty_and_a_cascade_reaches_what_is_on_its_way(
    moving: MemoryWriter,
) -> None:
    w = moving
    refused(w.delete("container", "c2", 99), "has_children")
    saved(w.delete("container", "c1", 99))
    saved(w.delete("container", "c2", 99, cascade=True))
    w.finish_jobs()
    assert {w.state("container", "big"), w.state("container", "c2"), w.state("item", "i")} == {"deleted"}


def test_deleting_what_is_on_its_way_ends_the_move(moving: MemoryWriter) -> None:
    w = moving
    saved(w.delete("container", "big", 99, cascade=True))
    row = w.rows[("container", "big")]
    assert (row.pending_container, row.pending_parent) == (None, None)
    w.finish_jobs()
    assert w.state("container", "big") == "deleted"


def test_two_large_moves_cannot_make_a_loop_together(moving: MemoryWriter) -> None:
    refused(moving.push(box("c2", 3, access(3, "none", CAT), parent="big")), "parent_cycle")


def test_a_list_does_not_settle_the_place_that_is_still_owed(w: MemoryWriter) -> None:
    """A pass that only takes away has seen the container elsewhere. The same list may be sent alone meanwhile."""
    saved(w.push(box("low", 1, access(1, "none", ANN), parent="c1")))
    saved(w.push(Change("container", "low", access=long_list(w, 2, ANN, CAT))))
    saved(w.push(box("low", 2, long_list(w, 3, ANN, CAT), parent="c2", mode="remove_only")))
    saved(w.push(Change("container", "low", access=long_list(w, 3, ANN, CAT))))
    w.finish_jobs()
    saved(w.push(Change("container", "low", access=long_list(w, 4, ANN, CAT))))
    w.finish_jobs()
    assert w.readers("container", "low") == {"ann", "cat"}


def test_the_place_that_is_still_owed_can_be_sent_after_the_list(w: MemoryWriter) -> None:
    saved(w.push(box("low", 1, access(1, "none", ANN), parent="c1")))
    saved(w.push(box("low", 1, access(2, "none", ANN), parent="c2", mode="remove_only")))
    saved(w.push(Change("container", "low", access=long_list(w, 2, ANN, CAT))))
    w.finish_jobs()
    saved(w.push(box("low", 1, long_list(w, 2, ANN, CAT), parent="c2")))
    w.finish_jobs()
    assert w.links[("container", "low")].parent == "c2"
    assert w.readers("container", "low") == {"ann", "cat"}


@pytest.fixture
def long(w: MemoryWriter, monkeypatch: pytest.MonkeyPatch) -> MemoryWriter:
    """One person is a short list here; container c1 and group g hold a long one."""
    monkeypatch.setattr(rules, "MAX_INLINE_GRANTS", 1)
    saved(w.push(replace(team("g", 1), access=long_list(w, 1, ANN, BOB))))
    saved(w.push(box("c1", 1, long_list(w, 2, ANN, BOB))))
    w.finish_jobs()
    return w


@pytest.mark.parametrize("key", [("container", "c1"), ("group", "g")])
def test_deleting_any_long_list_is_a_job(long: MemoryWriter, key: tuple) -> None:
    decision = saved(long.delete(*key, 99))
    row = decision.writes.row
    assert (decision.result, decision.writes.needs_job) == ("applying", True)
    assert (row.state, row.list_job, row.job_target) == ("deleting", "removing", "empty")
    long.finish_jobs()
    assert long.state(*key) == "deleted"


@pytest.mark.parametrize("key", [("container", "c1"), ("group", "g")])
def test_a_full_sync_takes_a_long_list_away_with_a_job(long: MemoryWriter, key: tuple) -> None:
    w = long
    w.open_sync("s1")
    for change in (box("c1", 1), box("c2", 1), replace(team("g", 1), access=long_list(w, 1, ANN, BOB))):
        if (change.entity, change.external_id) != key:
            saved(w.push(replace(change, session="s1")))
    assert w.sweep("s1") == {key}
    if key[0] == "group":
        # Emptied in place, which takes a job: the writer, which has none, refuses and the full sync counts it as left.
        assert w.rows[key].state == "live" and w.links[key].grants == frozenset()
        return
    assert w.rows[key].list_job == "removing"
    w.finish_jobs()
    assert w.links[key].grants == frozenset()
    assert w.state(*key) == "swept"
    again = Change(*key, version=1, content=Content(title="n"), access=access(1, "none", ANN))
    refused(w.push(again), "item_deleted")


def test_a_full_sync_closes_a_container_that_still_has_items(w: MemoryWriter) -> None:
    saved(w.push(box("c1", 2, access(2, "none", BOB))))
    put(w, acc=access(10, "container", ANN))
    assert w.readers("item", "i") == {"ann", "bob"}
    w.open_sync("s1")
    for change in (item("i", 10), box("c2", 1)):
        saved(w.push(change))
    assert w.sweep("s1") == {("container", "c1")}
    assert w.state("container", "c1") == "live"
    # What is named on the item stays; what came from the container goes.
    assert (w.readers("container", "c1"), w.readers("item", "i")) == (set(), {"ann"})
    assert w.sweep("s1") == set()  # closed once
    # An older list stays refused; the same one opens it again.
    assert w.push(box("c1", 2, access(1, "none", BOB, ANN))).error is not None
    saved(w.push(box("c1", 2, access(2, "none", BOB))))
    assert w.readers("item", "i") == {"ann", "bob"}


def test_a_full_sync_empties_a_group_and_the_next_push_fills_it(w: MemoryWriter) -> None:
    saved(w.push(team("g", 1, BOB)))
    w.open_sync("s1")
    assert ("group", "g") in w.sweep("s1")
    assert (w.state("group", "g"), w.links[("group", "g")].grants) == ("live", frozenset())
    assert ("group", "g") not in w.sweep("s1")
    w.open_sync("s2")
    assert ("group", "g") not in w.sweep("s2")  # emptied is no candidate again
    saved(w.push(team("g", 1, BOB)))
    assert {g.email for g in w.links[("group", "g")].grants} == {BOB.email}


def test_a_full_sync_takes_a_container_that_holds_only_containers(w: MemoryWriter) -> None:
    """Only the parent goes: the ones below were seen, and keep their own readers."""
    saved(w.push(box("low", 1, access(1, "parent", BOB), parent="c1")))
    w.open_sync("s1")
    for change in (box("low", 1), box("c2", 1)):
        saved(w.push(change))
    assert w.sweep("s1") == {("container", "c1")}
    assert w.state("container", "low") == "live"
    assert w.readers("container", "low") == {"bob"}


def test_a_cascade_from_a_parent_that_was_never_sent_takes_its_children(w: MemoryWriter) -> None:
    put(w, parent="top", acc=access(10, "none", BOB))
    assert w.state("item", "top") == "undefined"
    assert saved(w.delete("item", "top", 99, cascade=True)).result == "applying"
    w.finish_jobs()
    assert (w.state("item", "top"), w.state("item", "i")) == ("deleted", "deleted")


def test_the_facts_that_keep_people_out_cannot_be_left_out(w: MemoryWriter) -> None:
    put(w)
    row = w.rows[("item", "i")]
    with pytest.raises(TypeError):
        rules.decide_access_change(row, edit(11, 10, [BOB]), frozenset({ANN}), NOW)
    with pytest.raises(TypeError):
        rules.decide_delete(row, DeleteTarget("item", "i", 99), NOW)
    whole = {f.name: getattr(w.facts(item("i", 10)), f.name) for f in fields(Facts)}
    for name in ("removing_lists", "has_children", "has_items", "below", "parent_cycle", "source_uses_all", "paused", "deleting_below", "deleting_above"):
        with pytest.raises(TypeError):
            Facts(**{k: v for k, v in whole.items() if k != name})


@pytest.mark.parametrize("inherit", ["parent", "none"])
def test_a_short_list_sent_again_does_not_jump_the_job_of_the_long_one(long: MemoryWriter, inherit: str) -> None:
    w, key = long, ("container", "c1")
    people = [user(f"p{n}@x.io") for n in range(5)]
    saved(w.push(box("c1", 3, long_list(w, 3, *people, inherit="parent"), parent="c2")))
    w.finish_jobs()
    assert saved(w.push(Change(*key, access=access(4, "parent", BOB)))).result == "applying"
    decision = saved(w.push(Change(*key, access=access(5, inherit, BOB))))
    assert len(w.links[key].grants) == 5
    assert w.rows[key].grant_count == 5
    assert w.rows[key].list_job == "removing"
    assert not decision.writes.access or decision.writes.access.grants is None
    w.finish_jobs()
    assert w.readers(*key) == ({"bob"} if inherit == "none" else {"ann", "bob"})


@pytest.mark.parametrize("version", [2, 3])
def test_what_a_list_file_holds_is_checked_like_a_list_in_the_request(version: int) -> None:
    w = MemoryWriter(groups_supported=False, org_grants_supported=False, org_grants_allowed=False)
    saved(w.push(box("c1", 2, access(2, "none", ANN))))
    for grant, code_ in ((group("g"), "groups_not_supported"), (EVERYONE, "org_grants_not_supported")):
        change = Change("container", "c1", access=long_list(w, version, ANN, grant))
        refused(nothing_changed(w, lambda change=change: w.push(change)), code_)
        refused(w.push(box("new", 1, long_list(w, version, ANN, grant))), code_)
        assert w.state("container", "new") in (None, "undefined")


def test_an_org_grant_in_a_list_file_is_named_while_it_is_switched_off(w: MemoryWriter) -> None:
    w.capabilities["org_grants_allowed"] = False
    saved_without = w.push(Change("container", "c1", access=long_list(w, 2, BOB, EVERYONE)))
    refused(saved_without, "org_grant_not_allowed")
    w.finish_jobs()
    assert w.links[("container", "c1")].grants == {BOB}
    w.capabilities["org_grants_allowed"] = True
    saved(w.push(Change("container", "c1", access=long_list(w, 2, BOB, EVERYONE))))
    w.finish_jobs()
    assert w.links[("container", "c1")].grants == {BOB, EVERYONE}


def test_an_org_grant_in_a_list_file_stays_owed_after_a_change(w: MemoryWriter) -> None:
    w.capabilities["org_grants_allowed"] = False
    refused(w.push(Change("container", "c1", access=long_list(w, 2, BOB, EVERYONE))), "org_grant_not_allowed")
    w.finish_jobs()
    saved(w.change(AccessChange("container", "c1", 3, 2, (ANN,), ())))
    w.capabilities["org_grants_allowed"] = True
    saved(w.push(Change("container", "c1", access=long_list(w, 3, ANN, BOB, EVERYONE))))
    w.finish_jobs()
    assert w.links[("container", "c1")].grants == {ANN, BOB, EVERYONE}


@pytest.mark.parametrize("large", [False, True])
def test_the_row_names_the_place_the_entry_is_in(
    w: MemoryWriter, monkeypatch: pytest.MonkeyPatch, large: bool
) -> None:
    key = ("container", "low")
    place = lambda: (w.rows[key].container, w.rows[key].parent)  # noqa: E731
    for n, top in enumerate(("one", "two", "three")):
        saved(w.push(box(top, n + 1, access(n + 1, "none", ANN))))
    saved(w.push(box("low", 4, access(4, "none", ANN), parent="one")))
    assert place() == (None, "one")
    if large:
        monkeypatch.setattr(rules, "MAX_MOVE_IN_ONE_TRANSACTION", -1)
    saved(w.push(box("low", 5, access(4, "none", ANN), parent="two")))
    assert place() == (None, None if large else "two")
    w.finish_jobs()
    assert place() == (None, "two")
    saved(w.push(box("low", 6, access(6, "none", ANN), parent="three", mode="remove_only")))
    assert place() == (None, "two")
    saved(w.delete("container", "low", 7))
    assert place() == (None, None)


@pytest.mark.parametrize("gone", ["deleted", "swept"])
def test_a_pass_that_took_away_leaves_no_list_for_a_restore_to_disagree_with(w: MemoryWriter, gone: str) -> None:
    whole = box("c9", 1, access(1, "none", ANN))
    saved(w.push(whole))
    newer = replace(whole, access=access(5, "none", BOB))
    saved(w.push(replace(newer, mode="remove_only")))  # takes Ann away, and does not add Bob
    assert w.links[("container", "c9")].grants == frozenset()
    if gone == "swept":
        w.open_sync("s")
        w.sweep("s")
    else:
        saved(w.delete("container", "c9", 6))
    assert w.state("container", "c9") == gone
    version = w.rows[("container", "c9")].delete_version
    saved(w.push(replace(newer, restore_of=version)))
    assert w.links[("container", "c9")].grants == {BOB}


def add_a_name(w: MemoryWriter) -> Decision:
    return w.push(Change("container", "top", access=access(9, "none", ANN, BOB)))


def add_a_name_by_a_change(w: MemoryWriter) -> Decision:
    return w.change(AccessChange("container", "top", 9, 3, (BOB,), ()))


def add_a_member(w: MemoryWriter) -> Decision:
    return w.push(team("known", 9, ANN, BOB))


def add_a_member_by_a_change(w: MemoryWriter) -> Decision:
    return w.change(AccessChange("group", "known", 9, 1, (BOB,), ()))


def inherit_from_above(w: MemoryWriter) -> Decision:
    return w.push(Change("container", "top", access=access(9, "parent", ANN, combine="any")))


ADDITIONS = [add_a_name, add_a_name_by_a_change, add_a_member, add_a_member_by_a_change, inherit_from_above]


@pytest.fixture
def emptying(w: MemoryWriter) -> MemoryWriter:
    """Something in the middle is deleted with all below it. The delete is accepted, and its job has not begun."""
    saved(w.push(team("known", 1, ANN)))
    saved(w.push(box("roof", 2, access(2, "none", BOB))))
    saved(w.push(box("top", 3, access(3, "none", ANN), parent="roof")))
    saved(w.push(box("mid", 4, access(4, "parent", group("known"), combine="any"), parent="top")))
    saved(w.push(box("low", 5, access(5, "parent", combine="any"), parent="mid")))
    own = access(5, "none", group("known"))
    saved(w.push(item("above", 5, container="top", parent=None, access=own)))
    # Below an item that goes, and yet it has its readers from the container.
    saved(w.push(item("beside", 6, container="top", parent="above", access=access(6, "container", combine="any"))))
    return w


@pytest.mark.parametrize("add", ADDITIONS)
@pytest.mark.parametrize("root", [("container", "mid"), ("item", "above")])
def test_nobody_new_gets_into_what_is_being_deleted(
    emptying: MemoryWriter, root: tuple[str, str], add: Callable[[MemoryWriter], Decision]
) -> None:
    w = emptying
    saved(w.delete(*root, 7, True))
    going = w.below(root)
    assert going
    before = {key: w.readers(*key) for key in going}
    refused(add(w), "access_applying")
    while w.job_step(root):
        assert all(w.readers(*key) <= before[key] for key in going)
    saved(add(w))  # it can be sent again, and then it is taken
    assert "bob" in w.readers("container", "top") or add in (add_a_member, add_a_member_by_a_change)


def test_a_delete_elsewhere_does_not_hold_a_named_person(emptying: MemoryWriter) -> None:
    saved(emptying.push(box("far", 6, access(6, "none", ANN))))
    saved(emptying.delete("container", "mid", 7, True))
    saved(emptying.change(AccessChange("container", "far", 8, 6, (BOB,), ())))


def test_a_list_file_sent_again_gives_back_what_a_delete_above_it_took(w: MemoryWriter) -> None:
    saved(w.push(box("top", 1, access(1, "none"))))
    saved(w.push(box("low", 2, long_list(w, 2, ANN, BOB), parent="top")))
    w.finish_jobs()
    low = ("container", "low")
    assert w.links[low].grants == {ANN, BOB}
    saved(w.delete("container", "top", 3, True))
    w.job_step(("container", "top"))  # access goes first, everywhere below
    assert w.state(*low) == "live"
    assert w.links[low].grants == frozenset()
    saved(w.push(box("low", 4, long_list(w, 2, ANN, BOB), parent=None)))  # moved out in time
    w.finish_jobs()
    assert w.state(*low) == "live"
    assert w.links[low].grants == {ANN, BOB}


@pytest.mark.parametrize("inherit", ["none", "parent"])
def test_a_newer_version_with_the_same_list_file_gives_back_what_a_delete_above_it_took(
    w: MemoryWriter, inherit: str
) -> None:
    saved(w.push(box("top", 1, access(1, "none"))))
    saved(w.push(box("low", 2, long_list(w, 2, ANN, BOB), parent="top")))
    w.finish_jobs()
    low = ("container", "low")
    saved(w.delete("container", "top", 3, True))
    w.job_step(("container", "top"))
    assert w.links[low].grants == frozenset()
    newer = replace(long_list(w, 4, ANN, BOB), inherit_from=inherit)
    saved(w.push(box("low", 4, newer, parent="c1")))  # moved out in time
    w.finish_jobs()
    assert w.links[low].grants == {ANN, BOB}


def test_people_in_a_list_file_come_back_after_a_delete_above_although_the_org_grant_may_not(w: MemoryWriter) -> None:
    w.capabilities["org_grants_allowed"] = False
    listed = long_list(w, 2, ANN, BOB, EVERYONE)
    saved(w.push(box("top", 1, access(1, "none"))))
    w.push(box("low", 2, listed, parent="top"))
    w.finish_jobs()
    low = ("container", "low")
    assert w.links[low].grants == {ANN, BOB}
    saved(w.delete("container", "top", 3, True))
    w.job_step(("container", "top"))
    assert w.links[low].grants == frozenset()
    w.push(box("low", 4, listed, parent="c1"))  # moved out in time
    w.finish_jobs()
    assert w.links[low].grants == {ANN, BOB}


def test_a_short_pass_that_only_takes_away_ends_the_job_that_was_adding(w: MemoryWriter) -> None:
    key = ("container", "c1")
    saved(w.push(box("c1", 2, long_list(w, 2, ANN, BOB, CAT))))
    while w.rows[key].list_job == "removing":
        w.job_step(key)
    assert w.rows[key].list_job == "adding"
    saved(w.push(replace(box("c1", 3, access(3, "none", ANN)), mode="remove_only")))
    assert w.rows[key].list_job is None
    assert w.rows[key].job_target is None
    w.finish_jobs()
    assert w.links[key].grants == {ANN}


@pytest.mark.parametrize("inherit", ["container", "parent"])
@pytest.mark.parametrize("known", [False, True])
def test_a_combine_that_was_left_out_is_refused(w: MemoryWriter, known: bool, inherit: str) -> None:
    """With a default of "any", forgetting it would open a restricted entry to everyone above it."""
    saved(w.push(item("above", 1, container="c1", parent=None, access=access(1, "none", ANN))))
    if known:
        saved(w.push(item("i1", 1, container="c1", parent="above", access=access(1, "none", BOB))))
    forgot = Access(version=2, inherit_from=inherit, grants=(BOB,))
    assert forgot.combine is None
    decision = refused(w.push(item("i1", 2, container="c1", parent="above", access=forgot)), "invalid_entry")
    assert decision.error.details["field"] == "access.combine"


@pytest.mark.parametrize("combine", ["any", "all"])
@pytest.mark.parametrize("sent", ["older access", "the same access"])
@pytest.mark.parametrize("job", ["removing", "adding", "done"])
def test_a_parent_cannot_be_cleared_while_inheriting_from_it_waits_for_a_job(
    w: MemoryWriter, job: str, sent: str, combine: str
) -> None:
    """The answer is the same before and after the job has linked what was asked for."""
    low = ("container", "low")
    saved(w.push(box("top", 1, access(1, "none", ANN, BOB, CAT))))
    saved(w.push(box("low", 5, access(5, "none", BOB), parent="top")))
    wanted = long_list(w, 13, ANN, CAT, inherit="parent", combine=combine)
    saved(w.push(Change("container", "low", access=wanted)))
    while (w.rows[low].list_job or "done") != job:
        w.job_step(low)
    assert w.rows[low].pending_inherit_from == (None if job == "done" else "parent")
    acc = access(8, "none", group("g")) if sent == "older access" else wanted
    cleared = box("low", 8, acc, name="new", parent=None)
    decision = refused(nothing_changed(w, lambda: w.push(cleared)), "invalid_entry")
    assert decision.error.details["field"] == "access.inheritFrom"
    w.finish_jobs()
    assert w.links[low].follows == ("container", "top")
    assert w.readers(*low) == ({"ann", "bob", "cat"} if combine == "any" else {"ann", "cat"})


@pytest.mark.parametrize(("before", "after"), [(("parent", "all"), ("none", "any")), (("none", "any"), ("parent", "any"))])
def test_what_was_still_to_be_opened_when_a_delete_above_ended_the_job_is_repaired(
    w: MemoryWriter, before: tuple[str, str], after: tuple[str, str]
) -> None:
    """The row still says what was linked before; the same access sent again says what is meant."""
    low = ("container", "low")
    saved(w.push(box("top", 1, access(1, "none", ANN, BOB))))
    saved(w.push(box("low", 2, access(2, before[0], ANN, BOB, combine=before[1]), parent="top")))
    wanted = long_list(w, 3, ANN, inherit=after[0], combine=after[1])
    saved(w.push(box("low", 3, wanted, parent="top")))
    assert w.rows[low].pending_combine or w.rows[low].pending_inherit_from
    saved(w.delete("container", "top", 4, True))
    w.job_step(("container", "top"))
    # Moved out in time; the list is short, and this time it comes in the message itself.
    saved(w.push(box("low", 5, access(3, after[0], ANN, combine=after[1]), parent="c1")))
    w.finish_jobs()
    assert w.links[low].grants == {ANN}
    assert w.links[low].combine == after[1]
    assert w.links[low].follows == (("container", "c1") if after[0] == "parent" else None)


def test_a_move_with_old_access_does_not_hide_that_a_delete_above_took_the_list(w: MemoryWriter) -> None:
    low = ("container", "low")
    listed = long_list(w, 5, ANN, BOB)
    saved(w.push(box("top", 1, access(1, "none"))))
    saved(w.push(box("low", 5, listed, parent="top")))
    w.finish_jobs()
    saved(w.delete("container", "top", 6, True))
    w.job_step(("container", "top"))
    refused(w.push(box("low", 7, access(4, "none", CAT), parent="c1")), "stale_access_version")
    w.finish_jobs()
    assert w.rows[low].access_state == "unresolved"
    saved(w.push(box("low", 7, listed, parent="c1")))
    w.finish_jobs()
    assert w.links[low].grants == {ANN, BOB}


def test_what_was_only_named_so_far_waits_for_a_delete_below_it(w: MemoryWriter) -> None:
    # Nothing is known of the roof yet.
    saved(w.push(item("mid", 1, container="c1", parent="roof", access=access(1, "parent", ANN))))
    saved(w.push(item("low", 2, container="c1", parent="mid", access=access(2, "parent"))))
    saved(w.delete("item", "mid", 3, True))
    refused(w.push(item("roof", 4, container="c1", parent=None, access=access(4, "none", BOB))), "access_applying")
    saved(w.push(item("roof", 4, container="c1", parent=None, access=access(4, "none"))))  # nobody comes in this way


@pytest.mark.parametrize("member", [group("other"), EVERYONE])
@pytest.mark.parametrize("listed", [False, True])
def test_only_people_are_members_of_a_group(w: MemoryWriter, member: Grant, listed: bool) -> None:
    acc = long_list(w, 1, BOB, member) if listed else access(1, "none", BOB, member)
    assert w.push(replace(team("g", 1), access=acc)).error is not None
    assert w.state("group", "g") in (None, "undefined")


@pytest.mark.parametrize("entity", ["container", "group"])
def test_a_list_in_the_request_holds_at_most_1000(w: MemoryWriter, entity: str) -> None:
    people = [user(f"p{n}@x.io") for n in range(1_001)]
    new = Change(entity, "new", version=1, content=Content(title="n"), access=access(1, "none", *people))
    refused(w.push(new), "too_many_grants")
    saved(w.push(replace(new, access=access(1, "none", *people[1:]))))


@pytest.mark.parametrize("large", [False, True])
def test_children_lose_a_parent_that_moves_to_another_container(
    w: MemoryWriter, monkeypatch: pytest.MonkeyPatch, large: bool
) -> None:
    put(w, id_="top", acc=access(10, "none", BOB))
    put(w, parent="top", acc=access(10, "parent"))
    if large:
        monkeypatch.setattr(rules, "MAX_MOVE_IN_ONE_TRANSACTION", 0)
    decision = saved(w.push(item("top", 11, container="c2", parent=None, access=access(11, "none", BOB, CAT))))
    assert decision.writes.cut_children
    assert w.readers("item", "i") == set()
    assert w.rows[("item", "i")].access_state == "unresolved"
    w.finish_jobs()
    assert w.readers("item", "i") == set()


def test_children_lose_a_late_parent_that_turns_up_in_another_container(w: MemoryWriter) -> None:
    put(w, parent="top", acc=access(10, "parent", ANN))
    decision = saved(w.push(item("top", 1, container="c2", access=access(1, "none", BOB))))
    assert decision.writes.cut_children
    assert w.readers("item", "i") == {"ann"}
    assert w.rows[("item", "i")].access_state == "unresolved"


def test_an_org_grant_that_is_switched_off_and_on_again_comes_back(w: MemoryWriter) -> None:
    put(w, acc=access(10, "none", ANN, EVERYONE))
    same = item("i", 10, container="c1", parent=None, access=access(10, "none", ANN, EVERYONE))
    w.capabilities["org_grants_allowed"] = False
    w.links[("item", "i")].grants = frozenset({ANN})  # switching it off takes it away everywhere
    refused(w.push(same), "org_grant_not_allowed")
    assert w.rows[("item", "i")].access_state == "unresolved"
    w.capabilities["org_grants_allowed"] = True
    saved(w.push(same))
    assert w.links[("item", "i")].grants == {ANN, EVERYONE}


def test_taking_away_a_place_does_not_write_the_list(w: MemoryWriter) -> None:
    """The list can be long, and nobody on it goes."""
    saved(w.push(box("low", 1, access(1, "parent", BOB, CAT), parent="c1")))
    decision = w.push(box("low", 2, access(1, "parent", BOB, CAT), parent="c2", mode="remove_only"))
    assert decision.writes.access.grants is None
    assert w.readers("container", "low") == {"bob", "cat"}


@pytest.mark.parametrize("narrowed", [False, True])
def test_a_name_waits_on_a_folder_with_things_in_it_only_if_the_source_combines_lists(
    leaving: MemoryWriter, narrowed: bool
) -> None:
    w = leaving
    if narrowed:
        w.finish_jobs()
        put(w, id_="j", container="c2", acc=access(10, "container", BOB, combine="all"))
        saved(w.push(Change("container", "c2", access=long_list(w, 4, CAT))))
    assert w.below(("container", "c1"))
    pushed = w.push(Change("container", "c1", access=access(3, "none", ANN, group("known"), CAT)))
    changed = w.change(AccessChange("container", "c1", 4, w.rows[("container", "c1")].access_version, add=(BOB,)))
    assert {code(pushed), code(changed)} == ({"access_applying"} if narrowed else {None})


@pytest.mark.parametrize("place", [{"container": "c2"}, {"container": None}, {"parent": "top"}, {"parent": None}])
def test_another_place_without_access_is_refused(w: MemoryWriter, place: dict) -> None:
    put(w, id_="top")
    put(w, id_="other")
    now = "other" if "parent" in place else None
    put(w, parent=now)
    refused(nothing_changed(w, lambda: w.push(item("i", 11, **place))), "access_required")
    assert w.place(("item", "i")) == ("c1", now)


def test_a_container_cannot_change_place_without_access_either(w: MemoryWriter) -> None:
    saved(w.push(box("low", 1, access(1, "none", BOB), parent="c1")))
    for parent in ("c2", None):
        refused(nothing_changed(w, lambda parent=parent: w.push(box("low", 2, parent=parent))), "access_required")
    saved(w.push(box("low", 2, name="other", parent="c1")))


def test_a_new_item_without_content_is_refused(w: MemoryWriter) -> None:
    for left_out in (UNSET, Content(title="t")):
        new = Change("item", "i", version=1, content=left_out, container="c1", access=access(1, "none", ANN))
        refused(w.push(new), "content_missing")
        assert w.state("item", "i") in (None, "undefined")
    nothing = Content(title="t", body=Body("none", reason="too_large"))
    saved(w.push(Change("item", "i", version=1, content=nothing, container="c1", access=access(1, "none", ANN))))


# -- a list that has to be written again at the version it has ---------------------------------------------------------


def mark(w: MemoryWriter, key: tuple[str, str] = ("container", "c9")) -> None:
    """Something is missing from the links although nothing changed at the source: the next whole list is written."""
    w.rows[key] = replace(w.rows[key], access_digest="", list_digest="", last_change_digest="", adds_due=True)


@pytest.fixture
def marked(w: MemoryWriter) -> MemoryWriter:
    saved(w.push(box("c9", 1, access(1, "none", ANN, BOB))))
    w.links[("container", "c9")].grants = frozenset({BOB})
    mark(w)
    return w


def test_a_marked_list_is_applied_at_the_same_version(marked: MemoryWriter) -> None:
    decision = saved(marked.push(box("c9", 1, access(1, "none", ANN, BOB))))
    assert (decision.content, decision.access) == ("unchanged", "applied")
    assert marked.links[("container", "c9")].grants == {ANN, BOB}
    assert not marked.rows[("container", "c9")].adds_due


def test_a_marked_list_with_nothing_missing_is_unchanged_and_settled(w: MemoryWriter) -> None:
    saved(w.push(box("c9", 1, access(1, "none", ANN, BOB))))
    mark(w)
    assert saved(w.push(box("c9", 1, access(1, "none", ANN, BOB)))).access == "unchanged"
    assert w.links[("container", "c9")].grants == {ANN, BOB}
    assert not w.rows[("container", "c9")].adds_due


def test_what_the_writer_leaves_out_of_the_stored_grants_decides(w: MemoryWriter) -> None:
    """Bob is stored, but counts as missing for the writer. Only a stored set without him makes the rules write."""
    change = box("c9", 1, access(1, "none", ANN, BOB))
    saved(w.push(change))
    mark(w)
    row, facts = w.rows[("container", "c9")], w.facts(change)
    without = rules.decide(row, change, replace(facts, stored_grants=frozenset({ANN})), w.now)
    assert (facts.stored_grants, without.access) == ({ANN, BOB}, "applied")
    assert set(without.writes.access.grants) == {ANN, BOB}


def test_a_marked_list_file_starts_its_job_again(w: MemoryWriter) -> None:
    key = ("container", "c9")
    saved(w.push(box("c9", 1, long_list(w, 1, ANN, BOB))))
    w.finish_jobs()
    w.links[key].grants = frozenset({BOB})
    mark(w)
    assert saved(w.push(box("c9", 1, long_list(w, 1, ANN, BOB)))).access == "applying"
    w.finish_jobs()
    assert w.links[key].grants == {ANN, BOB}
    assert not w.rows[key].adds_due


def test_a_writer_that_forgets_the_list_digest_when_marking_is_caught(w: MemoryWriter) -> None:
    """The rules then take the file for one they have already stored. The writer must not pass that on."""
    key = ("container", "c9")
    saved(w.push(box("c9", 1, long_list(w, 1, ANN, BOB))))
    w.finish_jobs()
    w.links[key].grants = frozenset({BOB})
    digest = w.rows[key].list_digest
    mark(w)
    w.rows[key] = replace(w.rows[key], list_digest=digest)
    with pytest.raises(AssertionError, match="no job writes it"):
        w.push(box("c9", 1, long_list(w, 1, ANN, BOB)))


def test_a_change_keeps_what_is_owed(marked: MemoryWriter) -> None:
    key = ("container", "c9")
    saved(marked.change(AccessChange("container", "c9", 2, 1, (), (BOB,))))
    assert marked.rows[key].adds_due
    saved(marked.push(box("c9", 1, access(3, "none", ANN))))
    assert marked.links[key].grants == {ANN}
    assert not marked.rows[key].adds_due


def test_a_change_removes_and_adds_somebody_who_is_not_linked_yet(marked: MemoryWriter) -> None:
    """For a removal the writer counts everybody it knows of; an addition of one who is not linked is written."""
    row, facts = marked.rows[("container", "c9")], marked.facts(Change("container", "c9"))
    take = AccessChange("container", "c9", 2, 1, (), (ANN,))
    assert set(rules.decide_access_change(row, take, frozenset({ANN, BOB}), 5, facts).writes.access.remove) == {ANN}
    refused(rules.decide_access_change(row, take, frozenset({BOB}), 5, facts), "nothing_to_remove")
    add = AccessChange("container", "c9", 2, 1, (ANN,), ())
    assert set(rules.decide_access_change(row, add, frozenset({BOB}), 5, facts).writes.access.add) == {ANN}


def test_an_old_change_sent_again_does_not_hide_that_a_list_is_owed(w: MemoryWriter) -> None:
    saved(w.push(box("c9", 1, access(1, "none", BOB))))
    old = AccessChange("container", "c9", 2, 1, (ANN,), ())
    saved(w.change(old))
    assert saved(w.change(old)).access == "unchanged"
    mark(w)
    refused(w.change(old), "base_version_mismatch")


def test_nothing_is_written_again_while_nothing_is_owed(w: MemoryWriter) -> None:
    key = ("container", "c9")
    saved(w.push(box("c9", 1, access(1, "none", ANN, BOB))))
    before = w.rows[key]
    w.links[key].grants = frozenset({BOB})  # the writer knows, and has not marked it
    decision = saved(w.push(box("c9", 1, access(1, "none", ANN, BOB))))
    assert decision.access == "unchanged"
    assert (w.rows[key].access_digest, w.rows[key].list_digest) == (before.access_digest, before.list_digest)
    assert w.links[key].grants == {BOB}


def test_old_content_that_names_a_container_being_deleted_still_takes_the_new_access(w: MemoryWriter) -> None:
    saved(w.push(box("top", 1, access(1, "none", ANN))))
    saved(w.push(box("low", 5, access(5, "none", ANN, BOB), parent="top")))
    saved(w.delete("container", "top", 9, cascade=True))
    old = w.push(box("low", 4, access(6, "none", ANN), parent="top", name="old"))
    assert (old.content, old.access) == ("stale", "applied"), old
    assert w.readers("container", "low") == {"ann"}


def _changed(w: MemoryWriter, version: int = 11, base: int = 10, *, add: tuple = (), remove: tuple = ()) -> Decision:
    put(w)
    return w.change(AccessChange("item", "i", version=version, base_version=base, add=add, remove=remove))


def _push(w: MemoryWriter, acc: object, **more: object) -> Decision:
    more.setdefault("container", "c1")
    more.setdefault("parent", None)
    return w.push(item("i", 10, access=acc, **more))


def _under(w: MemoryWriter, parent: str, container: str) -> Decision:
    put(w, id_="p")
    return _push(w, access(10, "parent", ANN), parent=parent, container=container)


def _again_as(w: MemoryWriter, **more: object) -> Decision:
    put(w)
    return w.push(item("i", 11, access=access(11, "none", ANN), **more))


_TOO_MANY = tuple(user(f"u{n}@x.io") for n in range(rules.MAX_ITEM_GRANTS + 1))
_FIELD_REFUSALS = [
    ("container_not_found", "container", {}, lambda w: _push(w, access(10, "container", ANN), container="nope")),
    ("container_not_found", "parent", {}, lambda w: w.push(box("s", 1, access(1, "parent", ANN), parent="nope"))),
    ("parent_in_other_container", "parent", {}, lambda w: _under(w, "p", "c2")),
    ("parent_cycle", "parent", {}, lambda w: _under(w, "i", "c1")),
    ("invalid_entry", "access.inheritFrom", {}, lambda w: _push(w, access(10, "parent", ANN))),
    ("invalid_entry", "access.combine", {}, lambda w: _push(w, access(10, "none", ANN, combine="all"))),
    ("not_supported_yet", "access.combine", {"combine_all_supported": False},
     lambda w: _push(w, access(10, "container", ANN, combine="all"))),
    ("version_out_of_range", "access.version", {}, lambda w: _push(w, access(10**30, "none", ANN))),
    ("version_out_of_range", "version", {}, lambda w: w.push(item("i", 10**30, access=access(1, "none", ANN)))),
    ("version_out_of_range", "version", {}, lambda w: _changed(w, version=10**30, add=(BOB,))),
    ("version_out_of_range", "baseVersion", {}, lambda w: _changed(w, base=10**30, add=(BOB,))),
    ("version_out_of_range", "version", {}, lambda w: w.delete("item", "i", 10**30)),
    ("groups_not_supported", "access.grants", {"groups_supported": False},
     lambda w: _push(w, access(10, "none", Grant("group", id="g")))),
    ("org_grants_not_supported", "access.grants", {"org_grants_supported": False},
     lambda w: _push(w, access(10, "none", Grant("org")))),
    ("groups_not_supported", "add", {"groups_supported": False},
     lambda w: _changed(w, add=(Grant("group", id="g"),))),
    ("org_grants_not_supported", "add", {"org_grants_supported": False},
     lambda w: _changed(w, add=(Grant("org"),))),
    ("org_grant_not_allowed", "access.grants", {"org_grants_allowed": False},
     lambda w: _push(w, access(10, "none", Grant("org")))),
    ("org_grant_not_allowed", "add", {"org_grants_allowed": False}, lambda w: _changed(w, add=(Grant("org"),))),
    ("too_many_grants", "access.grants", {}, lambda w: _push(w, access(10, "none", *_TOO_MANY))),
    ("too_many_grants", "add", {}, lambda w: _changed(w, add=_TOO_MANY)),
    ("nothing_to_remove", "remove", {}, lambda w: _changed(w, remove=(BOB,))),
    ("kind_conflict", "kind", {}, lambda w: _again_as(w, kind="other")),
    ("too_deep", "parent", {"depth": 0}, lambda w: _under(w, "p", "c1")),
]


@pytest.mark.parametrize(("expected", "field", "limits", "act"), _FIELD_REFUSALS)
def test_a_refusal_about_one_field_names_it(
    w: MemoryWriter, monkeypatch: pytest.MonkeyPatch, expected: str, field: str, limits: dict, act: Callable,
) -> None:
    limits = dict(limits)
    if (depth := limits.pop("depth", None)) is not None:
        monkeypatch.setattr(rules, "MAX_PARENTS", {"item": depth, "container": depth})
    w.capabilities.update(limits)
    decision = refused(act(w), expected)
    assert decision.error.details["field"] == field


def test_an_older_access_that_arrives_late_does_not_open_what_a_newer_one_closed(w: MemoryWriter) -> None:
    saved(w.push(box("c3", 1, access(1, "parent", combine="all"), parent="c1")))
    older = Change("container", "c3", access=access(10, "parent"))
    saved(w.push(Change("container", "c3", access=access(11, "none"))))
    decision = w.push(older)
    assert code(decision) == "stale_access_version", decision
    assert w.readers("container", "c3") == set()


# -- what counts as sent again after a restore from backup --------------------------------------------------------------

_HOLDS_PLACE = "stored place left out"


@pytest.mark.parametrize(("stored", "again", "confirmed"), [
    pytest.param(item("i", 1, container="c1", parent=None), {"parent": UNSET}, True, id="item-without-parent-left-out"),
    pytest.param(item("i", 1, container=None, parent=None), {"container": UNSET}, True, id="item-without-container-left-out"),
    pytest.param(item("i", 1, container=None, parent=None), {"container": UNSET, "parent": UNSET}, True, id="both-left-out"),
    pytest.param(item("i", 1, container="c1", parent=None), {}, True, id="both-named"),
    pytest.param(item("i", 1, container="c1", parent="p"), {"parent": UNSET}, False, id=f"item-{_HOLDS_PLACE}-parent"),
    pytest.param(item("i", 1, container="c1", parent=None), {"container": UNSET}, False, id=f"item-{_HOLDS_PLACE}-container"),
    pytest.param(item("i", 1, container="c1", parent="p"), {"parent": UNSET, "version": 2, "content": content("new", "b")}, False,
                 id=f"changed-item-{_HOLDS_PLACE}-parent"),
    pytest.param(box("f", 1), {"parent": UNSET}, True, id="folder-without-parent-left-out"),
    pytest.param(box("f", 1, parent="c1"), {"parent": UNSET}, False, id=f"folder-{_HOLDS_PLACE}"),
    pytest.param(team("g", 1, ANN), {}, True, id="group"),
])
def test_after_a_restore_a_left_out_place_counts_only_where_none_is_stored(
    w: MemoryWriter, stored: Change, again: dict, confirmed: bool,
) -> None:
    saved(w.push(item("p", 1, container="c1", parent=None, access=access(1, "none", ANN))))
    stored = stored if stored.access is not UNSET else replace(stored, access=access(1, "none", ANN))
    saved(w.push(stored))
    facts = w.facts
    w.facts = lambda change: replace(facts(change), restore_id="r1")

    decision = w.push(replace(stored, **again))

    assert decision.error is None
    assert (w.rows[(stored.entity, stored.external_id)].restore_id == "r1") is confirmed


# ---------------------------------------------------------------- what a full sync closed


_NOTHING = Facts(removing_lists=0, removals_left=0, has_children=False, has_items=False, below=0, parent_cycle=False,
                 source_uses_all=False, paused=False, deleting_below=False, deleting_above=False, stored_grants=frozenset())


def _closed_group() -> MemoryWriter:
    w = MemoryWriter()
    w.accounts = {f"{n}@x.io": n for n in ("ann", "bob", "cat")}
    saved(w.push(team("g", 1, BOB)))
    w.open_sync("s1")
    assert ("group", "g") in w.sweep("s1")
    return w


def _add_ann(w: MemoryWriter) -> Decision:
    v = w.rows[("group", "g")].access_version
    return w.change(AccessChange("group", "g", version=v + 1, base_version=v, add=(ANN,), remove=()))


def test_nobody_is_added_to_a_closed_group_by_a_change() -> None:
    w = _closed_group()
    refused(_add_ann(w), "base_version_mismatch")
    assert w.links[("group", "g")].grants == frozenset()


@pytest.mark.parametrize("members", [(BOB,), (BOB, ANN)], ids=["the same list", "another list"])
def test_the_whole_list_opens_a_closed_group_also_at_the_same_version(members: tuple[Grant, ...]) -> None:
    w = _closed_group()
    v = w.rows[("group", "g")].access_version
    saved(w.push(team("g", v, *members)))
    assert w.links[("group", "g")].grants == frozenset(members)
    assert w.rows[("group", "g")].last_error is None


def test_an_older_list_does_not_open_a_closed_group() -> None:
    w = MemoryWriter()
    w.accounts = {f"{n}@x.io": n for n in ("ann", "bob")}
    saved(w.push(team("g", 2, BOB)))
    w.open_sync("s1")
    w.sweep("s1")
    refused(w.push(team("g", 1, BOB)), "stale_access_version")
    assert w.links[("group", "g")].grants == frozenset()


def test_a_rename_of_a_closed_folder_links_nothing_and_says_so() -> None:
    w = MemoryWriter()
    w.accounts = {f"{n}@x.io": n for n in ("ann", "bob")}
    saved(w.push(box("p", 1, access(1, "none", ANN))))
    saved(w.push(box("c", 1, access(1, "parent", BOB), parent="p")))
    saved(w.push(item("i", 1, container="c", access=access(1, "container"))))
    w.open_sync("s1")
    saved(w.push(box("p", 1, access(1, "none", ANN))))
    saved(w.push(item("i", 1, container="c", access=access(1, "container"))))
    w.sweep("s1")
    assert w.readers("container", "c") == set()
    decision = w.push(box("c", 2, name="new"))
    assert decision.error is None and [x.code for x in decision.warnings] == ["not_in_sync"]
    assert w.readers("container", "c") == set()


def test_a_closed_entry_with_something_stored_again_is_closed_again() -> None:
    w = _closed_group()
    row = w.rows[("group", "g")]
    facts = replace(_NOTHING, stored_grants=frozenset({ANN}))
    assert rules.decide_delete(row, DeleteTarget("group", "g", sweep_round=row.round + 1), NOW, facts).writes
    assert not rules.decide_delete(row, DeleteTarget("group", "g", sweep_round=row.round + 1), NOW, _NOTHING).writes
