"""A figure the model writes as a source link's text stays readable in the text shown while a run goes on."""

import pytest

from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("Closed [527](ref1) tickets.", "Closed 527 [1](ref1) tickets."),
        ("Closed [1,250](ref1) tickets.", "Closed 1,250 [1](ref1) tickets."),
        ("See [124](ref124).", "See [1](ref124)."),  # the source's own number
        ("See [2](ref1) and [12](ref5).", "See [2](ref1) and [12](ref5)."),  # badges
    ],
)
def test_a_figure_keeps_its_place_in_front_of_the_badge(written: str, shown: str) -> None:
    once = TranscriptCollector._prenormalize_source_citations(written)
    assert once == shown
    assert TranscriptCollector._prenormalize_source_citations(once) == shown
