"""The process-wide state of the cleanup of gone nodes (connector_stats._tidied, kg.gone's cursor and pace) is reset for every test (tests/conftest.py)."""
from __future__ import annotations

from app.services.graph_db.postgres import connector_stats
from app.services.graph_db.postgres.kg import gone


def test_a_test_that_leaves_cleanup_state_behind() -> None:
    connector_stats._tidied.add("org-left")
    gone._cursor["org-left"] = 7
    gone._due["org-left"] = 1e12
    gone._fast.add("org-left")


def test_the_next_test_starts_without_it() -> None:
    assert not connector_stats._tidied and not gone._cursor and not gone._due and not gone._fast
