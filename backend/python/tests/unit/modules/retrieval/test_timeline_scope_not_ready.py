"""A timeline search refuses a not-ready code-summary scope for the whole request, not period by period."""
from __future__ import annotations

from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops.timeline import timeline_search_response
from app.exceptions.fastapi_responses import Status

pytestmark = pytest.mark.asyncio

REFUSED = {"status": Status.CODE_VECTOR_SCOPE_NOT_READY.value, "status_code": 422, "searchResults": [], "message": "not ready"}


@pytest.mark.parametrize("refused_call", [1, 2, 3])
async def test_one_refused_period_refuses_the_timeline_though_the_others_answered(refused_call: int) -> None:
    """The marker may be set while the periods run: earlier searches are refused, later ones return hits. The request is refused, never answered in part."""
    calls = 0

    async def search(time_range: dict[str, int] | None, limit: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == refused_call:
            return dict(REFUSED)
        return {"status_code": 200, "searchResults": [{"metadata": {"recordId": f"r{calls}", "virtualRecordId": f"v{calls}"}}], "records": [], "virtual_to_record_map": {}}

    result = await timeline_search_response(search, start_ms=1_700_000_000_000, end_ms=1_710_000_000_000, date_field="created")

    assert calls >= refused_call
    assert result is not None and result["status"] == "code_vector_scope_not_ready" and result["status_code"] == 422
    assert not result.get("searchResults")


async def test_a_timeline_with_no_refusal_is_answered_as_before() -> None:
    async def search(time_range: dict[str, int] | None, limit: int) -> dict[str, Any]:
        return {"status_code": 200, "searchResults": [], "records": [], "virtual_to_record_map": {}}

    result = await timeline_search_response(search, start_ms=1_700_000_000_000, end_ms=1_710_000_000_000, date_field="created")

    assert result is None or result.get("status") != "code_vector_scope_not_ready"
