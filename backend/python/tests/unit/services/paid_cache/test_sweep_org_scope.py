"""The retention sweep starts detached, with no org bound, and reads one org's files: it binds that org itself."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.core import org_context
from app.core.org_context import spawn_detached
from app.services.paid_cache import access

if TYPE_CHECKING:
    import pytest


async def test_the_detached_sweep_reads_the_store_inside_the_records_org(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []

    async def sweep(_store: Any, org_id: str, _record_id: str, **_: Any) -> None:  # noqa: ANN401
        seen.append(org_context.bound_org_id())
        assert org_id == "org-1"

    monkeypatch.setattr(access, "sweep_record", sweep)
    run = SimpleNamespace(org_id="org-1", record_id="rec-1")
    await spawn_detached(
        access._sweep(SimpleNamespace(store=None), run, logging.getLogger(__name__)),  # type: ignore[arg-type]
        name="paid-cache-sweep",
    )
    assert seen == ["org-1"]
