"""The Box folder and owner filters' values and decisions (``app/connectors/sources/box/scope.py``), without Box."""

from __future__ import annotations

import pytest

from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.core.registry.folder_id_scope import Ancestry, ScopeOutcome
from app.connectors.sources.box.scope import (
    BoxScope,
    box_folder_id,
    combine,
    owner_key,
    owner_view_place,
    value_problems,
)

KEEP, PASS, SKIP, UNKNOWN = ScopeOutcome.KEEP, ScopeOutcome.PASS_THROUGH, ScopeOutcome.SKIP, ScopeOutcome.UNKNOWN


def scope(**values: tuple[str, list[str]]) -> BoxScope:
    return BoxScope.from_filters(FilterCollection.from_dict(
        {key: {"operator": op, "type": "list", "value": items} for key, (op, items) in values.items()},
    ))


def owner(box_id: str, login: str) -> dict:
    return {"type": "user", "id": box_id, "login": login}


@pytest.mark.parametrize(("value", "folder_id"), [
    ("123", "123"),
    (" 123 ", "123"),
    ("https://app.box.com/folder/123", "123"),
    ("https://app.box.com/folder/123/", "123"),
    ("http://app.box.com/folder/123?s=abc", "123"),
    ("app.box.com/folder/123", "123"),
    ("https://acme.app.box.com/folder/123", "123"),
    ("https://app.box.com/s/abcdef/folder/456", "456"),
    ("https://box.com/folder/123", "123"),
])
def test_a_folder_id_or_link_names_the_folder(value: str, folder_id: str) -> None:
    assert box_folder_id(value) == folder_id


@pytest.mark.parametrize("value", [
    "", "0", "https://app.box.com/folder/0", "Finance", "12a", "https://app.box.com/s/abcdef",
    "https://evil.example/folder/123", "https://app.box.com.evil.example/folder/123", "https://app.box.com/file/123",
    "https://app.box.com/folder/abc", None, 123,
    # Digits of other scripts, and a leading zero, name no Box ID: read as one, they would match nothing.
    "\uff11\uff10\uff11", "\u0661\u0660\u0661", "https://app.box.com/folder/\uff11\uff10\uff11", "0101",
    "https://app.box.com/folder/0101",
])
def test_anything_else_names_no_folder(value: object) -> None:
    assert box_folder_id(value) is None


@pytest.mark.parametrize(("value", "key"), [
    ("123", "id:123"), (" 123 ", "id:123"), ("Ann@Acme.test", "login:ann@acme.test"), (" ann@acme.test ", "login:ann@acme.test"),
])
def test_an_owner_id_or_login_is_a_key(value: str, key: str) -> None:
    assert owner_key(value) == key


@pytest.mark.parametrize("value", [
    "", "ann", "ann@", "@acme.test", "a b@acme.test", None, 7, "\uff11\uff12", "\u0661\u0662", "012",
])
def test_anything_else_is_no_owner(value: object) -> None:
    assert owner_key(value) is None


def test_saved_values_are_checked_by_position_never_quoted() -> None:
    problems = value_problems({
        "folder_ids": {"operator": "not_in", "type": "list", "value": ["1", {"id": "Finance", "label": "Finance"}, ""]},
        "owner_ids": {"operator": "in", "type": "list", "value": "secret-person"},
    })

    assert problems == [
        "Folders: entry 2 is not a Box folder ID or a folder link (app.box.com/folder/<ID>).",
        "Owners: entry 1 is not a Box user ID or a login email.",
    ]
    assert not any("Finance" in p or "secret-person" in p for p in problems)


def test_an_object_entry_is_refused_at_save_as_the_sync_cannot_read_it() -> None:
    """The sync loads saved values strictly as strings, so a folder saved as an object would stop every run."""
    problems = value_problems({
        "folder_ids": {"operator": "not_in", "type": "list", "value": ["101", {"id": "123", "label": "Team"}]},
        "owner_ids": {"operator": "in", "type": "list", "value": ["7", {"id": "8"}]},
    })

    assert problems == [
        "Folders: entry 2 is not a Box folder ID or a folder link (app.box.com/folder/<ID>).",
        "Owners: entry 2 is not a Box user ID or a login email.",
    ]


def test_a_value_that_is_not_one_of_its_kind_cannot_be_read() -> None:
    with pytest.raises(FilterSettingsUnavailableError):
        scope(folder_ids=("not_in", ["101", "Finance"]))
    with pytest.raises(FilterSettingsUnavailableError):
        scope(owner_ids=("in", ["ann"]))


def test_no_filter_is_everything_with_an_empty_key() -> None:
    assert BoxScope().is_everything and BoxScope().key() == ""
    assert scope(folder_ids=("not_in", [])).is_everything
    assert scope(folder_ids=("in", ["", " "])).key() == ""


def test_the_key_is_what_the_filters_mean() -> None:
    by_id = scope(folder_ids=("not_in", ["101", "102"]))
    assert scope(folder_ids=("not_in", ["https://app.box.com/folder/102", "101", "101"])).key() == by_id.key()
    assert scope(folder_ids=("not_in", ["101"])).key() != by_id.key()
    assert scope(folder_ids=("not_in", ["101", "102"]), owner_ids=("in", ["7"])).key() != by_id.key()
    assert scope(owner_ids=("in", ["7"])).key() != scope(owner_ids=("not_in", ["7"])).key()
    found = scope(owner_ids=("in", ["7", "8"])).found_owner_keys(["id:7"])
    assert found.key() == scope(owner_ids=("in", ["8", "7"])).key()


def test_include_by_folder_cannot_be_read() -> None:
    """Not available yet: one saved anyway stops the sync, so no In behaviour runs."""
    with pytest.raises(FilterSettingsUnavailableError):
        scope(folder_ids=("in", ["101"]))
    assert value_problems({"folder_ids": {"operator": "in", "type": "list", "value": ["101"]}}) == [
        "Include by folder is not available yet; use the owner filter for company content.",
    ]


def test_an_excluded_folder_leaves_out_itself_and_what_is_under_it() -> None:
    excluded = scope(folder_ids=("not_in", ["101"]))
    ann = owner("7", "ann@acme.test")

    assert excluded.check(ann, Ancestry("101", (), True)).outcome is SKIP
    assert excluded.check(ann, Ancestry(None, ("102", "101"), True)).outcome is SKIP
    assert excluded.check(ann, Ancestry("102", ("103",), True)).outcome is KEEP
    # Not placed: only the item's own ID can settle it.
    assert excluded.check(ann, None).outcome is UNKNOWN
    assert excluded.check_unplaced({"type": "folder", "id": "101", "owned_by": ann}).outcome is SKIP
    assert excluded.check_unplaced({"type": "folder", "id": "105", "owned_by": ann}).outcome is UNKNOWN
    # A file is never matched by its own ID.
    assert excluded.check_unplaced({"type": "file", "id": "101", "owned_by": ann}).outcome is UNKNOWN


def test_owners_found_before_stay_found() -> None:
    chosen = scope(owner_ids=("in", ["7", "nobody@acme.test"]))
    one = chosen.found_owner_keys(["id:7"])
    both = one.locate_owners([owner("9", "nobody@acme.test")])

    assert one.owners.missing == {"login:nobody@acme.test"} and one.held
    assert both.owners.missing == frozenset() and not both.held
    assert both.check(owner("7", "x@acme.test"), Ancestry(None)).outcome is KEEP


def test_the_folder_filter_is_never_held() -> None:
    """Not in needs nothing found: what it leaves out is removable at once, and it holds nothing back."""
    excluded = scope(folder_ids=("not_in", ["101"]))

    assert not excluded.held
    assert excluded.check(owner("7", "a@acme.test"), Ancestry(None, ("101",), True)).removable is True


def test_owners_by_id_or_login_under_not_in_and_in() -> None:
    ann, bob = owner("7", "Ann@acme.test"), owner("8", "bob@acme.test")
    by_login = scope(owner_ids=("not_in", ["ANN@acme.test"]))
    by_id = scope(owner_ids=("not_in", ["7"]))
    for left_out in (by_login, by_id):
        assert left_out.check(ann, None).outcome is SKIP and left_out.check(ann, None).removable
        assert left_out.check(bob, Ancestry(None)).outcome is KEEP
    company = scope(owner_ids=("in", ["7"]))
    assert company.check(ann, Ancestry(None)).outcome is KEEP
    assert company.check(bob, Ancestry(None)).outcome is SKIP
    # Box named no owner: not known, whatever the operator.
    assert by_id.check(None, Ancestry(None)).outcome is UNKNOWN
    assert company.check(None, Ancestry(None)).outcome is UNKNOWN


def test_an_owner_named_under_in_is_found_in_the_user_list_before_anything_is_removed() -> None:
    company = scope(owner_ids=("in", ["7", "bob@acme.test", "nobody@acme.test"]))
    bob = owner("8", "bob@acme.test")
    assert company.held and company.check(owner("9", "x@acme.test"), Ancestry(None)).removable is False

    found = company.locate_owners([{"id": "7", "login": "ann@acme.test"}, bob])

    assert found.owners.missing == {"login:nobody@acme.test"} and found.held
    assert found.locate_owners([owner("10", "nobody@acme.test")]).held is False
    # A file outside the folder filter is removable by it even while the owner filter waits for an owner.
    both = BoxScope(scope(folder_ids=("not_in", ["101"])).folders, found.owners)
    assert both.check(bob, Ancestry(None, ("101",), True)).removable is True


def test_both_filters_must_keep_an_item() -> None:
    assert combine(KEEP, SKIP) is SKIP and combine(UNKNOWN, SKIP) is SKIP
    assert combine(KEEP, UNKNOWN) is UNKNOWN and combine(PASS, KEEP) is PASS and combine(KEEP, KEEP) is KEEP
    both = scope(folder_ids=("not_in", ["101"]), owner_ids=("not_in", ["8"]))
    assert both.check(owner("8", "b@acme.test"), Ancestry(None, (), True)).outcome is SKIP
    assert both.check(owner("7", "a@acme.test"), Ancestry(None, ("101",), True)).outcome is SKIP
    assert both.check(owner("7", "a@acme.test"), Ancestry(None, ("102",), True)).outcome is KEEP


def test_the_owners_path_places_an_item() -> None:
    entry = {"type": "folder", "id": "103", "path_collection": {"entries": [{"id": "0"}, {"id": "101"}, {"id": "102"}]}}

    assert owner_view_place(entry) == Ancestry("103", ("102", "101"), True)
    assert owner_view_place({"type": "file", "id": "9", "path_collection": {"entries": []}}) == Ancestry(None, (), True)
