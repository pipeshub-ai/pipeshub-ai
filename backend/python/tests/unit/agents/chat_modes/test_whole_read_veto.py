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
]
GRID_REQUESTS = [
    FILE, *SPOKEN, "Summarize the board pack", "List every item in the 2023 board pack", "Summarize the v3 API spec",
    "Summarize the API spec", "Summarize the FY27 budget", "Summarize release notes 4.2",
    "Summarize the 2024 employee handbook", "Summarize the SOC 3 report", "Summarize Harbourline",
    'Summarize "HR Policy"', "Compare the v2 and v3 API specs", "Summarize the Q3 results",
]
GRID_ORDERS = {2: ["6A2B", "2A6B", "3A3B", "1B9A"], 3: ["5A2B1C", "1C5A2B", "3A3B2C", "2C6A1B"]}


def _grid() -> list[tuple[str, list[str], dict[str, str]]]:
    return [
        (request, _order(order), titles)
        for titles, request in itertools.product(GRID_TITLES, GRID_REQUESTS)
        for order in GRID_ORDERS[len(titles)]
    ]


def changed_decisions() -> list[tuple[str, dict[str, str], str, tuple[str | None, str], tuple[str | None, str]]]:
    """Every grid case whose decision the veto changed: (request, titles, order, before, after)."""
    from app.agents.chat_modes.setup import _ranked_decision

    out = []
    for request, records, titles in _grid():
        before, after = _ranked_decision(request, records, titles), _whole_read_decision(request, records, titles)
        if before != after:
            order = "".join(f"{len(list(g))}{r.upper()}" for r, g in itertools.groupby(records))
            out.append((request, titles, order, before, after))
    return out


def test_the_veto_only_turns_a_contradicted_read_into_none_or_the_record_the_request_states() -> None:
    from app.agents.chat_modes.setup import _contradicted

    changes = changed_decisions()
    assert changes, "the grid exercises the veto"
    for request, titles, _, before, after in changes:
        dropped = _contradicted(request, titles)
        assert dropped, f"a decision changed with no title contradicting the request: {request!r} {titles}"
        assert after[0] not in dropped, "a contradicting title is never read"
        # A read only moves off a record the request contradicts, or onto one where there was none.
        assert after[0] is None or before[0] is None or before[0] in dropped
        assert after[1] in WHOLE_READ_REASONS


def test_nothing_changes_where_no_title_contradicts_the_request() -> None:
    from app.agents.chat_modes.setup import _contradicted, _ranked_decision

    for request, records, titles in _grid():
        if not _contradicted(request, titles):
            assert _whole_read_decision(request, records, titles) == _ranked_decision(request, records, titles)


if __name__ == "__main__":
    for request, titles, order, before, after in changed_decisions():
        print(f"{request!r:45} {order:8} {before} -> {after}  {titles}")
