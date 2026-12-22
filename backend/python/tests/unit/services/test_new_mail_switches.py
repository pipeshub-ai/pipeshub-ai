"""The mail added to two long-live inbox notices has its own switch: on, until NOTIFICATION_EVENTS_DISABLED names it."""


from app.services.llm_gateway.fleet_hold import HoldEntry, notice_document

ENTRY = HoldEntry("pk", "l", "ep1", "ChatX:m@host", 0, "org-1", 3)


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
