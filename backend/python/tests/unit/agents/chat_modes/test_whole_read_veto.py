"""A request that states an identifier (a year, a quarter, a dotted version, a code of one series such as "v3" or
"FY27") is not about a retrieved title that holds a different one of that class and none of the request's own: such a
title is never read whole for it, and when no title left holds the identifier, nothing is.

The differential grid at the end runs the decision without the veto (`_ranked_decision`, the rule as it was) and with
it over title sets and requests, and checks that it changes nothing else. ``python -m
tests.unit.agents.chat_modes.test_whole_read_veto`` (from ``backend/python``) prints every changed decision."""

from __future__ import annotations

import itertools

import pytest

from app.agents.chat_modes.setup import (
    WHOLE_READ_REASONS,
    _whole_read_decision,
    _whole_read_target,
)

FILE = "Summarize Q3-2024-Board-Pack.pdf"
SPOKEN = ["Summarize the Q3 2024 board pack", "Summarize the third quarter 2024 board pack"]
Q3_23, Q4_24, Q3_24 = "Q3-2023-Board-Pack.pdf", "Q4-2024-Board-Pack.pdf", "Q3-2024-Board-Pack.pdf"


def _order(spec: str) -> list[str]:
    """"6A3B1C" -> six a, three b, one c, in that order."""
    out: list[str] = []
    number = ""
    for ch in spec:
        if ch.isdigit():
            number += ch
        else:
            out += [ch.lower()] * int(number or 1)
            number = ""
    return out


@pytest.mark.parametrize("request_text", [FILE, *SPOKEN])
def test_a_sibling_of_another_year_is_not_read_for_a_file_that_was_not_retrieved(request_text: str) -> None:
    # The asked file is absent; its sibling shares the quarter and every word but the year.
    target, reason = _whole_read_decision(request_text, _order("6A2B"), {"a": Q3_23, "b": "HR Policy"})
    assert (target, reason) == (None, "named_absent")


@pytest.mark.parametrize("request_text", [FILE, *SPOKEN])
def test_the_asked_file_is_read_beside_siblings_that_share_some_of_its_identifiers(request_text: str) -> None:
    # Every word of the asked title is shared with a sibling, and another quarter holds most passages.
    titles = {"a": Q4_24, "b": Q3_23, "c": Q3_24}
    assert _whole_read_target(request_text, _order("5A2B1C"), titles) == "c"


@pytest.mark.parametrize("request_text", [FILE, *SPOKEN])
def test_siblings_that_each_contradict_the_request_are_not_read(request_text: str) -> None:
    # The quarter alone used to move the read to the off-ranking sibling of another year.
    target, reason = _whole_read_decision(request_text, _order("3A3B"), {"a": Q4_24, "b": Q3_23})
    assert (target, reason) == (None, "named_absent")


@pytest.mark.parametrize(("request_text", "titles", "order", "expected"), [
    # A code of one series: v2 and v3 are one series, so "v3" is not about "v2".
    ("Summarize the v3 API spec", {"a": "API Spec v2", "b": "Onboarding Guide"}, "6A2B", None),
    ("Summarize the v3 API spec", {"a": "API Spec v2", "b": "API Spec v3"}, "6A2B", "b"),
    ("Summarize the FY27 budget", {"a": "Budget FY26", "b": "Budget FY27", "c": "Travel Policy"}, "5A2B1C", "b"),
    # A dotted version.
    ("Summarize the 4.2 release notes", {"a": "Release Notes 4.1", "b": "Release Notes 4.2"}, "6A2B", "b"),
    ("Summarize the 4.2 release notes", {"a": "Release Notes 4.1", "b": "Travel Policy"}, "6A2B", None),
    # A code of another series is no contradiction: "K5" says nothing of "v2".
    ("Summarize the K5 API spec", {"a": "API Spec v2", "b": "Travel Policy"}, "6A2B", "a"),
])
def test_each_identifier_class_contradicts_only_within_its_class(
    request_text: str, titles: dict[str, str], order: str, expected: str | None,
) -> None:
    assert _whole_read_target(request_text, _order(order), titles) == expected


@pytest.mark.parametrize(("request_text", "title", "contradicts"), [
    # A fiscal year written with two digits or four is one year.
    ("Summarize the FY2026 budget", "Budget FY26", False), ("Summarize the FY26 budget", "Budget FY2026", False),
    ("Summarize the fy2026 budget", "Budget FY26", False), ("Summarize the FY26 budget", "Budget FY27", True),
    ("Summarize the FY2026 budget", "Budget FY27", True), ("Summarize the FY26 budget", "Budget FY2027", True),
])
def test_a_fiscal_year_in_two_or_four_digits_is_the_same_year(request_text: str, title: str, contradicts: bool) -> None:
    from app.agents.chat_modes.setup import _contradicted

    titles = {"a": title, "b": "Travel Policy"}
    assert bool(_contradicted(request_text, titles)) is contradicts
    expected = (None, "named_absent") if contradicts else ("a", "named")
    assert _whole_read_decision(request_text, _order("6A2B"), titles) == expected


@pytest.mark.parametrize(("request_text", "titles"), [
    # A bare number is a count or a page as often as a name: "3" and "Report 7" contradict nothing.
    ("Summarize the SOC 3 report", {"a": "SOC 7 Report", "b": "Travel Policy"}),
    # A four-digit number outside 1900-2099 is no year.
    ("Summarize the 3100 manual", {"a": "Manual 3200", "b": "Travel Policy"}),
])
def test_a_bare_number_is_no_identifier(request_text: str, titles: dict[str, str]) -> None:
    assert _whole_read_target(request_text, _order("6A2B"), titles) == "a"


def test_no_record_is_called_absent_without_a_contradicting_title() -> None:
    # No retrieved title states a year, so nothing says the 2024 pack is missing: the rule is as before.
    titles = {"a": "Board Pack Notes", "b": "HR Policy"}
    assert _whole_read_decision("Summarize the 2024 board pack", _order("6A2B"), titles) == ("a", "named")


def test_a_title_holding_the_request_identifier_and_another_is_kept() -> None:
    titles = {"a": "Strategy 2023-2024", "b": "Travel Policy"}
    assert _whole_read_target("Summarize the 2024 strategy", _order("6A2B"), titles) == "a"


def test_the_quarter_exception_still_applies_after_the_veto() -> None:
    # The 2023 release is dropped; the Q3 release named off the ranking by a quarter alone is still read.
    titles = {"a": "Board Report 2024", "b": "Third Quarter Press Release 2024", "c": "Q3 Press Release 2023"}
    assert _whole_read_target("Summarize the Q3 2024 report", _order("8A1B1C"), titles) == "b"


def test_named_absent_is_a_reason() -> None:
    assert "named_absent" in WHOLE_READ_REASONS


def test_the_file_name_typed_exactly_is_read_by_its_exact_name() -> None:
    titles = {"a": Q4_24, "b": Q3_23, "c": Q3_24}
    assert _whole_read_decision(FILE, _order("5A2B1C"), titles) == ("c", "exact_name")


@pytest.mark.parametrize(("request_text", "titles", "order", "expected"), [
    # A quoted title wins over a longer title holding the same words and most passages.
    ('Summarize "HR Policy"', {"a": "HR Policy Guide", "b": "HR Policy"}, "6A2B", "b"),
    # A file name with spaces in it, given whole.
    ("Summarize Board Pack Notes.pdf", {"a": "Harbourline Services Overview", "b": "Board Pack Notes.pdf"}, "6A2B", "b"),
    # The stored extension left out.
    ("Summarize Q3-2024-Board-Pack please", {"a": Q4_24, "c": Q3_24}, "6A2C", "c"),
])
def test_a_quoted_or_file_name_shaped_title_given_exactly_is_read(
    request_text: str, titles: dict[str, str], order: str, expected: str,
) -> None:
    assert _whole_read_decision(request_text, _order(order), titles) == (expected, "exact_name")


def test_an_upload_stored_without_its_extension_is_named_exactly_only_by_its_own_type() -> None:
    titles, order = {"a": "Harbourline Services Overview", "c": "Q3-2024-Board-Pack"}, _order("6A2C")
    assert _whole_read_decision(FILE, order, titles, {"c": "application/pdf"}) == ("c", "exact_name")
    assert _whole_read_decision("Summarize Q3-2024-Board-Pack.docx", order, titles, {"c": "application/pdf"})[1] != (
        "exact_name"
    )


@pytest.mark.parametrize("request_text", [
    'Compare "HR Policy" with "Travel Policy"', "Summarize Board Pack Notes.pdf and the Harbourline overview",
])
def test_an_exact_name_reads_nothing_when_the_request_asks_for_two_documents(request_text: str) -> None:
    titles = {"a": "Harbourline Services Overview", "b": "Board Pack Notes.pdf", "c": "HR Policy", "d": "Travel Policy"}
    assert _whole_read_target(request_text, _order("4A2B2C2D"), titles) is None


_FOUR = {"a": "Harbourline Services Overview", "b": "Board Pack Notes.pdf", "c": "HR Policy", "d": "Travel Policy"}


@pytest.mark.parametrize(("request_text", "titles", "order"), [
    # The join is judged on the words, not on which rule the ranking reached first.
    ('Summarize "HR Policy" and the travel policy', _FOUR, "4A2B2C2D"),
    ('Summarize "HR Policy Manual" and the Harbourline overview', {**_FOUR, "c": "HR Policy Manual"}, "4A2C1B1D"),
])
def test_an_exact_name_joined_to_another_named_document_reads_nothing(
    request_text: str, titles: dict[str, str], order: str,
) -> None:
    assert _whole_read_target(request_text, _order(order), titles) is None


@pytest.mark.parametrize(("request_text", "titles"), [
    # An unquoted name shaped like a file ends where the file-shaped word ends; a title equal to that prefix is not
    # what the request names more fully.
    ("Summarize the Q3-2024 board pack", {"a": "Q3-2024", "b": "Q3-2024 Board Pack"}),
    ("Summarize the 2024-03-12 standup notes", {"a": "2024-03-12", "b": "2024-03-12 Standup Notes"}),
    ("Summarize the v2.1 API spec", {"a": "v2.1", "b": "v2.1 API Spec"}),
])
def test_an_unquoted_prefix_of_the_name_does_not_replace_the_record_named_more_fully(
    request_text: str, titles: dict[str, str],
) -> None:
    assert _whole_read_decision(request_text, _order("9A1B"), titles) == ("b", "named_off_ranking")


def test_a_quoted_title_keeps_its_priority_over_a_fuller_name() -> None:
    titles = {"a": "Q3-2024", "b": "Q3-2024 Board Pack"}
    assert _whole_read_decision('Summarize "Q3-2024" board pack', _order("1B9A"), titles) == ("a", "exact_name")


@pytest.mark.parametrize(("request_text", "titles"), [
    # A dropped title the request names by no other word says nothing about whether the asked document is there.
    ("Summarize the 2024 board pack", {"a": "Board Pack", "b": "Invoice 2023-114"}),
    ("Summarize the v3 API spec", {"a": "API Spec", "b": "Tooling v2 migration"}),
])
def test_an_unrelated_contradicting_title_is_no_evidence_of_absence(request_text: str, titles: dict[str, str]) -> None:
    assert _whole_read_decision(request_text, _order("9A1B"), titles) == ("a", "named")


def test_a_contradicting_share_leader_is_still_not_read() -> None:
    # No evidence of absence (the board pack shares no word with the request), but it led the share: nothing is read.
    titles = {"a": "Q3-2023-Board-Pack.pdf", "b": "HR Policy"}
    assert _whole_read_decision("Summarize the 2024 employee handbook", _order("6A2B"), titles) == (None, "unnamed_split")


@pytest.mark.parametrize("request_text", [
    "Summarize what changed since 2023", "Summarize the changes before 2023",
    "Summarize the plan until 2024", "Summarize the plan till 2024", "Summarize the plan from 2022 to 2024",
    "Summarize the plan from Q1 until Q3", "Summarize the minutes between 2022 and 2024", "Summarize the risks as of Q3 2023",
    "Summarize the rules prior to 2023",
])
def test_a_year_or_quarter_after_a_time_word_is_a_time_not_a_name(request_text: str) -> None:
    from app.agents.chat_modes.setup import _identifiers

    assert _identifiers(request_text) == {}


@pytest.mark.parametrize(("titles", "order"), [
    *(({"a": Q4_24, "b": Q3_23, "c": Q3_24}, order) for order in ["5A2B1C", "1C5A2B", "3A3B2C", "2C6A1B"]),
    *(({"a": Q4_24, "b": Q3_23}, order) for order in ["6A2B", "2A6B", "3A3B"]),
    ({"a": "Board Pack 2024", "b": "HR Policy"}, "6A2B"),
])
def test_an_incidental_year_decides_as_the_rule_without_the_veto(titles: dict[str, str], order: str) -> None:
    from app.agents.chat_modes.setup import _ranked_decision

    request_text = "Summarize the board pack and what changed since 2023"
    assert _whole_read_decision(request_text, _order(order), titles) == _ranked_decision(request_text, _order(order), titles)


@pytest.mark.parametrize(("request_text", "titles"), [
    # A year or quarter after a time word is a time only when it stands right after it, as a word of its own: "from"
    # and "after the" also lead to a name, and so does a file name.
    ("List the risks from the Q3 2024 board pack", {"a": Q3_23, "b": "HR Policy"}),
    ("Summarize the risks from Q3-2024-Board-Pack.pdf", {"a": Q3_23, "b": "HR Policy"}),
    ("Extract every action item from the 2023 board pack", {"a": "Board Pack 2024", "b": "HR Policy"}),
    ("Summarize everything after the 2023 board pack", {"a": "Board Pack 2024", "b": "HR Policy"}),
    ("Summarize the board pack from Q3 2024", {"a": Q3_23, "b": "HR Policy"}),
    ("Summarize the changes after the 2023 audit", {"a": "Audit 2024", "b": "HR Policy"}),
])
def test_a_year_or_quarter_in_a_name_after_a_time_word_still_vetoes(request_text: str, titles: dict[str, str]) -> None:
    assert _whole_read_decision(request_text, _order("6A2B"), titles) == (None, "named_absent")


@pytest.mark.parametrize("titles", [{"a": "v2.1", "b": "v2.1 API Spec"}, {"a": "API Spec v2.10", "b": "API Spec v2.1"}])
def test_a_comparison_is_logged_as_one_whatever_the_veto_drops(titles: dict[str, str]) -> None:
    assert _whole_read_decision("Compare the v2 and v3 API specs", _order("6A2B"), titles) == (None, "compares")


def test_a_year_naming_the_document_still_vetoes_another_year() -> None:
    from app.agents.chat_modes.setup import _contradicted

    assert _contradicted("List every item in the 2023 board pack", {"a": "Board Pack 2024"}) == {"a": {"year"}}
    assert _contradicted("List the 2023 board pack items since Q2", {"a": "Board Pack 2024"}) == {"a": {"year"}}


@pytest.mark.parametrize(("text", "identifiers"), [
    # A dotted version is one identifier however the title words split it, with its series' letters or without.
    ("API Spec v2.1", {"code:v": {"v2.1"}}), ("Summarize the v2.10 API spec", {"code:v": {"v2.10"}}),
    ("Release-Notes-v2.1.pdf", {"code:v": {"v2.1"}}), ("Release Notes 4.2.1", {"version": {"4.2.1"}}),
    ("Release Notes 2.1", {"version": {"2.1"}}), ("API Spec v2", {"code:v": {"v2"}}),
])
def test_a_dotted_version_is_one_identifier(text: str, identifiers: dict[str, set[str]]) -> None:
    from app.agents.chat_modes.setup import _identifiers

    assert _identifiers(text) == identifiers


@pytest.mark.parametrize(("titles", "order", "expected"), [
    # v2.1 is not v2: with only v2 and v3 retrieved, the asked version is absent.
    ({"a": "API Spec v2", "b": "API Spec v3"}, "1B9A", (None, "named_absent")),
    ({"a": "API Spec v2.1", "b": "API Spec v2"}, "1B9A", ("a", "named_off_ranking")),
    ({"a": "API Spec v2.10", "b": "API Spec v2.1"}, "9A1B", ("b", "named_off_ranking")),
])
def test_a_dotted_version_contradicts_its_series_other_versions(
    titles: dict[str, str], order: str, expected: tuple[str | None, str],
) -> None:
    assert _whole_read_decision("Summarize the v2.1 API spec", _order(order), titles) == expected


@pytest.mark.parametrize(("request_text", "titles", "order", "reason"), [
    # The veto drops the board pack of another year; the request still asks for two documents, one of them absent.
    ("Summarize the 2024 board pack and HR policy", {"a": "Board Pack 2023", "b": "HR Policy 2024"}, "6B2A", "named_joined"),
    ("Summarize the 2024 board pack and HR policy", {"a": "Board Pack 2023", "b": "HR Policy 2024"}, "6A2B", "named_absent"),
])
def test_two_documents_joined_read_none_whichever_title_the_veto_drops(
    request_text: str, titles: dict[str, str], order: str, reason: str,
) -> None:
    assert _whole_read_decision(request_text, _order(order), titles) == (None, reason)


def test_an_unquoted_prefix_does_not_win_beside_a_title_the_request_names_more_fully() -> None:
    titles, order = {"a": "v2.1", "b": "v2.1 Guide"}, _order("9A1B")
    assert _whole_read_decision("Summarize the v2.1 guide", order, titles) == (None, "named_lead_too_small")
    assert _whole_read_decision("Summarize v2.1", order, titles) == ("a", "exact_name")


def test_a_long_quoted_title_is_given_exactly() -> None:
    long = "Board Pack Notes for the Annual General Meeting 2024"
    titles = {"a": f"{long} draft", "b": long}
    assert _whole_read_decision(f'Summarize "{long}"', _order("9A1B"), titles) == ("b", "exact_name")


@pytest.mark.parametrize("request_text", [
    "Summarize the 2024 board pack", "Summarize Q3-2024-Board-Pack.pdf", "Summarize the third quarter 2024 board pack",
    'Summarize "Board Pack Notes for the Annual General Meeting 2024"',
])
def test_a_title_sharing_only_the_identifier_is_not_the_document_asked_for(request_text: str) -> None:
    # The 2023 board pack is the asked one's sibling; the 2024 HR policy holds the year and nothing else asked for.
    titles = {"a": "Board Pack 2023", "b": "HR Policy 2024"}
    assert _whole_read_decision(request_text, _order("1B9A"), titles) == (None, "named_absent")


@pytest.mark.parametrize("request_text", ["Summarize the v2.1 guide", "Summarize v2.1"])
def test_the_veto_makes_no_share_read_the_rule_without_it_did_not(request_text: str) -> None:
    # Dropping "Tooling v2 migration" leaves no title named, and the share rule would read the API spec instead.
    titles = {"a": "API Spec", "b": "Tooling v2 migration"}
    assert _whole_read_decision(request_text, _order("6A2B"), titles) == (None, "unnamed_split")


_QUOTED_SECTIONS = [
    # A quoted section or phrase inside a request about another document is not that document's exact name.
    ('Summarize the "Leave" section of the HR Policy', {"a": "Leave", "b": "HR Policy"}, "6B2A"),
    ("Summarize the Q3 report's \"Outlook\" section", {"a": "Outlook", "b": "Q3 Report"}, "6B2A"),
    ("Summarize the Q3 report's \"Outlook\" section", {"a": "Outlook", "b": "Q3 Report"}, "2A6B"),
    ('Summarize the "Risks" section of the board pack', {"a": "Risks", "b": "Board Pack"}, "6A2B"),
    ('Summarize the "Introduction" chapter of the employee handbook', {"a": "Introduction", "b": "Employee Handbook"}, "6A2B"),
    ('Summarize the notes that mention "Budget"', {"a": "Budget", "b": "Meeting Notes"}, "6A2B"),
]


@pytest.mark.parametrize(("request_text", "titles", "order"), _QUOTED_SECTIONS)
def test_a_quoted_phrase_does_not_replace_the_document_the_request_names(
    request_text: str, titles: dict[str, str], order: str,
) -> None:
    from app.agents.chat_modes.setup import _ranked_decision

    assert _whole_read_decision(request_text, _order(order), titles) == _ranked_decision(request_text, _order(order), titles)


_OTHER_DOCUMENT_OF_THE_YEAR = [
    # The asked sibling's year or version is held by a different document: that is not the one asked for.
    (FILE, {"a": "Q3-2023-Board-Pack.pdf", "b": "Q3-2024-Board-Minutes.pdf"}),
    ("Summarize the Q3 2024 board pack", {"a": "Board Pack Q3 2023", "b": "Board Minutes Q3 2024"}),
    ("Summarize the v3 API spec", {"a": "API Spec v2", "b": "API Changelog v3"}),
    ("Summarize the 2024 travel policy", {"a": "Travel Policy 2023", "b": "Travel Expense FAQ 2024"}),
    ("Summarize the travel policy as it applied in 2024", {"a": "Travel Policy 2023", "b": "Travel Expense FAQ 2024"}),
]


@pytest.mark.parametrize(("request_text", "titles"), _OTHER_DOCUMENT_OF_THE_YEAR)
def test_another_document_holding_the_asked_identifier_is_not_the_one_asked_for(
    request_text: str, titles: dict[str, str],
) -> None:
    assert _whole_read_decision(request_text, _order("6A2B"), titles) == (None, "named_absent")


def test_an_exact_name_joined_to_a_title_it_contains_reads_nothing() -> None:
    titles = {"a": "Board Pack", "b": "Board Pack Notes", "c": "Travel Policy"}
    request_text = 'Summarize "Board Pack Notes" and the board pack'
    assert _whole_read_decision(request_text, _order("6C1A1B"), titles) == (None, "named_lead_too_small")


_NOT_CONTRADICTIONS = [
    # A range of years holds every year in it.
    ("Summarize the roadmap for 2025", {"a": "Roadmap 2024-2026", "b": "Travel Policy"}),
    ("Summarize the 2025 budget", {"a": "Budget 2024-25", "b": "Travel Policy"}),
    # A number with a point is a version only beside a version word: not a rating or an address.
    ("Summarize the release notes rated 4.5 stars", {"a": "Release Notes 2.0", "b": "Travel Policy"}),
    ("Summarize the server setup guide for 10.0.0.1", {"a": "Server Setup Guide 10.0.0.2", "b": "Travel Policy"}),
    # A major version asked for holds its minor versions.
    ("Summarize the v2 API spec", {"a": "API Spec v2.1", "b": "Travel Policy"}),
    ("Summarize the version 4.2 release notes", {"a": "Release Notes version 4.2.1", "b": "Travel Policy"}),
]


@pytest.mark.parametrize(("request_text", "titles"), _NOT_CONTRADICTIONS)
def test_a_title_compatible_with_the_asked_identifier_is_not_vetoed(request_text: str, titles: dict[str, str]) -> None:
    from app.agents.chat_modes.setup import _contradicted

    assert _contradicted(request_text, titles) == {}
    assert _whole_read_decision(request_text, _order("6A2B"), titles) == ("a", "named")


def test_a_minor_version_asked_for_still_vetoes_its_major() -> None:
    # The reverse is not held: "API Spec v2" says nothing of v2.1.
    titles = {"a": "API Spec v2", "b": "API Spec v3"}
    assert _whole_read_decision("Summarize the v2.1 API spec", _order("1B9A"), titles) == (None, "named_absent")


_ROADMAPS = {"a": "Roadmap from 2022 to 2023", "b": "Travel Policy"}
_API_SPEC = {"a": "API Spec 4.1", "b": "Travel Policy"}
_JOINED_TITLE = {"a": "Board Pack", "b": "Board Pack and Notes", "c": "Travel Policy"}
_ANNUAL = {"a": "Annual Report 2023", "b": "Board Pack 2023", "c": "Annual Report 2024"}

# (request, titles, order): the document asked for was not retrieved, or a time or a rating is no name of one.
_READS_NOTHING = [
    # A file name typed after a time word is that time, and its title contradicts the year the request names.
    ("Summarize the 2024 report since 2023 board-pack.pdf", {"a": "2023 Board-Pack.pdf", "b": "Other"}, "8A"),
    # A record left holds the year and the word naming one dropped sibling, not those naming the other.
    *(("Summarize the 2024 annual board pack", _ANNUAL, order) for order in ("6C1A1B", "1C6A1B", "1A1B6C", "3A3B2C")),
    # No one record left holds both the asked year and the asked quarter.
    ("Summarize the Q3 2024 board pack",
     {"a": "Board Pack Q3 2023", "b": "Board Pack Q4 2024", "c": "Board Pack 2024", "d": "Q3 Board Pack"}, "2A2B2C6D"),
    # A title's own time words are part of its name.
    ("Summarize the 2024 roadmap", _ROADMAPS, "6A2B"),
    ("Summarize the 2024 changes", {"a": "Changes since 2023", "b": "Travel Policy"}, "6A2B"),
    ("Summarize the 2025 roadmap", {"a": "Roadmap between 2022 and 2024", "b": "Travel Policy"}, "6A2B"),
    # A spelled quarter, however its words are parted.
    *((f"Summarize the third{mark}quarter board pack", {"a": "Board Pack Q4", "b": "HR Policy"}, "6A2B")
      for mark in ("-", " ", "_", "\u2011")),
    # A dotted number beside a word of a title that has one is a version.
    ("Summarize the 4.2 API spec", _API_SPEC, "6A2B"), ("Summarize API-Spec-4.2.pdf", _API_SPEC, "6A2B"),
    ("Summarize the 4.2 user guide", {"a": "User Guide 4.1", "b": "Travel Policy"}, "6A2B"),
]


@pytest.mark.parametrize(("request_text", "titles", "order"), _READS_NOTHING)
def test_a_request_whose_document_is_absent_reads_nothing(request_text: str, titles: dict[str, str], order: str) -> None:
    assert _whole_read_decision(request_text, _order(order), titles) == (None, "named_absent")


def test_a_file_named_as_a_time_is_not_read_by_its_exact_name() -> None:
    titles = {"a": "2023 Summary.pdf", "b": "Travel Policy", "c": "Unrelated Notes"}
    request_text = "Summarize the 2024 findings after 2023 Summary.pdf was published"
    assert _whole_read_target(request_text, _order("6C1A1B"), titles) is None


_LONG_NAME = "Board Pack " + "Annual " * 42 + "Notes"
# (request, titles, order, record): given exactly.
_READ_BY_EXACT_NAME = [
    # A title has no length limit, so neither has a quoted one.
    (f'Summarize "{_LONG_NAME}"', {"a": f"{_LONG_NAME} draft", "b": _LONG_NAME}, "9A1B", "b"),
    # The "and" inside a quoted title joins words of one name, whichever record leads the ranking.
    ('Summarize "Board Pack and Notes"', _JOINED_TITLE, "6C1A1B", "b"),
    ('Summarize "Board Pack and Notes"', _JOINED_TITLE, "6B1A1C", "b"),
    ('Summarize "Terms, Fees & Notes"', {"a": "Terms", "b": "Terms, Fees & Notes", "c": "Travel Policy"}, "6C1A1B", "b"),
    # A quoted title is a name through and through, its time words too.
    ('Summarize "Changes since 2023" for the 2024 audit', {"a": "Changes since 2023", "b": "Travel Policy"}, "6A2B", "a"),
]


@pytest.mark.parametrize(("request_text", "titles", "order", "record"), _READ_BY_EXACT_NAME)
def test_a_quoted_title_is_read_whatever_its_own_words_are(
    request_text: str, titles: dict[str, str], order: str, record: str,
) -> None:
    assert _whole_read_decision(request_text, _order(order), titles) == (record, "exact_name")


@pytest.mark.parametrize("request_text", [
    'Summarize "Board Pack and Notes" and the board pack', 'Summarize "Board Pack and Notes" and the travel policy',
    # Without quotes nothing says where the name begins, so the "and" may join two documents.
    "Summarize the board pack and notes",
])
@pytest.mark.parametrize("order", ["6C1A1B", "6B1A1C"])
def test_a_joiner_outside_a_quoted_title_still_joins_two_documents(request_text: str, order: str) -> None:
    assert _whole_read_target(request_text, _order(order), _JOINED_TITLE) is None


_WITHIN_A_TITLES_RANGE = [
    ("Summarize the 2023 roadmap", {"a": "Roadmap from 2022 to 2024", "b": "Travel Policy"}),
    ("Summarize the 2023 roadmap", {"a": "Roadmap from Q1 2022 to Q3 2024", "b": "Travel Policy"}),
    ("Summarize the 2023 minutes", {"a": "Minutes between 2022 and 2024", "b": "Travel Policy"}),
    ("Summarize the Q2 results", {"a": "Results from Q1 to Q3", "b": "Travel Policy"}),
    ("Summarize the Q2 results", {"a": "Results Q1-Q4", "b": "Travel Policy"}),
]


@pytest.mark.parametrize(("request_text", "titles"), _WITHIN_A_TITLES_RANGE)
def test_a_range_in_a_title_holds_what_lies_within_it(request_text: str, titles: dict[str, str]) -> None:
    assert _whole_read_decision(request_text, _order("6A2B"), titles) == ("a", "named")


@pytest.mark.parametrize("request_text", [
    "Summarize the API spec rated 4.5 stars", "Summarize the API spec for 10.0.0.2", "Summarize section 4.2 of the API spec",
    "Summarize the API spec 10.0.0.2",
])
def test_a_number_beside_no_title_word_is_no_version(request_text: str) -> None:
    assert _whole_read_decision(request_text, _order("6A2B"), _API_SPEC) == ("a", "named")


def test_what_changed_since_a_spelled_quarter_is_a_time() -> None:
    from app.agents.chat_modes.setup import _identifiers

    assert _identifiers("Summarize what changed since third-quarter 2023") == {}


# What a name or a period can stand in without changing what it is.
_MARKS = [
    "{}", '"{}"', "'{}'", "\u201c{}\u201d", "\u2018{}\u2019", "\u00ab{}\u00bb", "\u201e{}\u201c", "({})", "[{}]", '("{}")',
    "**{}**", "`{}`", "_{}_",
]
_TIME_LEADS = ["since", "before", "after", "until", "till", "as of", "prior to"]
# One word in several scripts, with combining marks, composed and decomposed.
_SCRIPTS = ["Board Pack", "बोर्ड पैक", "नीति", "理事会資料", "تقرير المجلس", "R\u00e9sum\u00e9", "Re\u0301sume\u0301"]
_JOINS = ["{} and {}", "{}, then {}", "{} & {}", "{}; {}", "{} plus {}", "{} as well as {}", "{} और {}"]


def _spelled(quarter: int, year: int) -> list[str]:
    ordinal = ["first", "second", "third", "fourth"][quarter - 1]
    return [
        f"Q{quarter} {year}", f"q{quarter}-{year}", f"{year} Q{quarter}", f"{year}-Q{quarter}", f"Q{quarter} of {year}",
        f"{ordinal} quarter {year}", f"{ordinal}-quarter of {year}",
    ]


@pytest.mark.parametrize("mark", _MARKS)
@pytest.mark.parametrize("lead", _TIME_LEADS)
def test_a_period_after_a_time_word_is_a_time_in_any_marks_and_spelling(lead: str, mark: str) -> None:
    for name, period in itertools.product(_SCRIPTS, ["2023", *_spelled(3, 2023), "2023-03-01"]):
        time = f"{lead} {mark.format(period)}"
        absent = {"a": f"{name} 2023", "b": "HR Policy"}
        both = {"a": f"{name} 2023", "b": f"{name} 2024", "c": "HR Policy"}
        for order in ("6A2B", "3A3B"):
            assert _whole_read_target(f"Summarize the 2024 {name} {time}", _order(order), absent) != "a", (name, time)
        for order in ("6A1B1C", "3A3B2C"):
            assert _whole_read_target(f"Summarize the 2024 {name} {time}", _order(order), both) != "a", (name, time)
        # The time vetoes nothing either: a document of another year is still the one the request names.
        reason = _whole_read_decision(f"Summarize the {name} {time}", _order("6A2B"), {"a": f"{name} 2024", "b": "HR Policy"})[1]
        assert reason != "named_absent", (name, time)


@pytest.mark.parametrize("mark", _MARKS)
@pytest.mark.parametrize("lead", _TIME_LEADS)
def test_a_file_a_time_word_introduces_is_never_the_document_asked_for(lead: str, mark: str) -> None:
    for the, name in itertools.product(["", "the "], ["2023 Summary.pdf", "2023-Summary.pdf", "Board Pack 2023.pdf", "2023_नीति.pdf"]):
        request_text = f"Summarize the 2024 findings {lead} {the}{mark.format(name)} was published"
        titles = {"a": name, "b": "Travel Policy", "c": "Unrelated Notes"}
        for order in ("6C1A1B", "6A1B1C"):
            assert _whole_read_target(request_text, _order(order), titles) != "a", request_text


_PERIODS = [(1, 2024, 3, 2024), (4, 2023, 1, 2024), (2, 2023, 1, 2025), (1, 2023, 3, 2024)]


@pytest.mark.parametrize("form", ["from {} to {}", "{} - {}", "{} \u2013 {}", "between {} and {}", "({} until {})", '"{}" through "{}"'])
@pytest.mark.parametrize("ends", _PERIODS)
def test_a_range_of_quarters_with_years_holds_exactly_what_lies_within_it(ends: tuple[int, int, int, int], form: str) -> None:
    from app.agents.chat_modes.setup import _contradicted

    first, last = ends[1] * 4 + ends[0] - 1, ends[3] * 4 + ends[2] - 1
    quarters, years = {n % 4 + 1 for n in range(first, last + 1)}, {n // 4 for n in range(first, last + 1)}
    for start, end in itertools.product(_spelled(*ends[:2]), _spelled(*ends[2:])):
        titles = {"a": "Board Pack " + form.format(start, end)}
        for quarter in range(1, 5):
            vetoed = bool(_contradicted(f"Summarize the Q{quarter} board pack", titles))
            assert vetoed == (quarter not in quarters), (titles, quarter)
        for year in range(2022, 2027):
            assert bool(_contradicted(f"Summarize the {year} board pack", titles)) == (year not in years), (titles, year)


_JOINED_PAIRS = [
    # (the exact title, the other title, the other as the request names it)
    ("Board Pack", "Board Pack 2023", "2023 board pack"), ("Board Pack Notes", "Board Pack", "board pack"),
    ("HR Policy", "Travel Policy", "travel policy"), ("नीति", "नीति 2023", "2023 नीति"),
    ("Budget 2024", "Budget 2023", "2023 budget"), ("Terms and Fees", "Fees", "fees"),
]


@pytest.mark.parametrize("join", _JOINS)
@pytest.mark.parametrize(("exact", "title", "asked"), _JOINED_PAIRS)
def test_an_exact_name_joined_to_any_other_title_reads_neither(exact: str, title: str, asked: str, join: str) -> None:
    # The third title shares a word with the second, so no word of its own names that one.
    titles = {"a": exact, "b": title, "c": f"Unrelated {title.split()[-1]}"}
    for quotes, turned in itertools.product(_MARKS[1:7], [False, True]):
        pair = (f"the {asked}", quotes.format(exact)) if turned else (quotes.format(exact), f"the {asked}")
        for order in ("6A1B1C", "1C5A2B", "3A3B2C", "3A3B1C", "1B6A1C"):
            decision = _whole_read_decision(f"Summarize {join.format(*pair)}", _order(order), titles)
            assert decision[0] is None, (pair, order, decision)


@pytest.mark.parametrize("join", _JOINS)
@pytest.mark.parametrize(("exact", "asked", "retrieved"), [
    ('"Board Pack"', "the Board Pack 2024", {"a": "Board Pack", "b": "Board Pack 2023"}),
    ('"Board Pack"', "the 2024 board pack", {"a": "Board Pack", "b": "Board Pack 2023"}),
    ("Board-Pack.pdf", "the Board Pack 2024", {"a": "Board-Pack.pdf", "b": "Board Pack 2023"}),
    ('"नीति"', "the नीति 2024", {"a": "नीति", "b": "नीति 2023"}),
    # The absent sibling is seen from the exact title alone.
    ('"Board Pack 2023"', "the Board Pack 2024", {"a": "Board Pack 2023", "b": "Travel Policy"}),
])
def test_an_exact_name_reads_nothing_beside_a_sibling_that_was_not_retrieved(
    exact: str, asked: str, retrieved: dict[str, str], join: str,
) -> None:
    for order in ("6A2B", "2A6B", "3A3B", "1B9A"):
        assert _whole_read_target(f"Summarize {join.format(exact, asked)}", _order(order), retrieved) is None


@pytest.mark.parametrize(("asked", "other"), [("4.2", "4.1"), ("v2.1", "v2.2"), ("v3", "v2"), ("2024", "2023"), ("Q3", "Q4")])
@pytest.mark.parametrize("name", _SCRIPTS)
def test_an_identifier_vetoes_beside_a_name_in_any_script(name: str, asked: str, other: str) -> None:
    for mark, request_text in itertools.product(_MARKS, ["Summarize the {n} {i}", "Summarize the {i} {n}"]):
        text = request_text.format(n=name, i=mark.format(asked))
        assert _whole_read_target(text, _order("6A2B"), {"a": f"{name} {other}", "b": "HR Policy"}) is None, text
        assert _whole_read_target(text, _order("6A2B"), {"a": f"{name} {asked}", "b": "HR Policy"}) == "a", text


@pytest.mark.parametrize("name", [*_SCRIPTS, "Board Pack and Notes", "Changes since 2023", "Compared Risks"])
def test_an_exact_name_alone_is_read_in_any_quotes(name: str) -> None:
    # What the rules above must not cost: nothing else is asked for, or only a year that names no title.
    for quotes, rest, order in itertools.product(_MARKS[1:7], ["", " for the 2024 audit"], ["6A2B", "2B6A", "6B2A"]):
        request_text = f"Summarize {quotes.format(name)}{rest}"
        assert _whole_read_target(request_text, _order(order), {"a": name, "b": "HR Policy"}) == "a", (request_text, order)


def test_a_title_the_rest_of_the_request_gives_in_full_is_another_document() -> None:
    titles = {"a": "Leave", "b": "Leave Policy"}
    assert _whole_read_target('Summarize the "Leave" section of the Leave Policy', _order("6A2B"), titles) != "a"


def test_the_longest_typed_name_is_the_one_given() -> None:
    titles = {"a": "Notes.pdf", "b": "Board Pack Notes.pdf"}
    assert _whole_read_decision("Summarize Board Pack Notes.pdf", _order("6A2B"), titles) == ("b", "exact_name")


@pytest.mark.parametrize("typed", ["Summarize the board pack", None])
def test_an_attachment_names_no_document(typed: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    # The factory adds the attachment to the description too, which is the request when no person typed one.
    import logging
    from types import SimpleNamespace

    from app.agent_loop_lib.core.types import Goal
    from app.agents.agent_loop import private_turn
    from app.agents.chat_modes import setup
    from app.agents.chat_modes.prefetch import PrefetchResult
    from app.utils.chat_helpers import CitationRefMapper

    seen: list[tuple[str | None, str]] = []
    decide = setup._whole_read_decision

    def recorded(*args: object) -> tuple[str | None, str]:
        seen.append(decide(*args))  # type: ignore[arg-type]
        return None, seen[-1][1]

    titles = {"a": "Q3 2024 Board Pack", "b": "Travel Policy"}
    units = [
        {"virtual_record_id": r, "block_index": i, "content": "text", "metadata": {"recordId": r, "recordName": titles[r]},
         "block_web_url": f"https://app.example/record/{r}/preview#blockIndex={i}"}
        for i, r in enumerate(_order("6A2B"))
    ]
    records = {r: {"id": r, "virtual_record_id": r, "record_name": title} for r, title in titles.items()}
    result = PrefetchResult(
        formatted_context="", final_results=units, virtual_record_id_to_result=records, tool_records=list(records.values()),
        citation_ref_mapper=CitationRefMapper(), is_empty=False, ranked_results=units,
    )
    attachment = "The attachment discusses Q3 2023 earnings"
    goal = Goal(
        description=f"Summarize the board pack\n\n{attachment}", user_message=typed, attachment_text=attachment,
    )
    monkeypatch.setattr(setup, "_whole_read_decision", recorded)
    monkeypatch.setattr(private_turn, "fixed_tool_turn", lambda _: True)
    monkeypatch.setattr(private_turn, "evidence_share", lambda *_, **__: 600)
    context = SimpleNamespace(tool_state={}, needs_whole_document=True, attachment_image_blocks=[])
    setup._apply_private_prefetch(context, goal, result, log=logging.getLogger(__name__))  # type: ignore[arg-type]
    assert seen == [("a", "named")]


_STACK = "Summarize this error\n" + "".join(
    f'  File "/srv/app/module_{i}.py", line {i * 7}, in handler_{i}\n    result = step_{i}(payload)\n' for i in range(240)
)
_FILES = "Summarize these: " + " ".join(f"report-{i:04d}-final.pdf" for i in range(2000))
_UNTERMINATED = 'Summarize "' + "the quarterly figures and the board notes " * 2000
_LONG = " ".join(
    f"Summarize the Q{1 + i % 4} {2015 + i % 10} board pack v{i % 9} and note what changed in section {i}."
    for i in range(1300)
)
_TITLES_30 = {f"r{i}": f"Module {i} Handler Notes {2015 + i % 10}" for i in range(30)}
_TITLES_100 = {f"r{i}": f"Board Pack Q{1 + i % 4} {2015 + i % 10} part {i}.pdf" for i in range(100)}
# Marks that open a quote and never close it, and time and range words with no end.
_OPENINGS = "Summarize " + "\u201cthe board pack \u2018notes 'and \"figures " * 2000
_RANGES = "Summarize " + "from 2022 between q1 since 2023 2024 to 4.2 board pack " * 1500
_EXACT = {"exact": (f'{_LONG} Then "Board Pack Q1 2015 part 0.pdf"', _TITLES_100)}
LONG_CASES = {"openings": (_OPENINGS, _TITLES_100), "ranges": (_RANGES, _TITLES_100),
              "stack": (_STACK, _TITLES_30), "files": (_FILES, _TITLES_100), "quote": (_UNTERMINATED, _TITLES_100),
              "long": (_LONG, _TITLES_100), **_EXACT}


@pytest.mark.parametrize("case", list(LONG_CASES))
def test_a_long_request_costs_about_what_the_rule_without_the_veto_costs(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from app.agents.chat_modes import setup

    request_text, titles = LONG_CASES[case]
    records = [r for r in titles for _ in range(2)]
    calls = {"is_named": 0, "request_parsed": 0}
    is_named, identifiers = setup.is_named, setup._identifiers

    def counted_is_named(*args: object) -> bool:
        calls["is_named"] += 1
        return is_named(*args)

    def counted_identifiers(text: str, **kwargs: object) -> dict[str, set[str]]:
        calls["request_parsed"] += text == request_text
        return identifiers(text, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(setup, "is_named", counted_is_named)
        patch.setattr(setup, "_identifiers", counted_identifiers)
        setup._whole_read_decision(request_text, records, titles)
    # Each span is a lookup, so only a title it may name is checked; the request is read for identifiers once.
    assert calls["is_named"] <= len(titles) and calls["request_parsed"] == 1

    def best(decide: object) -> float:
        times = []
        for _ in range(3):
            start = time.perf_counter()
            decide(request_text, records, titles)  # type: ignore[operator]
            times.append(time.perf_counter() - start)
        return min(times)

    # A generous bound for a shared machine; the measured ratios are reported with the change.
    assert best(setup._whole_read_decision) <= max(6 * best(setup._ranked_decision), 0.5)


@pytest.mark.parametrize("piece", [
    "\u201cboard ", "\u2018board ", "'board ", '"board ', "it's ", "since 2023 ", "from 2022 ", "between 2022 ", "2022 to ",
    "q1 - ", "third ", "third - ", "4.2 ", " ", "\t-",
])
def test_reading_a_long_request_takes_time_in_line_with_its_length(piece: str) -> None:
    import time

    from app.agents.chat_modes import setup

    def best(times: int) -> float:
        text, runs = "Summarize " + piece * times + "x", []
        for _ in range(5):
            start = time.perf_counter()
            list(setup._QUOTED_TITLE.finditer(text))
            setup._identifiers(text)
            runs.append(time.perf_counter() - start)
        return min(runs)

    # Eight times the text: 8 in line with its length, 64 when each start is scanned to the end.
    assert best(16000) <= max(24 * best(2000), 0.05)


def test_titles_given_exactly_alike_are_judged_as_alike() -> None:
    titles = {"a": "HR Policy", "b": "HR Policy", "c": "Travel Policy"}
    assert _whole_read_decision('Summarize "HR Policy"', _order("6A2B1C"), titles)[1] != "exact_name"


# The differential grid: title sets with and without identifiers, requests stating them in file, spoken and plain
# forms, and passage orders the share rule reads differently.
GRID_TITLES: list[dict[str, str]] = [
    {"a": Q3_23, "b": "HR Policy"},
    {"a": Q4_24, "b": Q3_23, "c": Q3_24},
    {"a": Q4_24, "b": Q3_23},
    {"a": Q3_24, "b": "HR Policy"},
    {"a": "API Spec v2", "b": "API Spec v3"},
    {"a": "Budget FY26", "b": "Budget FY27", "c": "Travel Policy"},
    {"a": "Release Notes 4.1", "b": "Release Notes 4.2"},
    {"a": "Harbourline Services Overview", "b": "Tidewatch Programme Notes"},
    {"a": "Third Quarter Results", "b": "Q3 Results Board Pack"},
    {"a": "Employee Handbook 2024", "b": "Employee Handbook 2023"},
    {"a": "SOC 3 Report", "b": "Board Pack Notes"},
    # An exact name beside the other documents a request can join it to.
    _FOUR, {**_FOUR, "c": "HR Policy Manual"},
    # A title equal to the file-shaped prefix of a fuller name.
    {"a": "Q3-2024", "b": "Q3-2024 Board Pack"}, {"a": "2024-03-12", "b": "2024-03-12 Standup Notes"},
    {"a": "v2.1", "b": "v2.1 API Spec"},
    # A contradicting title the request names by no other word.
    {"a": "Board Pack", "b": "Invoice 2023-114"}, {"a": "API Spec", "b": "Tooling v2 migration"},
    {"a": "Board Pack 2024", "b": "HR Policy"},
    # A dotted version beside other versions of its series.
    {"a": "API Spec v2.1", "b": "API Spec v2"}, {"a": "API Spec v2.10", "b": "API Spec v2.1"},
    # A file-shaped prefix beside a fuller title, a second document of another year, and a long quoted title.
    {"a": "v2.1", "b": "v2.1 Guide"}, {"a": "Board Pack 2023", "b": "HR Policy 2024"},
    {"a": "Board Pack Notes for the Annual General Meeting 2024 draft", "b": "Board Pack Notes for the Annual General Meeting 2024"},
    # The reviewed cases: quoted sections, another document of the asked year, a contained title joined, ranges,
    # decimals and addresses, major and minor versions, an incidental code.
    *(titles for _, titles, _ in _QUOTED_SECTIONS[::2]), {"a": "Budget", "b": "Meeting Notes"},
    *(titles for _, titles in _OTHER_DOCUMENT_OF_THE_YEAR[:4]),
    {"a": "Board Pack", "b": "Board Pack Notes", "c": "Travel Policy"},
    *(titles for _, titles in _NOT_CONTRADICTIONS), {"a": "Onboarding Doc B1", "b": "Travel Policy"},
    # Two dropped siblings, a time in a title, a dotted version with no version word, a joiner inside a title.
    _ANNUAL, _ROADMAPS, _API_SPEC, _JOINED_TITLE,
    # A name in quotes after a time word, a range of quarters with years, an exact name beside its own siblings.
    {"a": "2023 Summary.pdf", "b": "Travel Policy", "c": "Unrelated Notes"},
    {"a": "Board Pack from Q1 2024 to Q3 2024", "b": "Travel Policy"}, {"a": "नीति 4.1", "b": "Travel Policy"},
    {"a": "Board Pack", "b": "Board Pack 2023"}, {"a": "Board Pack", "b": "Board Pack 2023", "c": "HR Policy 2023"},
]
GRID_REQUESTS = [
    FILE, *SPOKEN, "Summarize the board pack", "List every item in the 2023 board pack", "Summarize the v3 API spec",
    "Summarize the API spec", "Summarize the FY27 budget", "Summarize release notes 4.2",
    "Summarize the 2024 employee handbook", "Summarize the SOC 3 report", "Summarize Harbourline",
    'Summarize "HR Policy"', "Compare the v2 and v3 API specs", "Summarize the Q3 results",
    'Summarize "HR Policy" and the travel policy', 'Summarize "HR Policy Manual" and the Harbourline overview',
    "Summarize the Q3-2024 board pack", "Summarize the 2024-03-12 standup notes", "Summarize the v2.1 API spec",
    "Summarize the 2024 board pack", "Summarize the board pack and what changed since 2023",
    "Summarize the v2.1 guide", "Summarize v2.1", "Summarize the 2024 board pack and HR policy",
    'Summarize "Board Pack Notes for the Annual General Meeting 2024"',
    *dict.fromkeys(request for request, _, _ in _QUOTED_SECTIONS), 'Summarize "Q3-2024" board pack',
    *(request for request, _ in _OTHER_DOCUMENT_OF_THE_YEAR[1:]), 'Summarize "Board Pack Notes" and the board pack',
    *(request for request, _ in _NOT_CONTRADICTIONS), "Summarize the onboarding doc for team B2",
    *dict.fromkeys(request for request, _, _ in _READS_NOTHING), *(request for request, _ in _WITHIN_A_TITLES_RANGE[::4]),
    *dict.fromkeys(request for request, *_ in _READ_BY_EXACT_NAME[1:]),
    'Summarize "Board Pack and Notes" and the board pack', "Summarize the API spec rated 4.5 stars",
    'Summarize the 2024 board pack after "2023"', 'Summarize the 2024 findings after "2023 Summary.pdf" was published',
    "Summarize the Q2 2024 board pack", 'Summarize "Board Pack" and the 2023 board pack', "Summarize the नीति 4.2",
    'Summarize "Board Pack" and the Board Pack 2024', 'Summarize the "Leave" section of the Leave Policy',
]
GRID_ORDERS = {
    2: ["6A2B", "2A6B", "3A3B", "1B9A", "6B2A"], 3: ["5A2B1C", "1C5A2B", "3A3B2C", "2C6A1B", "6C1A1B"],
    4: ["4A2B2C2D", "4A2C1B1D", "1C4A2B2D", "2D2C4A1B"],
}


def _grid() -> list[tuple[str, list[str], dict[str, str]]]:
    return [
        (request, _order(order), titles)
        for titles, request in itertools.product(GRID_TITLES, GRID_REQUESTS)
        for order in GRID_ORDERS[len(titles)]
    ]


def changed_decisions() -> list[tuple[str, dict[str, str], str, tuple[str | None, str], tuple[str | None, str]]]:
    """Every grid case whose decision the veto or an exact name changed: (request, titles, order, before, after)."""
    from app.agents.chat_modes.setup import _ranked_decision

    out = []
    for request, records, titles in _grid():
        before, after = _ranked_decision(request, records, titles), _whole_read_decision(request, records, titles)
        if before != after:
            order = "".join(f"{len(list(g))}{r.upper()}" for r, g in itertools.groupby(records))
            out.append((request, titles, order, before, after))
    return out


def test_the_veto_only_turns_a_contradicted_read_into_none_or_the_record_the_request_states() -> None:
    from app.agents.chat_modes.setup import _contradicted, _exact_names, _identifiers

    changes = changed_decisions()
    assert changes, "the grid exercises the veto"
    for request, titles, _, before, after in changes:
        names = _exact_names(request, titles, {})
        if after[1] == "exact_name":
            assert after[0] in names.quoted | names.typed
            continue
        if after[0] is None and names.quoted | names.typed:
            continue  # an exact name joined to another document reads neither
        dropped = _contradicted(request, titles)
        assert dropped, f"a decision changed with no title contradicting the request: {request!r} {titles}"
        assert after[0] not in dropped, "a contradicting title is never read"
        # A read only moves off a record the request contradicts, or onto one where there was none.
        assert after[0] in (None, before[0]) or before[0] is None or before[0] in dropped
        # And onto one only through an identifier the request states as a name, not as a time.
        assert not (before[0] is None and after[0] is not None) or _identifiers(request)
        assert after[1] in WHOLE_READ_REASONS


def test_nothing_changes_where_no_title_contradicts_the_request_or_is_given_exactly() -> None:
    from app.agents.chat_modes.setup import (
        _contradicted,
        _exact_names,
        _ranked_decision,
    )

    for request, records, titles in _grid():
        if not _contradicted(request, titles) and not (_exact_names(request, titles, {}).quoted | _exact_names(request, titles, {}).typed):
            assert _whole_read_decision(request, records, titles) == _ranked_decision(request, records, titles)


if __name__ == "__main__":
    for request, titles, order, before, after in changed_decisions():
        print(f"{request!r:45} {order:8} {before} -> {after}  {titles}")


# A request that joins two documents reads neither, also when the retrieval returned only one of them: reading the one
# it found answers half of what was asked.
PRICE, SNAPSHOT, HANDBOOK, PIPELINE = (
    "VBI-Price-List-2026", "inventory-snapshot-2026-10-31", "VBI-Employee-Handbook-2026", "VBI-Sales-Pipeline-FY2026-Q4",
)
TWO = "Can I get the key points of the 2026 price list and of the 31 October inventory snapshot?"


@pytest.mark.parametrize(
    ("titles", "order"),
    [
        ({"a": PRICE, "c": HANDBOOK, "d": PIPELINE}, "1A2C3D"),  # the second document was not retrieved
        ({"a": PRICE, "c": HANDBOOK, "d": PIPELINE}, "3A1C2D"),
        ({"a": PRICE, "b": SNAPSHOT, "c": HANDBOOK}, "1A2B3C"),  # it was: the join rule saw it before
    ],
)
def test_two_documents_joined_read_neither_whether_or_not_both_were_retrieved(titles, order) -> None:
    assert _whole_read_decision(TWO, _order(order), titles, {}) == (None, "named_joined")


def test_a_part_of_another_document_joined_after_it_is_a_second_document_too() -> None:
    request = "Summarize the 2026 price list and the employee handbook's leave section"
    assert _whole_read_decision(request, _order("4A2C"), {"a": PRICE, "c": PIPELINE}, {}) == (None, "named_joined")


@pytest.mark.parametrize(
    "request_text",
    [
        "Summarize the 2026 price list and tell me what changed",  # a verb goes on with the same document
        "Summarize the 2026 price list and its discounts",  # one word after the joiner is no document of its own
        "Summarize the 2026 price list and the price changes",  # it elaborates the price list in its own words
        "Summarize the 2026 price list, please",  # a comma is not a word joiner
    ],
)
def test_a_phrase_after_the_named_document_that_is_no_second_document_still_reads_it(request_text) -> None:
    decision = _whole_read_decision(request_text, _order("4A2C"), {"a": PRICE, "c": PIPELINE}, {})
    assert decision == ("a", "named")
