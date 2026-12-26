"""The folder-ID scope: where an item sits decides whether it is synced, and what a changed filter removes.

Include (In) keeps the chosen folders' subtrees and the folders above them; Exclude (Not in) drops the chosen
subtrees. An item whose folders are not all known is neither in scope nor removed. Removal waits until every
chosen folder was found, deletes folders only once nothing is left in them, and runs once per change of the
filter, which it keeps in KV.

A walk only asks what to fetch and write: the removal is the one way out of the store, so a mistyped chosen ID
deletes nothing and an excluded folder never goes before what is stored in it.
"""
from __future__ import annotations

import contextlib
import json
import logging
import random
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.configuration_service import ConfigConflict
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as dsep,
)
from app.connectors.core.registry import folder_id_scope
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.core.registry.folder_id_scope import (
    Ancestry,
    FolderIdScope,
    FolderIdScoped,
    Removed,
    ScopeOutcome,
    ScopeRemoval,
    apply_scope,
    check_records,
    remove_contents_first,
    remove_records_outside,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from tests.unit.connectors.core.folder_id_world import (
    CONNECTOR_ID,
    ScopedConnector,
    World,
    config_service,
    record,
)

KEEP, PASS_THROUGH, SKIP, UNKNOWN = ScopeOutcome.KEEP, ScopeOutcome.PASS_THROUGH, ScopeOutcome.SKIP, ScopeOutcome.UNKNOWN
APPLIED_PATH = f"/services/connectors/{CONNECTOR_ID}/folder_id_scope/folder_ids"
LOG = logging.getLogger("test.folder_id_scope")

# external id -> (parent, is a folder)
TREE: dict[str, tuple[str | None, bool]] = {
    "top": (None, True),
    "a": ("top", True),
    "a1": ("a", False),
    "a-sub": ("a", True),
    "s1": ("a-sub", False),
    "p": ("top", True),
    "p1": ("p", False),
    "p-other": ("p", True),
    "o1": ("p-other", False),
    "c2": ("p", True),
    "c21": ("c2", False),
    "z": ("top", True),
    "z1": ("z", False),
}


def place(external_id: str) -> Ancestry:
    parents: list[str] = []
    parent, folder = TREE[external_id]
    while parent is not None:
        parents.append(parent)
        parent = TREE[parent][0]
    return Ancestry(external_id if folder else None, tuple(parents))


def tree_world() -> World:
    return World(*(record(x, parent, folder=folder) for x, (parent, folder) in TREE.items()))


def scope(operator: str, *folders: object) -> FolderIdScope:
    return FolderIdScope.from_filters(FilterCollection.from_dict(
        {"folder_ids": {"operator": operator, "type": "list", "value": list(folders)}}
    ))


def located(s: FolderIdScope) -> FolderIdScope:
    return s.locate({f: place(f) for f in s.folder_ids})


def test_include_roles() -> None:
    """An included folder's subtree is KEEP, the folders above it PASS_THROUGH, the rest SKIP."""
    chosen = scope("in", "a", {"id": "c2", "label": "/p/c2"})
    assert chosen.folder_ids == {"a", "c2"} and not chosen.exclude
    assert chosen.missing == {"a", "c2"}
    s = located(chosen)
    assert s.missing == frozenset()

    outcomes = {x: s.outcome(place(x)) for x in TREE}

    assert outcomes == {
        "top": PASS_THROUGH, "a": KEEP, "a1": KEEP, "a-sub": KEEP, "s1": KEEP,
        # Above c2: its record and access stay, its other files and folders do not.
        "p": PASS_THROUGH, "p1": SKIP, "p-other": SKIP, "o1": SKIP,
        "c2": KEEP, "c21": KEEP, "z": SKIP, "z1": SKIP,
    }
    assert [x for x, o in outcomes.items() if o.in_scope] == ["top", "a", "a1", "a-sub", "s1", "p", "c2", "c21"]


def test_a_chosen_folder_inside_another_is_kept_not_passed_through() -> None:
    s = located(scope("in", "a", "a-sub"))
    assert s.outcome(place("a")) is KEEP and s.outcome(place("a-sub")) is KEEP and s.outcome(place("s1")) is KEEP


def test_exclude_roles() -> None:
    """The excluded subtree is SKIP, everything else KEEP; Not in needs no folder found."""
    s = scope("not_in", "p")
    assert s.exclude and s.missing == frozenset() and s.locate({}) is s

    outcomes = {x: s.outcome(place(x)) for x in TREE}

    excluded = {"p", "p1", "p-other", "o1", "c2", "c21"}
    assert outcomes == {x: SKIP if x in excluded else KEEP for x in TREE}


def test_a_file_is_never_matched_by_its_own_id() -> None:
    """Files and folders may share IDs at the source (Box keeps them apart): only folders are chosen."""
    s = scope("not_in", "f9")
    assert s.outcome(Ancestry(None, ("top",))) is KEEP
    assert s.outcome(Ancestry("f9", ("top",))) is SKIP


@pytest.mark.parametrize(("operator", "ancestry", "missing"), [
    ("in", Ancestry(None, ("gone",), complete=False), False),
    ("in", Ancestry("gone-folder", ("gone",), complete=False), False),
    # Complete, but under In a folder may lead to a chosen folder not found yet.
    ("in", Ancestry("z", ("top",)), True),
    ("not_in", Ancestry(None, ("gone",), complete=False), False),
    ("not_in", Ancestry("k", ("gone",), complete=False), False),
], ids=["in-file-above-unknown", "in-folder-above-unknown", "in-folder-chosen-missing",
        "not_in-file-above-unknown", "not_in-folder-above-unknown"])
def test_unknown_ancestor_is_not_in_scope(operator: str, ancestry: Ancestry, missing: bool) -> None:
    """An item whose folders are not all known is never KEEP, nor SKIP (never removed)."""
    s = scope(operator, "a", "c2")
    if operator == "in":
        s = s.locate({"a": place("a")} if missing else {f: place(f) for f in ("a", "c2")})

    outcome = s.outcome(ancestry)

    assert outcome is UNKNOWN
    assert not outcome.in_scope


def test_a_known_folder_settles_an_item_whose_upper_folders_are_unknown() -> None:
    """Only the unknown part is never taken as in scope: a chosen folder known to be above still decides."""
    assert located(scope("in", "a")).outcome(Ancestry(None, ("a", "gone"), complete=False)) is KEEP
    assert scope("not_in", "a").outcome(Ancestry(None, ("a", "gone"), complete=False)) is SKIP
    assert scope("in", "a").outcome(Ancestry(None, ("a",))) is KEEP, "a file under a chosen folder needs nothing located"


def test_a_record_that_cannot_be_placed_is_unsure_for_the_reindex() -> None:
    records = [record("a1", "a"), record("z1", "z"), record("u1", "gone")]
    s = scope("in", "a")

    check = check_records(s, records, {"rec-a1": place("a1"), "rec-z1": place("z1"), "rec-u1": None})

    assert check.outside == {"rec-z1"} and check.unsure == {"rec-u1"}
    assert check_records(s, records, {}).unsure == {"rec-a1", "rec-z1", "rec-u1"}, "no answer is no placement"


def test_scope_key() -> None:
    """The key is the filter's meaning, whatever the order, repetition, labels or what was found."""
    base = scope("in", "a", "b").key()
    assert scope("in", "b", "a", " a ", "b", "").key() == base
    assert scope("in", {"id": "a", "label": "/A"}, "b").key() == base
    assert located(scope("in", "a", "c2")).key() == scope("in", "c2", "a").key()
    unset = FolderIdScope.from_filters(FilterCollection()).key()
    assert scope("in").key() == scope("not_in").key() == FolderIdScope.from_filters(None).key() == unset

    assert scope("in", "a", "b", "c").key() != base, "a widened filter is noticed"
    assert scope("in", "a").key() != base
    assert scope("in", "a", "x").key() != base
    assert scope("not_in", "a", "b").key() != base
    assert scope("in", "a").key() != unset


async def test_removal_waits_for_all_folders_found() -> None:
    """Nothing is deleted while a chosen folder is not found; once all are, what is outside goes, counted."""
    world = tree_world()
    partly = scope("in", "a", "c2").locate({"a": place("a")})

    held = await remove_records_outside(world.processor, CONNECTOR_ID, partly, world.ancestry, LOG)

    assert held == ScopeRemoval(held=True) and not held.complete
    assert world.deleted == [] and world.processor.get_records_by_status.await_count == 0

    done = await remove_records_outside(world.processor, CONNECTOR_ID, located(partly), world.ancestry, LOG)

    assert done == ScopeRemoval(removed=5) and done.complete
    assert world.stored() == {"top", "a", "a1", "a-sub", "s1", "p", "c2", "c21"}
    assert set(world.deleted) == {"p1", "p-other", "o1", "z", "z1"}


async def test_removal_deletes_an_excluded_folder_only_after_what_is_inside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A folder deleted first re-points what is in it at the folder above, out of the excluded folder: read a page
    later, those records would be kept. Small pages make the excluded folder come before its contents."""
    monkeypatch.setattr(folder_id_scope, "_PAGE_SIZE", 2)
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("x-sub", "x", folder=True),
        record("x1", "x"), record("xs1", "x-sub"), record("k1", "top"),
    )

    result = await remove_records_outside(world.processor, CONNECTOR_ID, scope("not_in", "x"), world.ancestry, LOG)

    assert result == ScopeRemoval(removed=4)
    assert world.stored() == {"top", "k1"}
    assert world.deleted.index("x-sub") > world.deleted.index("xs1")
    assert world.deleted.index("x") > max(world.deleted.index(r) for r in ("x1", "x-sub"))


async def test_a_folder_still_holding_a_record_that_cannot_be_placed_is_kept() -> None:
    world = World(record("top", folder=True), record("x", "top", folder=True), record("x1", "x"), record("u1", "x"))
    world.unplaceable.add("u1")

    result = await remove_records_outside(world.processor, CONNECTOR_ID, scope("not_in", "x"), world.ancestry, LOG)

    assert result == ScopeRemoval(removed=1, failed=1, unknown=1) and not result.complete
    assert world.stored() == {"top", "x", "u1"}


async def test_a_failed_delete_is_counted_and_keeps_its_folder() -> None:
    world = World(record("top", folder=True), record("x", "top", folder=True), record("x1", "x"), record("x2", "x"))
    world.refuse_delete.add("rec-x1")

    result = await remove_records_outside(world.processor, CONNECTOR_ID, scope("not_in", "x"), world.ancestry, LOG)

    assert result == ScopeRemoval(removed=1, failed=2) and not result.complete
    assert world.stored() == {"top", "x", "x1"}


async def test_everything_removes_nothing_and_reads_nothing() -> None:
    world = tree_world()
    assert await remove_records_outside(world.processor, CONNECTOR_ID, FolderIdScope(), world.ancestry, LOG) == ScopeRemoval()
    assert world.processor.get_records_by_status.await_count == 0


async def test_the_applied_filter_is_kept_in_kv_and_a_second_run_removes_nothing() -> None:
    world, config = tree_world(), config_service()
    s = scope("not_in", "z")

    first = await apply_scope(config, world.processor, CONNECTOR_ID, s, world.ancestry, LOG)
    second = await apply_scope(config, world.processor, CONNECTOR_ID, s, world.ancestry, LOG)

    assert first == ScopeRemoval(removed=2) and second is None
    assert config.stored[APPLIED_PATH] == {"applied": s.key()}
    assert world.ancestry_calls == 1, "an applied filter is not checked again"
    read = config.get_config.await_args_list[0]
    assert read.args == (APPLIED_PATH,) and read.kwargs["raise_on_error"] is True and read.kwargs["use_cache"] is False


async def test_a_held_removal_leaves_the_filter_unapplied_until_every_folder_is_found() -> None:
    world, config = tree_world(), config_service()
    partly = scope("in", "a", "c2").locate({"a": place("a")})

    assert await apply_scope(config, world.processor, CONNECTOR_ID, partly, world.ancestry, LOG) == ScopeRemoval(held=True)
    assert APPLIED_PATH not in config.stored
    assert await apply_scope(config, world.processor, CONNECTOR_ID, located(partly), world.ancestry, LOG) == ScopeRemoval(removed=5)
    assert config.stored[APPLIED_PATH] == {"applied": partly.key()}


async def test_a_changed_filter_clears_the_old_mark_before_anything_is_removed() -> None:
    """Records written under the new filter must not be trusted to the old one: going back to it removes again."""
    world = tree_world()
    old = scope("not_in", "z")
    config = config_service({APPLIED_PATH: {"applied": old.key()}})
    new = scope("in", "a", "c2").locate({"a": place("a")})

    assert await apply_scope(config, world.processor, CONNECTOR_ID, new, world.ancestry, LOG) == ScopeRemoval(held=True)
    assert config.stored[APPLIED_PATH] == {"applied": None}
    assert await apply_scope(config, world.processor, CONNECTOR_ID, old, world.ancestry, LOG) == ScopeRemoval(removed=2)


async def test_clearing_the_filter_is_applied_too_so_setting_it_again_removes_again() -> None:
    world, config = tree_world(), config_service()
    z_out = scope("not_in", "z")
    await apply_scope(config, world.processor, CONNECTOR_ID, z_out, world.ancestry, LOG)
    world.records.update({r.id: r for r in (record("z", "top", folder=True), record("z1", "z"))})

    assert await apply_scope(config, world.processor, CONNECTOR_ID, FolderIdScope(), world.ancestry, LOG) == ScopeRemoval()
    assert await apply_scope(config, world.processor, CONNECTOR_ID, z_out, world.ancestry, LOG) == ScopeRemoval(removed=2)


async def test_an_unreadable_mark_stops_the_sync_and_removes_nothing() -> None:
    world = tree_world()
    with pytest.raises(FilterSettingsUnavailableError):
        await apply_scope(config_service(unreadable=True), world.processor, CONNECTOR_ID, scope("not_in", "z"), world.ancestry, LOG)
    assert world.deleted == []


async def test_a_mark_that_cannot_be_cleared_stops_the_sync_and_removes_nothing() -> None:
    world = tree_world()
    config = config_service({APPLIED_PATH: {"applied": scope("not_in", "a").key()}}, refuse_writes=True)
    with pytest.raises(FilterSettingsUnavailableError):
        await apply_scope(config, world.processor, CONNECTOR_ID, scope("not_in", "z"), world.ancestry, LOG)
    assert world.deleted == []


async def test_a_mark_that_cannot_be_saved_leaves_the_removal_to_run_again() -> None:
    world, config = tree_world(), config_service(refuse_writes=True)
    s = scope("not_in", "z")
    assert await apply_scope(config, world.processor, CONNECTOR_ID, s, world.ancestry, LOG) == ScopeRemoval(removed=2)
    assert await apply_scope(config, world.processor, CONNECTOR_ID, s, world.ancestry, LOG) == ScopeRemoval()


_REFUSALS = [
    pytest.param(lambda: ConfigConflict(APPLIED_PATH), id="kept-losing-to-another-writer"),
    pytest.param(lambda: SecretUnavailable(APPLIED_PATH, "tag_failure"), id="stored-mark-unreadable"),
]


@pytest.mark.parametrize("refusal", _REFUSALS)
async def test_a_mark_the_store_refuses_to_clear_stops_the_sync_with_the_filter_error(refusal) -> None:
    """Not the store's own error: the sync stops as for any mark that cannot be cleared, before anything is removed."""
    world = tree_world()
    config = config_service({APPLIED_PATH: {"applied": scope("not_in", "a").key()}})
    config.update_config = AsyncMock(side_effect=refusal())

    with pytest.raises(FilterSettingsUnavailableError):
        await apply_scope(config, world.processor, CONNECTOR_ID, scope("not_in", "z"), world.ancestry, LOG)
    with pytest.raises(FilterSettingsUnavailableError):
        await folder_id_scope.forget_applied_scope(config, CONNECTOR_ID)
    assert world.deleted == []


@pytest.mark.parametrize("refusal", _REFUSALS)
async def test_a_mark_the_store_refuses_to_save_keeps_the_removal_and_runs_it_again(refusal, caplog) -> None:
    """The removal is done and answered, the sync goes on, and the next run applies the filter again."""
    world, config = tree_world(), config_service()
    config.update_config = AsyncMock(side_effect=refusal())
    s = scope("not_in", "z")

    with caplog.at_level(logging.WARNING):
        assert await apply_scope(config, world.processor, CONNECTOR_ID, s, world.ancestry, LOG) == ScopeRemoval(removed=2)

    assert "folder_scope.applied_not_saved" in caplog.text
    assert APPLIED_PATH not in config.stored


async def test_a_forgotten_mark_makes_the_next_pass_remove_what_was_written_meanwhile() -> None:
    """A sync that holds its filter writes without applying it: the mark it clears lets the next pass remove that."""
    world, config = tree_world(), config_service()
    s = scope("not_in", "z")
    await apply_scope(config, world.processor, CONNECTOR_ID, s, world.ancestry, LOG)
    world.records.update({r.id: r for r in (record("z", "top", folder=True), record("z1", "z"))})

    await folder_id_scope.forget_applied_scope(config, CONNECTOR_ID)

    assert config.stored[APPLIED_PATH] == {"applied": None}
    assert await apply_scope(config, world.processor, CONNECTOR_ID, s, world.ancestry, LOG) == ScopeRemoval(removed=2)


async def test_forgetting_no_mark_writes_nothing() -> None:
    config = config_service()
    await folder_id_scope.forget_applied_scope(config, CONNECTOR_ID)
    await folder_id_scope.forget_applied_scope(config_service({APPLIED_PATH: {"applied": None}}), CONNECTOR_ID)
    assert config.set_config.await_count == 0 and APPLIED_PATH not in config.stored


@pytest.mark.parametrize("config", [
    pytest.param(lambda: config_service(unreadable=True), id="unreadable"),
    pytest.param(lambda: config_service({APPLIED_PATH: {"applied": "{}"}}, refuse_writes=True), id="not-cleared"),
])
async def test_a_mark_that_cannot_be_forgotten_stops_the_sync(config) -> None:
    with pytest.raises(FilterSettingsUnavailableError):
        await folder_id_scope.forget_applied_scope(config(), CONNECTOR_ID)


async def test_a_connector_plugs_in_with_its_placement_alone() -> None:
    """FolderIdScoped gives the reindex check and the removal from ``folder_ancestry`` and the filters."""
    world, config = tree_world(), config_service()
    connector = ScopedConnector(world, config)
    filters = FilterCollection.from_dict({"folder_ids": {"operator": "not_in", "type": "list", "value": ["z"]}})
    records = [world.records["rec-z1"], world.records["rec-a1"]]

    check = await connector.records_outside_sync_filters(records, filters)
    removal = await connector.remove_records_outside_folder_scope(connector.folder_scope(filters))

    assert check.outside == {"rec-z1"} and check.unsure == frozenset()
    assert (await connector.records_outside_sync_filters(records, FilterCollection())).outside == frozenset()
    assert removal == ScopeRemoval(removed=2) and config.stored[APPLIED_PATH] == {"applied": scope("not_in", "z").key()}


async def test_under_include_the_reindex_check_puts_nothing_outside_until_a_sync_applied_the_filter() -> None:
    """A chosen folder no sync has found (a mistyped ID) would put every record outside: they are unsure until then."""
    world, config = tree_world(), config_service()
    connector = ScopedConnector(world, config)
    filters = FilterCollection.from_dict({"folder_ids": {"operator": "in", "type": "list", "value": ["a"]}})
    records = [world.records["rec-z1"], world.records["rec-a1"]]

    before = await connector.records_outside_sync_filters(records, filters)
    config.stored[APPLIED_PATH] = {"applied": scope("in", "a").key()}
    after = await connector.records_outside_sync_filters(records, filters)
    config.stored[APPLIED_PATH] = {"applied": scope("in", "a", "c2").key()}
    another = await connector.records_outside_sync_filters(records, filters)

    assert before.outside == frozenset() and before.unsure == {"rec-z1"}
    assert after.outside == {"rec-z1"} and after.unsure == frozenset()
    assert another.outside == frozenset(), "a filter applied before is not this one"


async def test_the_reindex_check_stops_when_it_cannot_read_whether_the_filter_was_applied() -> None:
    world = tree_world()
    connector = ScopedConnector(world, config_service(unreadable=True))
    filters = FilterCollection.from_dict({"folder_ids": {"operator": "in", "type": "list", "value": ["a"]}})
    with pytest.raises(FilterSettingsUnavailableError):
        await connector.records_outside_sync_filters([world.records["rec-z1"]], filters)



# The walk's contract: outcomes decide what is fetched and written; only the removal deletes.


@pytest.mark.parametrize("chosen", [["fin4nce"], ["a", "hr-typo"]],
                         ids=["the-only-chosen-id-is-mistyped", "a-typo-beside-a-found-folder"])
async def test_a_mistyped_include_deletes_nothing_along_the_contract(chosen: list[str]) -> None:
    """The files outside the folders found are SKIP, so the walk does not write them, and that is all
    SKIP does. The one call that deletes holds while a chosen folder is missing, whatever the outcomes say."""
    world, config = tree_world(), config_service()
    connector = ScopedConnector(world, config)
    s = connector.folder_scope(FilterCollection.from_dict(
        {"folder_ids": {"operator": "in", "type": "list", "value": chosen}}
    )).locate({f: place(f) for f in chosen if f in TREE})
    placed = await world.ancestry(list(world.records.values()))
    assert s.missing and any(s.outcome(placed[r.id]) is SKIP for r in world.records.values())

    removal = await connector.remove_records_outside_folder_scope(s)

    assert removal == ScopeRemoval(held=True)
    assert world.deleted == [] and world.stored() == set(TREE)
    assert APPLIED_PATH not in config.stored


@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_an_excluded_folder_goes_with_its_contents_and_never_before_them(
    soft_delete: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk does not delete the excluded folder it meets; the removal takes it with what is stored in
    it, contents first. Pages of one record put the folders before their contents."""
    monkeypatch.setattr(folder_id_scope, "_PAGE_SIZE", 1)
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("x-sub", "x", folder=True),
        record("x1", "x"), record("xs1", "x-sub"), record("k1", "top"), soft_delete=soft_delete,
    )
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_outside_folder_scope(connector.folder_scope(
        FilterCollection.from_dict({"folder_ids": {"operator": "not_in", "type": "list", "value": ["x"]}})
    ))

    assert removal == ScopeRemoval(removed=4)
    assert world.stored() == {"top", "k1"}
    assert world.deleted.index("xs1") < world.deleted.index("x-sub") < world.deleted.index("x")
    assert world.deleted.index("x1") < world.deleted.index("x")


@pytest.mark.parametrize(("soft_delete", "deleted_first", "left"), [
    # x-sub is re-pointed at top, so it and xs1 are placed in scope, and the filter would be marked applied.
    (False, "rec-x", ScopeRemoval()),
    # xs1 still names x-sub, which is in the trash: it cannot be placed, so it is never removed.
    (True, "rec-x-sub", ScopeRemoval(removed=1, unknown=1)),
], ids=["hard-delete", "soft-delete"])
async def test_a_folder_deleted_before_its_contents_strands_them(
    soft_delete: bool, deleted_first: str, left: ScopeRemoval,
) -> None:
    """Why the walk never deletes on SKIP: an excluded folder deleted before what is stored in it leaves that behind,
    where the removal can no longer place it inside the folder."""
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("x-sub", "x", folder=True),
        record("xs1", "x-sub"), soft_delete=soft_delete,
    )
    await world.processor.on_record_deleted(deleted_first)

    result = await remove_records_outside(world.processor, CONNECTOR_ID, scope("not_in", "x"), world.ancestry, LOG)

    assert result == left
    assert "xs1" in world.stored()


def test_nothing_but_the_removal_deletes() -> None:
    """The scope gives a walk outcomes and no way to delete per item: the removal code, which the reindex shares, is
    the one way out of the store, once per change of the filter and for a record found out of scope where it now is.
    A new public name here changes that contract."""
    def public(cls: type) -> set[str]:
        return {name for name in dir(cls) if not name.startswith("_")}

    assert public(FolderIdScope) == {
        "exclude", "folder_ids", "from_filters", "is_everything", "key", "locate", "located", "located_parent",
        "missing", "outcome",
    }
    assert public(FolderIdScoped) == {
        "folder_ancestry", "folder_scope", "folder_scope_filter", "records_outside_sync_filters",
        "remove_records_found_outside", "remove_records_outside_folder_scope",
    }
    assert {o.name for o in ScopeOutcome} == {"KEEP", "PASS_THROUGH", "SKIP", "UNKNOWN"}


async def test_contents_first_takes_nested_folders_in_any_order_and_keeps_what_still_holds_records() -> None:
    world = World(
        record("top", folder=True), record("a", "top", folder=True), record("b", "a", folder=True),
        record("c", "b", folder=True), record("k", "top", folder=True), record("k1", "k"),
    )
    outermost_first = [world.records[i] for i in ("rec-a", "rec-b", "rec-c", "rec-k")]

    done = await remove_contents_first(world.processor, CONNECTOR_ID, outermost_first, LOG)

    assert done == Removed(removed=3, kept_back=1)
    assert world.deleted == ["c", "b", "a"] and world.stored() == {"top", "k", "k1"}


async def test_contents_first_counts_a_failed_read_or_delete_and_goes_on() -> None:
    world = World(record("top", folder=True), record("f1", "top"), record("f2", "top"), record("f3", "top"))
    world.refuse_delete.add("rec-f1")
    children = world.processor.get_records_by_parent.side_effect

    async def read(connector_id: str, parent: str, *args: object, **kwargs: object) -> list:
        if parent == "f2":
            raise ConnectionError("graph down")
        return await children(connector_id, parent, *args, **kwargs)

    world.processor.get_records_by_parent.side_effect = read

    done = await remove_contents_first(
        world.processor, CONNECTOR_ID, [world.records[i] for i in ("rec-f1", "rec-f2", "rec-f3")], LOG,
    )

    assert done == Removed(removed=1, failed=2)
    assert world.stored() == {"top", "f1", "f2"}


async def test_a_chosen_folder_found_without_its_whole_chain_stays_missing_and_holds_the_removal() -> None:
    """``locate()`` takes a chosen folder only with its complete chain. Taken with a partial one, the
    folders above the cut would be SKIP, not PASS_THROUGH: the removal would delete them, and with them the access a
    share on them grants."""
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("xs", "x", folder=True),
        record("xs1", "xs"), record("t1", "top"),
    )
    cut = scope("in", "xs").locate({"xs": Ancestry("xs", ("x",), complete=False)})
    assert cut.missing == {"xs"}

    assert await remove_records_outside(world.processor, CONNECTOR_ID, cut, world.ancestry, LOG) == ScopeRemoval(held=True)
    assert world.deleted == []

    whole = scope("in", "xs").locate({"xs": Ancestry("xs", ("x", "top"))})
    assert await remove_records_outside(world.processor, CONNECTOR_ID, whole, world.ancestry, LOG) == ScopeRemoval(removed=1)
    assert world.stored() == {"top", "x", "xs", "xs1"}


# The key: kept in KV and compared by later processes.

SEED = 179590848172


def test_the_key_is_one_fixed_form_of_the_saved_meaning() -> None:
    """A later process, whose string hashing differs, must read the same key: sorted JSON, whatever the order the IDs
    were saved in. With twenty IDs, a key in set order would almost never come out sorted."""
    ids = [f"id{i:02d}" for i in range(20)]
    for operator, exclude in (("in", False), ("not_in", True)):
        assert scope(operator, *random.Random(7).sample(ids, len(ids))).key() == json.dumps(
            {"exclude": exclude, "folders": ids}
        )


def _saved_as(rng: random.Random, ids: list[str]) -> list[object]:
    """The same IDs as a save may hold them: padded, as {id, label}, repeated, shuffled, with a blank."""
    forms: list[object] = [rng.choice([f" {i} ", {"id": i, "label": f"/{i}"}, i]) for i in ids]
    forms += [*rng.sample(forms, k=min(2, len(forms))), ""]
    rng.shuffle(forms)
    return forms


def test_the_key_is_the_meaning_only() -> None:
    """Order, padding, repeats, labels and where folders were found leave the key; the operator, a
    widened list and a change of case move it."""
    rng = random.Random(SEED)
    for w in range(200):
        ids = [f"id{rng.randint(0, 6)}" for _ in range(rng.randint(1, 5))]
        op = rng.choice(["in", "not_in"])
        a, b = scope(op, *_saved_as(rng, ids)), scope(op, *_saved_as(rng, ids))
        assert a.key() == b.key(), w
        assert a.locate({i: Ancestry(i, ("top",)) for i in ids}).key() == a.key(), w
        assert scope("not_in" if op == "in" else "in", *ids).key() != a.key(), w
        assert scope(op, *ids, "extra").key() != a.key(), w
    assert scope("not_in", "AbC").key() != scope("not_in", "abc").key()


def _random_tree(rng: random.Random) -> dict[str, tuple[str | None, bool]]:
    nodes: dict[str, tuple[str | None, bool]] = {"top": (None, True)}
    for n in range(rng.randint(3, 15)):
        nodes[f"n{n}"] = (rng.choice([k for k, (_, folder) in nodes.items() if folder]), rng.random() < 0.5)
    return nodes


def _parents(nodes: dict[str, tuple[str | None, bool]], nid: str) -> tuple[str, ...]:
    out: list[str] = []
    parent = nodes[nid][0]
    while parent is not None:
        out.append(parent)
        parent = nodes[parent][0]
    return tuple(out)


def test_one_key_places_every_item_alike() -> None:
    """Walks and checkpoints trust the key, so two scopes with one key place every item the same,
    complete chains and cut ones alike."""
    rng = random.Random(SEED + 1)
    for w in range(300):
        nodes = _random_tree(rng)
        ids = rng.sample(sorted(nodes), k=min(3, len(nodes)))
        op = rng.choice(["in", "not_in"])
        s1, s2 = scope(op, *_saved_as(rng, ids)), scope(op, *_saved_as(rng, ids))
        assert s1.key() == s2.key(), w
        if op == "in":
            found = {i: Ancestry(i, _parents(nodes, i)) if nodes[i][1] else None for i in ids}
            s1, s2 = s1.locate(found), s2.locate(found)
        for nid, (_, folder) in nodes.items():
            parents = _parents(nodes, nid)
            cut = rng.randrange(len(parents) + 1)
            ancestry = Ancestry(nid if folder else None, parents[:cut], complete=cut == len(parents))
            assert s1.outcome(ancestry) is s2.outcome(ancestry), (w, nid)


# A record found out of scope where it now is, after the filter was applied: no whole pass meets it again.


def _not_in(*ids: str) -> FilterCollection:
    return FilterCollection.from_dict({"folder_ids": {"operator": "not_in", "type": "list", "value": list(ids)}})


def _in(*ids: str) -> FilterCollection:
    return FilterCollection.from_dict({"folder_ids": {"operator": "in", "type": "list", "value": list(ids)}})


@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_a_record_moved_into_an_excluded_folder_goes_with_its_subtree(soft_delete: bool) -> None:
    """After the filter was applied, the file k1 and the folder kf move into the excluded x. Their stored parents
    still say k; the change feed read where they are now. Only x has to be known: an excluded folder is definite."""
    world = World(
        record("top", folder=True), record("k", "top", folder=True),
        record("k1", "k"), record("kf", "k", folder=True), record("kf1", "kf"), soft_delete=soft_delete,
    )
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_not_in("x"))
    assert await connector.remove_records_outside_folder_scope(s) == ScopeRemoval()

    removal = await connector.remove_records_found_outside(s, [
        (world.records["rec-k1"], Ancestry(None, ("x", "top"))),
        (world.records["rec-kf"], Ancestry("kf", ("x", "top"))),
    ])

    assert removal == ScopeRemoval(removed=3)
    assert world.stored() == {"top", "k"}
    assert world.deleted.index("kf1") < world.deleted.index("kf")
    assert await connector.remove_records_outside_folder_scope(s) is None, "the filter did not change"


async def test_a_record_moved_out_of_the_chosen_folders_goes() -> None:
    world = World(record("top", folder=True), record("a", "top", folder=True), record("a1", "a"), record("a2", "a"))
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_in("a")).locate({"a": Ancestry("a", ("top",))})
    assert await connector.remove_records_outside_folder_scope(s) == ScopeRemoval()

    removal = await connector.remove_records_found_outside(s, [(world.records["rec-a1"], Ancestry(None, ("z", "top")))])

    assert removal == ScopeRemoval(removed=1) and world.stored() == {"top", "a", "a2"}


async def test_under_include_nothing_found_outside_goes_while_a_chosen_folder_is_missing() -> None:
    """Under In, outside means "under no chosen folder", which a mistyped chosen ID makes of everything."""
    world = World(record("top", folder=True), record("a", "top", folder=True), record("a1", "a"))
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_in("a", "hr-typo")).locate({"a": Ancestry("a", ("top",))})

    removal = await connector.remove_records_found_outside(s, [(world.records["rec-a1"], Ancestry(None, ("z", "top")))])

    assert removal == ScopeRemoval(held=True)
    assert world.deleted == [] and world.processor.get_records_by_parent.await_count == 0


async def test_a_record_found_in_scope_or_where_it_cannot_be_placed_is_kept() -> None:
    world = World(record("top", folder=True), record("k", "top", folder=True), record("k1", "k"), record("k2", "k"))
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_found_outside(connector.folder_scope(_not_in("x")), [
        (world.records["rec-k1"], Ancestry(None, ("k", "top"))),
        (world.records["rec-k2"], Ancestry(None, ("gone",), complete=False)),
    ])

    assert removal == ScopeRemoval(unknown=1) and world.deleted == []


async def test_a_chosen_folder_moved_with_its_parent_stays_and_keeps_that_parent() -> None:
    """Under In the folder f moves out of scope holding the chosen folder c, which moved with it: c and what is in it
    stay, f is kept back because it still holds c, and only f's other file goes."""
    world = World(
        record("top", folder=True), record("f", "top", folder=True), record("c", "f", folder=True),
        record("c1", "c"), record("f1", "f"),
    )
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_in("c")).locate({"c": Ancestry("c", ("old", "top"))})

    removal = await connector.remove_records_found_outside(s, [(world.records["rec-f"], Ancestry("f", ("z", "top")))])

    assert removal == ScopeRemoval(removed=1, failed=1)
    assert world.stored() == {"top", "f", "c", "c1"}


async def test_what_is_under_a_folder_found_above_a_chosen_one_without_its_whole_chain_is_unsure() -> None:
    """Under In the folder p, above the chosen c, is found where not every folder above it could be read: what else p
    holds cannot be placed. It is kept and counted, so the removal is not complete and runs again."""
    world = World(
        record("top", folder=True), record("p", "top", folder=True), record("c", "p", folder=True),
        record("c1", "c"), record("p1", "p"),
    )
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_in("c")).locate({"c": Ancestry("c", ("p", "top"))})

    removal = await connector.remove_records_found_outside(
        s, [(world.records["rec-p"], Ancestry("p", ("gone",), complete=False))],
    )

    assert removal == ScopeRemoval(unknown=1) and not removal.complete
    assert world.deleted == []


async def test_what_cannot_be_placed_under_a_moved_folder_is_kept_and_so_is_the_folder() -> None:
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("kf", "top", folder=True),
        record("kf1", "kf"), record("kf2", "kf"),
    )
    world.unplaceable.add("kf2")
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(world.records["rec-kf"], Ancestry("kf", ("x", "top")))],
    )

    assert removal == ScopeRemoval(removed=1, failed=1, unknown=1)
    assert world.stored() == {"top", "x", "kf", "kf2"}


@pytest.mark.parametrize("page", [1, 2, 500])
@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_a_record_that_holds_others_goes_after_them_folder_or_not(
    soft_delete: bool, page: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list holds its items, but it is not a folder. Deleted first, it would leave its items under a record in the
    trash (soft delete), where they can no longer be placed: they would stay stored and searchable."""
    monkeypatch.setattr(folder_id_scope, "_PAGE_SIZE", page)
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("L", "x"), record("L1", "L"),
        record("L2", "L"), record("k1", "top"), soft_delete=soft_delete,
    )
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_outside_folder_scope(connector.folder_scope(_not_in("x")))

    assert removal == ScopeRemoval(removed=4)
    assert world.stored() == {"top", "k1"}
    assert world.deleted.index("L") > max(world.deleted.index("L1"), world.deleted.index("L2"))


@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_a_list_moved_into_an_excluded_folder_goes_after_its_items(soft_delete: bool) -> None:
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("L", "top"), record("L1", "L"),
        record("L2", "L"), soft_delete=soft_delete,
    )
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(world.records["rec-L"], Ancestry(None, ("x", "top")))],
    )

    assert removal == ScopeRemoval(removed=3)
    assert world.stored() == {"top", "x"} and world.deleted[-1] == "L"


@pytest.mark.parametrize("order", ["folder-first", "file-first"])
@pytest.mark.parametrize(("f1_now", "unknown"), [
    (Ancestry(None, ("k", "top")), 0),
    (Ancestry(None, ("gone",), complete=False), 1),
], ids=["placed-in-scope", "cannot-be-placed"])
@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_a_record_found_in_scope_is_never_deleted_through_the_folder_it_left(
    soft_delete: bool, f1_now: Ancestry, unknown: int, order: str,
) -> None:
    """One feed batch: f1 moved out of kf, and kf into the excluded x. The store has not taken f1's move yet, so f1
    still names kf. Where f1 is now decides: it stays, and kf is kept back while it holds f1."""
    world = World(
        record("top", folder=True), record("k", "top", folder=True), record("kf", "top", folder=True),
        record("f1", "kf"), record("f2", "kf"), soft_delete=soft_delete,
    )
    connector = ScopedConnector(world, config_service())
    found = [(world.records["rec-kf"], Ancestry("kf", ("x", "top"))), (world.records["rec-f1"], f1_now)]
    if order == "file-first":
        found.reverse()

    removal = await connector.remove_records_found_outside(connector.folder_scope(_not_in("x")), found)

    assert removal == ScopeRemoval(removed=1, failed=1, unknown=unknown)
    assert world.stored() == {"top", "k", "kf", "f1"}


async def test_with_the_moves_in_scope_written_first_the_folder_they_left_goes() -> None:
    world = World(
        record("top", folder=True), record("k", "top", folder=True), record("kf", "top", folder=True),
        record("f1", "kf"), record("f2", "kf"),
    )
    connector = ScopedConnector(world, config_service())
    world.records["rec-f1"].parent_external_record_id = "k"  # the feed wrote f1's move first

    removal = await connector.remove_records_found_outside(connector.folder_scope(_not_in("x")), [
        (world.records["rec-kf"], Ancestry("kf", ("x", "top"))), (world.records["rec-f1"], Ancestry(None, ("k", "top"))),
    ])

    assert removal == ScopeRemoval(removed=2) and removal.complete
    assert world.stored() == {"top", "k", "f1"}


@pytest.mark.parametrize(("places", "left"), [
    ([("x", "top"), ("k", "top")], {"top", "k", "k1"}),
    ([("k", "top"), ("x", "top")], {"top", "k"}),
], ids=["out-then-back-in", "in-then-out"])
async def test_a_record_found_twice_is_where_it_was_found_last(places: list[tuple[str, ...]], left: set[str]) -> None:
    world = World(record("top", folder=True), record("k", "top", folder=True), record("k1", "k"))
    connector = ScopedConnector(world, config_service())

    await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(world.records["rec-k1"], Ancestry(None, p)) for p in places],
    )

    assert world.stored() == left


@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_a_record_mapped_with_a_new_id_removes_the_stored_copy(soft_delete: bool) -> None:
    """A feed that maps a source item to a new Record gives it a new id. The processor deletes an id it does not
    store without a word under soft delete, so the count would say removed while the stored copy stays."""
    world = World(
        record("top", folder=True), record("L", "top"), record("L1", "L"), record("L2", "L"), soft_delete=soft_delete,
    )
    connector = ScopedConnector(world, config_service())
    mapped = world.records["rec-L"].model_copy(update={"id": "fresh-id"})

    removal = await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(mapped, Ancestry(None, ("x", "top")))],
    )

    assert removal == ScopeRemoval(removed=3)
    assert world.stored() == {"top"} and world.deleted[-1] == "L"


async def test_a_record_found_but_not_stored_is_passed_over() -> None:
    world = World(record("top", folder=True), record("k", "top", folder=True), record("k1", "k"))
    connector = ScopedConnector(world, config_service())
    never_stored = record("new1", "k")

    removal = await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(never_stored, Ancestry(None, ("x", "top")))],
    )

    assert removal == ScopeRemoval()
    assert world.deleted == [] and world.processor.get_records_by_parent.await_count == 0


async def test_a_failed_lookup_raises_before_anything_is_deleted() -> None:
    world = World(record("top", folder=True), record("k1", "top"), record("k2", "top"))
    lookup = world.processor.get_record_by_external_id.side_effect
    world.processor.get_record_by_external_id.side_effect = [ConnectionError("graph down")]
    connector = ScopedConnector(world, config_service())

    with pytest.raises(ConnectionError):
        await connector.remove_records_found_outside(connector.folder_scope(_not_in("x")), [
            (world.records["rec-k1"], Ancestry(None, ("x", "top"))),
        ])

    world.processor.get_record_by_external_id.side_effect = lookup
    assert world.deleted == []
    await_args = world.processor.get_record_by_external_id.await_args
    assert await_args.kwargs == {"raise_on_error": True}, "a failed read must raise, not read as not stored"


async def test_the_processor_deletes_an_id_it_does_not_store_as_the_double_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under soft delete: False, and nothing else, not even a log line. The double answers the same."""
    tx = MagicMock()
    tx.get_record_by_key = AsyncMock(return_value=None)

    @contextlib.asynccontextmanager
    async def transaction(*_: object, **__: object):  # noqa: ANN202
        yield tx

    processor = object.__new__(dsep.DataSourceEntitiesProcessor)
    processor.data_store_provider = MagicMock(transaction=transaction)
    processor.config_service = MagicMock()
    processor.org_id = "org1"
    processor.logger = MagicMock(spec=logging.Logger)
    processor.on_records_soft_deleted = AsyncMock()
    monkeypatch.setattr(dsep, "is_soft_delete_enabled", AsyncMock(return_value=True))

    assert await processor.on_record_deleted("not-stored") is False
    processor.on_records_soft_deleted.assert_not_awaited()
    assert not processor.logger.method_calls

    world = World(record("top", folder=True), soft_delete=True)
    assert await world.processor.on_record_deleted("not-stored") is False
    assert world.stored() == {"top"} and world.deleted == []


async def test_a_removal_that_is_not_complete_goes_when_the_feed_reports_the_move_again() -> None:
    """Not complete: the caller keeps its change cursor, the source reports the move again, and what is left goes."""
    world = World(
        record("top", folder=True), record("k", "top", folder=True), record("kf", "k", folder=True),
        record("kf1", "kf"), record("kf2", "kf"),
    )
    world.refuse_delete.add("rec-kf1")
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_not_in("x"))
    moved = [(world.records["rec-kf"], Ancestry("kf", ("x", "top")))]

    first = await connector.remove_records_found_outside(s, moved)
    assert first == ScopeRemoval(removed=1, failed=2) and not first.complete  # kf1's delete failed; kf holds it
    world.refuse_delete.clear()

    again = await connector.remove_records_found_outside(s, moved)

    assert again == ScopeRemoval(removed=2) and again.complete
    assert world.stored() == {"top", "k"}


@pytest.mark.timeout(10)
async def test_a_cycle_in_the_stored_parents_ends() -> None:
    """A source or connector bug can store two folders as each other's parent: the walk must still end."""
    world = World(record("a", "b", folder=True), record("b", "a", folder=True), record("a1", "a"))
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(world.records["rec-a"], Ancestry("a", ("x",)))],
    )

    assert removal == ScopeRemoval(removed=1, failed=2) and world.stored() == {"a", "b"}


def _lines(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == event]


async def test_the_whole_pass_tells_the_admin_the_counts(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="test.folder_scope")
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("x1", "x"), record("x2", "x"),
        record("k1", "top"),
    )
    world.refuse_delete.add("rec-x2")
    connector = ScopedConnector(world, config_service())

    await connector.remove_records_outside_folder_scope(connector.folder_scope(_not_in("x")))

    [line] = _lines(caplog, "folder_scope.removal")
    assert line.levelno == logging.WARNING
    fields = {k: getattr(line, k) for k in ("connector_id", "removed", "failed", "unknown", "held", "missing_folders")}
    assert fields == {"connector_id": CONNECTOR_ID, "removed": 1, "failed": 2, "unknown": 0, "held": False,
                      "missing_folders": 0}
    caplog.clear()
    world.refuse_delete.clear()
    await connector.remove_records_outside_folder_scope(connector.folder_scope(_not_in("x")))
    [line] = _lines(caplog, "folder_scope.removal")
    assert line.levelno == logging.INFO and (line.removed, line.failed) == (2, 0)


@pytest.mark.parametrize(("refused", "level", "counts"), [
    (set(), logging.INFO, (2, 0, 0)),
    ({"rec-kf1"}, logging.WARNING, (0, 2, 0)),
], ids=["complete", "not-complete"])
async def test_a_found_outside_removal_tells_the_admin_the_counts(
    caplog: pytest.LogCaptureFixture, refused: set[str], level: int, counts: tuple[int, int, int],
) -> None:
    caplog.set_level(logging.INFO, logger="test.folder_scope")
    world = World(record("top", folder=True), record("kf", "top", folder=True), record("kf1", "kf"))
    world.refuse_delete |= refused
    connector = ScopedConnector(world, config_service())

    await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(world.records["rec-kf"], Ancestry("kf", ("x", "top")))],
    )

    [line] = _lines(caplog, "folder_scope.found_outside_removed")
    assert line.levelno == level
    assert (line.connector_id, line.held) == (CONNECTOR_ID, False)
    assert (line.removed, line.failed, line.unknown) == counts


async def test_a_found_outside_removal_that_only_could_not_place_warns(caplog: pytest.LogCaptureFixture) -> None:
    """A record that cannot be placed is kept, so the result is not complete: the caller has to report it again."""
    caplog.set_level(logging.INFO, logger="test.folder_scope")
    world = World(record("top", folder=True), record("k1", "top"))
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_found_outside(
        connector.folder_scope(_not_in("x")), [(world.records["rec-k1"], Ancestry(None, ("gone",), complete=False))],
    )

    assert removal == ScopeRemoval(unknown=1)
    [line] = _lines(caplog, "folder_scope.found_outside_removed")
    assert line.levelno == logging.WARNING and line.unknown == 1


async def test_a_removal_that_did_nothing_writes_no_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="test.folder_scope")
    world = World(record("top", folder=True), record("k1", "top"))
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_not_in("x"))

    assert await connector.remove_records_outside_folder_scope(s) == ScopeRemoval()
    assert await connector.remove_records_found_outside(s, [(world.records["rec-k1"], Ancestry(None, ("top",)))]) == ScopeRemoval()

    assert _lines(caplog, "folder_scope.removal") == [] and _lines(caplog, "folder_scope.found_outside_removed") == []


async def test_a_record_found_in_scope_is_not_counted_again_where_it_was_stored() -> None:
    """f1's place is known, so it is not unknown, though the connector cannot place it under the folder it left."""
    world = World(
        record("top", folder=True), record("k", "top", folder=True), record("kf", "top", folder=True),
        record("f1", "kf"), record("f2", "kf"),
    )
    world.unplaceable.add("f1")
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_found_outside(connector.folder_scope(_not_in("x")), [
        (world.records["rec-f1"], Ancestry(None, ("k", "top"))), (world.records["rec-kf"], Ancestry("kf", ("x", "top"))),
    ])

    assert removal == ScopeRemoval(removed=1, failed=1)
    assert world.stored() == {"top", "k", "kf", "f1"}


@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_records_found_inside_one_another_go_once(soft_delete: bool) -> None:
    world = World(
        record("top", folder=True), record("k", "top", folder=True), record("kf", "k", folder=True),
        record("kf1", "kf"), record("kfs", "kf", folder=True), record("kfs1", "kfs"), soft_delete=soft_delete,
    )
    connector = ScopedConnector(world, config_service())

    removal = await connector.remove_records_found_outside(connector.folder_scope(_not_in("x")), [
        (world.records["rec-kf"], Ancestry("kf", ("x", "top"))),
        (world.records["rec-kfs"], Ancestry("kfs", ("kf", "x", "top"))),
    ])

    assert removal == ScopeRemoval(removed=4)
    assert sorted(world.deleted) == ["kf", "kf1", "kfs", "kfs1"]
    assert world.processor.on_record_deleted.await_count == 4


async def test_a_whole_pass_that_only_could_not_place_warns(caplog: pytest.LogCaptureFixture) -> None:
    """Not complete, so the filter is not marked applied and the pass runs again: the admin is told why."""
    caplog.set_level(logging.INFO, logger="test.folder_scope")
    world = World(record("top", folder=True), record("k1", "top"))
    world.unplaceable.add("k1")
    connector = ScopedConnector(world, config_service())

    assert await connector.remove_records_outside_folder_scope(connector.folder_scope(_not_in("x"))) == ScopeRemoval(
        unknown=1,
    )

    [line] = _lines(caplog, "folder_scope.removal")
    assert line.levelno == logging.WARNING and line.unknown == 1


# Under In, a moved folder that stays in scope because it holds a chosen folder (PASS_THROUGH) is looked under too.


def _nested_world(*, soft_delete: bool = False) -> World:
    """In [b, c]: c is in f, f in b. f1, g and g1 are in scope only through b."""
    return World(
        record("top", folder=True), record("b", "top", folder=True), record("f", "b", folder=True),
        record("c", "f", folder=True), record("c1", "c"), record("f1", "f"),
        record("g", "f", folder=True), record("g1", "g"), soft_delete=soft_delete,
    )


def _nested_scope(connector: ScopedConnector, *above_c: str) -> FolderIdScope:
    return connector.folder_scope(_in("b", "c")).locate(
        {"b": Ancestry("b", ("top",)), "c": Ancestry("c", above_c)})


@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_a_moved_folder_still_in_scope_leaves_nothing_it_holds_out_of_scope(soft_delete: bool) -> None:
    """In [b, c], c inside f inside b. f moves out of b into z, c with it: f stays (it is above c), and what it holds
    that only b kept in scope goes, contents first; c and what is in it stay."""
    world = _nested_world(soft_delete=soft_delete)
    connector = ScopedConnector(world, config_service())
    assert await connector.remove_records_outside_folder_scope(_nested_scope(connector, "f", "b", "top")) == ScopeRemoval()
    moved = _nested_scope(connector, "f", "z", "top")
    place_now = Ancestry("f", ("z", "top"))
    assert moved.outcome(place_now) is PASS_THROUGH

    removal = await connector.remove_records_found_outside(moved, [(world.external("f"), place_now)])

    assert removal == ScopeRemoval(removed=3)
    assert world.stored() == {"top", "b", "f", "c", "c1"}
    assert world.deleted.index("g1") < world.deleted.index("g")


@pytest.mark.parametrize("z_stored", [True, False], ids=["new-parent-stored", "new-parent-not-stored"])
async def test_a_moved_folder_written_first_still_has_what_it_holds_out_of_scope_removed(z_stored: bool) -> None:
    """The feed writes f's move first (its new parent stored or not). The found-outside
    call alone now removes f1; before, only a reindex with z stored, or a full sync, took it."""
    world = World(
        record("top", folder=True), record("b", "top", folder=True), record("f", "b", folder=True),
        record("c", "f", folder=True), record("c1", "c"), record("f1", "f"),
    )
    connector = ScopedConnector(world, config_service())
    assert await connector.remove_records_outside_folder_scope(_nested_scope(connector, "f", "b", "top")) == ScopeRemoval()
    world.external("f").parent_external_record_id = "z"
    if z_stored:
        world.records["rec-z"] = record("z", "top", folder=True)

    removal = await connector.remove_records_found_outside(
        _nested_scope(connector, "f", "z", "top"), [(world.external("f"), Ancestry("f", ("z", "top")))],
    )

    assert removal == ScopeRemoval(removed=1)
    assert "f1" not in world.stored() and {"f", "c", "c1"} <= world.stored()


async def test_a_found_folder_above_a_chosen_one_is_never_deleted_nor_counted() -> None:
    world = World(record("top", folder=True), record("f", "top", folder=True), record("c", "f", folder=True))
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_in("c")).locate({"c": Ancestry("c", ("f", "z"))})

    removal = await connector.remove_records_found_outside(s, [(world.external("f"), Ancestry("f", ("z",)))])

    assert removal == ScopeRemoval() and world.deleted == []


async def test_what_is_below_a_kept_folder_is_not_read() -> None:
    """Under In everything below a kept folder is kept: the walk under a moved folder reads none of it."""
    world = World(
        record("top", folder=True), record("f", "top", folder=True), record("c", "f", folder=True),
        record("cs", "c", folder=True), record("cs1", "cs"), record("f1", "f"),
    )
    connector = ScopedConnector(world, config_service())
    s = connector.folder_scope(_in("c")).locate({"c": Ancestry("c", ("f", "z"))})

    removal = await connector.remove_records_found_outside(s, [(world.external("f"), Ancestry("f", ("z",)))])

    assert removal == ScopeRemoval(removed=1) and world.stored() == {"top", "f", "c", "cs", "cs1"}
    read = [c.args[1] if len(c.args) > 1 else c.kwargs.get("parent_external_record_id")
            for c in world.processor.get_records_by_parent.await_args_list]
    assert read.count("f") >= 1 and "c" not in read and "cs" not in read


@pytest.mark.parametrize("soft_delete", [False, True], ids=["hard-delete", "soft-delete"])
async def test_nested_chosen_folders_keep_both_and_the_inner_one_moved_out_stays(soft_delete: bool) -> None:
    """In [b, c] with c inside b: the whole pass keeps both subtrees. c moved out of b on its own stays, with
    what is in it, wherever it goes."""
    world = _nested_world(soft_delete=soft_delete)
    world.records["rec-o"] = record("o", "top")
    connector = ScopedConnector(world, config_service())

    assert await connector.remove_records_outside_folder_scope(_nested_scope(connector, "f", "b", "top")) == ScopeRemoval(
        removed=1,
    )
    assert world.stored() == {"top", "b", "f", "c", "c1", "f1", "g", "g1"}

    removal = await connector.remove_records_found_outside(
        _nested_scope(connector, "z", "top"), [(world.external("c"), Ancestry("c", ("z", "top")))],
    )

    assert removal == ScopeRemoval() and world.stored() == {"top", "b", "f", "c", "c1", "f1", "g", "g1"}


@pytest.mark.parametrize("operator", ["in", "not_in"])
def test_an_item_no_folder_holds_is_outside_the_filter_whatever_its_operator(operator: str) -> None:
    """A SharePoint page: neither In nor Not in names a folder that holds it, so the filter leaves it alone."""
    s = located(scope(operator, "a"))
    page = Ancestry(None, (), True, outside_folders=True)
    assert s.outcome(page) is KEEP
    assert s.outcome(Ancestry(None, (), True)) is (SKIP if operator == "in" else KEEP)
