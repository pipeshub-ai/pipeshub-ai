"""``person_identity.label_for`` / ``labels_for`` and ``HIDE_EMAIL`` (docs/record-query.md, "Person labels")."""
from __future__ import annotations

import time

import pytest

from app.modules.retrieval.people_filter import _named_users
from app.modules.retrieval.people_lookup import _entry
from app.modules.retrieval.person_identity import (
    NOT_A_MEMBER,
    Viewer,
    group_people,
    is_address,
    label_for,
    labels_for,
    name_of,
    person_from_nodes,
)
from app.modules.retrieval.record_query.evaluate import groups
from app.modules.retrieval.record_query.model import RecordQuery
from app.utils.hide_email import emails_hidden

SHOWN, HIDDEN = Viewer(shows_member_email=True), Viewer(shows_member_email=False)


def _member(node_id: str, name: str, email: str) -> dict:
    return {"id": node_id, "collection": "users", "name": name, "email": email}


def _outsider(node_id: str, name: str, email: str = "") -> dict:
    return {"id": node_id, "collection": "person", "name": name, "email": email}


@pytest.mark.parametrize(("value", "hidden"), [
    ("true", True), (None, False), ("", False), ("false", False), ("TRUE", False), ("1", False), (" true", False),
])
def test_hide_email_is_read_as_node_reads_it(monkeypatch: pytest.MonkeyPatch, value: str | None, hidden: bool) -> None:
    # Node hides an email only for the exact value "true" (user_management/utils/hide-email.ts).
    if value is None:
        monkeypatch.delenv("HIDE_EMAIL", raising=False)
    else:
        monkeypatch.setenv("HIDE_EMAIL", value)
    assert emails_hidden() is hidden
    assert Viewer.of_install().shows_member_email is not hidden


class TestLabelFor:
    def test_a_member_is_named_with_their_email_only_while_emails_are_shown(self) -> None:
        ravi = person_from_nodes([_member("u-r", "Ravi", "ravi@x.io")])
        assert label_for(ravi, SHOWN) == "Ravi (ravi@x.io)"
        assert label_for(ravi, HIDDEN) == "Ravi"

    def test_a_non_member_never_gets_an_email(self) -> None:
        casey = person_from_nodes([_outsider("p-1", "Casey", "casey@customer.example")])
        assert label_for(casey, SHOWN) == f"Casey ({NOT_A_MEMBER})"
        assert label_for(casey, HIDDEN) == f"Casey ({NOT_A_MEMBER})"

    @pytest.mark.parametrize("cut", ["", "\n", "\t", "\x85", "\u2028", "\u202e"])
    def test_a_non_members_address_is_no_name_also_when_something_unseen_stands_in_it(self, cut: str) -> None:
        casey = person_from_nodes([_outsider("p-1", f"casey@{cut}customer.example")])
        assert label_for(casey, SHOWN) == f"unnamed ({NOT_A_MEMBER})"

    def test_nodes_without_a_collection_get_no_email(self) -> None:
        (bare,) = group_people([{"id": "x", "name": "Bare", "email": "bare@x.io"}])
        assert "@" not in label_for(bare, SHOWN)

    def test_a_member_without_a_name_is_their_email_only_while_shown(self) -> None:
        stub = person_from_nodes([_member("u-s", "", "stub@x.io")])
        assert label_for(stub, SHOWN) == "stub@x.io"
        assert "@" not in label_for(stub, HIDDEN)

    def test_a_member_and_a_person_of_one_email_are_named_as_the_member(self) -> None:
        both = person_from_nodes([_outsider("a-p", "Rav S", "ravi@x.io"), _member("z-u", "Ravi Shankar", "ravi@x.io")])
        assert both.member and label_for(both, SHOWN) == "Ravi Shankar (ravi@x.io)"

    def test_the_install_setting_reaches_person_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ravi = person_from_nodes([_member("u-r", "Ravi", "ravi@x.io")])
        monkeypatch.setenv("HIDE_EMAIL", "true")
        assert ravi.label == "Ravi"


class TestNamesakes:
    def test_namesakes_are_told_apart_by_the_apps_of_their_shown_records(self) -> None:
        a, b = (person_from_nodes([_outsider("p-a", "Alex", "a@one.example")]),
                person_from_nodes([_outsider("p-b", "Alex", "b@two.example")]))
        labels = labels_for([a, b], SHOWN, apps={a.key: ["Jira"], b.key: ["Slack", "Jira"]})
        assert labels == [f"Alex ({NOT_A_MEMBER}, in Jira)", f"Alex ({NOT_A_MEMBER}, in Jira, Slack)"]

    def test_namesakes_still_equal_get_their_id_never_an_email(self) -> None:
        a, b = person_from_nodes([_member("u-a", "Alex", "a@x.io")]), person_from_nodes([_member("u-b", "Alex", "b@x.io")])
        labels = labels_for([a, b], HIDDEN, apps={a.key: ["Jira"], b.key: ["Jira"]})
        assert labels == ["Alex (in Jira, id u-a)", "Alex (in Jira, id u-b)"]
        assert not any("@" in label for label in labels)

    def test_people_with_different_labels_get_nothing_added(self) -> None:
        a, b = person_from_nodes([_member("u-a", "Alex", "a@x.io")]), person_from_nodes([_member("u-b", "Sam", "b@x.io")])
        assert labels_for([a, b], HIDDEN, apps={a.key: ["Jira"]}) == ["Alex", "Sam"]

    def test_without_handles_namesakes_stay_equal(self) -> None:
        a, b = person_from_nodes([_member("u-a", "Alex", "a@x.io")]), person_from_nodes([_member("u-b", "Alex", "b@x.io")])
        assert labels_for([a, b], HIDDEN, handles=False) == ["Alex", "Alex"]


def _ticket(key: str, connector: str, people: list[dict]) -> dict:
    return {"_key": key, "recordName": key, "recordType": "TICKET", "connectorId": connector, "createdAt": 1,
            "updatedAt": 1, "ticket": {"status": "OPEN"}, "people": people, "organizations": [], "links": []}


# An address as sources, directories and people write it, and what nobody would call one.
SPELLED = [
    "zoe@\u200acorp-rv.example", "zoe@\u2009corp-rv.example", "zoe@\u202fcorp-rv.example", "zoe@\u00a0corp-rv.example",
    "zoe@\u3000corp-rv.example", "zoe @ corp-rv.example", "zoe@corp-rv. example", "zoe@corprv", "zoe\uff20corp-rv.example",
    "zoe\ufe6bcorp-rv.example", "zoe@corp-rv\u3002example", "zoe@corp-rv\uff0eexample", "zoe @ corp-rv\u3002example", "zoe@<corp-rv.example>", "zoe%40corp-rv.example",
    "zoe&#64;corp-rv.example", "zoe (at) corp-rv [dot] example", "zoe@\u200bcorprv", "zoe\u200a@corprv", "zoe\u3164@corp-rv.example",
    "Zoe <zoe@corprv>", "MAILTO:ZOE@CORP-RV.EXAMPLE", "Zoe @ home (zoe@corp-rv.example)",
    # Taken for one, as there is no telling.
    "M@tt", "Dana @ Acme.io", "Dana @ Acme Inc. Berlin", "Zoe (@zoe.b)",
]
NAMES = ["Zoe", "Zoe at Corp", "zoe at corp-rv.example", "Dana @ Acme", "Dana @ Acme Inc.", "Support @Acme", "Zoe (@zoe)", "@zoe", "(@zoe.b)", "AT&T",
         "100% Ada", "L@", "J. R. Smith", "山田 太郎", "\u0627\u0644\u0641"]


class TestAnAddressForAName:
    @pytest.mark.parametrize("name", SPELLED, ids=ascii)
    def test_of_a_non_member_it_is_shown_in_no_spelling(self, name: str) -> None:
        zoe = person_from_nodes([_outsider("p-1", name)])
        assert (label_for(zoe, SHOWN), name_of(zoe, SHOWN)) == (f"unnamed ({NOT_A_MEMBER})", "")

    @pytest.mark.parametrize("name", NAMES, ids=ascii)
    def test_a_name_stays(self, name: str) -> None:
        zoe = person_from_nodes([_outsider("p-1", name, "someone@else.example")])
        assert (label_for(zoe, SHOWN), name_of(zoe, SHOWN)) == (f"{name} ({NOT_A_MEMBER})", name)

    @pytest.mark.parametrize(("name", "email"), [
        ("zoe at corp-rv.example", "Zoe@corp-rv.example"), ("Zoe AT corp-rv DOT example", "zoe@corp-rv.example"),
        ("Zoe, corp-rv.example", "zoe@corp-rv.example"), ("zoe @corprv", "zoe@corprv"), ("Zo\u200be at corp-rv.example", "zoe@corp-rv.example"),
        ("Zo\u3164e at corp-rv.example", "zoe@corp-rv.example"), ("Zo\u0336e at corp-rv.example", "zoe@corp-rv.example"),
    ])
    def test_their_own_address_is_found_however_it_is_spelled(self, name: str, email: str) -> None:
        zoe = _outsider("p-1", name, email)
        assert name_of(person_from_nodes([zoe]), SHOWN) == ""
        assert _entry([{**zoe, "fullName": name}], set()) is None

    @pytest.mark.parametrize(("name", "email"), [
        ("Zoe", "zoe@corp-rv.example"), ("Zoe Corp", "zoe@corp"), ("Zoe of Corp", "zoe@corp.example"), ("Ada", "ada"), ("Ada", "@ada"),
        ("Example", "at@example.example"),
    ])
    def test_a_name_that_only_looks_like_their_address_stays(self, name: str, email: str) -> None:
        assert name_of(person_from_nodes([_outsider("p-1", name, email)]), SHOWN) == name

    @pytest.mark.parametrize("name", ["zoe@corp-rv.example", "Zoe <zoe@corprv>", "zoe at corp-rv.example"])
    def test_a_member_is_called_by_it_only_while_emails_are_shown(self, name: str) -> None:
        zoe = person_from_nodes([_member("u-1", name, "zoe@corp-rv.example")])
        assert (label_for(zoe, SHOWN), name_of(zoe, SHOWN)) == (f"{name} (zoe@corp-rv.example)", name)
        assert (label_for(zoe, HIDDEN), name_of(zoe, HIDDEN)) == ("unnamed", "")

    def test_two_members_without_a_name_to_show_are_told_apart_by_their_id(self) -> None:
        both = [person_from_nodes([_member(f"u-{i}", f"{i}@corp-rv.example", f"{i}@corp-rv.example")]) for i in "ab"]
        assert labels_for(both, HIDDEN) == ["unnamed (id u-a)", "unnamed (id u-b)"]

    def test_a_long_name_is_judged_at_once(self) -> None:
        for name in ("@" * 200_000, "a@ " * 70_000, "(" * 200_000, "a " * 100_000, "%40" * 70_000, " (at" * 50_000):
            began = time.perf_counter()
            is_address(name, "zoe@corp-rv.example")
            assert time.perf_counter() - began < 2


def _assigned(node: dict) -> dict:
    return {"role": "ASSIGNED_TO", **node}


class TestGroupLabels:
    query = RecordQuery.model_validate({"group_by": {"person_role": "assignee"}})

    def test_namesake_groups_name_the_app_of_their_own_rows(self) -> None:
        rows = [_ticket("a", "jira-1", [_assigned(_outsider("p-a", "Alex", "a@one.example"))]),
                _ticket("b", "slack-1", [_assigned(_outsider("p-b", "Alex", "b@two.example"))])]
        out = groups(self.query, rows, app_names={"jira-1": "Jira", "slack-1": "Slack"}, viewer=SHOWN)
        assert sorted(g.label for g in out) == [f"Alex ({NOT_A_MEMBER}, in Jira)", f"Alex ({NOT_A_MEMBER}, in Slack)"]

    def test_an_app_the_reader_may_not_name_is_not_used(self) -> None:
        rows = [_ticket("a", "jira-1", [_assigned(_outsider("p-a", "Alex"))]),
                _ticket("b", "hidden-1", [_assigned(_outsider("p-b", "Alex"))])]
        out = groups(self.query, rows, app_names={"jira-1": "Jira"}, viewer=SHOWN)
        # The other group's app is not one the reader may name: told apart without it.
        assert sorted(g.label for g in out) == [f"Alex ({NOT_A_MEMBER})", f"Alex ({NOT_A_MEMBER}, in Jira)"]
        assert not any("hidden" in g.label.casefold() for g in out)

    def test_the_id_a_label_shows_is_one_the_person_condition_takes_back(self) -> None:
        rows = [_ticket("a", "jira-1", [_assigned(_member("u-a", "Alex", "a@x.io"))]),
                _ticket("b", "jira-1", [_assigned(_member("u-b", "Alex", "b@x.io"))])]
        out = groups(self.query, rows, app_names={"jira-1": "Jira"}, viewer=HIDDEN)
        handles = sorted(g.label.rsplit("id ", 1)[1].rstrip(")") for g in out)
        assert handles == ["u-a", "u-b"] and sorted(g.key for g in out) == handles
        RecordQuery.model_validate({"where": [{"person": {"role": "assignee", "ids": [handles[0]]}}]})


class TestNameRulesWithEmailsHidden:
    rows = [{"id": "u-1", "collection": "users", "fullName": "Dana Fox", "email": "zed@x.io"}]

    def test_shown_an_email_and_its_local_part_match(self) -> None:
        assert _named_users(self.rows, "zed@x.io") == self.rows
        assert _named_users(self.rows, "zed") == self.rows

    def test_hidden_neither_matches_but_the_name_still_does(self) -> None:
        assert _named_users(self.rows, "zed@x.io", match_email=False) == []
        assert _named_users(self.rows, "zed", match_email=False) == []
        assert _named_users(self.rows, "dana", match_email=False) == self.rows


@pytest.mark.parametrize("name", ["", "zed@else.com", "Zed <zed@else.com>"])
def test_a_non_member_without_a_name_is_not_labelled_or_suggested_by_address(name: str) -> None:
    node = {"id": "p1", "collection": "person", "name": name, "fullName": name, "email": "zed@else.com"}
    assert "@" not in person_from_nodes([node]).label
    assert _entry([node], set()) is None


def test_a_member_without_a_name_is_still_suggested_by_address() -> None:
    node = {"id": "u1", "collection": "users", "fullName": "", "email": "bob@x.io"}
    assert _entry([node], set())["name"] == "bob@x.io"
