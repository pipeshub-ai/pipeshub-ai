"""A figure the model writes as a source link's text stays readable in the text shown while a run goes on."""

import pytest

from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("Closed [527](ref1) tickets.", "Closed 527 [1](ref1) tickets."),
        ("Closed [1,250](ref1) tickets.", "Closed 1,250 [1](ref1) tickets."),
        ("See [124](ref124).", "See [1](ref124)."),  # the source's own number
        ("[100](ref100) [101](ref101)", "[1](ref100) [2](ref101)"),
        ("See [99](ref2). Closed [100](ref1) tickets.", "See [99](ref2). Closed 100 [1](ref1) tickets."),
        ("See [526](ref2). Closed [527](ref1).", "See 526 [1](ref2). Closed 527 [2](ref1)."),
        ("[" + "7" * 5000 + "](ref1)", "7" * 5000 + " [1](ref1)"),
        ("See [2](ref1) and [12](ref5).", "See [2](ref1) and [12](ref5)."),  # badges
    ],
)
def test_a_figure_keeps_its_place_in_front_of_the_badge(written: str, shown: str) -> None:
    once = TranscriptCollector._prenormalize_source_citations(written)
    assert once == shown
    assert TranscriptCollector._prenormalize_source_citations(once) == shown


def test_a_hundred_badges_keep_their_numbers_when_read_again() -> None:
    once = TranscriptCollector._prenormalize_source_citations(" ".join(f"[source](ref{n})" for n in range(500, 602)))
    assert once.endswith("[99](ref598) [100](ref599) [101](ref600) [102](ref601)")
    assert TranscriptCollector._prenormalize_source_citations(once) == once
