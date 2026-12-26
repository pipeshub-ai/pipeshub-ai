"""Which record a whole-document request is about, for the server to read into the first model call: one clear
target among the passages the retrieval returned (before any cut for the evidence or the read), on a request that
names no other retrieved record by its title and compares nothing; or none (the model keeps the fetch tool)."""

from __future__ import annotations

import pytest

from app.agents.chat_modes.setup import (
    WHOLE_READ_REASONS,
    _named_records,
    _read_turn_order,
    _unit_records,
    _whole_read_decision,
    _whole_read_target,
)
from app.utils.chat_helpers import build_block_web_url

LIST = "List every obligation in the register."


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


@pytest.mark.parametrize(("spec", "expected"), [
    # The 60 % share and the half rule, at their edges.
    ("6A3B1C", "a"), ("6A4B", None), ("3A1B1C", "a"), ("3A2B", None),
    ("17A1B1C1D1E1F1G1H1I1J1B1C1D", None),   # 17 of 29: 58.6 %
    ("18A1B1C1D1E1F1G1H1I1J1B1C", "a"),      # 18 of 29: 62 %
    ("1B9A", None), ("1A", "a"), ("1A1B", None), ("5A5B5C", None), ("8A4B1C", "a"),
    # Any 50/50 split, whichever comes first.
    ("2A2B", None), ("1A1B1A1B", None), ("1A2B1A", None),
])
def test_the_share_rules(spec: str, expected: str | None) -> None:
    assert _whole_read_target(LIST, _order(spec)) == expected


@pytest.mark.parametrize("request_text", [
    "Compare the action plan and the audit report.",
    "Summarize the differences between the 2026 and 2027 registers.",
    "List the obligations in both agreements.",
    "How does the plan differ from the audit?",
    "List the actions versus the findings.",
    "Contrast the management action plan with the internal audit report.",
    "Which is better, the management action plan or the internal audit report?",
    "Summarize the management action plan against the internal audit report.",
    "Summarize how the management action plan relates to the internal audit report.",
    "Summarize the management action plan and the internal audit report side by side.",
    "Summarize each of the supplier contracts.",
])
def test_comparison_wording_has_no_target(request_text: str) -> None:
    assert _whole_read_target(request_text, ["a"] * 10) is None


# Single-document requests: with one record retrieved, every one is that record's read.
SINGLE = [
    "Summarize the report's plan section.", "Summarize the VBI Group Policy Manual 2027.",
    "Summarize the Employee Handbook policy.", "List every item in the Annual Budget Report.",
    "Give me a full summary of the Project Plan document.", "Summarize the Q3 board pack.",
    "List all obligations in the master services agreement.", "Summarize the audit report.",
    "Summarize the travel policy.", "List all risks in the risk register.",
    "Summarize every section of the onboarding guide.", "List all actions in the management action plan.",
    "Summarize the incident postmortem.", "Give me all the decisions in the March minutes.",
    "Summarize the data retention policy document.", "List every clause in the supplier contract.",
    "Summarize the security standard's appendix.", "Summarize the product roadmap deck.",
    "List all the line items in the invoice file.", "Summarize the review of the Kelpie field log.",
    "Summarize the policy section of the staff handbook.", "List all the findings of the security review report.",
    "Summarize the proposal for the Atlas rollout.", "Summarize the Tidewatch programme brief.",
    "Summarize the budget spreadsheet.", "List every memo point in the CEO memo.",
    "Summarize the whole specification.", "Summarize the charter.", "List all sections in the style guide.",
    "Summarize the contract's payment schedule.", "Summarize the plan.", "Summarize Harbourline.",
    "List all the terms of the Ostrava supply agreement.", "Summarize the letter from the regulator.",
    "Give me an overview of the presentation slides.", "Summarize the training manual's safety chapter.",
    "Summarize the quarterly business review report.", "List all the KPIs in the performance report.",
    "Summarize the vendor policy and procedures manual.", "Summarize the IA-2026-07 internal audit report.",
    "Summarise the release plan document for Atlas.", "Summarize the full board meeting minutes pack.",
    "Summarize the onboarding policy guide.", "List every item in the safety standard handbook.",
]


@pytest.mark.parametrize("request_text", SINGLE)
def test_a_single_document_request_gets_its_read(request_text: str) -> None:
    assert _whole_read_target(request_text, ["r1"] * 10, {"r1": "Retrieved Document"}) == "r1"


# Multi-document requests, each over a retrieval holding both documents.
MULTI = [
    ("Summarize the plan and the report.", "Project Plan", "Audit Report"),
    ("Compare the policy with the manual.", "Travel Policy", "Staff Manual"),
    ("Summarize both contracts.", "Supplier Contract", "Licence Contract"),
    ("List the actions in the plan and the findings in the audit report.", "Action Plan", "Audit Report"),
    ("Summarize the budget and the roadmap.", "Annual Budget", "Product Roadmap"),
    ("Summarize the agreement against the invoice.", "Supply Agreement", "Invoice 0931"),
]


@pytest.mark.parametrize(("request_text", "first", "second"), MULTI)
@pytest.mark.parametrize("spec", ["7A3B", "7A1B"])
def test_a_multi_document_request_has_no_target(request_text: str, first: str, second: str, spec: str) -> None:
    assert _whole_read_target(request_text, _order(spec), {"a": first, "b": second}) is None


# Title pairs, English and Hinglish: a request naming both retrieved records reads neither.
TITLE_PAIRS = [
    "Summarize Harbourline and Tidewatch.",
    "Give me an overview of Harbourline as well as Tidewatch.",
    "Summarise Harbourline, then Tidewatch.",
    "List all obligations in Harbourline plus all those in Tidewatch.",
    "What are all the risks across Harbourline and Tidewatch?",
    "List every action in Harbourline alongside every note in Tidewatch.",
    "Summarize Harbourline in light of Tidewatch.",
    "Summarize what Harbourline and Tidewatch each say.",
    "Give me a summary of how Harbourline stacks up to Tidewatch.",
    "Summarize the similarities of Harbourline and Tidewatch.",
    "Summarize Harbourline with Tidewatch.",
    "List all items of Harbourline & Tidewatch.",
    "Harbourline aur Tidewatch dono ka poora summary do.",
    "Harbourline ke saare actions list karo aur Tidewatch ke bhi.",
    "Harbourline vs Tidewatch ka summary batao.",
    "Summarize all of Harbourline and Tidewatch together.",
]
TITLES = {"a": "Harbourline Services Overview", "b": "Tidewatch Programme Notes"}


@pytest.mark.parametrize("request_text", TITLE_PAIRS)
@pytest.mark.parametrize("spec", ["7A3B", "7A1B"])
def test_a_request_joining_two_retrieved_titles_has_no_target(request_text: str, spec: str) -> None:
    assert _whole_read_target(request_text, _order(spec), TITLES) is None


@pytest.mark.parametrize(("request_text", "titles", "expected"), [
    # A neighbour's word inside the target's phrase does not make two documents; the target is still read.
    ("Summarize the leave section of the employee handbook.",
     {"a": "Employee Handbook", "b": "Leave Policy", "c": "Handbook FAQ"}, "a"),
    ("List all the KPIs in the performance report.",
     {"a": "Performance Report H1", "b": "KPI Glossary", "c": "Performance Review Guide"}, "a"),
    ("Summarize the client onboarding checklist.",
     {"a": "Onboarding Checklist", "b": "Client FAQ", "c": "Onboarding Plan"}, "a"),
    # Named more strongly than the target: two documents, or the other one.
    ("Summarize Harbourline and the Tidewatch notes.", TITLES, None),
    # Not naming the first record at all, but a neighbour, by three words of its own: the neighbour is read.
    ("Summarize the Tidewatch programme notes.", TITLES, "b"),
])
def test_how_strongly_and_how_a_neighbour_is_named_decides(
    request_text: str, titles: dict[str, str], expected: str | None,
) -> None:
    assert _whole_read_target(request_text, _order("7A2B1C"), titles) == expected
    if expected:
        named = _named_records(request_text, titles)
        ordered, lead = _read_turn_order(_units("aaaaaaabbc"), expected, 1, named)
        assert {u["metadata"]["recordId"] for u in ordered[:lead]} >= named, "a named record stays beside the read"


def test_a_record_other_than_the_top_is_read_only_when_named_by_a_clear_margin() -> None:
    assert _whole_read_target("Summarize the Tidewatch programme notes.", _order("7A1B"), TITLES) == "b"
    assert _whole_read_target("Summarize the Harbourline services overview.", _order("7A1B"), TITLES) == "a"
    # One word of its own is not enough to move the read off the record the ranking leads with.
    assert _whole_read_target("Summarize the programme.", _order("7A1B"), TITLES) is None


def _compares(request_text: str) -> bool:
    from app.agents.chat_modes.setup import _MULTI_TARGET_RE

    return bool(_MULTI_TARGET_RE.search(request_text))


def _units(spec: str) -> list[dict]:
    return [
        {"block_web_url": f"https://app.test/record/{r}/preview#blockIndex={i}", "metadata": {"recordId": r}}
        for i, r in enumerate(spec)
    ]


@pytest.mark.parametrize(("request_text", "titles", "named"), [
    # A titled manual with a year, and a title of two document words: one document each.
    ("Summarize the VBI Group Policy Manual 2027.",
     {"a": "VBI-Group-Policy-Manual-2027.pdf", "b": "VBI-Employee-Handbook-2026.pdf"}, {"a"}),
    ("Summarize the report's plan section.", {"a": "Annual Report 2026", "b": "Kelpie Field Log"}, {"a"}),
    # A word every retrieved title shares names none of them.
    ("Summarize the VBI report.", {"a": "VBI Annual Report", "b": "VBI Board Report"}, set()),
    ("Summarize Harbourline and Tidewatch.", TITLES, {"a", "b"}),
    ("Summarise the plan", {"a": "Project Plans", "b": "Audit Report"}, {"a"}),
])
def test_records_are_named_by_a_title_word_no_other_title_has(
    request_text: str, titles: dict[str, str], named: set[str],
) -> None:
    assert _named_records(request_text, titles) == named


def test_the_records_are_the_whole_retrieval_one_per_block_link() -> None:
    units = [
        {"block_web_url": build_block_web_url("https://app.test", r, i), "metadata": {"recordId": r}}
        for i, r in [(0, "a"), (1, "b"), (0, "a"), (2, "a"), (3, "b")]
    ]
    units.append({"block_web_url": "", "metadata": {"recordId": "c"}})
    assert _unit_records(units) == ["a", "b", "a", "b"]


def test_a_read_turn_leads_with_the_best_passage_of_every_large_record() -> None:
    units = _units("aaaaaabbbc")
    ordered, lead = _read_turn_order(units, "a", 1)
    # a is the target; b holds 30 % (kept); c holds 10 % and is not in the first passage (not kept).
    assert [u["metadata"]["recordId"] for u in ordered[:lead]] == ["a", "b"]
    assert ordered[1] is units[6], "b's best passage"
    assert len(ordered) == len(units)


@pytest.mark.parametrize(("spec", "top_n", "named", "lead"), [
    # Every other record among the passages an ordinary turn shows keeps its best passage, whatever its share.
    ("aaaaaaaaab", 10, set(), ["a", "b"]),
    ("aaabaaacad", 8, set(), ["a", "b", "c"]),
    ("aaabaaacad", 5, set(), ["a", "b"]),
    ("aaabaaacad", 3, set(), ["a"]),
    # A record the request names keeps its best passage too, wherever it ranks.
    ("aaaaaaaaab", 3, {"b"}, ["a", "b"]),
])
def test_no_record_an_ordinary_turn_would_show_is_hidden_by_the_read(
    spec: str, top_n: int, named: set[str], lead: list[str],
) -> None:
    ordered, count = _read_turn_order(_units(spec), "a", top_n, named)
    assert [u["metadata"]["recordId"] for u in ordered[:count]] == lead


@pytest.mark.parametrize(("request_text", "titles", "named"), [
    # Versions stay one word.
    ("List all changes in release notes 4.1 and 4.2.", {"a": "Release Notes 4.1", "b": "Release Notes 4.2"}, {"a", "b"}),
    ("Summarize release notes 4.2.", {"a": "Release Notes 4.2", "b": "Release Notes 4.1"}, {"a"}),
    ("Summarize the security standard v3.", {"a": "Security Standard v3", "b": "Security Standard v2"}, {"a"}),
    # A title of function words only is named by them.
    ("Summarize the plan and the summary.", {"a": "Plan", "b": "Summary"}, {"a", "b"}),
    ("Summarize the notes.", {"a": "Notes", "b": "Plan"}, {"a"}),
    # Devanagari titles keep their vowel signs and conjuncts; Hinglish and mixed-script requests name them.
    ("नीति पुस्तिका aur यात्रा नीति dono ka summary do.", {"a": "नीति पुस्तिका 2026", "b": "यात्रा नीति"}, {"a", "b"}),
    ("Summarize नीति पुस्तिका and यात्रा नीति.", {"a": "नीति पुस्तिका 2026", "b": "यात्रा नीति"}, {"a", "b"}),
    ("यात्रा नीति ka poora summary do.", {"a": "यात्रा नीति", "b": "खर्च नीति"}, {"a"}),
    ("Summarize the travel policy (यात्रा नीति).", {"a": "Travel Policy", "b": "यात्रा नीति"}, {"a", "b"}),
    ("Kelpie K5 manual ka poora summary do.", {"a": "Kelpie K5 Manual", "b": "Kelpie K7 Manual"}, {"a"}),
    # A word every title shares names none.
    ("Summarize the Kelpie manual.", {"a": "Kelpie K5 Manual", "b": "Kelpie K7 Manual"}, set()),
])
def test_titles_are_matched_by_whole_words_in_any_script(
    request_text: str, titles: dict[str, str], named: set[str],
) -> None:
    assert _named_records(request_text, titles) == named


def test_a_devanagari_title_has_words() -> None:
    from app.agents.chat_modes.setup import _title_tokens

    assert _title_tokens("यात्रा नीति") == {"यात्रा", "नीति"}
    assert _title_tokens("Release Notes 4.1") == {"release", "note", "4.1"}
    assert _title_tokens("Summary") == {"summary"}


# Single-document requests, each over its title and two neighbours at 7/2/1. The read is lost
# only for the three ambiguous requests below.
SINGLE_R3 = [
    ("Summarize the Policy Manual 2027.", "Policy Manual 2027", ["Policy Manual 2026", "Travel Policy"]),
    ("List every rule in the travel policy.", "Travel Policy", ["Expense Policy", "Policy Manual 2027"]),
    ("Summarize the Q4 report.", "Q4 Report", ["Q3 Report", "Q4 Board Pack"]),
    ("Give me a full summary of the onboarding plan.", "Onboarding Plan", ["Onboarding Notes", "Offboarding Plan"]),
    ("Summarize the plan.", "Plan", ["Notes", "Summary"]),
    ("Summarize the notes from the plan review.", "Plan Review Notes", ["Plan", "Review Checklist"]),
    ("List all action items in the incident postmortem for the outage.", "Outage Postmortem",
     ["Incident Runbook", "Outage Timeline"]),
    ("Summarize the security standard.", "Security Standard v3", ["Security Standard v2", "Security FAQ"]),
    ("List all the risks in the Tidewatch risk register.", "Tidewatch Risk Register",
     ["Tidewatch Programme Notes", "Risk Policy"]),
    ("Summarize the Kelpie K5 manual.", "Kelpie K5 Manual", ["Kelpie K7 Manual", "Kelpie Field Log"]),
    ("Summarize the budget for FY27.", "Budget FY27.xlsx", ["Budget FY26.xlsx", "FY27 Roadmap"]),
    ("Summarize release notes 4.2.", "Release Notes 4.2", ["Release Notes 4.1", "Upgrade Guide"]),
    ("Give me an overview of the employee handbook's leave section.", "Employee Handbook", ["Leave Policy", "Handbook FAQ"]),
    ("Summarize the leave section of the employee handbook.", "Employee Handbook", ["Leave Request Form", "Benefits Guide"]),
    ("List every clause in the Ostrava supply agreement.", "Ostrava Supply Agreement", ["Ostrava Supply Terms", "Supplier Code"]),
    ("Summarize the board minutes from March.", "Board Minutes March", ["Board Minutes February", "Board Pack March"]),
    ("Summarize the March board pack.", "Board Pack March", ["Board Minutes March", "Board Pack February"]),
    ("Summarize the sales deck.", "Sales Deck 2026", ["Sales Playbook", "Marketing Deck"]),
    ("Summarize all the terms of the NDA.", "Mutual NDA", ["NDA Template", "MSA"]),
    ("List all the KPIs in the performance report.", "Performance Report H1", ["KPI Glossary", "Performance Review Guide"]),
    ("Summarize the data retention policy.", "Data Retention Policy", ["Data Classification Policy", "Retention Schedule"]),
    ("Summarize the vendor security questionnaire.", "Vendor Security Questionnaire", ["Vendor List", "Security Policy"]),
    ("Summarize the design doc for search.", "Search Design Doc", ["Search Runbook", "Design Review Notes"]),
    ("Summarize the API changelog.", "API Changelog", ["API Reference", "Changelog Process"]),
    ("Summarize the client onboarding checklist.", "Onboarding Checklist", ["Client FAQ", "Onboarding Plan"]),
    ("Give me a complete summary of the audit.", "Internal Audit 2026", ["Audit Charter", "Audit Findings Tracker"]),
    ("Summarize the summary of findings.", "Summary of Findings", ["Findings Tracker", "Executive Summary"]),
    ("Summarize the executive summary.", "Executive Summary", ["Summary of Findings", "Board Pack"]),
    ("Summarize the notes.", "Notes", ["Plan", "Minutes"]),
    ("Summarize the meeting notes from the Atlas kickoff.", "Atlas Kickoff Notes", ["Atlas Plan", "Kickoff Template"]),
    ("Summarize the Atlas plan's milestones.", "Atlas Plan", ["Atlas Kickoff Notes", "Milestone Tracker"]),
    ("Summarize the Harbourline services overview.", "Harbourline Services Overview",
     ["Harbourline Pricing", "Services Catalogue"]),
    ("Summarize the pricing.", "Harbourline Pricing", ["Harbourline Services Overview", "Pricing Policy"]),
    ("Summarize यात्रा नीति.", "यात्रा नीति", ["नीति पुस्तिका 2026", "खर्च नीति"]),
    ("यात्रा नीति ka poora summary do.", "यात्रा नीति", ["नीति पुस्तिका 2026", "खर्च नीति"]),
    ("Summarize the travel policy (यात्रा नीति).", "Travel Policy", ["यात्रा नीति", "Expense Policy"]),
    ("Summarise the 2027 travel policy.", "Travel Policy 2027", ["Travel Policy 2026", "Expense Policy 2027"]),
    ("Summarize the contract with Acme.", "Acme MSA", ["Acme SOW", "Contract Template"]),
    ("Summarize the Acme statement of work.", "Acme SOW", ["Acme MSA", "Statement Template"]),
    ("List every task in the migration runbook.", "Migration Runbook", ["Migration Plan", "Runbook Index"]),
    ("Summarize the slides from the all hands.", "All Hands Q3 Slides", ["All Hands Q2 Slides", "Q3 Report"]),
    ("Summarize the Q3 all hands slides.", "All Hands Q3 Slides", ["All Hands Q2 Slides", "Q3 Report"]),
    ("Summarize the post-incident review.", "Post-Incident Review INC-2291", ["Incident Review Template", "INC-2291 Timeline"]),
    ("Summarize INC-2291.", "Post-Incident Review INC-2291", ["INC-2291 Timeline", "Incident Review Template"]),
    ("Summarize the readme.", "README.md", ["CONTRIBUTING.md", "CHANGELOG.md"]),
]
# The requests that still get no read, each for a stated reason (the true ambiguous cases).
AMBIGUOUS_R3 = {
    # Names the neighbour titled "यात्रा नीति" by two of its words, the target "Travel Policy" by one.
    "Summarize the travel policy (यात्रा नीति).",
    # Names only a neighbour ("Contract Template", "Statement Template"); the target "Acme MSA" / "Acme SOW" is
    # asked for by an alias the title does not hold.
    "Summarize the contract with Acme.",
    "Summarize the Acme statement of work.",
}


def test_single_document_false_negatives_are_the_ambiguous_ones() -> None:
    lost = {
        request for request, top, neighbours in SINGLE_R3
        if _whole_read_target(request, ["top"] * 7 + ["n0"] * 2 + ["n1"],
                              {"top": top, **{f"n{i}": t for i, t in enumerate(neighbours)}}) is None
    }
    assert lost == AMBIGUOUS_R3, sorted(lost ^ AMBIGUOUS_R3)


def test_two_documents_joined_as_two_get_no_read_whatever_each_title_matched() -> None:
    """The first title matches three words, the second two: joined by "and", they are still two documents."""
    titles = {"a": "Travel Reimbursement Policy", "b": "Expenses Handbook"}
    request = "Summarize the Travel Reimbursement Policy and the Expenses Handbook."
    assert _whole_read_target(request, _order("7A3B"), titles) is None
    # Named alone, the first is still read.
    assert _whole_read_target("Summarize the Travel Reimbursement Policy.", _order("7A3B"), titles) == "a"


def test_the_join_check_is_one_pass_over_long_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.chat_modes import setup
    from app.agents.chat_modes.setup import _joined

    checks = 0
    real = setup._JOINER_MARK_RE

    class _Counting:
        def fullmatch(self, word: str) -> object:
            nonlocal checks
            checks += 1
            return real.fullmatch(word)

    monkeypatch.setattr(setup, "_JOINER_MARK_RE", _Counting())
    first, second = {"tide"}, {"berth"}
    request = " ".join(["tide berth"] * 300)  # every pair adjacent, no joiner anywhere
    assert not _joined(request, first, second)
    # One look per word, plus the tokenising pass: never one per pair of matches (300 x 300).
    assert checks <= 3 * 600, checks
    assert _joined("the tide table and the berth list", first, second)
    assert _joined("the berth list, then the tide table", first, second)
    assert not _joined("the berth list of the tide table", first, second)


def test_two_titles_joined_in_devanagari_are_two_documents() -> None:
    from app.agents.chat_modes.setup import _joined

    assert _joined("travel policy और expenses handbook का सारांश", {"travel", "policy"}, {"expenses", "handbook"})
    assert _joined("travel policy या expenses handbook", {"travel", "policy"}, {"expenses", "handbook"})


QUARTER_PRESS = "Asana Announces Record Third Quarter Fiscal 2023 Revenues.pdf"
SOC_REPORT = "Asana - SOC 3 Report 01-31-24.pdf"


@pytest.mark.parametrize("request_text", [
    "Summarize Asana Q3 report", "Summarize the Asana 3rd quarter report", "Summarize the Asana third quarter report",
])
def test_a_short_quarter_names_the_title_that_spells_it_out(request_text: str) -> None:
    # "report" alone names the SOC 3 report; the quarter names the press release by two words of its own, so the
    # request is about the press release and it is read whole.
    titles = {"a": QUARTER_PRESS, "b": SOC_REPORT}
    assert _whole_read_target(request_text, _order("9A1B"), titles) == "a"


def test_a_named_first_record_is_read_whatever_share_the_retrieval_gave_it() -> None:
    # Live: "Summarize Asana Q3 report" ranked the press release first, but gave it 5 of 16 passages and the SOC
    # report 11. "Q3" names the press release and "report" the SOC report, one word each: the ranking breaks the tie.
    titles = {"a": QUARTER_PRESS, "b": SOC_REPORT}
    live = ["a"] + ["b"] * 11 + ["a"] * 4
    assert _whole_read_target("Summarize Asana Q3 report", live, titles) == "a"
    # Live again, the SOC report's passage ranked first: the quarter still outweighs "report", and a lead by a
    # quarter moves the read off the first record.
    assert _whole_read_target("Summarize Asana Q3 report", ["b", "a"] + ["b"] * 7, titles) == "a"
    # Unnamed, the same split still has no single clear target.
    assert _whole_read_target("Summarize the document", live, titles) is None
    # The SOC report named by three words of its own is read, wherever it ranks.
    assert _whole_read_target("Summarize the SOC 3 report", live, titles) == "b"
    # Joined to another document: no read.
    assert _whole_read_target("Summarize the Q3 results and the SOC report", live, titles) is None


@pytest.mark.parametrize(("request_text", "titles", "order", "expected"), [
    # A quarter outweighs one word, not two: "board pack" names the board pack more strongly than "Q3" the release.
    ("Summarize the Q3 board pack", {"a": "Board Pack Notes", "b": "Third Quarter Press Release"}, "9A1B", "a"),
    ("Summarize the Q3 board pack", {"a": "Board Pack Notes", "b": "Third Quarter Press Release"}, "1B1A8B", None),
    ("Summarize the Q3 SOC report", {"a": SOC_REPORT, "b": "Third Quarter Press Release"}, "9A1B", "a"),
    ("Summarize the Q3 SOC report", {"a": SOC_REPORT, "b": "Third Quarter Press Release"}, "1B1A8B", None),
    # Written out, the quarter weighs the same as "Q3".
    ("Summarize the third quarter board pack", {"a": "Board Pack Notes", "b": "Third Quarter Press Release"}, "9A1B", "a"),
    ("Summarize the 3rd quarter SOC report", {"a": SOC_REPORT, "b": "Third Quarter Press Release"}, "9A1B", "a"),
    # Three words of its own, one short of the margin over the quarter-named first record: no read, not the release.
    ("Summarize the Q3 earnings call transcript", {"a": "Earnings Call Transcript", "b": "Third Quarter Press Release"},
     "1B10A", None),
])
def test_a_quarter_outweighs_one_title_word_but_not_two(
    request_text: str, titles: dict[str, str], order: str, expected: str | None,
) -> None:
    assert _whole_read_target(request_text, _order(order), titles) == expected


@pytest.mark.parametrize(("request_text", "titles"), [
    # The first record's title has no word of its own (its words all sit in the other's), so it is never named; the
    # request splits their words around "and", so it reads neither.
    ("Summarize Third Quarter Results and Q3 Results Board Pack.",
     {"a": "Third Quarter Results", "b": "Q3 Results Board Pack"}),
    ("Summarize Q3 Results and Third Quarter Results Board Pack.",
     {"a": "Third Quarter Results", "b": "Q3 Results Board Pack"}),
    ("Summarize Third Quarter Results and Third Quarter Results Board Pack.",
     {"a": "Third Quarter Results", "b": "Third Quarter Results Board Pack"}),
    ("Summarize the Employee Handbook and the Employee Handbook 2024 Benefits Addendum.",
     {"a": "Employee Handbook", "b": "Employee Handbook 2024 Benefits Addendum"}),
])
@pytest.mark.parametrize("order", ["9A1B", "1B1A8B"])
def test_two_documents_asked_for_together_never_move_the_read_off_the_first(
    request_text: str, titles: dict[str, str], order: str,
) -> None:
    # Whichever title the ranking leads with: the longer one holds every word of the request, so it often does.
    assert _whole_read_target(request_text, _order(order), titles) is None


@pytest.mark.parametrize("request_text", [
    "Summarize Q3 Results Board Pack.",
    # A joiner that does not stand between two titles does not make two documents.
    "Please also summarize the Q3 Results Board Pack.",
    "Summarize the Q3 Results Board Pack, please.",
    "Summarize the Q3 Results Board Pack and note the dates.",
])
def test_one_document_named_alone_moves_the_read_off_the_first(request_text: str) -> None:
    titles = {"a": "Third Quarter Results", "b": "Q3 Results Board Pack"}
    assert _whole_read_target(request_text, _order("9A1B"), titles) == "b"


def test_a_joiner_word_inside_a_request_about_one_document_moves_nothing() -> None:
    live = {"a": QUARTER_PRESS, "b": SOC_REPORT}
    assert _whole_read_target("Summarize the SOC 3 report as well", ["a"] + ["b"] * 11 + ["a"] * 4, live) == "b"
    assert _whole_read_target("Please also summarize Asana Q3 report", ["b", "a"] + ["b"] * 7, live) == "a"
    titles = {"a": "Harbourline Services Overview", "b": "Well-being Policy"}
    assert _whole_read_target("Summarize the well-being policy", _order("9A1B"), titles) == "b"


_TQ = {"a": "Third Quarter Results", "b": "Q3 Results Board Pack"}
_EH = {"a": "Employee Handbook", "b": "Employee Handbook 2024 Benefits Addendum"}


@pytest.mark.parametrize("order", ["9A1B", "1B1A8B"])
@pytest.mark.parametrize(("request_text", "titles"), [
    # A title whose words all sit in the target's, asked for on its own side of the joiner, the target's own words
    # on the other: two documents, whichever the ranking leads with.
    ("Summarize Q3 Results and the board pack.", _TQ),
    ("Summarize the Employee Handbook and the 2024 benefits addendum.", _EH),
    ("Summarize the Employee Handbook and the addendum.", _EH),
    ("Summarize the handbook and the addendum.", _EH),
    # One of the longer title's own words beside the shorter one does not join them into one document.
    ("Summarize the Employee Handbook 2024 and the benefits addendum.", _EH),
    ("Summarize the employee handbook benefits and the addendum.", _EH),
])
def test_a_contained_title_asked_for_beside_the_target_is_a_second_document(
    request_text: str, titles: dict[str, str], order: str,
) -> None:
    assert _whole_read_target(request_text, _order(order), titles) is None


@pytest.mark.parametrize(("request_text", "titles", "order"), [
    # The contained title's words on both sides, or only the target's own words after the joiner: one document.
    ("Summarize the Q3 Results Board Pack, especially the results.", _TQ, "1B1A8B"),
    ("Summarize the Q3 Results Board Pack and note the results.", _TQ, "1B1A8B"),
    ("Summarize the Q3 Results Board Pack and the Q3 outlook.", _TQ, "1B1A8B"),
    ("Summarize the Q3 Results Board Pack and the board decisions.", _TQ, "9A1B"),
    ("Summarize the Employee Handbook 2024 Benefits Addendum and its 2024 updates.", _EH, "9A1B"),
])
def test_a_request_about_the_longer_title_alone_is_read(request_text: str, titles: dict[str, str], order: str) -> None:
    assert _whole_read_target(request_text, _order(order), titles) == "b"


@pytest.mark.parametrize("request_text", ["Summarize Q3", "Summarize the third quarter", "Summarize the 3rd quarter"])
@pytest.mark.parametrize(("order", "expected"), [("9A1B", "a"), ("1A9B", None), ("9B1A", "b")])
def test_every_way_of_writing_a_quarter_picks_the_same_record(request_text: str, order: str, expected: str | None) -> None:
    # Both titles are the third quarter: however the request writes it, it names neither and the share rule decides.
    titles = {"a": "Third Quarter Fiscal Results", "b": "Q3 Launch Plan"}
    assert _whole_read_target(request_text, _order(order), titles) == expected


@pytest.mark.parametrize("request_text", [
    "Summarize Third Quarter Results and Q3 Results.", "Summarize the third quarter and the Q3 report.",
    "Summarize the third quarter and the results.", "Summarize the Q3 and the results.",  # one word of the pair each side
    "Summarize the quarter and the Q3 results.", "Summarize the Q3 and the quarter.",  # a bare word of one title's spelling
])
@pytest.mark.parametrize("order", ["9A1B", "9B1A"])
def test_two_titles_a_quarter_makes_alike_asked_for_as_two_get_no_read(request_text: str, order: str) -> None:
    # Once "third quarter" and "Q3" are one word, neither title is named; the request still asks for both.
    titles = {"a": "Third Quarter Results", "b": "Q3 Results"}
    assert _whole_read_target(request_text, _order(order), titles) is None


@pytest.mark.parametrize("request_text", [
    "Summarize the Q3 results", "Summarize the Q3 results, especially the results.",
    "Summarize the Q3 results, especially the third quarter.",
    "Summarize the Q3 results, especially the quarter.", "Summarize the Q3 results and note the quarter.",
    "Summarize the Q3 results and note the results.",  # a word repeated after the joiner is not a second title
])
@pytest.mark.parametrize("order", ["9A1B", "9B1A"])
def test_one_of_two_titles_alike_asked_for_once_is_read_by_the_share(request_text: str, order: str) -> None:
    titles = {"a": "Third Quarter Results", "b": "Q3 Results"}
    assert _whole_read_target(request_text, _order(order), titles) == order[1].lower()


_ALIKE_AND_SOC = {"a": "Third Quarter Results", "b": "Q3 Results", "c": "SOC 3 Report"}


@pytest.mark.parametrize(("request_text", "order"), [
    ("Summarize the Q3 results.", "8C1A1B"),                          # the pair's words, a first passage of the third
    ("Summarize Third Quarter Results and Q3 Results.", "8C1A1B"),
    ("Summarize the SOC report and the Q3 results.", "9A1B"),         # the pair joined to the third title's own words
])
def test_two_alike_titles_do_not_send_the_read_to_another_record(request_text: str, order: str) -> None:
    assert _whole_read_target(request_text, _order(order), _ALIKE_AND_SOC) is None


_ALIKE_AND_PACK = {"a": "Third Quarter Results", "b": "Q3 Results", "c": "Q3 Results Board Pack"}


@pytest.mark.parametrize("request_text", [
    "Summarize the Q3 Results Board Pack, especially the third quarter.",  # the far side restates the quarter
    "Summarize the Q3 Results Board Pack, especially the results.", "Summarize the Q3 Results Board Pack and note the results.",
    "Summarize the Q3 Results Board Pack and the board decisions.", "Summarize the Q3 Results Board Pack and the Q3 outlook.",
])
@pytest.mark.parametrize("order", ["9C1A", "1C1A8B"])
def test_the_longer_title_holding_the_alike_words_is_read_alone(request_text: str, order: str) -> None:
    assert _whole_read_target(request_text, _order(order), _ALIKE_AND_PACK) == "c"


def test_the_alike_words_and_the_longer_titles_own_words_joined_are_two() -> None:
    assert _whole_read_target("Summarize Q3 Results and the board pack.", _order("9C1A"), _ALIKE_AND_PACK) is None


@pytest.mark.parametrize(("request_text", "titles"), [
    ("Summarize the third quarter board pack", {"a": "Third Quarter Results", "b": "Q3 Results", "c": "Board Pack Notes", "d": "Weekly Status"}),
    ("Summarize the Q3 board pack", {"a": "Third Quarter Results", "b": "Q3 Results", "c": "Board Pack Notes", "d": "Weekly Status"}),
    ("Summarize the Q3 SOC report", {"a": "Third Quarter Results", "b": "Q3 Results", "c": "SOC 3 Report", "d": "Budget Notes"}),
])
def test_a_record_named_by_its_own_words_beside_alike_titles_goes_to_the_named_rule(
    request_text: str, titles: dict[str, str],
) -> None:
    assert _whole_read_target(request_text, _order("8D1C1A"), titles) == "c"


@pytest.mark.parametrize("request_text", [
    "Summarize the Results Board Pack, especially the results.", "Summarize the Results Board Pack and note the results.",
    "Summarize the Results Board Pack and the board decisions.",
])
@pytest.mark.parametrize("order", ["9C1A", "1C1A8B"])
def test_a_title_sharing_some_alike_words_is_read_alone(request_text: str, order: str) -> None:
    titles = {"a": "Third Quarter Results", "b": "Q3 Results", "c": "Results Board Pack"}
    assert _whole_read_target(request_text, _order(order), titles) == "c"


def test_the_alike_pair_named_off_the_ranking_gets_no_read() -> None:
    # "board pack" names neither board pack (they share it); "Q3" names the pair, and the ranking leads with neither.
    titles = {"a": "Third Quarter Results", "b": "Q3 Results", "c": "Board Pack Notes", "d": "Board Pack Agenda",
              "e": "Weekly Status"}
    assert _whole_read_target("Summarize the Q3 board pack", _order("8E1C1A"), titles) is None
    assert _whole_read_target("Summarize the Q3 board pack", _order("8A1C"), titles) is None  # a leads, board pack asked


@pytest.mark.parametrize(("order", "expected"), [("5A5B", None), ("4A4B3C", None), ("9A1B", "a")])
def test_alike_titles_keep_their_own_passages_for_the_share_rule(order: str, expected: str | None) -> None:
    # One candidate to naming, two documents to the share rule: 5 and 5 passages is no 60 % for either.
    titles = {"a": "Third Quarter Results", "b": "Q3 Results", "c": "SOC 3 Report"}
    assert _whole_read_target("Summarize the document", _order(order), titles) == expected


def test_the_third_record_named_by_its_own_words_is_still_read() -> None:
    assert _whole_read_target("Summarize the SOC 3 report", _order("8C1A1B"), _ALIKE_AND_SOC) == "c"


def test_a_short_quarter_in_the_title_matches_the_spelled_request() -> None:
    titles = {"a": "Board Pack Q2", "b": "Board Pack Q4"}
    assert _named_records("Summarize the second quarter board pack", titles) == {"a"}


def test_a_short_quarter_joined_to_another_title_is_two_documents() -> None:
    titles = {"a": QUARTER_PRESS, "b": SOC_REPORT}
    assert _whole_read_target("Summarize the Q3 results and the SOC report", _order("9A1B"), titles) is None


def test_another_quarter_is_not_named_by_the_word_quarter() -> None:
    # A Q4 release does not answer a Q3 request: only "report" names a record (the SOC report), so nothing is read.
    titles = {"a": "Asana Announces Record Fourth Quarter Fiscal 2023 Revenues.pdf", "b": SOC_REPORT}
    assert _whole_read_target("Summarize Asana Q3 report", _order("9A1B"), titles) is None


def test_one_quarter_written_two_ways_names_neither_title() -> None:
    # Both titles are the third quarter, so the quarter names neither; the share rule decides.
    titles = {"a": "Third Quarter Fiscal Results", "b": "Q3 Launch Plan"}
    assert _named_records("Summarize Q3", titles) == set()
    assert _whole_read_target("Summarize Q3", _order("9A1B"), titles) == "a"


def test_the_word_quarter_alone_still_names_the_title_that_has_it() -> None:
    # "quarter" is the press release's word alone: the request is not about the SOC report, so nothing is read whole.
    titles = {"a": SOC_REPORT, "b": QUARTER_PRESS}
    assert _named_records("Summarize the Asana quarter", titles) == {"b"}
    assert _whole_read_target("Summarize the Asana quarter", _order("9A1B"), titles) is None


@pytest.mark.parametrize("request_text", ["Summarize the 3rd report", "Summarize the notes from the meeting on the 3rd"])
def test_an_ordinal_without_quarter_is_not_a_quarter(request_text: str) -> None:
    titles = {"a": "Third Quarter Revenues", "b": "SOC 3 Report"}
    assert "a" not in _named_records(request_text, titles)


_TQ_TITLES = {"a": "Third Quarter Results", "b": "Q3 Results Board Pack"}


_REASON_CASES = [
    ("Summarize the list", [], {}, "no_passages"),
    ("Compare the action plan and the audit report.", ["a"] * 10, {}, "compares"),
    # Two titles named equally, neither the first passage's.
    ("Summarize Alpha Beta", _order("1C5A4B"), {"a": "Alpha Plan", "b": "Beta Plan", "c": "Gamma Notes"},
     "named_tie_off_ranking"),
    ("Summarize the programme.", _order("7A1B"), TITLES, "named_lead_too_small"),
    ("Summarize Q3 Results and the board pack.", _order("9A1B"), _TQ_TITLES, "contained_title_joined"),
    ("Summarize the Harbourline services overview and the Tidewatch notes.", _order("7A2B1C"), TITLES, "named_joined"),
    ("Summarize the Harbourline services overview.", _order("7A1B"), TITLES, "named"),
    ("Summarize the Tidewatch programme notes.", _order("7A1B"), TITLES, "named_off_ranking"),
    ("Summarize the document", _order("6A4B"), {}, "unnamed_split"),
    ("Summarize the document", _order("6A3B1C"), {}, "unnamed_share"),
    # The only title of the quarter asked for is of another year.
    ("Summarize Q3-2024-Board-Pack.pdf", _order("6A2B"), {"a": "Q3-2023-Board-Pack.pdf", "b": "HR Policy"},
     "named_absent"),
    ('Summarize "HR Policy"', _order("6A2B"), {"a": "HR Policy Guide", "b": "HR Policy"}, "exact_name"),
]


@pytest.mark.parametrize(("request_text", "records", "titles", "reason"), _REASON_CASES)
def test_every_decision_says_why(request_text: str, records: list[str], titles: dict[str, str], reason: str) -> None:
    target, why = _whole_read_decision(request_text, records, titles)
    assert why == reason and why in WHOLE_READ_REASONS
    assert target == _whole_read_target(request_text, records, titles)
    assert (target is not None) == (why in {"named", "named_off_ranking", "unnamed_share", "exact_name"})


def test_every_reason_is_reachable() -> None:
    # The cases above cover the whole set: a reason added without a case fails here.
    assert {case[3] for case in _REASON_CASES} == WHOLE_READ_REASONS
