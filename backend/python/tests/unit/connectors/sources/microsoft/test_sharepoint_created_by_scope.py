"""The SharePoint Created by filter's rules (``created_by_scope``), over Graph's own driveItem models."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from msgraph.generated.models.drive_item import DriveItem
from msgraph.generated.models.file import File
from msgraph.generated.models.folder import Folder
from msgraph.generated.models.identity import Identity
from msgraph.generated.models.identity_set import IdentitySet
from msgraph.generated.models.root import Root

from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.core.registry.folder_id_scope import ScopeOutcome
from app.connectors.sources.microsoft.sharepoint_online.created_by_scope import (
    CreatedByScope,
    creator_keys,
    creator_value,
    entry_positions,
    value_problems,
)

ANA = "11111111-aaaa-4aaa-8aaa-111111111111"
BOB = "22222222-bbbb-4bbb-8bbb-222222222222"
CAROL = "33333333-cccc-4ccc-8ccc-333333333333"
ANA_UPN = "ana.lopez@contoso.onmicrosoft.com"
# As the store keeps them: the mail, or the sign-in name when there is no mail.
USERS = [SimpleNamespace(source_user_id=ANA, email="ana@contoso.com"),
         SimpleNamespace(source_user_id=BOB, email="bob@contoso.com")]
PRINCIPAL_NAMES = {ANA: ANA_UPN, BOB: "bob@contoso.com"}


def user(user_id: str | None = None, email: str | None = None, name: str = "Someone") -> IdentitySet:
    return IdentitySet(user=Identity(id=user_id, display_name=name, additional_data={"email": email} if email else {}))


def item(created_by: IdentitySet | None, *, kind: str = "file") -> DriveItem:
    return DriveItem(
        id="i1", created_by=created_by,
        file=File() if kind == "file" else None,
        folder=Folder(child_count=1) if kind == "folder" else None,
        root=Root() if kind == "root" else None,
    )


def scope(*values: str, operator: str = "in") -> CreatedByScope:
    return CreatedByScope.from_filters(FilterCollection.from_dict(
        {"created_by": {"operator": operator, "type": "list", "value": list(values)}}
    ))


class TestValues:
    @pytest.mark.parametrize(("value", "key"), [
        (ANA, f"id:{ANA}"), (ANA.upper(), f"id:{ANA}"), (f"  {ANA} ", f"id:{ANA}"),
        ("Ana@Contoso.com", "email:ana@contoso.com"),
        ("Ana.Lopez@contoso.onmicrosoft.com", f"email:{ANA_UPN}"),
        ("guest_fabrikam.com#EXT#@contoso.onmicrosoft.com", "email:guest_fabrikam.com#ext#@contoso.onmicrosoft.com"),
        ("o'brien+x@sub.contoso.com", "email:o'brien+x@sub.contoso.com"),
    ])
    def test_a_user_id_a_sign_in_name_or_an_email_is_a_value(self, value: str, key: str) -> None:
        assert creator_value(value) == key

    @pytest.mark.parametrize("value", ["Ana", "ana@", "1234", "https://contoso.sharepoint.com/u/ana", "", 7, None])
    def test_anything_else_is_not(self, value: object) -> None:
        assert creator_value(value) is None

    @pytest.mark.parametrize("value", [
        "mailto:ana@contoso.com", "<ana@contoso.com>", "ana@contoso.com;", "ana@contoso.com,bob@contoso.com",
        '"ana"@contoso.com', "Ana <ana@contoso.com>", "ana@contoso", "ana@@contoso.com", "ana @contoso.com",
        "ana@-.com", "ana@-contoso.com", "ana@contoso-.com", "ana@contoso.-com",
    ])
    def test_a_value_no_user_can_have_is_refused_at_save(self, value: str) -> None:
        """No directory address carries a scheme, brackets, quotes or a separator: such a value never matches, so
        under Not in it would leave out nothing."""
        assert creator_value(value) is None
        assert value_problems({"created_by": {"operator": "not_in", "value": [value]}})

    def test_a_saved_value_that_is_not_one_stops_the_read(self) -> None:
        with pytest.raises(FilterSettingsUnavailableError):
            scope(ANA, "Bob Smith")

    def test_problems_name_the_entry_by_position_never_its_value(self) -> None:
        problems = value_problems({"created_by": {"value": ["ana@contoso.com", "", "bob smith"]}})
        assert problems == ["Created by: entry 3 is not an Entra user object ID, a sign-in name or an email."]
        assert value_problems({}) == []


class TestCreators:
    def test_a_user_is_matched_on_the_object_id_when_graph_gives_one(self) -> None:
        assert creator_keys(user(ANA.upper(), "Ana@Contoso.com")) == (f"id:{ANA}",)

    def test_on_the_email_only_when_graph_gives_no_object_id(self) -> None:
        assert creator_keys(user(None, "Ana@Contoso.com")) == ("email:ana@contoso.com",)
        assert creator_keys(user("i:0#.f|membership|ana", "ana@contoso.com")) == ("email:ana@contoso.com",)

    def test_an_app_a_device_the_system_account_or_no_creator_is_no_one(self) -> None:
        assert creator_keys(IdentitySet(application=Identity(id="app-1", display_name="Flow"))) == ()
        assert creator_keys(IdentitySet(device=Identity(id="dev-1"))) == ()
        assert creator_keys(user(name="System Account")) == ()
        assert creator_keys(user(name="SharePoint App")) == ()
        assert creator_keys(None) == ()
        assert creator_keys(IdentitySet()) == ()


class TestOutcome:
    @pytest.mark.parametrize(("operator", "creator", "outcome"), [
        ("in", user(ANA, "ana@contoso.com"), ScopeOutcome.KEEP),
        ("in", user(BOB, "bob@contoso.com"), ScopeOutcome.SKIP),
        ("in", IdentitySet(application=Identity(id="app-1")), ScopeOutcome.SKIP),
        ("in", user(name="System Account"), ScopeOutcome.SKIP),
        ("in", IdentitySet(device=Identity(id="dev-1")), ScopeOutcome.SKIP),
        ("in", None, ScopeOutcome.SKIP),
        ("not_in", user(ANA, "ana@contoso.com"), ScopeOutcome.SKIP),
        ("not_in", user(BOB, "bob@contoso.com"), ScopeOutcome.KEEP),
        ("not_in", IdentitySet(application=Identity(id="app-1")), ScopeOutcome.KEEP),
        ("not_in", user(name="System Account"), ScopeOutcome.KEEP),
        # D-5: a file whose creator is no user is by nobody the filter excludes.
        ("not_in", IdentitySet(device=Identity(id="dev-1")), ScopeOutcome.KEEP),
        ("not_in", IdentitySet(), ScopeOutcome.KEEP),
        ("not_in", None, ScopeOutcome.KEEP),
    ])
    def test_a_file(self, operator: str, creator: IdentitySet | None, outcome: ScopeOutcome) -> None:
        assert scope(ANA, operator=operator).located(USERS).outcome(item(creator)) is outcome

    @pytest.mark.parametrize("kind", ["folder", "root"])
    @pytest.mark.parametrize("operator", ["in", "not_in"])
    def test_folders_and_the_root_are_always_kept(self, kind: str, operator: str) -> None:
        assert scope(ANA, operator=operator).located(USERS).outcome(item(user(BOB), kind=kind)) is ScopeOutcome.KEEP

    def test_no_filter_keeps_everything(self) -> None:
        assert CreatedByScope().outcome(item(None)) is ScopeOutcome.KEEP

    @pytest.mark.parametrize("operator", ["in", "not_in"])
    def test_an_email_typed_matches_a_file_that_names_the_user_by_id_only(self, operator: str) -> None:
        located = scope("ANA@contoso.com", operator=operator).located(USERS)
        by_id = item(user(ANA))
        assert located.outcome(by_id) is (ScopeOutcome.KEEP if operator == "in" else ScopeOutcome.SKIP)


class TestResolution:
    """A value names the person whether the admin typed the object ID, the sign-in name or the mail."""

    @pytest.mark.parametrize("value", [ANA, ANA.upper(), "ana@contoso.com", ANA_UPN, ANA_UPN.upper()])
    @pytest.mark.parametrize("operator", ["in", "not_in"])
    def test_each_of_a_users_keys_names_them(self, value: str, operator: str) -> None:
        located = scope(value, operator=operator).located(USERS, PRINCIPAL_NAMES)
        want = ScopeOutcome.KEEP if operator == "in" else ScopeOutcome.SKIP
        assert not located.held and located.unmatched == frozenset()
        for creator in (user(ANA, "ana@contoso.com"), user(ANA), user(ANA, ANA_UPN), user(None, ANA_UPN),
                        user(None, "ana@contoso.com")):
            assert located.outcome(item(creator)) is want

    def test_a_file_by_another_user_is_not_matched_by_the_email_it_carries(self) -> None:
        """The object ID decides: a creator with another ID is someone else whatever email Graph adds."""
        located = scope("ana@contoso.com", operator="not_in").located(USERS, PRINCIPAL_NAMES)
        assert located.outcome(item(user(BOB, "ana@contoso.com"))) is ScopeOutcome.KEEP

    def test_without_the_sign_in_names_a_typed_sign_in_name_names_nobody(self) -> None:
        located = scope(ANA_UPN, operator="not_in").located(USERS)
        assert located.unmatched == frozenset({f"email:{ANA_UPN}"})
        assert located.outcome(item(user(ANA))) is ScopeOutcome.KEEP


class TestHeld:
    def test_an_in_value_no_listed_user_has_holds_the_filter(self) -> None:
        located = scope(ANA, "carol@contoso.com").located(USERS)
        assert located.held and located.missing == frozenset({"email:carol@contoso.com"})

    def test_every_value_found_does_not_hold(self) -> None:
        assert not scope(ANA, "bob@contoso.com").located(USERS).held

    def test_before_the_users_are_read_an_in_filter_holds(self) -> None:
        assert scope(ANA).held

    def test_not_in_never_holds_but_names_what_matched_nobody(self) -> None:
        located = scope("carol@contoso.com", BOB, operator="not_in").located(USERS)
        assert not located.held
        assert located.unmatched == frozenset({"email:carol@contoso.com"})

    def test_an_unlisted_guest_under_in_holds(self) -> None:
        assert scope("guest@fabrikam.com").located(USERS, PRINCIPAL_NAMES).held

    def test_entries_are_numbered_as_the_save_check_numbers_them(self) -> None:
        entries = [ANA, " ", "Carol@contoso.com", "", "dave@contoso.com"]
        assert entry_positions(entries, {"email:carol@contoso.com", "email:dave@contoso.com"}) == [3, 5]


class TestKey:
    def test_the_key_ignores_order_repetition_and_case(self) -> None:
        assert scope(ANA, "ana@contoso.com").key() == scope("Ana@Contoso.com", ANA.upper(), ANA).key()
        assert (scope(ANA, "ana@contoso.com").located(USERS).key()
                == scope("Ana@Contoso.com", ANA.upper(), ANA).located(USERS).key())

    def test_what_the_values_resolve_to_changes_it(self) -> None:
        """A user listed after the filter was applied changes what it leaves out: the next run must list again."""
        alone = scope("ana@contoso.com", operator="not_in").located(USERS[1:])
        listed = scope("ana@contoso.com", operator="not_in").located(USERS)
        assert alone.key() != listed.key()
        assert listed.key() == scope("ana@contoso.com", operator="not_in").located(list(reversed(USERS))).key()

    def test_the_operator_and_the_values_change_it(self) -> None:
        assert scope(ANA).key() != scope(ANA, operator="not_in").key()
        assert scope(ANA).key() != scope(BOB).key()

    def test_no_filter_is_the_empty_key(self) -> None:
        assert CreatedByScope().key() == ""
        assert scope().key() == ""


class TestApplied:
    """The reindex decides as the sync that wrote the mark did, from the resolution the mark holds."""

    def test_the_mark_gives_back_the_resolution_it_was_written_with(self) -> None:
        located = scope(ANA_UPN, operator="not_in").located(USERS, PRINCIPAL_NAMES)
        again = scope(ANA_UPN, operator="not_in").as_applied(located.key())
        assert again == located
        assert again.outcome(item(user(ANA))) is ScopeOutcome.SKIP

    @pytest.mark.parametrize("applied", [None, "", "not json", "[]", '{"created_by": 1}',
                                         '{"created_by": {"exclude": true, "values": []}, "resolved": {}}'])
    def test_no_mark_or_another_filters_mark_gives_nothing(self, applied: str | None) -> None:
        assert scope(ANA, operator="not_in").as_applied(applied) is None

    def test_a_mark_of_another_operator_or_value_gives_nothing(self) -> None:
        mark = scope(ANA).located(USERS).key()
        assert scope(ANA, operator="not_in").as_applied(mark) is None
        assert scope(BOB).as_applied(mark) is None

    def test_under_in_a_value_whose_user_is_no_longer_stored_holds(self) -> None:
        with_carol = [*USERS, SimpleNamespace(source_user_id=CAROL, email="carol@contoso.com")]
        applied = scope(ANA, "carol@contoso.com").as_applied(scope(ANA, "carol@contoso.com").located(with_carol).key())
        assert applied is not None and applied.found_among(with_carol)
        assert not applied.found_among(USERS)

    def test_a_sign_in_name_is_found_by_the_object_id_it_resolved_to(self) -> None:
        applied = scope(ANA_UPN).as_applied(scope(ANA_UPN).located(USERS, PRINCIPAL_NAMES).key())
        assert applied is not None and applied.found_among(USERS)

    def test_not_in_is_always_found(self) -> None:
        applied = scope("carol@contoso.com", operator="not_in")
        assert applied.as_applied(applied.located(USERS).key()).found_among([])


class TestKeptResolution:
    """A value keeps every user it resolved to under the same filter; later runs only add to it."""

    def test_a_value_the_listing_no_longer_resolves_keeps_what_it_named(self) -> None:
        before = scope(ANA_UPN, operator="not_in").located(USERS, PRINCIPAL_NAMES)
        now = scope(ANA_UPN, operator="not_in").located(USERS, {})
        assert now.unmatched == {"email:" + ANA_UPN}
        kept = now.kept_with(now.as_applied(before.key()))
        assert kept == before
        assert kept.outcome(item(user(ANA))) is ScopeOutcome.SKIP
        assert not kept.unmatched

    def test_new_keys_are_added(self) -> None:
        before = scope(ANA_UPN).located([], PRINCIPAL_NAMES)
        now = scope(ANA_UPN).located(USERS, PRINCIPAL_NAMES)
        assert now.kept_with(before) == now

    def test_keys_found_since_are_added_to_what_was_kept(self) -> None:
        """The value first resolved without the sign-in name (a listing that did not give it); now with it."""
        before = scope("ana@contoso.com", operator="not_in").located(USERS)
        now = scope("ana@contoso.com", operator="not_in").located(USERS, PRINCIPAL_NAMES)
        assert dict(now.kept_with(before).resolved)["email:ana@contoso.com"] == (
            "email:ana.lopez@contoso.onmicrosoft.com", "email:ana@contoso.com", f"id:{ANA}",
        )

    def test_nothing_kept_or_not_located_adds_nothing(self) -> None:
        now = scope(ANA).located(USERS)
        assert now.kept_with(None) == now
        assert now.kept_with(scope(ANA)) == now
        assert scope(ANA).kept_with(now) == scope(ANA)

    def test_a_mark_whose_values_differ_from_the_filters_gives_nothing(self) -> None:
        """The mark names the same filter but resolves another set of values: it is not this filter's."""
        state = json.loads(scope(ANA).located(USERS).key())
        assert scope(ANA).as_applied(json.dumps(state)) is not None
        for resolved in ({**state["resolved"], f"id:{BOB}": []}, {}):
            assert scope(ANA).as_applied(json.dumps({**state, "resolved": resolved})) is None


class TestSystemAccount:
    @pytest.mark.parametrize("carries", [{"user_id": ANA}, {"email": "ana@contoso.com"}])
    def test_the_system_account_is_nobody_whatever_it_carries(self, carries: dict[str, str]) -> None:
        system = user(name="System Account", **carries)
        assert creator_keys(system) == ()
        assert scope(ANA, "ana@contoso.com", operator="not_in").located(USERS).outcome(item(system)) is ScopeOutcome.KEEP


class TestPickedEntries:
    """The form saves a person picked from the list as {id, label}; the id is what is checked and matched."""

    OBJECT_ID = "5f0b2c1e-9a3d-4e7f-8b6a-1c2d3e4f5a6b"

    def test_a_picked_person_passes_the_save_check(self) -> None:
        values = {"created_by": {"operator": "in", "type": "list", "value": [{"id": self.OBJECT_ID, "label": "Ann"}]}}
        assert value_problems(values) == []

    def test_a_picked_entry_with_a_bad_id_is_refused_by_position(self) -> None:
        values = {"created_by": {"operator": "in", "type": "list", "value": ["ann@acme.test", {"id": "nope", "label": "x"}]}}
        assert value_problems(values) == ["Created by: entry 2 is not an Entra user object ID, a sign-in name or an email."]

    def test_a_picked_person_is_matched_by_its_id(self) -> None:
        filters = FilterCollection.from_dict(
            {"created_by": {"operator": "in", "type": "list", "value": [{"id": self.OBJECT_ID, "label": "Ann"}]}}
        )
        assert CreatedByScope.from_filters(filters).chosen == frozenset({f"id:{self.OBJECT_ID}"})

    def test_the_created_by_field_is_a_picker(self) -> None:
        from app.connectors.core.registry.filters import OptionSourceType
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            SharePointConnector,
        )

        filters = SharePointConnector._connector_metadata["config"]["filters"]
        fields = [
            f for section in filters.values() if isinstance(section, dict)
            for f in section.get("schema", {}).get("fields", []) if f.get("name") == "created_by"
        ]
        assert len(fields) == 1
        assert fields[0]["optionSourceType"] == OptionSourceType.DYNAMIC.value
