"""Groups: a deleted group's id is used up, and no change call takes a list past what a delete can handle."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.connectors.sources.custom_source.model import AccessChange, Grant
from tests.unit.connectors.sources.custom_source.memory_writer import (
    MemoryWriter,
    access,
    group,
    user,
)
from tests.unit.connectors.sources.custom_source.test_rules import (
    ANN,
    BOB,
    CAT,
    box,
    item,
    refused,
    saved,
    team,
)

MANY = tuple(user(f"p{n}@x.io") for n in range(1000))


@pytest.fixture
def w() -> MemoryWriter:
    """Item ``i`` is open to Ann and to group ``g``, whose member is Bob."""
    writer = MemoryWriter()
    writer.accounts = {name + "@x.io": name for name in ("ann", "bob", "cat")}
    saved(writer.push(team("g", 1, BOB)))
    saved(writer.push(item("i", 1, access=access(1, "none", ANN, group("g")))))
    assert writer.readers("item", "i") == {"ann", "bob"}
    return writer


@pytest.mark.parametrize("restore", [True, False])
def test_a_deleted_group_cannot_be_made_again_so_nobody_inherits_its_grants(w: MemoryWriter, restore: bool) -> None:
    saved(w.delete("group", "g", 5))
    again = team("g", 9, CAT, **({"restore_of": w.rows[("group", "g")].delete_version} if restore else {}))
    decision = refused(w.push(again), "group_id_retired")
    assert decision.writes is None or decision.writes.access is None
    assert w.rows[("group", "g")].state == "deleted"
    assert w.readers("item", "i") == {"ann"}


def test_a_change_call_on_a_deleted_group_says_the_id_is_used_up(w: MemoryWriter) -> None:
    saved(w.delete("group", "g", 5))
    refused(w.change(AccessChange("group", "g", 9, 1, add=(CAT,))), "group_id_retired")
    assert w.readers("item", "i") == {"ann"}


def test_a_group_deleted_before_it_was_ever_sent_is_used_up_too() -> None:
    w = MemoryWriter()
    saved(w.delete("group", "late", 5))
    refused(w.push(team("late", 9, ANN)), "group_id_retired")


def test_the_row_of_a_deleted_group_never_expires_and_one_of_an_item_does(w: MemoryWriter) -> None:
    saved(w.delete("group", "g", 5))
    assert w.rows[("group", "g")].expires_at is None
    saved(w.delete("group", "g", 6))  # the delete sent again
    assert w.rows[("group", "g")].expires_at is None
    saved(w.delete("item", "i", 5))
    assert w.rows[("item", "i")].expires_at is not None


def test_an_entry_that_names_a_used_up_id_is_saved_with_a_warning(w: MemoryWriter) -> None:
    saved(w.delete("group", "g", 5))
    decision = saved(w.push(item("j", 1, access=access(1, "none", ANN, group("g")))))
    assert [(x.code, x.ref) for x in decision.warnings] == [("group_not_defined", "g")]
    assert w.readers("item", "j") == {"ann"}


def test_an_access_change_that_grants_to_a_used_up_id_is_applied_with_a_warning(w: MemoryWriter) -> None:
    saved(w.push(item("j", 1, access=access(1, "none", ANN))))
    saved(w.delete("group", "g", 5))
    sent = AccessChange("item", "j", 2, 1, add=(group("g"),))
    for _ in range(2):  # the same call sent again is told the same
        decision = saved(w.change(sent))
        assert [(x.code, x.ref) for x in decision.warnings] == [("group_not_defined", "g")]
    assert w.readers("item", "j") == {"ann"}


def test_emptying_a_group_instead_of_deleting_it_can_be_undone(w: MemoryWriter) -> None:
    saved(w.push(team("g", 2)))
    assert w.readers("item", "i") == {"ann"}
    saved(w.push(team("g", 3, BOB)))
    assert w.readers("item", "i") == {"ann", "bob"}


@pytest.mark.parametrize(("entity", "made"), [
    ("group", team("big", 1, *MANY)),
    ("item", item("big", 1, access=access(1, "none", *MANY))),
])
def test_a_change_call_cannot_take_a_list_past_a_thousand_and_can_always_shorten_it(
    entity: str, made: object,
) -> None:
    w = MemoryWriter()
    saved(w.push(made))
    decision = refused(w.change(AccessChange(entity, "big", 2, 1, add=(CAT, ANN), remove=(MANY[0],))), "too_many_grants")
    assert decision.writes is None  # nor the removal
    saved(w.change(AccessChange(entity, "big", 2, 1, add=(CAT,), remove=(MANY[0],))))
    # A list that is already longer, from before the limit held here: taking off still works.
    w.rows[(entity, "big")] = replace(w.rows[(entity, "big")], grant_count=1500)
    saved(w.change(AccessChange(entity, "big", 3, 2, remove=(MANY[1],))))
    assert Grant("user", "p1@x.io") not in w.links[(entity, "big")].grants


def test_a_container_still_grows_past_a_thousand_by_change_calls() -> None:
    w = MemoryWriter()
    saved(w.push(box("big", 1, access(1, "none", *MANY))))
    saved(w.change(AccessChange("container", "big", 2, 1, add=(CAT,))))
    assert len(w.links[("container", "big")].grants) == 1001
