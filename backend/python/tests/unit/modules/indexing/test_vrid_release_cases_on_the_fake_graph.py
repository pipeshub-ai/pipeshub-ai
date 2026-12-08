"""The cases the real-store suites run (``tests/integration/graph_db/vrid_mapping_release_cases.py``), run on the in-memory graph.

They keep those cases honest where no store is available: a case that cannot pass here would not pass on a real one."""
from __future__ import annotations

import pytest

from app.services.vector_db import membership
from tests.integration.graph_db import vrid_mapping_release_cases as cases
from tests.support.vrid_release_world import FakeGraph


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(membership, "EMPTY_CONFIRM_DELAY_SECONDS", 0)


def _graph() -> FakeGraph:
    return FakeGraph([])


async def test_an_abandoned_mapping_row_is_removed() -> None:
    await cases.an_abandoned_mapping_row_is_removed(_graph(), cases.unscoped)


async def test_removing_by_a_key_field_is_refused() -> None:
    await cases.removing_by_a_key_field_is_refused(_graph(), cases.unscoped)


async def test_the_release_of_an_abandoned_copy_leaves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.the_release_of_an_abandoned_copy_leaves_nothing(_graph(), cases.unscoped, monkeypatch)


async def test_a_failed_purge_leaves_a_tombstone() -> None:
    await cases.a_failed_purge_leaves_a_tombstone(_graph(), cases.unscoped)
