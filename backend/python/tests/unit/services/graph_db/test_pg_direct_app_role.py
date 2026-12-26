"""The PostgreSQL role walk reads several direct grants as the other engines do: the highest wins, whatever the order they come back in."""
from __future__ import annotations

import itertools

import pytest

from app.services.graph_db.postgres.permissions import _direct_app_role


@pytest.mark.parametrize(("roles", "expected"), [
    (["READER", "OWNER"], "OWNER"),
    (["OWNER", "READER"], "OWNER"),
    (["READER", "WRITER"], "WRITER"),
    (["WRITER", "READER"], "WRITER"),
    (["READER"], "READER"),
    ([], None),
])
def test_the_highest_connector_grant_wins_in_any_order(roles: list[str], expected: str | None) -> None:
    assert _direct_app_role(roles, "ONEDRIVE") == expected


@pytest.mark.parametrize("order", list(itertools.permutations(["READER", "WRITER", "OWNER"])))
def test_the_order_of_the_rows_does_not_matter(order: tuple[str, ...]) -> None:
    assert _direct_app_role(list(order), "ONEDRIVE") == "OWNER"


def test_a_collection_reads_only_the_roles_it_carries() -> None:
    assert _direct_app_role(["EDITOR", "READER"], "KB") == "READER"
    assert _direct_app_role(["EDITOR"], "KB") is None
    assert _direct_app_role(["EDITOR", "READER"], "ONEDRIVE") == "EDITOR"
