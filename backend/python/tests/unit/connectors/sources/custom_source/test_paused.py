"""A paused source writes only what takes access away; everything else is refused, and nothing of it is saved."""

from __future__ import annotations

import pytest

from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    Change,
    Content,
    Decision,
    Grant,
)
from tests.unit.connectors.sources.custom_source.memory_writer import (
    MemoryWriter,
    access,
    content,
    group,
    user,
)

PEOPLE = [user(f"{n}@x.io") for n in ("ann", "bob", "cat", "dan")]
ANN, BOB, CAT, DAN = PEOPLE


@pytest.fixture
def w() -> MemoryWriter:
    writer = MemoryWriter()
    writer.accounts = {f"{n}@x.io": n for n in ("ann", "bob", "cat", "dan")}
    return writer


def pause(w: MemoryWriter, paused: bool = True) -> None:
    w.capabilities["paused"] = paused


def put(w: MemoryWriter, entity: str, id_: str, acc: Access, title: str = "t", **place: str) -> Decision:
    body = "b" if entity == "item" else None
    decision = w.push(Change(entity, id_, version=1, content=content(title, body), access=acc, **place))
    assert decision.error is None, decision.error
    return decision


def only(w: MemoryWriter, entity: str, id_: str, acc: Access) -> Decision:
    """An entry with its access alone."""
    return w.push(Change(entity, id_, access=acc))


def change(w: MemoryWriter, base: int, version: int, *, add: tuple = (), remove: tuple = ()) -> Decision:
    return w.change(AccessChange("item", "i", version, base, add=add, remove=remove))


def abc(w: MemoryWriter) -> None:
    put(w, "item", "i", access(6, "none", ANN, BOB, CAT))
    pause(w)


def readers(w: MemoryWriter, entity: str = "item", id_: str = "i") -> set[str]:
    return w.readers(entity, id_)


def refused(decision: Decision, code: str) -> Decision:
    assert decision.error is not None and decision.error.code == code, decision
    assert decision.writes is None, "something of a refused entry is saved"
    return decision


def accepted(decision: Decision) -> Decision:
    assert decision.error is None, decision.error
    return decision


# -- what only takes away ----------------------------------------------------------------------------------------


def test_a_shorter_list_of_an_item_is_written(w: MemoryWriter) -> None:
    abc(w)
    accepted(only(w, "item", "i", access(7, "none", ANN, BOB)))
    assert readers(w) == {"ann", "bob"}


def test_a_folder_loses_a_reader_and_so_does_what_inherits_from_it(w: MemoryWriter) -> None:
    put(w, "container", "c", access(1, "none", ANN, BOB))
    put(w, "item", "i", access(1, "container"), container="c")
    pause(w)
    accepted(w.push(Change("container", "c", version=1, content=Content(title="t"), access=access(2, "none", ANN))))
    assert readers(w) == {"ann"}


def test_inheritance_is_cut(w: MemoryWriter) -> None:
    put(w, "container", "c", access(1, "none", BOB))
    put(w, "item", "i", access(1, "container", ANN), container="c")
    pause(w)
    accepted(only(w, "item", "i", access(2, "none", ANN)))
    assert readers(w) == {"ann"}


def test_any_to_all_is_written(w: MemoryWriter) -> None:
    put(w, "container", "c", access(1, "none", ANN))
    put(w, "item", "i", access(1, "container", ANN, BOB), container="c")
    pause(w)
    accepted(only(w, "item", "i", access(2, "container", ANN, BOB, combine="all")))
    assert readers(w) == {"ann"}


def test_a_group_loses_a_member(w: MemoryWriter) -> None:
    w.push(Change("group", "g", version=1, content=Content(title="g"), access=access(1, "none", ANN, BOB)))
    put(w, "item", "i", access(1, "none", group("g")))
    pause(w)
    accepted(w.push(Change("group", "g", version=2, content=Content(title="g"), access=access(2, "none", ANN))))
    assert readers(w) == {"ann"}


def test_a_change_call_that_only_removes_and_a_delete(w: MemoryWriter) -> None:
    abc(w)
    accepted(change(w, 6, 7, remove=(CAT,)))
    assert readers(w) == {"ann", "bob"}
    accepted(w.delete("item", "i", 9))
    assert w.state("item", "i") == "deleted"


def test_an_unchanged_entry_keeps_its_higher_version_so_that_an_older_list_stays_old(w: MemoryWriter) -> None:
    put(w, "item", "i", access(4, "none", ANN, BOB))
    pause(w)
    accepted(only(w, "item", "i", access(6, "none", ANN, BOB)))
    pause(w, False)
    assert only(w, "item", "i", access(5, "none", ANN, BOB, CAT)).error.code == "stale_access_version"
    assert readers(w) == {"ann", "bob"}


# -- what gives anything is refused whole ------------------------------------------------------------------------


def test_any_to_all_may_link_as_today(w: MemoryWriter) -> None:
    """Everybody on the new list was on the old one, so the link can only take away from it."""
    put(w, "container", "c", access(1, "none", DAN))
    put(w, "item", "i", access(1, "none", ANN, BOB), container="c")
    pause(w)
    accepted(only(w, "item", "i", access(2, "container", ANN, combine="all")))
    assert readers(w) == set()


@pytest.mark.parametrize("acc", [
    access(7, "none", ANN, BOB, CAT, DAN),
    access(7, "none", ANN, BOB, DAN),            # one out, one in: refused whole
    access(7, "container", ANN, BOB),            # fewer names, and it now inherits
])
def test_a_list_that_gives_anything_is_refused_and_nothing_of_it_is_saved(w: MemoryWriter, acc: Access) -> None:
    put(w, "container", "c", access(1, "none", DAN))
    put(w, "item", "i", access(6, "none", ANN, BOB, CAT), container="c")
    pause(w)
    decision = refused(only(w, "item", "i", acc), "source_paused")
    assert decision.error.details["currentAccessVersion"] == 6
    assert readers(w) == {"ann", "bob", "cat"}


def test_under_all_neither_all_to_any_nor_a_cut_is_written(w: MemoryWriter) -> None:
    put(w, "container", "c", access(1, "none", ANN))
    put(w, "item", "i", access(1, "container", ANN, BOB, combine="all"), container="c")
    pause(w)
    refused(only(w, "item", "i", access(2, "container", ANN, BOB)), "source_paused")
    refused(only(w, "item", "i", access(2, "none", ANN)), "source_paused")
    accepted(only(w, "item", "i", access(2, "container", ANN, combine="all")))
    assert readers(w) == {"ann"}


@pytest.mark.parametrize("entry", [
    Change("item", "new", version=1, content=content("t", "b"), access=access(1, "none", ANN)),
    Change("container", "new", version=1, content=content("t"), access=access(1, "none", ANN)),
    Change("group", "new", version=1, content=content("t"), access=access(1, "none", ANN)),
    Change("item", "i", version=2, content=content("renamed", "b"), access=access(7, "none", ANN)),
    Change("item", "i", version=2, content=content("t", "new text")),
    Change("item", "gone", version=9, content=content("t", "b"), access=access(9, "none", ANN), restore_of=5),
])
def test_content_new_entries_and_restores_are_refused(w: MemoryWriter, entry: Change) -> None:
    put(w, "item", "i", access(6, "none", ANN, BOB))
    w.delete("item", "gone", 5)
    pause(w)
    refused(w.push(entry), "source_paused")
    assert readers(w) == {"ann", "bob"}


def test_a_change_call_that_adds_is_refused_whole(w: MemoryWriter) -> None:
    abc(w)
    for add, remove in (((DAN,), ()), ((DAN,), (CAT,))):
        decision = refused(change(w, 6, 7, add=add, remove=remove), "source_paused")
        assert decision.error.details["currentAccessVersion"] == 6
    assert readers(w) == {"ann", "bob", "cat"}


def test_the_answer_of_a_change_already_made_stays_unchanged(w: MemoryWriter) -> None:
    put(w, "item", "i", access(6, "none", ANN))
    accepted(change(w, 6, 7, add=(BOB,)))
    pause(w)
    assert accepted(change(w, 6, 7, add=(BOB,))).access == "unchanged"


# -- a removal after a refused addition --------------------------------------------------------------------------


def test_a_removal_after_a_refused_add_goes_through_from_the_current_version(w: MemoryWriter) -> None:
    abc(w)
    current = refused(change(w, 6, 7, add=(DAN,)), "source_paused").error.details["currentAccessVersion"]
    assert change(w, 7, 8, remove=(CAT,)).error.code == "base_version_mismatch"
    accepted(change(w, current, 8, remove=(CAT,)))
    assert readers(w) == {"ann", "bob"}


def test_a_refused_list_sent_again_after_the_pause_is_a_normal_apply(w: MemoryWriter) -> None:
    abc(w)
    refused(only(w, "item", "i", access(7, "none", ANN, BOB, DAN)), "source_paused")
    pause(w, False)
    accepted(only(w, "item", "i", access(7, "none", ANN, BOB, DAN)))
    assert readers(w) == {"ann", "bob", "dan"}


@pytest.mark.parametrize("by_change_call", [False, True])
def test_after_its_removal_went_alone_the_rest_needs_a_higher_number(w: MemoryWriter, by_change_call: bool) -> None:
    abc(w)
    rest = access(7, "none", ANN, BOB, DAN)
    refused(only(w, "item", "i", rest), "source_paused")
    accepted(change(w, 6, 7, remove=(CAT,)) if by_change_call else only(w, "item", "i", access(7, "none", ANN, BOB)))
    assert only(w, "item", "i", rest).error.code == "version_conflict"  # still paused
    pause(w, False)
    assert only(w, "item", "i", rest).error.code == "version_conflict"
    accepted(only(w, "item", "i", access(8, "none", ANN, BOB, DAN)))
    assert readers(w) == {"ann", "bob", "dan"}


def test_the_queued_list_does_not_bring_a_removed_reader_back(w: MemoryWriter) -> None:
    abc(w)
    queued = access(7, "none", ANN, BOB, CAT, DAN)
    refused(only(w, "item", "i", queued), "source_paused")
    accepted(change(w, 6, 7, remove=(CAT,)))
    pause(w, False)
    assert only(w, "item", "i", queued).error.code == "version_conflict"
    assert readers(w) == {"ann", "bob"}


def test_an_access_only_entry_has_no_content_to_refuse(w: MemoryWriter) -> None:
    abc(w)
    decision = accepted(w.push(Change("item", "i", content=UNSET, access=access(7, "none", Grant("user", email="ann@x.io")))))
    assert decision.writes is not None and readers(w) == {"ann"}


@pytest.mark.parametrize("entry", [
    Change("item", "new", version=1, content=content("t", "b"), access=access(1, "container"), container="box"),
    Change("item", "new", version=1, content=content("t", "b"), access=access(1, "parent"), container="c", parent="box"),
    Change("container", "sub", version=1, content=content("t"), access=access(1, "parent"), parent="box"),
])
def test_a_new_entry_under_one_that_is_missing_is_answered_as_paused(w: MemoryWriter, entry: Change) -> None:
    put(w, "container", "c", access(1, "none", ANN))
    pause(w)
    first, second = w.push(Change("container", "box", version=1, content=content("t"), access=access(1, "none", ANN))), \
        w.push(entry)
    refused(first, "source_paused")
    refused(second, "source_paused")


def test_a_queued_list_under_a_higher_number_is_the_sender_s_word_again(w: MemoryWriter) -> None:
    """The limit the texts name: a list kept from before a removal, with a higher number, brings the reader back."""
    abc(w)
    seven, eight = access(7, "none", ANN, BOB, CAT, DAN), access(8, "none", ANN, BOB, CAT, DAN)
    for queued in (seven, eight):
        refused(only(w, "item", "i", queued), "source_paused")
    accepted(change(w, 6, 7, remove=(CAT,)))
    pause(w, False)
    accepted(only(w, "item", "i", eight))
    assert readers(w) == {"ann", "bob", "cat", "dan"}


# -- an organization grant that is not allowed --------------------------------------------------------------------

EVERYONE = Grant("org")


def owed(w: MemoryWriter) -> None:
    """A stored item whose list names the organization, which is not allowed: that grant is owed."""
    w.capabilities["org_grants_allowed"] = False
    w.push(Change("item", "i", version=1, content=content("t", "b"), access=access(6, "none", ANN, BOB, EVERYONE)))
    pause(w)


def test_a_shorter_list_that_newly_names_the_organization_is_refused_whole(w: MemoryWriter) -> None:
    abc(w)
    w.capabilities["org_grants_allowed"] = False
    refused(only(w, "item", "i", access(7, "none", ANN, EVERYONE)), "source_paused")
    assert readers(w) == {"ann", "bob", "cat"}


def test_an_organization_grant_owed_before_does_not_hold_a_removal_back(w: MemoryWriter) -> None:
    owed(w)
    decision = only(w, "item", "i", access(7, "none", ANN, EVERYONE))
    assert decision.writes is not None and decision.error.code == "org_grant_not_allowed"
    assert readers(w) == {"ann"}


def test_a_change_call_that_adds_the_organization_is_refused_whole(w: MemoryWriter) -> None:
    abc(w)
    w.capabilities["org_grants_allowed"] = False
    refused(change(w, 6, 7, add=(EVERYONE,), remove=(CAT,)), "source_paused")
    assert readers(w) == {"ann", "bob", "cat"}


def test_a_change_call_removes_although_the_organization_is_owed(w: MemoryWriter) -> None:
    owed(w)
    accepted(change(w, 6, 7, remove=(BOB,)))
    assert readers(w) == {"ann"}


def test_a_stored_organization_grant_does_not_hold_a_removal_back(w: MemoryWriter) -> None:
    put(w, "item", "i", access(6, "none", ANN, BOB, EVERYONE))
    pause(w)
    w.capabilities["org_grants_allowed"] = False
    decision = only(w, "item", "i", access(7, "none", ANN, EVERYONE))
    assert decision.writes is not None and decision.error.code == "org_grant_not_allowed"
    assert "bob" not in readers(w)


def test_old_content_with_a_newer_list_that_newly_names_the_organization_is_refused_whole(w: MemoryWriter) -> None:
    put(w, "container", "c", access(1, "none", DAN))
    decision = w.push(Change("item", "i", version=5, content=content("t", "b"), container="c",
                             access=access(6, "none", ANN, BOB)))
    assert decision.error is None, decision.error
    pause(w)
    w.capabilities["org_grants_allowed"] = False
    stale = Change("item", "i", version=1, content=content("old", "b"), container="c", parent=None,
                   access=access(7, "none", ANN, EVERYONE))
    refused(w.push(stale), "source_paused")
    assert readers(w) == {"ann", "bob"}
