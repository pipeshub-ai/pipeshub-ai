"""Outlook mails carry their own state (read, flag, importance) from what the delta read selects; both Outlook
connectors are listed as writers, so the store gets it. A read or flag change is written without re-indexing the mail
and without listing its attachments again."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.email_address import EmailAddress
from msgraph.generated.models.followup_flag import FollowupFlag
from msgraph.generated.models.followup_flag_status import FollowupFlagStatus
from msgraph.generated.models.importance import Importance
from msgraph.generated.models.message import Message
from msgraph.generated.models.recipient import Recipient

from app.config.constants.arangodb import Connectors
from app.connectors.sources.microsoft.common.outlook_constants import (
    OutlookAPIFields,
    OutlookSyncPointKeys,
)
from app.connectors.sources.microsoft.common.outlook_folders import (
    IMMUTABLE_ID_TYPE,
    carries_mail_state,
    mail_state_fields,
)
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from app.models import mail_state
from app.models.entities import MailRecord, OriginTypes, RecordType
from tests.support.data_store import runs_in_its_transaction

SENT = datetime(2026, 3, 1, 9, 5, tzinfo=timezone.utc)


def _message(**overrides: object) -> Message:
    fields: dict[str, object] = {
        "id": "msg-1", "subject": "Quote", "change_key": "ck", "body_preview": "hi", "web_link": "https://outlook/msg-1",
        "from_": Recipient(email_address=EmailAddress(address="maria@acme.com")),
        "to_recipients": [Recipient(email_address=EmailAddress(address="ops@acme.com"))], "cc_recipients": [],
        "conversation_id": "conv-1", "has_attachments": True, "is_draft": False, "sent_date_time": SENT,
        "received_date_time": SENT, "last_modified_date_time": SENT, "created_date_time": SENT,
        "is_read": False, "flag": FollowupFlag(flag_status=FollowupFlagStatus.Flagged), "importance": Importance.High,
    }
    fields.update(overrides)
    return Message(**fields)


class TestStateFromGraph:
    def test_the_delta_read_selects_the_state(self) -> None:
        assert {"isRead", "flag", "importance"} <= set(OutlookAPIFields.MESSAGE_SELECT_FIELDS)

    def test_a_mail_gives_the_stored_forms(self) -> None:
        assert mail_state_fields(_message()) == {"is_read": False, "flag_status": "FLAGGED", "importance": "HIGH"}

    @pytest.mark.parametrize(("status", "stored"), [
        (FollowupFlagStatus.NotFlagged, "NONE"), (FollowupFlagStatus.Complete, "COMPLETE"),
        (FollowupFlagStatus.Flagged, "FLAGGED"),
    ])
    def test_every_flag_status_graph_documents_is_stored(self, status: FollowupFlagStatus, stored: str) -> None:
        assert mail_state_fields(_message(flag=FollowupFlag(flag_status=status)))["flag_status"] == stored

    @pytest.mark.parametrize(("importance", "stored"), [
        (Importance.Low, "LOW"), (Importance.Normal, "NORMAL"), (Importance.High, "HIGH"),
    ])
    def test_every_importance_graph_documents_is_stored(self, importance: Importance, stored: str) -> None:
        assert mail_state_fields(_message(importance=importance))["importance"] == stored

    def test_every_stored_value_is_one_the_mails_rule_accepts(self) -> None:
        for status in FollowupFlagStatus:
            assert mail_state_fields(_message(flag=FollowupFlag(flag_status=status)))["flag_status"] in mail_state.MAIL_FLAG_STATUSES
        for importance in Importance:
            assert mail_state_fields(_message(importance=importance))["importance"] in mail_state.MAIL_IMPORTANCES

    def test_what_graph_did_not_return_stays_unknown(self) -> None:
        assert set(mail_state_fields(_message(is_read=None, flag=None, importance=None)).values()) == {None}
        assert mail_state_fields(_message(flag=FollowupFlag()))["flag_status"] is None

    def test_a_value_graph_does_not_document_stays_unknown(self) -> None:
        fields = mail_state_fields(_message(flag=FollowupFlag(flag_status="pinned"), importance="urgent"))
        assert fields["flag_status"] is None and fields["importance"] is None


def _mail(connector: Connectors, **state: object) -> MailRecord:
    return MailRecord(id="r1", org_id="org-1", record_name="Quote", record_type=RecordType.MAIL, external_record_id="m1",
                      version=0, origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="conn-1",
                      thread_id="conv-1", **state)


class TestWriterGate:
    def test_both_outlook_connectors_are_writers(self) -> None:
        assert {Connectors.OUTLOOK, Connectors.OUTLOOK_INDIVIDUAL} <= mail_state.MAIL_STATE_WRITERS

    def test_a_writer_writes_known_values_and_leaves_unknown_out(self) -> None:
        doc = _mail(Connectors.OUTLOOK, is_read=False, flag_status="NONE").to_arango_record()
        assert (doc["isRead"], doc["flagStatus"]) == (False, "NONE")
        assert "importance" not in doc and "attachmentNames" not in doc and "listId" not in doc

    def test_a_connector_not_listed_writes_no_state(self) -> None:
        doc = _mail(Connectors.GOOGLE_MAIL, is_read=True, flag_status="FLAGGED", importance="HIGH").to_arango_record()
        assert not set(mail_state.MAIL_STATE_PROPERTIES.values()) & set(doc)

    def test_a_mail_carries_state_only_when_a_writer_read_some(self) -> None:
        assert carries_mail_state(_mail(Connectors.OUTLOOK, is_read=False))
        assert not carries_mail_state(_mail(Connectors.OUTLOOK))
        assert not carries_mail_state(_mail(Connectors.GOOGLE_MAIL, is_read=False))


def _processor() -> MagicMock:
    processor = MagicMock()
    processor.org_id = "org-1"
    return processor


def _team() -> OutlookConnector:
    return OutlookConnector(
        logging.getLogger("t"), _processor(), runs_in_its_transaction(MagicMock()), MagicMock(), "conn-1", "team", "u-1",
    )


def _personal() -> OutlookIndividualConnector:
    return OutlookIndividualConnector(
        logger=logging.getLogger("t"), data_entities_processor=_processor(),
        data_store_provider=runs_in_its_transaction(MagicMock()), config_service=MagicMock(),
        connector_id="conn-1", scope="PERSONAL", created_by="u-1",
    )


def _ready(c: OutlookConnector | OutlookIndividualConnector) -> OutlookConnector | OutlookIndividualConnector:
    c.indexing_filters = MagicMock()
    c.indexing_filters.is_enabled = MagicMock(return_value=True)
    c._get_existing_record = AsyncMock(return_value=None)
    return c


class TestConnectors:
    async def test_the_team_connector_sets_the_state_on_the_mail(self) -> None:
        update = await _ready(_team())._process_single_email_with_folder(
            "org-1", "owner@acme.com", _message(), "folder-1", "Inbox", mailbox_id="mbx-1",
        )
        record = update.record
        assert (record.is_read, record.flag_status, record.importance) == (False, "FLAGGED", "HIGH")

    async def test_the_personal_connector_sets_the_state_on_the_mail(self) -> None:
        update = await _ready(_personal())._process_single_email_with_folder(
            "org-1", "owner@acme.com", _message(is_read=True), "folder-1",
        )
        assert (update.record.is_read, update.record.flag_status, update.record.importance) == (True, "FLAGGED", "HIGH")

    @pytest.mark.parametrize("make", [_team, _personal])
    async def test_a_read_change_writes_the_mail_alone_without_listing_attachments(self, make) -> None:  # noqa: ANN001
        connector = _ready(make())
        connector._nothing_to_write = AsyncMock(return_value=True)
        connector._process_email_attachments_with_folder = AsyncMock(return_value=[])
        connector._unread_folders = set()
        user = MagicMock(email="owner@acme.com", source_user_id="mbx-1")

        updates, ok = await connector._process_single_message("org-1", user, _message(), "folder-1", "Inbox")

        assert ok and [u.record.external_record_id for u in updates] == ["msg-1"]
        assert updates[0].record.is_read is False
        connector._process_email_attachments_with_folder.assert_not_called()

    @pytest.mark.parametrize("make", [_team, _personal])
    async def test_an_unchanged_mail_with_no_state_read_is_left_as_it_is(self, make) -> None:  # noqa: ANN001
        connector = _ready(make())
        connector._nothing_to_write = AsyncMock(return_value=True)
        connector._process_email_attachments_with_folder = AsyncMock(return_value=[])
        connector._unread_folders = set()
        user = MagicMock(email="owner@acme.com", source_user_id="mbx-1")

        updates, ok = await connector._process_single_message(
            "org-1", user, _message(is_read=None, flag=None, importance=None), "folder-1", "Inbox")

        assert ok and updates == []
        connector._process_email_attachments_with_folder.assert_not_called()


class TestSavedLink:
    def _point(self, **extra: object) -> dict[str, object]:
        return {OutlookSyncPointKeys.ID_TYPE: IMMUTABLE_ID_TYPE, OutlookSyncPointKeys.DELTA_LINK: "https://graph/delta?t=1",
                OutlookSyncPointKeys.READ_PAST_FILTER_CAP: True, OutlookSyncPointKeys.FOLDER_ID: "f1", **extra}

    @pytest.mark.parametrize("make", [_team, _personal])
    def test_a_link_saved_before_the_read_selected_the_state_is_not_continued(self, make) -> None:  # noqa: ANN001
        assert make()._saved_delta_link(self._point()) is None

    @pytest.mark.parametrize("make", [_team, _personal])
    def test_a_link_whose_read_selects_the_state_is_continued(self, make) -> None:  # noqa: ANN001
        point = self._point(**{OutlookSyncPointKeys.SELECTS_MAIL_STATE: True})
        assert make()._saved_delta_link(point) == "https://graph/delta?t=1"

    async def test_a_saved_link_is_marked_as_selecting_the_state(self) -> None:
        connector = _team()
        connector.email_delta_sync_point = MagicMock(update_sync_point=AsyncMock())
        connector._pending_removals = None
        connector._delete_removed_mail = AsyncMock()

        await connector._save_folder_link("key", {OutlookSyncPointKeys.DELTA_LINK: "https://graph/delta?t=2"}, "f1", [])

        saved = connector.email_delta_sync_point.update_sync_point.await_args.args[1]
        assert saved[OutlookSyncPointKeys.SELECTS_MAIL_STATE] is True
