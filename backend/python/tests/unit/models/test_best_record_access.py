"""The access path a record's details show is the highest role, and on equal roles the nearest path, whatever order the store lists them in."""
from __future__ import annotations

import itertools

import pytest

from app.models.permission import best_record_access

DIRECT_AND_TEAM = [{"type": "KNOWLEDGE_BASE", "role": "READER"}, {"type": "KNOWLEDGE_BASE_TEAM", "role": "READER"}]


@pytest.mark.parametrize("access", list(itertools.permutations(DIRECT_AND_TEAM)))
def test_a_direct_grant_and_a_team_grant_of_equal_role_show_the_direct_grant(access: tuple) -> None:
    assert best_record_access(list(access), None)["type"] == "KNOWLEDGE_BASE"


@pytest.mark.parametrize("access", list(itertools.permutations(
    [{"type": "DIRECT", "role": "READER"}, {"type": "GROUP", "role": "READER"}, {"type": "ORGANIZATION", "role": "COMMENTER"}])))
def test_equal_roles_show_the_users_own_grant(access: tuple) -> None:
    assert best_record_access(list(access), None)["type"] == "DIRECT"


def test_a_higher_role_still_wins_over_a_nearer_path() -> None:
    access = [{"type": "DIRECT", "role": "READER"}, {"type": "KNOWLEDGE_BASE_TEAM", "role": "WRITER"}]
    assert best_record_access(access, None) == {"type": "KNOWLEDGE_BASE_TEAM", "role": "WRITER"}


def test_an_unlisted_path_ranks_after_every_listed_one() -> None:
    assert best_record_access([{"type": "CONNECTOR", "role": "READER"}, {"type": "KNOWLEDGE_BASE_TEAM", "role": "READER"}], None)["type"] == "KNOWLEDGE_BASE_TEAM"
