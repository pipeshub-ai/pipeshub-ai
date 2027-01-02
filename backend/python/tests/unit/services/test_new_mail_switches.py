"""The mail added to two long-live inbox notices has its own switch: on, until NOTIFICATION_EVENTS_DISABLED names it."""

from unittest.mock import AsyncMock

import pytest

from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.sharing import ArtifactSharingService
from app.services.llm_gateway.fleet_hold import HoldEntry, notice_document

ENTRY = HoldEntry("pk", "l", "ep1", "ChatX:m@host", 0, "org-1", 3)


@pytest.mark.parametrize(
    ("is_report", "link"),
    [(False, "/artifacts/?tab=shared&artifactId=art-1"), (True, "/artifacts/report/?artifactId=art-1")],
    ids=["a file", "a report"],
)
@pytest.mark.parametrize(("disabled", "template"), [("", "artifact.sharedEmail"), ("artifact.sharedEmail", None)])
@pytest.mark.asyncio
async def test_artifact_share_mail_follows_its_switch(monkeypatch, disabled, template, is_report, link) -> None:
    monkeypatch.delenv("NOTIFICATION_EVENTS_LIVE", raising=False)
    monkeypatch.setenv("NOTIFICATION_EVENTS_DISABLED", disabled)
    graph, notifications = AsyncMock(), AsyncMock()
    graph.get_user_by_user_id.return_value = {"fullName": "Ada"}

    await ArtifactSharingService(graph, notifications)._notify(
        Actor(org_id="org-1", user_id="owner"), "art-1", "report.pdf", ["bob"], is_report=is_report
    )

    kwargs = notifications.publish_notification.await_args.kwargs
    assert kwargs["email_template"] == template
    assert kwargs["recipient_user_ids"] == ["bob"]
    assert kwargs["redirect_link"] == link


def test_provider_hold_notice_has_mail_unless_switched_off(monkeypatch) -> None:
    monkeypatch.delenv("NOTIFICATION_EVENTS_LIVE", raising=False)
    monkeypatch.setenv("NOTIFICATION_EVENTS_DISABLED", "indexing.providerHoldEmail")
    assert "emailIntent" not in notice_document(ENTRY, "enter", now_ms=60_000)

    monkeypatch.delenv("NOTIFICATION_EVENTS_DISABLED")
    document = notice_document(ENTRY, "release", now_ms=60_000)
    assert document["emailIntent"] == {
        "template": "indexing.providerHoldEmail",
        "title": document["title"],
        "message": document["message"],
    }
