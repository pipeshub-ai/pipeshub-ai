"""The cited source's own name, written as a citation's link text, is not left loose in the sentence.

Models write "[FDA guidance](ref1)" where the prompt asks for "[source](ref1)". Keeping every descriptive link text
(P4.11 CR-1) then printed "… are the enforceable requirements. FDA guidance [1]"."""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.utils.citations import _MD_LINK_PATTERN, _renumber_citation_links

FDA = {"title": "Guidance for Industry", "url": "https://www.fda.gov/media/119267/download"}
CFR = {"title": "21 CFR 211.68 -- Automatic, mechanical, and electronic equipment.", "url": "https://ecfr.gov/x"}
MEDLINE = {"title": "Malaria: MedlinePlus Medical Encyclopedia", "url": "https://nlm.nih.gov/medlineplus/1"}
CDC = {"title": "Malaria - CDC Yellow Book, 2026 edition", "url": "https://ncbi.nlm.nih.gov/books/2"}
TRAVEL = {"title": "qa-travel-policy.md", "url": "https://app.test/record/r1/preview", "internal": True}
GOWNS = {"title": "gown_inventory_notes.txt", "url": "https://app.test/record/r2/preview", "internal": True}
TICKET = {"title": "NW-118: Login crash", "url": "https://app.test/record/r3/preview", "internal": True}


def _shown(text: str, *sources: dict[str, Any]) -> str:
    """``text`` as renumbered, each badge as a bare ``[N]``."""
    citations = [
        {"chunkIndex": i, "citationType": "vectordb|document" if s.get("internal") else "web|url",
         "metadata": {"recordName": s["title"], "webUrl": s["url"]}}
        for i, s in enumerate(sources, 1)
    ]
    refs = {f"ref{i}": s["url"] for i, s in enumerate(sources, 1)}
    numbers = {s["url"]: i for i, s in enumerate(sources, 1)}
    out = _renumber_citation_links(text, list(re.finditer(_MD_LINK_PATTERN, text)), numbers, ref_to_url=refs, citations=citations)
    for url, number in numbers.items():
        out = out.replace(f"[{number}]({url})", f"[{number}]")
    return out


@pytest.mark.parametrize(
    ("text", "sources", "shown"),
    [
        ("The rules are enforceable. [FDA guidance](ref1) [FDA guidance, scope and status](ref2)\n\nNext.",
         (FDA, {"title": "Scope and Status of FDA Guidance", "url": "https://www.fda.gov/media/2"}),
         "The rules are enforceable. [1] [2]\n\nNext."),
        ("- **Validate systems.** Keep records. [21 CFR 211.68](ref1)", (CFR,), "- **Validate systems.** Keep records. [1]"),
        ("The stock is 60 gowns. [gown inventory note](ref1)", (GOWNS,), "The stock is 60 gowns. [1]"),
        ("Ask your **line manager.** [Travel policy](ref1)", (TRAVEL,), "Ask your **line manager.** [1]"),
        ("There are 60 gowns. [gown inventory note](ref1) The limit is 80.", (GOWNS,), "There are 60 gowns. [1] The limit is 80."),
        ("| Gowns | There are 60. [Gown inventory](ref1) |", (GOWNS,), "| Gowns | There are 60. [1] |"),
        ("Are the rules enforceable? [FDA guidance](ref1)", (FDA,), "Are the rules enforceable? [1]"),
        ("规则可以执行吗？ [FDA guidance](ref1)", (FDA,), "规则可以执行吗？ [1]"),
        ("Keep records! [21 CFR 211.68](ref1)", (CFR,), "Keep records! [1]"),
    ],
)
def test_after_a_finished_sentence_only_the_badge_is_left(text: str, sources: tuple[dict[str, Any], ...], shown: str) -> None:
    assert _shown(text, *sources) == shown


def test_run_on_from_the_sentence_the_name_goes_in_brackets() -> None:
    text = "It is spread by *Anopheles* mosquitoes [MedlinePlus](ref1).\nTake preventive medicine [CDC Yellow Book](ref2)."
    assert _shown(text, MEDLINE, CDC) == (
        "It is spread by *Anopheles* mosquitoes (MedlinePlus) [1].\nTake preventive medicine (CDC Yellow Book) [2]."
    )


def test_a_site_and_a_kind_of_document_name_the_source_too() -> None:
    label = {"title": "Metformin tablets, for oral use", "url": "https://www.accessdata.fda.gov/label"}
    assert _shown("Firms must keep audit trails [FDA guidance](ref1).", label) == "Firms must keep audit trails (FDA guidance) [1]."


def test_before_a_next_sentence_the_name_goes_in_brackets() -> None:
    assert _shown("Records are kept. [FDA guidance](ref1) Section 5 explains.", FDA) == (
        "Records are kept. (FDA guidance) [1] Section 5 explains."
    )


@pytest.mark.parametrize(
    ("text", "sources", "shown"),
    [
        # Part of the sentence.
        ("Limits are set by the [Travel policy](ref1).", (TRAVEL,), "Limits are set by the Travel policy [1]."),
        ("[Travel policy](ref1) sets the limits.", (TRAVEL,), "Travel policy [1] sets the limits."),
        ("It changed. [Travel policy](ref1) now sets it.", (TRAVEL,), "It changed. Travel policy [1] now sets it."),
        # The start of a line, a list item or what follows a colon.
        ("1. [Travel policy](ref1)\n2. [Gown inventory](ref2)", (TRAVEL, GOWNS), "1. Travel policy [1]\n2. Gown inventory [2]"),
        ("Files found:\n- [Travel policy](ref1)", (TRAVEL,), "Files found:\n- Travel policy [1]"),
        ("Two files: [Travel policy](ref1)", (TRAVEL,), "Two files: Travel policy [1]"),
        ("Limits apply (see [Travel policy](ref1))", (TRAVEL,), "Limits apply (see Travel policy [1])"),
        ("Please review [Travel policy](ref1).", (TRAVEL,), "Please review Travel policy [1]."),
        ("For details, consult the [Travel policy](ref1).", (TRAVEL,), "For details, consult the Travel policy [1]."),
        # An id or a file name is what was asked for.
        ("One ticket is open. [NW-118](ref1)", (TICKET,), "One ticket is open. NW-118 [1]"),
        ("One file matches. [qa-travel-policy.md](ref1)", (TRAVEL,), "One file matches. qa-travel-policy.md [1]"),
        # Not the source's name: it may be the answer.
        ("The owner is new. [Lena Fischer](ref1)", (TRAVEL,), "The owner is new. Lena Fischer [1]"),
        ("Who approves it? [Travel policy owner](ref1)", (TRAVEL,), "Who approves it? Travel policy owner [1]"),
        ("Some rules, e.g. [Travel policy](ref1)", (TRAVEL,), "Some rules, e.g. Travel policy [1]"),
        # The answer, starting with a word of the source's name.
        ("Please note this. [Travel is not reimbursable](ref1).", (TRAVEL,), "Please note this. Travel is not reimbursable [1]."),
        ("Note this. [Travel policy, not the handbook, applies](ref1).", (TRAVEL,),
         "Note this. Travel policy, not the handbook, applies [1]."),
        ("Please note this. [Travel policy, reimbursement denied](ref1).", (TRAVEL,),
         "Please note this. Travel policy, reimbursement denied [1]."),
        # The subject of the next sentence, a clause after it.
        ("It changed. [Travel policy](ref1), however, still sets the limits.", (TRAVEL,),
         "It changed. Travel policy [1], however, still sets the limits."),
        # A file name with a one-letter extension.
        ("One file matches. [main.c](ref1)", ({"title": "main.c", "url": "https://app.test/record/r4/preview", "internal": True},),
         "One file matches. main.c [1]"),
        ("One file matches. [`main.c`](ref1)", ({"title": "main.c", "url": "https://app.test/record/r4/preview", "internal": True},),
         "One file matches. `main.c` [1]"),
        # File names with no extension, and dotfiles.
        ("One file matches. [`Dockerfile`](ref1)", ({"title": "Dockerfile", "url": "https://app.test/record/r5/preview", "internal": True},),
         "One file matches. `Dockerfile` [1]"),
        ("One file matches. [Dockerfile](ref1)", ({"title": "Dockerfile", "url": "https://app.test/record/r5/preview", "internal": True},),
         "One file matches. Dockerfile [1]"),
        ("One file matches. [.gitignore](ref1)", ({"title": ".gitignore", "url": "https://app.test/record/r6/preview", "internal": True},),
         "One file matches. .gitignore [1]"),
        # A period that ends an abbreviation, not the sentence.
        ("Figures came from Acme Inc. [Acme annual report](ref1).",
         ({"title": "Acme annual report 2025", "url": "https://app.test/record/r7/preview", "internal": True},),
         "Figures came from Acme Inc. Acme annual report [1]."),
    ],
)
def test_text_the_answer_needs_stays_as_written(text: str, sources: tuple[dict[str, Any], ...], shown: str) -> None:
    assert _shown(text, *sources) == shown
