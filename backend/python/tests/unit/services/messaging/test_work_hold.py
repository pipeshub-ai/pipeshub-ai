"""The hold a plug-in may put on work (``app/services/messaging/work_hold.py``), and that nothing waits without one."""

from unittest.mock import AsyncMock

import pytest

from app import plugins
from app.services.messaging.work_hold import WORK_HOLD, embedding_held, work_held


@pytest.fixture
def hold(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    gate = AsyncMock()
    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, gate)
    return gate


async def test_without_a_plug_in_nothing_is_ever_held(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(plugins._capabilities, WORK_HOLD, raising=False)
    assert await work_held("org-1") is False
    assert await work_held("org-1", "conn-1", fresh=True, models=True) is False
    assert await embedding_held() is False


async def test_the_plug_in_is_asked_with_what_the_work_needs(hold: AsyncMock) -> None:
    hold.held.return_value = True
    assert await work_held("org-1", "conn-1", models=True) is True
    hold.held.assert_awaited_once_with("org-1", "conn-1", fresh=False, models=True)
    hold.embedding_held.return_value = True
    assert await embedding_held() is True


async def test_work_of_no_organisation_is_not_asked_about(hold: AsyncMock) -> None:
    hold.held.return_value = True
    assert await work_held(None, "conn-1") is False
    hold.held.assert_not_awaited()
