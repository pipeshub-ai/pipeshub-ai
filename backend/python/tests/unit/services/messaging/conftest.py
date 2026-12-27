"""Settings the messaging unit tests share."""

from __future__ import annotations

import pytest

from app import plugins
from app.services.messaging import dead_letters


@pytest.fixture(autouse=True)
def _repurge_chain_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The paid-result re-purge tests drive the delayed hops, which are published only when the operator turns the
    chain on (``PAID_RESULT_REPURGE_CHAIN``); the default-off behaviour is tested by deleting the variable."""
    monkeypatch.setenv("PAID_RESULT_REPURGE_CHAIN", "true")


@pytest.fixture(autouse=True)
def _no_dead_letter_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Importing a service's main in another test leaves its plug-ins' store behind, never started: it refuses to keep."""
    monkeypatch.delitem(plugins._capabilities, dead_letters.DEAD_LETTERS, raising=False)
