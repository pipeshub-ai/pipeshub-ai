"""A burst holds at most as many writers as a record links people, so no writer of a burst is left without an author edge."""

from __future__ import annotations

import pytest

from app.connectors.core.base.data_processor.record_people import MAX_LINKED_PEOPLE
from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
from app.connectors.sources.slack.team.connector import SlackConnector

CONNECTORS = [SlackConnector, SlackIndividualConnector]


def _said(*users: str) -> list[dict]:
    return [{"ts": f"{1000 + i}.000100", "user": u, "text": "hi"} for i, u in enumerate(users)]


def _writers(burst) -> set[str]:
    return {m["user"] for m in burst.messages}


@pytest.mark.parametrize("cls", CONNECTORS)
def test_a_writer_past_the_limit_starts_a_new_burst(cls) -> None:
    users = [f"U{i}" for i in range(MAX_LINKED_PEOPLE + 1)]
    bursts = cls._detect_bursts(None, _said(*users))
    assert [len(_writers(b)) for b in bursts] == [MAX_LINKED_PEOPLE, 1]
    assert bursts[1].messages[0]["user"] == users[-1]


@pytest.mark.parametrize("cls", CONNECTORS)
def test_writers_up_to_the_limit_stay_in_one_burst_and_a_writer_already_in_it_never_splits_it(cls) -> None:
    users = [f"U{i}" for i in range(MAX_LINKED_PEOPLE)]
    bursts = cls._detect_bursts(None, _said(*users, "U0", users[-1]))
    assert len(bursts) == 1
    assert len(bursts[0].messages) == MAX_LINKED_PEOPLE + 2
