"""What a connector delete tells people: a long or retried delete is done, one keeps failing, one was put back."""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services import storage_release
from app.connectors.services.delete_notices import (
    DONE_AFTER_MS,
    DeleteNotices,
    intent_fields,
)
from app.connectors.services.storage_release import (
    list_pending_storage_releases,
    record_pending_storage_release,
    release_connector_storage,
)

from .test_storage_release_finisher import Config

NOW = 10 * 24 * 60 * 60 * 1000
ORG, CID, USER = "org1", "c1", "u1"
APP = {"_key": CID, "name": "Team Drive", "type": "Drive", "scope": "team"}

pytestmark = pytest.mark.asyncio


@pytest.fixture
def sent() -> list[dict[str, Any]]:
    return []


@pytest.fixture
def notices(sent: list[dict[str, Any]]) -> DeleteNotices:
    async def publish(message: dict[str, Any]) -> bool:
        payload = message.get("payload")
        sent.append(payload["notification"] if isinstance(payload, dict) and "notification" in payload else message)
        return True

    return DeleteNotices(SimpleNamespace(publish_notification=publish), MagicMock())


@pytest.fixture(autouse=True)
def _release_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_release, "delete_connector_schemas", AsyncMock(return_value=True))
    monkeypatch.setattr(storage_release, "retire_connector_epoch", AsyncMock(return_value=True))


def _helper(completed: bool) -> Any:  # noqa: ANN401
    return SimpleNamespace(release_connector_storage=AsyncMock(return_value=SimpleNamespace(completed=completed)))


async def _recorded(age_ms: int, **fields: Any) -> Config:  # noqa: ANN401
    config = Config()
    if fields:
        fields["deleteStartedAt"] = NOW - age_ms
    await record_pending_storage_release(config, org_id=ORG, connector_id=CID, now_ms=NOW - age_ms, **fields)
    return config


async def _release(config: Config, notices: DeleteNotices, *, completed: bool = True) -> bool:
    return await release_connector_storage(
        MagicMock(), _helper(completed), config, org_id=ORG, connector_id=CID, now_ms=lambda: NOW, notices=notices,
    )


async def test_a_quick_delete_sends_nothing(notices: DeleteNotices, sent: list) -> None:
    assert await _release(await _recorded(DONE_AFTER_MS - 1, **intent_fields(APP, USER)), notices) is True
    assert sent == []


async def test_a_long_delete_tells_whoever_asked_in_the_connectors_org(notices: DeleteNotices, sent: list) -> None:
    assert await _release(await _recorded(DONE_AFTER_MS + 1, **intent_fields(APP, USER)), notices) is True

    [notice] = sent
    assert (notice["orgId"], notice["type"], notice["severity"]) == (ORG, "CONNECTOR_SUCCESS", "success")
    assert (notice["recipientUserIds"], notice["recipientRoles"]) == ([USER], [])
    assert notice["title"] == "Team Drive removed"
    assert notice["redirectLink"] == "workspace/connectors/team/?connectorType=Drive"


async def test_a_retried_delete_is_told_when_done_however_quick(notices: DeleteNotices, sent: list) -> None:
    config = await _recorded(0, **intent_fields(APP, USER))
    assert await _release(config, notices, completed=False) is False
    assert await _release(config, notices) is True
    assert [n["type"] for n in sent] == ["CONNECTOR_SUCCESS"]


async def test_the_third_failure_tells_whoever_asked_and_the_admins_once(notices: DeleteNotices, sent: list) -> None:
    config = await _recorded(0, **intent_fields(APP, USER))
    for _ in range(5):
        assert await _release(config, notices, completed=False) is False

    [notice] = sent
    assert (notice["orgId"], notice["type"], notice["severity"]) == (ORG, "CONNECTOR_WARNING", "warning")
    assert (notice["recipientUserIds"], notice["recipientRoles"]) == ([USER], ["admin"])
    assert (await list_pending_storage_releases(config))[0]["attempts"] == 5


async def test_an_intent_without_the_connectors_details_sends_nothing(notices: DeleteNotices, sent: list) -> None:
    """A knowledge base, or a delete recorded before these fields existed."""
    config = await _recorded(DONE_AFTER_MS + 1)
    for _ in range(3):
        await _release(config, notices, completed=False)
    assert await _release(config, notices) is True
    assert sent == []


async def test_a_reverted_delete_tells_whoever_asked(notices: DeleteNotices, sent: list) -> None:
    await notices.reverted(ORG, {**APP, "orgId": ORG}, USER)
    await notices.reverted(ORG, APP, None)  # nobody to tell

    [notice] = sent
    assert (notice["orgId"], notice["type"], notice["severity"]) == (ORG, "CONNECTOR_WARNING", "error")
    assert notice["recipientUserIds"] == [USER]
    assert notice["title"] == "Team Drive could not be removed"


async def test_the_reconciler_counts_a_failed_finish_toward_the_stuck_notice(notices: DeleteNotices, sent: list) -> None:
    config = await _recorded(0, **intent_fields(APP, USER))
    reconciler = storage_release.StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=MagicMock(), config_service=config, lock=MagicMock(), notices=notices,
    )
    for _ in range(3):
        [intent] = await list_pending_storage_releases(config)
        await reconciler._reschedule(intent, NOW)
    assert [n["type"] for n in sent] == ["CONNECTOR_WARNING"]


async def test_a_redelivered_delete_keeps_the_first_requests_details(
    notices: DeleteNotices, sent: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The app row is gone when a redelivery records its own entry: the first request's details stay."""
    ids = itertools.count()
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex=f"r{next(ids)}"))
    config = await _recorded(DONE_AFTER_MS + 1, **intent_fields(APP, USER))
    await record_pending_storage_release(config, org_id=ORG, connector_id=CID, now_ms=NOW, **intent_fields(None, USER))

    assert await _release(config, notices) is True

    assert [(n["type"], n["title"]) for n in sent] == [("CONNECTOR_SUCCESS", "Team Drive removed")]


async def test_a_redelivery_does_not_restart_the_failure_count(
    notices: DeleteNotices, sent: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = itertools.count()
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex=f"r{next(ids)}"))
    config = await _recorded(0, **intent_fields(APP, USER))
    for _ in range(3):
        await _release(config, notices, completed=False)
    await record_pending_storage_release(config, org_id=ORG, connector_id=CID, now_ms=NOW, **intent_fields(None, USER))
    for _ in range(3):
        await _release(config, notices, completed=False)

    assert [n["type"] for n in sent] == ["CONNECTOR_WARNING"]
    assert (await list_pending_storage_releases(config))[0]["attempts"] == 6
