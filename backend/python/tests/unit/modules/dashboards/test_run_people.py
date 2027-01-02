"""The people chosen for a turn limit what a preview counts; what cannot be read is no number and no wider count."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.dashboards import tools
from tests.unit.modules.dashboards import in_run
from tests.unit.modules.dashboards.in_run import dashboard
from tests.unit.modules.dashboards.test_run_states import WORLD

PEOPLE = [{"role": "assignee", "ids": ["me"]}]


def _scope(records: list[str], early: Any = None) -> Any:  # noqa: ANN401
    return SimpleNamespace(early=early, checked={f"v-{r}": r for r in records})


@pytest.mark.parametrize(("answer", "value"), [
    (_scope(["c-team-000", "c-app-000"]), 2.0), (_scope([]), 0.0), (_scope([], {"status": "error"}), None), (SimpleNamespace(early=None, checked=None), None), (RuntimeError("down"), None),
], ids=["two", "none", "early", "unchecked", "outage"])
async def test_a_preview_counts_inside_the_people_of_the_turn(monkeypatch: pytest.MonkeyPatch, answer: Any, value: float | None) -> None:  # noqa: ANN401
    with in_run.offering(monkeypatch):
        context = in_run.chat(in_run.Store(WORLD), filters={"people": PEOPLE})
        ask = AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)
        context.tool_state["retrieval_service"] = SimpleNamespace(allowed_scope=ask)
        context.tool_state["user_info"] = {"userId": context.user_id, "orgId": context.org_id}
        got = await tools.PreviewTool(context).execute(definition=dashboard())
    tile = got.data["tiles"][0] if got.success else {"error": got.error}
    assert ask.await_count, "the filter was read"
    assert tile.get("value") == value
    if value is None:
        assert tile.get("status") == "failed"
