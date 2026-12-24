"""GET /api/v1/progress: nothing about a connector is read for a caller who may not open it."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api import router as api


def _call(*, allowed: bool = True, view: object = None, build_error: Exception | None = None):  # noqa: ANN202
    authorize = AsyncMock(side_effect=None if allowed else HTTPException(status_code=404, detail="This connector was not found"))
    build = AsyncMock(return_value=view, side_effect=build_error)
    return authorize, build, (
        patch.object(api, "authorize_connector_stats", authorize),
        patch.object(api, "build_progress_view", build),
        patch.object(api.org_context, "current_org_id", return_value="org-of-the-token"),
    )


async def _get(patches: tuple, detail: str = "summary") -> dict:
    with patches[0], patches[1], patches[2]:
        return await api.get_connector_progress_endpoint(MagicMock(), "c1", detail, AsyncMock())


async def test_a_caller_who_may_not_open_the_connector_gets_404_and_nothing_is_read() -> None:
    authorize, build, patches = _call(allowed=False)
    with pytest.raises(HTTPException) as refused:
        await _get(patches)
    assert refused.value.status_code == 404
    build.assert_not_awaited()


async def test_the_org_comes_from_the_caller_s_token() -> None:
    authorize, build, patches = _call(view={"connectorId": "c1"})
    assert await _get(patches, "full") == {"success": True, "data": {"connectorId": "c1"}}
    assert authorize.await_args.args[-2:] == ("c1", "org-of-the-token")
    assert build.await_args.args[1:] == ("org-of-the-token", "c1")
    assert build.await_args.kwargs == {"detail": "full"}


async def test_a_connector_removed_after_the_check_is_404() -> None:
    _, _, patches = _call(view=None)
    with pytest.raises(HTTPException) as gone:
        await _get(patches)
    assert gone.value.status_code == 404


async def test_a_failed_read_answers_500_without_the_error_s_text() -> None:
    _, _, patches = _call(build_error=RuntimeError("bolt://neo4j:7687 refused password=hunter2"))
    with pytest.raises(HTTPException) as failed:
        await _get(patches)
    assert failed.value.status_code == 500
    assert "hunter2" not in str(failed.value.detail) and "neo4j" not in str(failed.value.detail)
