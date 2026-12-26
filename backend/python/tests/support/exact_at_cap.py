"""The ``exact_at_cap`` rows' selection, shared by the vector store conftest and its own test (a conftest is never imported
by name). The rows build a corpus of 1.3 x each store's exact-scan cap and run by hand, one store at a time, with
``EXACT_AT_CAP_GATE=1``. Without it they are deselected, not skipped: the store jobs select by store name with ``-k``,
which matches the rows' class names, and fail on any skip."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

GATE_ENV = "EXACT_AT_CAP_GATE"
MARKER = "exact_at_cap"


def deselect_exact_at_cap(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get(GATE_ENV) == "1":
        return
    kept = [item for item in items if item.get_closest_marker(MARKER) is None]
    if len(kept) != len(items):
        config.hook.pytest_deselected(items=[item for item in items if item.get_closest_marker(MARKER) is not None])
        items[:] = kept
