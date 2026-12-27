"""Unit tests for app.connectors.sources.zoom.connector."""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import (
    Connectors,
    EntityRelations,
    MimeTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.core.registry.filters import FilterCollection, FilterOptionsResponse
from app.connectors.sources.zoom.connector import (
    ZoomConnector,
    ZoomIncompleteSyncError,
    ZoomMeetingDetail,
    ZoomMeetingReport,
    ZoomParticipant,
    ZoomReadError,
    ZoomUser,
)
from app.models.entities import (
    MeetingRecord,
    OriginTypes,
    Record,
    RecordGroupType,
    RecordType,
    SourcePerson,
)
from app.models.permission import PermissionType
from app.sources.client.zoom.zoom import ZoomResponse


def _make_connector(
    *,
    connector_id: str = "zoom-conn-1",
    scope: str = "personal",
) -> ZoomConnector:
    logger = MagicMock()
    dep = MagicMock()
    dep.org_id = "org-1"
    dep.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    dep.on_new_app_users = AsyncMock()
    dep.on_new_record_groups = AsyncMock()
    dep.on_new_records = AsyncMock()
    dep.reindex_existing_records = AsyncMock()
    dep.full_sync_running = MagicMock(return_value=False)
    dep.get_access_limit = AsyncMock(return_value=None)
    dep.get_records_in_record_group = AsyncMock(return_value=[])
    dep.note_kept_records = MagicMock()

    dsp = MagicMock()
    config_service = AsyncMock()

    return ZoomConnector(
        logger=logger,
        data_entities_processor=dep,
        data_store_provider=dsp,
        config_service=config_service,
        connector_id=connector_id,
        scope=scope,
        created_by="test-user-1",
    )


class TestZoomConnectorRecordBuilders:
    def test_build_meeting_record_weburl_is_transcript_page_with_text_fragment(self) -> None:
        """weburl is always the transcript listing page with #:~:text= for the topic."""
        connector = _make_connector()
        meeting_obj = ZoomMeetingReport(
            id=82768386593,
            topic="python basics overview",
            host_id="host-1",
            start_time="2026-03-30T18:00:00Z",
            end_time="2026-03-30T19:00:00Z",
            duration=60,
            type=2,
        )
        detail = ZoomMeetingDetail.model_validate(
            {"join_url": "https://us06web.zoom.us/j/82768386593?pwd=abc"}
        )

        rec = connector._build_meeting_record(
            meeting_obj=meeting_obj,
            meeting_uuid="uuid-1",
            meeting_detail=detail,
            host_email="host@example.com",
            record_group_id="group-1",
        )

        assert rec.record_name == "python basics overview (2026-03-30T18:00:00Z)"
        assert rec.external_revision_id == (
            "2026-03-30T18:00:00Z|2026-03-30T19:00:00Z|python basics overview"
        )
        assert rec.weburl == (
            "https://zoom.us/recording/meeting/transcript"
            "#:~:text=python%20basics%20overview"
        )

    def test_build_meeting_record_recording_url_stored_separately(self) -> None:
        """recording_url is stored on the record and does not affect weburl."""
        connector = _make_connector()
        meeting_obj = ZoomMeetingReport(
            id=82768386593,
            topic="python basics overview",
            host_id="host-1",
            start_time="2026-03-30T18:00:00Z",
            end_time="2026-03-30T19:00:00Z",
            duration=60,
            type=2,
        )

        rec = connector._build_meeting_record(
            meeting_obj=meeting_obj,
            meeting_uuid="uuid-1",
            meeting_detail=None,
            host_email="host@example.com",
            record_group_id="group-1",
            recording_url="https://us02web.zoom.us/rec/share/token123",
        )

        assert rec.recording_url == "https://us02web.zoom.us/rec/share/token123"
        # weburl is always the transcript page — recording_url does not change it
        assert rec.weburl == (
            "https://zoom.us/recording/meeting/transcript"
            "#:~:text=python%20basics%20overview"
        )

    def test_build_meeting_record_no_recording_url_is_none(self) -> None:
        """When no recording_url is passed, the field is None on the record."""
        connector = _make_connector()
        meeting_obj = ZoomMeetingReport(
            id=111222333,
            topic="Fallback URL",
            host_id="host-1",
            start_time="",
            end_time="",
            duration=30,
            type=2,
        )

        rec = connector._build_meeting_record(
            meeting_obj=meeting_obj,
            meeting_uuid="uuid-2",
            meeting_detail=None,
            host_email="host@example.com",
            record_group_id="group-1",
        )

        assert rec.record_name == "Fallback URL"
        assert rec.recording_url is None
        assert rec.weburl == "https://zoom.us/recording/meeting/transcript#:~:text=Fallback%20URL"

    def test_build_meeting_record_weburl_encodes_hyphens_and_symbols_in_topic(self) -> None:
        connector = _make_connector()
        meeting_obj = ZoomMeetingReport(
            id=789,
            topic="Q3 sync - e-mail, (draft) & more",
            host_id="host-1",
            start_time="",
            end_time="",
            duration=30,
            type=2,
        )

        rec = connector._build_meeting_record(
            meeting_obj=meeting_obj,
            meeting_uuid="uuid-3",
            meeting_detail=None,
            host_email="host@example.com",
            record_group_id="group-1",
        )

        fragment = rec.weburl.split("#:~:text=", 1)[1]
        assert fragment == "Q3%20sync%20%2D%20e%2Dmail%2C%20%28draft%29%20%26%20more"
        assert "-" not in fragment



class TestZoomConnectorPermissions:
    @pytest.mark.asyncio
    async def test_permissions_host_alt_hosts_participants_invitees_and_dedup(self) -> None:
        connector = _make_connector()
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ZoomParticipant(user_email="p1@example.com"),
                ZoomParticipant(user_email="Host@Example.com"),  # duplicate with host
                ZoomParticipant(user_email="jchill@example.com"),  # duplicate with alt host
            ]
        )

        meeting_detail = ZoomMeetingDetail.model_validate({
            "settings": {
                "alternative_hosts": "jchill@example.com;thill@example.com",
                "meeting_invitees": [
                    {"email": "invitee1@example.com", "internal_user": False},
                    {"email": "p1@example.com", "internal_user": False},  # duplicate
                ],
            }
        })

        perms, participants_read = await connector._build_meeting_permissions(
            meeting_detail=meeting_detail,
            encoded_uuid="encoded-uuid",
            host_email="host@example.com",
        )

        owner_emails = {
            p.email for p in perms if p.type == PermissionType.OWNER and p.email
        }
        read_emails = {
            p.email for p in perms if p.type == PermissionType.READ and p.email
        }

        assert owner_emails == {"host@example.com"}
        assert "jchill@example.com" in read_emails
        assert "thill@example.com" in read_emails
        assert "p1@example.com" in read_emails
        assert "invitee1@example.com" in read_emails
        # host should not be duplicated as READ
        assert "host@example.com" not in read_emails
        assert participants_read is True

    @pytest.mark.asyncio
    async def test_permissions_still_work_when_meeting_detail_missing(self) -> None:
        connector = _make_connector()
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomParticipant(user_email="participant@example.com")]
        )

        perms, participants_read = await connector._build_meeting_permissions(
            meeting_detail=None,
            encoded_uuid="encoded-uuid",
            host_email="host@example.com",
        )
        emails = {p.email for p in perms if p.email}
        assert emails == {"host@example.com", "participant@example.com"}
        assert participants_read is True

    @pytest.mark.asyncio
    async def test_permissions_when_participants_fetch_fails(self) -> None:
        connector = _make_connector()
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            side_effect=Exception("participants api failed")
        )
        meeting_detail = ZoomMeetingDetail.model_validate({
            "settings": {
                "alternative_hosts": "alt@example.com",
                "meeting_invitees": [{"email": "invitee@example.com"}],
            }
        })

        perms, participants_read = await connector._build_meeting_permissions(
            meeting_detail=meeting_detail,
            encoded_uuid="encoded-uuid",
            host_email="host@example.com",
        )
        emails = {p.email for p in perms if p.email}
        assert emails == {"host@example.com", "alt@example.com", "invitee@example.com"}
        assert participants_read is False

    @pytest.mark.asyncio
    async def test_permissions_keep_the_participants_read_before_a_page_fails(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.report_meeting_participants = AsyncMock(side_effect=[
            ZoomResponse(success=True, data={
                "participants": [{"user_email": "P1@example.com"}], "next_page_token": "t2",
            }),
            ZoomResponse(success=False, error="rate limited", message="rate limited", status_code=429),
        ])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        perms, participants_read = await connector._build_meeting_permissions(
            meeting_detail=None,
            encoded_uuid="encoded-uuid",
            host_email="host@example.com",
        )

        assert {p.email for p in perms if p.email} == {"host@example.com", "p1@example.com"}
        assert participants_read is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("empty_page", [1, 2])
    async def test_permissions_treat_a_participants_page_with_no_body_as_a_failed_read(
        self, empty_page: int
    ) -> None:
        connector = _make_connector()
        pages = [
            ZoomResponse(success=True, data={
                "participants": [{"user_email": "p1@example.com"}], "next_page_token": "t2",
            }),
            ZoomResponse(success=True, data={
                "participants": [{"user_email": "p2@example.com"}], "next_page_token": None,
            }),
        ]
        pages[empty_page - 1] = ZoomResponse(success=True, data=None, status_code=200)
        ds = MagicMock()
        ds.report_meeting_participants = AsyncMock(side_effect=pages)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        perms, participants_read = await connector._build_meeting_permissions(
            meeting_detail=None,
            encoded_uuid="encoded-uuid",
            host_email="host@example.com",
        )

        expected = {"host@example.com"} if empty_page == 1 else {"host@example.com", "p1@example.com"}
        assert {p.email for p in perms if p.email} == expected
        assert participants_read is False

    @pytest.mark.asyncio
    async def test_permissions_read_an_empty_participant_list_in_full(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.report_meeting_participants = AsyncMock(return_value=ZoomResponse(
            success=True, data={"participants": [], "next_page_token": ""}, status_code=200,
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        perms, participants_read = await connector._build_meeting_permissions(
            meeting_detail=None,
            encoded_uuid="encoded-uuid",
            host_email="host@example.com",
        )

        assert {p.email for p in perms if p.email} == {"host@example.com"}
        assert participants_read is True

    @pytest.mark.asyncio
    async def test_stream_participants_read_stays_strict_when_a_later_page_fails(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.report_meeting_participants = AsyncMock(side_effect=[
            ZoomResponse(success=True, data={
                "participants": [{"user_email": "p1@example.com"}], "next_page_token": "t2",
            }),
            ZoomResponse(success=False, error="rate limited", message="rate limited", status_code=429),
        ])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        with pytest.raises(HTTPException) as exc_info:
            await connector._list_meeting_participants("encoded-uuid", raise_on_error=True)
        assert exc_info.value.status_code == 429


class TestZoomConnectorFreshDatasource:
    @pytest.mark.asyncio
    async def test_get_fresh_datasource_updates_internal_token(self) -> None:
        connector = _make_connector()

        internal = MagicMock()
        internal.get_token.return_value = "old-token"
        external_client = MagicMock()
        external_client.get_client.return_value = internal
        connector.external_client = external_client
        connector.data_source = MagicMock()
        connector.config_service.get_config = AsyncMock(
            return_value={"credentials": {"access_token": "new-token"}}
        )

        ds = await connector._get_fresh_datasource()
        assert ds is connector.data_source
        internal.set_token.assert_called_once_with("new-token")

    @pytest.mark.asyncio
    async def test_get_fresh_datasource_no_update_when_token_same(self) -> None:
        connector = _make_connector()

        internal = MagicMock()
        internal.get_token.return_value = "same-token"
        external_client = MagicMock()
        external_client.get_client.return_value = internal
        connector.external_client = external_client
        connector.data_source = MagicMock()
        connector.config_service.get_config = AsyncMock(
            return_value={"credentials": {"access_token": "same-token"}}
        )

        await connector._get_fresh_datasource()
        internal.set_token.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_fresh_datasource_raises_when_token_missing(self) -> None:
        connector = _make_connector()
        connector.external_client = MagicMock()
        connector.data_source = MagicMock()
        connector.config_service.get_config = AsyncMock(return_value={"credentials": {}})

        with pytest.raises(HTTPException) as ei:
            await connector._get_fresh_datasource()
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value


class TestZoomConnectorSyncFlow:
    @pytest.mark.asyncio
    async def test_run_sync_attempts_every_user_then_ends_incomplete_when_one_fails(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._load_filters = AsyncMock()  # type: ignore[method-assign]
        connector._today = MagicMock(return_value=date(2026, 3, 31))  # type: ignore[method-assign]
        connector._list_users = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomUser(id="u1", email="u1@example.com"), ZoomUser(id="u2", email="u2@example.com")]
        )
        connector._build_app_users = MagicMock(return_value=[])  # type: ignore[method-assign]
        connector._sync_meetings_for_user = AsyncMock(  # type: ignore[method-assign]
            side_effect=[Exception("u1 failed"), None]
        )

        with pytest.raises(ZoomIncompleteSyncError):
            await connector.run_sync()

        assert connector._sync_meetings_for_user.await_count == 2
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_run_sync_resets_coverage_each_run(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._load_filters = AsyncMock()  # type: ignore[method-assign]
        connector._today = MagicMock(return_value=date(2026, 3, 31))  # type: ignore[method-assign]
        connector._list_users = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomUser(id="u1", email="u1@example.com")]
        )
        connector._build_app_users = MagicMock(return_value=[])  # type: ignore[method-assign]
        connector._sync_meetings_for_user = AsyncMock(  # type: ignore[method-assign]
            side_effect=[Exception("u1 failed"), None]
        )

        with pytest.raises(ZoomIncompleteSyncError):
            await connector.run_sync()
        assert connector.full_sync_coverage().complete is False

        await connector.run_sync()
        assert connector.full_sync_coverage().complete is True

    @pytest.mark.asyncio
    async def test_run_sync_raises_on_fatal_error(self) -> None:
        """Top-level failure (e.g. list_users crash) re-raises after logging."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._load_filters = AsyncMock()  # type: ignore[method-assign]
        connector._today = MagicMock(return_value=date(2026, 3, 31))  # type: ignore[method-assign]
        connector._list_users = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("auth failed")
        )

        with pytest.raises(RuntimeError, match="auth failed"):
            await connector.run_sync()

    @pytest.mark.asyncio
    async def test_run_incremental_sync_delegates_to_run_sync(self) -> None:
        connector = _make_connector()
        connector.run_sync = AsyncMock()  # type: ignore[method-assign]
        await connector.run_incremental_sync()
        connector.run_sync.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_meetings_for_user_no_chunks_updates_sync_point(self) -> None:
        """When calculate_sync_chunks returns [] the sync-point is still bumped."""
        connector = _make_connector()
        today = date(2026, 3, 31)
        zoom_user = ZoomUser(id="u1", email="u1@example.com", created_at=None)

        # last_sync = tomorrow → start = today >= today → empty chunks
        connector._get_user_meeting_sync_point = AsyncMock(  # type: ignore[method-assign]
            return_value=today + timedelta(days=1)
        )
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._list_report_meetings = AsyncMock(return_value=[])  # type: ignore[method-assign]
        connector._build_record_group = MagicMock(  # type: ignore[method-assign]
            return_value=(MagicMock(id="rg-1"), [])
        )

        await connector._sync_meetings_for_user(zoom_user, today)

        connector._list_report_meetings.assert_not_awaited()
        connector._update_user_meeting_sync_point.assert_awaited_once_with(
            "u1", today - timedelta(days=1), held=False
        )

    @pytest.mark.asyncio
    async def test_sync_meetings_for_user_skips_meeting_without_uuid(self) -> None:
        """Meetings with empty uuid are skipped; sync point still updated."""
        connector = _make_connector()
        today = date(2026, 3, 31)
        zoom_user = ZoomUser(id="u1", email="u1@example.com")

        connector._get_user_meeting_sync_point = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._build_record_group = MagicMock(  # type: ignore[method-assign]
            return_value=(MagicMock(id="rg-1"), [])
        )
        connector._list_report_meetings = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomMeetingReport(id=111, uuid="")]  # empty uuid
        )

        await connector._sync_meetings_for_user(zoom_user, today)

        connector.data_entities_processor.on_new_records.assert_not_awaited()
        connector._update_user_meeting_sync_point.assert_awaited_once()
        assert connector.full_sync_coverage().complete is True

    @pytest.mark.asyncio
    async def test_a_report_row_without_uuid_does_not_make_the_run_incomplete(self) -> None:
        connector = _make_connector()
        today = date(2026, 3, 31)
        zoom_user = ZoomUser(id="u1", email="host@example.com")

        connector._get_user_meeting_sync_point = AsyncMock(return_value=today)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._build_record_group = MagicMock(  # type: ignore[method-assign]
            return_value=(MagicMock(id="rg-1"), [])
        )
        connector._list_report_meetings = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ZoomMeetingReport(id=111, uuid=""),
                ZoomMeetingReport(id=222, uuid="good-uuid"),
            ]
        )
        ds = MagicMock()
        ds.recording_get = AsyncMock(return_value=MagicMock(success=False, data=None))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._build_meeting_permissions = AsyncMock(return_value=([], True))  # type: ignore[method-assign]

        await connector._sync_meetings_for_user(zoom_user, today)

        written = connector.data_entities_processor.on_new_records.await_args.args[0]
        assert [rec.external_record_id for rec, _ in written] == ["good-uuid"]
        assert connector.full_sync_coverage().complete is True

    @pytest.mark.asyncio
    async def test_failed_report_listing_keeps_the_checkpoint(self) -> None:
        """A chunk that could not be listed leaves the user's checkpoint where it was."""
        connector = _make_connector()
        today = date(2026, 3, 31)
        zoom_user = ZoomUser(id="u1", email="host@example.com")

        connector._get_user_meeting_sync_point = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._build_record_group = MagicMock(  # type: ignore[method-assign]
            return_value=(MagicMock(id="rg-1"), [])
        )
        connector._list_report_meetings = AsyncMock(  # type: ignore[method-assign]
            side_effect=[
                [ZoomMeetingReport(id=111, uuid="chunk-1-uuid")],
                RuntimeError("report_meetings failed"),
                [],
            ]
        )
        ds = MagicMock()
        ds.recording_get = AsyncMock(return_value=MagicMock(success=False, data=None))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._build_meeting_permissions = AsyncMock(return_value=([], True))  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="report_meetings failed"):
            await connector._sync_meetings_for_user(zoom_user, today)

        assert connector._list_report_meetings.await_count == 2
        written = connector.data_entities_processor.on_new_records.await_args.args[0]
        assert [rec.external_record_id for rec, _ in written] == ["chunk-1-uuid"]
        connector._update_user_meeting_sync_point.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_meeting_task_ending_in_a_base_exception_makes_the_run_incomplete(self) -> None:
        connector = _make_connector()
        today = date(2026, 3, 31)
        zoom_user = ZoomUser(id="u1", email="host@example.com")

        connector._get_user_meeting_sync_point = AsyncMock(return_value=today)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._build_record_group = MagicMock(  # type: ignore[method-assign]
            return_value=(MagicMock(id="rg-1"), [])
        )
        connector._list_report_meetings = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomMeetingReport(id=111, uuid="m-1")]
        )
        connector._process_one_meeting = AsyncMock(  # type: ignore[method-assign]
            side_effect=asyncio.CancelledError()
        )

        await connector._sync_meetings_for_user(zoom_user, today)

        connector.data_entities_processor.on_new_records.assert_not_awaited()
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_sync_meetings_per_meeting_exception_continues(self) -> None:
        """One bad meeting should not abort others in the same chunk."""
        connector = _make_connector()
        today = date(2026, 3, 31)
        zoom_user = ZoomUser(id="u1", email="host@example.com")

        # Use incremental mode to produce a single chunk and keep flush count deterministic.
        connector._get_user_meeting_sync_point = AsyncMock(return_value=today)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._build_record_group = MagicMock(  # type: ignore[method-assign]
            return_value=(MagicMock(id="rg-1"), [])
        )
        connector._list_report_meetings = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ZoomMeetingReport(id=111, uuid="bad-uuid"),
                ZoomMeetingReport(id=222, uuid="good-uuid"),
            ]
        )
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._build_meeting_permissions = AsyncMock(return_value=([], True))  # type: ignore[method-assign]

        # First meeting build raises, second succeeds
        original_build = connector._build_meeting_record
        call_count = {"n": 0}

        def _side_effect(**kwargs) -> object:
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise ValueError("bad meeting data")
            return original_build(**kwargs)

        connector._build_meeting_record = _side_effect  # type: ignore[method-assign]

        await connector._sync_meetings_for_user(zoom_user, today)

        # Second meeting still recorded
        connector.data_entities_processor.on_new_records.assert_awaited_once()
        connector._update_user_meeting_sync_point.assert_awaited_once()
        assert connector._update_user_meeting_sync_point.await_args.kwargs == {"held": True}
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_a_failed_meeting_holds_the_users_checkpoint_for_a_few_runs_only(self) -> None:
        """An incremental window starts a day before the saved date, so a meeting that failed is read again only while
        the date stays; after a few runs it moves on, so one meeting cannot stop the user's later meetings for good."""
        from app.connectors.core.base.sync_point.checkpoint_hold import (
            MAX_HELD_RUNS,
        )

        connector = _make_connector()
        saved: dict[str, dict] = {}

        async def read(key: str) -> dict:
            return dict(saved.get(key) or {})

        async def update(key: str, data: dict) -> None:
            saved[key] = dict(data)

        connector.sync_point = MagicMock(read_sync_point=AsyncMock(side_effect=read),
                                         update_sync_point=AsyncMock(side_effect=update))
        await connector._update_user_meeting_sync_point("u1", date(2026, 3, 1))

        for day in range(2, MAX_HELD_RUNS + 1):
            await connector._update_user_meeting_sync_point("u1", date(2026, 3, day), held=True)
            assert await connector._get_user_meeting_sync_point("u1") == date(2026, 3, 1)

        await connector._update_user_meeting_sync_point("u1", date(2026, 3, 9), held=True)
        assert await connector._get_user_meeting_sync_point("u1") == date(2026, 3, 9)
        await connector._update_user_meeting_sync_point("u1", date(2026, 3, 10), held=True)
        assert await connector._get_user_meeting_sync_point("u1") == date(2026, 3, 9), "the count starts over"


class TestKeepMeetingsOlderThanTheReportRange:
    @pytest.mark.asyncio
    async def test_old_meetings_are_read_only_during_a_full_sync(self) -> None:
        connector = _make_connector()
        today = date(2026, 3, 31)
        connector._get_user_meeting_sync_point = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._list_report_meetings = AsyncMock(return_value=[])  # type: ignore[method-assign]

        await connector._sync_meetings_for_user(ZoomUser(id="u1", email="u1@example.com"), today)

        connector.data_entities_processor.get_records_in_record_group.assert_not_awaited()
        connector.data_entities_processor.note_kept_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_full_sync_keeps_meetings_before_the_first_day_it_lists(self) -> None:
        connector = _make_connector()
        today = date(2026, 3, 31)
        connector.data_entities_processor.full_sync_running.return_value = True
        connector._get_user_meeting_sync_point = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._list_report_meetings = AsyncMock(return_value=[])  # type: ignore[method-assign]
        connector._keep_meetings_before = AsyncMock()  # type: ignore[method-assign]

        await connector._sync_meetings_for_user(ZoomUser(id="u1", email="u1@example.com"), today)

        connector._keep_meetings_before.assert_awaited_once_with(
            "u1", "u1@example.com", today - timedelta(days=180), set()
        )

    @pytest.mark.asyncio
    async def test_keep_meetings_before_pages_through_the_group(self) -> None:
        connector = _make_connector()
        read_from = date(2026, 1, 1)
        old_ms = int(datetime(2025, 12, 1, tzinfo=timezone.utc).timestamp() * 1000)
        boundary_ms = int(datetime(2026, 1, 1, 23, tzinfo=timezone.utc).timestamp() * 1000)
        recent_ms = int(datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)
        processor = connector.data_entities_processor

        def stored(name: str, ms: int | None) -> MagicMock:
            return MagicMock(id=name, external_record_id=f"uuid-{name}", source_created_at=ms)

        processor.get_records_in_record_group = AsyncMock(side_effect=[
            [stored("a", old_ms), stored("b", recent_ms)],
            [stored("c", boundary_ms), stored("d", None)],
            [stored("e", old_ms), stored("f", boundary_ms)],
            [],
        ])

        with patch("app.connectors.sources.zoom.connector._STORED_MEETINGS_PAGE", 2):
            await connector._keep_meetings_before("u1", "u1@example.com", read_from, {"uuid-f"})

        assert [c.args for c in processor.get_records_in_record_group.await_args_list] == [
            ("zoom-conn-1", "u1", 2, None),
            ("zoom-conn-1", "u1", 2, "b"),
            ("zoom-conn-1", "u1", 2, "d"),
            ("zoom-conn-1", "u1", 2, "f"),
        ]
        noted = processor.note_kept_records.call_args_list
        assert [i for c in noted if not c.kwargs for i in c.args[1]] == ["a", "c", "e"], "not f, which the report listed"
        assert not [i for c in noted if c.kwargs for i in c.args[1]], "nobody asked Zoom about them"
        assert not [i for c in processor.note_records_grants_read.call_args_list for i in c.args[1]]


# ============================================================================
# _process_one_meeting
# ============================================================================

class TestProcessOneMeeting:
    @pytest.mark.asyncio
    async def test_recording_fetch_failure_recording_url_is_none(self) -> None:
        """When recording_get raises, sync continues and recording_url is None on the record."""
        connector = _make_connector()
        ds = MagicMock()
        ds.recording_get = AsyncMock(side_effect=Exception("403 Forbidden"))
        ds.report_meeting_participants = AsyncMock(return_value=MagicMock(
            success=True, data={"participants": [], "next_page_token": None}
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._build_meeting_permissions = AsyncMock(return_value=([], True))  # type: ignore[method-assign]

        sem = asyncio.Semaphore(1)
        result = await connector._process_one_meeting(
            sem,
            ZoomMeetingReport(id=123, uuid="some-uuid"),
            "host@example.com",
            "rg-1",
        )

        assert result is not None
        rec, _ = result
        # weburl is always the transcript page regardless
        assert rec.weburl is not None and "zoom.us/recording/meeting/transcript" in rec.weburl
        # recording_url is None — no recording was fetched
        assert rec.recording_url is None

    @pytest.mark.asyncio
    async def test_recording_url_stored_when_recording_get_succeeds(self) -> None:
        """When recording_get succeeds, share_url is stored in recording_url (not in weburl)."""
        connector = _make_connector()
        ds = MagicMock()
        ds.recording_get = AsyncMock(return_value=MagicMock(
            success=True,
            data={"share_url": "https://us02web.zoom.us/rec/share/abc123"},
        ))
        ds.report_meeting_participants = AsyncMock(return_value=MagicMock(
            success=True, data={"participants": [], "next_page_token": None}
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._build_meeting_permissions = AsyncMock(return_value=([], True))  # type: ignore[method-assign]

        sem = asyncio.Semaphore(1)
        result = await connector._process_one_meeting(
            sem,
            ZoomMeetingReport(id=123, uuid="some-uuid"),
            "host@example.com",
            "rg-1",
        )

        assert result is not None
        rec, _ = result
        assert rec.recording_url == "https://us02web.zoom.us/rec/share/abc123"
        # weburl is always the transcript page — recording_url is stored separately
        assert rec.weburl is not None and "zoom.us/recording/meeting/transcript" in rec.weburl

    @pytest.mark.asyncio
    async def test_empty_uuid_skipped_before_recording_fetch(self) -> None:
        """Meetings with empty uuid return None without touching the recording API."""
        connector = _make_connector()
        ds = MagicMock()
        ds.recording_get = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        sem = asyncio.Semaphore(1)
        result = await connector._process_one_meeting(
            sem,
            ZoomMeetingReport(id=123, uuid=""),
            "host@example.com",
            "rg-1",
        )

        assert result is None
        ds.recording_get.assert_not_awaited()


def _acl_datasource(*, participants_ok: bool) -> MagicMock:
    """A datasource for a meeting with one alt host, one invitee and one participant."""
    ds = MagicMock()
    ds.recording_get = AsyncMock(return_value=MagicMock(success=False, data=None))
    if participants_ok:
        ds.report_meeting_participants = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "participants": [
                    {"user_email": "guest@example.com"},
                    {"user_email": "alt@example.com"},
                ],
                "next_page_token": None,
            },
        ))
    else:
        ds.report_meeting_participants = AsyncMock(return_value=MagicMock(
            success=False, data=None, status_code=429, message="Failed with status 429", error=None,
        ))
    return ds


_ACL_DETAIL = ZoomMeetingDetail.model_validate({
    "settings": {
        "alternative_hosts": "alt@example.com",
        "meeting_invitees": [{"email": "invitee@example.com"}],
    }
})


class TestProcessOneMeetingAcl:
    @pytest.mark.asyncio
    async def test_process_one_meeting_marks_full_acl_as_replacing(self) -> None:
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock(  # type: ignore[method-assign]
            return_value=_acl_datasource(participants_ok=True)
        )
        connector._get_meeting_detail = AsyncMock(return_value=_ACL_DETAIL)  # type: ignore[method-assign]

        result = await connector._process_one_meeting(
            asyncio.Semaphore(1), ZoomMeetingReport(id=123, uuid="uuid-1"), "host@example.com", "rg-1",
        )

        assert result is not None
        rec, perms = result
        assert rec.adds_permissions is False
        assert sorted((p.email, p.type) for p in perms) == sorted([
            ("host@example.com", PermissionType.OWNER),
            ("alt@example.com", PermissionType.READ),
            ("guest@example.com", PermissionType.READ),
            ("invitee@example.com", PermissionType.READ),
        ])

    @pytest.mark.asyncio
    async def test_a_new_meeting_with_a_failed_participants_read_gets_only_the_grants_read(self) -> None:
        connector = _make_connector()
        detail = ZoomMeetingDetail.model_validate({"settings": {"alternative_hosts": "alt@example.com"}})
        connector._get_fresh_datasource = AsyncMock(  # type: ignore[method-assign]
            return_value=_acl_datasource(participants_ok=False)
        )
        connector._get_meeting_detail = AsyncMock(return_value=detail)  # type: ignore[method-assign]

        result = await connector._process_one_meeting(
            asyncio.Semaphore(1), ZoomMeetingReport(id=123, uuid="uuid-1"), "host@example.com", "rg-1",
        )

        assert result is not None
        rec, perms = result
        assert rec.adds_permissions is True
        assert sorted((p.email, p.type) for p in perms) == sorted([
            ("host@example.com", PermissionType.OWNER),
            ("alt@example.com", PermissionType.READ),
        ])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "limited", "participants_ok", "replaces"), [
        (404, True, True, True), (404, True, False, False), (404, False, True, False),
        (429, True, True, False), (500, True, True, False), (400, True, True, False),
    ])
    async def test_a_meeting_zoom_no_longer_has_is_settled_by_who_took_part(
        self, status: int, limited: bool, participants_ok: bool, replaces: bool
    ) -> None:
        """Only in a full sync of a limited connector: whom it invited can never be confirmed, so nothing else could."""
        connector = _make_connector()
        ds = _acl_datasource(participants_ok=participants_ok)
        # As ZoomDataSource.meeting answers: the status is in the message only.
        ds.meeting = AsyncMock(return_value=ZoomResponse(success=False, message=f"Failed with status {status}"))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        processor = connector.data_entities_processor
        processor.full_sync_running.return_value = True
        processor.get_access_limit.return_value = "CREATOR" if limited else None

        rec, perms = await connector._process_one_meeting(
            asyncio.Semaphore(1), ZoomMeetingReport(id=123, uuid="uuid-1"), "host@example.com", "rg-1",
        )

        assert rec.adds_permissions is not replaces
        if replaces:
            assert {p.email for p in perms} == {"host@example.com", "guest@example.com", "alt@example.com"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "code", "ended_hours_ago", "limited", "settled"), [
        (404, 3001, 49, True, True), (400, 12702, 49, True, True),
        (404, 3001, 47, True, False), (404, 3001, None, True, False), (404, 3001, 49, False, False),
        (400, 4711, 49, True, False), (429, 429, 49, True, False), (500, 0, 49, True, False),
    ])
    async def test_a_meeting_whose_participants_zoom_no_longer_tells_is_settled_without_them(
        self, status: int, code: int, ended_hours_ago: int | None, limited: bool, settled: bool
    ) -> None:
        """Not before the report is due, and not for a missing scope or a failure."""
        connector = _make_connector()
        ds = _acl_datasource(participants_ok=True)
        ds.report_meeting_participants = AsyncMock(return_value=ZoomResponse(
            success=False, status_code=status, data={"code": code}, message=f"Failed with status {status}"))
        ds.meeting = AsyncMock(return_value=ZoomResponse(success=False, message="Failed with status 404"))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        connector.data_entities_processor.full_sync_running.return_value = True
        connector.data_entities_processor.get_access_limit.return_value = "CREATOR" if limited else None
        ended = datetime.now(timezone.utc) - timedelta(hours=ended_hours_ago) if ended_hours_ago else None

        rec, perms = await connector._process_one_meeting(
            asyncio.Semaphore(1),
            ZoomMeetingReport(id=123, uuid="uuid-1", end_time=ended.strftime("%Y-%m-%dT%H:%M:%SZ") if ended else ""),
            "host@example.com", "rg-1",
        )

        assert rec.adds_permissions is not settled
        assert {p.email for p in perms} == {"host@example.com"}

    @pytest.mark.asyncio
    async def test_a_failed_meeting_detail_read_adds_the_grants_read(self) -> None:
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock(  # type: ignore[method-assign]
            return_value=_acl_datasource(participants_ok=True)
        )
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]

        result = await connector._process_one_meeting(
            asyncio.Semaphore(1), ZoomMeetingReport(id=123, uuid="uuid-1"), "host@example.com", "rg-1",
        )

        assert result is not None
        rec, perms = result
        assert rec.adds_permissions is True
        assert {p.email for p in perms} == {"host@example.com", "guest@example.com", "alt@example.com"}

    @pytest.mark.asyncio
    async def test_a_meeting_without_an_id_adds_the_grants_read(self) -> None:
        """Without an id the meeting detail is never read, so alt hosts and invitees are unknown."""
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock(  # type: ignore[method-assign]
            return_value=_acl_datasource(participants_ok=True)
        )
        connector._get_meeting_detail = AsyncMock()  # type: ignore[method-assign]

        result = await connector._process_one_meeting(
            asyncio.Semaphore(1), ZoomMeetingReport(id=None, uuid="uuid-1"), "host@example.com", "rg-1",
        )

        assert result is not None
        assert result[0].adds_permissions is True
        connector._get_meeting_detail.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_process_one_meeting_partial_acl_does_not_make_run_incomplete(self) -> None:
        connector = _make_connector()
        today = date(2026, 3, 31)
        connector._get_user_meeting_sync_point = AsyncMock(return_value=today)  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        connector._build_record_group = MagicMock(  # type: ignore[method-assign]
            return_value=(MagicMock(id="rg-1"), [])
        )
        connector._list_report_meetings = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomMeetingReport(id=123, uuid="uuid-1")]
        )
        connector._get_fresh_datasource = AsyncMock(  # type: ignore[method-assign]
            return_value=_acl_datasource(participants_ok=False)
        )
        connector._get_meeting_detail = AsyncMock(return_value=_ACL_DETAIL)  # type: ignore[method-assign]

        await connector._sync_meetings_for_user(ZoomUser(id="u1", email="host@example.com"), today)

        written = connector.data_entities_processor.on_new_records.await_args.args[0]
        assert [(rec.external_record_id, rec.adds_permissions) for rec, _ in written] == [("uuid-1", True)]
        assert connector.full_sync_coverage().complete is True


# ============================================================================
# Sync-point / checkpoint
# ============================================================================

class TestZoomSyncPoint:
    @pytest.mark.asyncio
    async def test_get_user_meeting_sync_point_valid_date(self) -> None:
        connector = _make_connector()
        connector.sync_point = MagicMock()
        connector.sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_date": "2026-03-20"}
        )
        result = await connector._get_user_meeting_sync_point("u1")
        assert result == date(2026, 3, 20)

    @pytest.mark.asyncio
    async def test_get_user_meeting_sync_point_missing_returns_none(self) -> None:
        connector = _make_connector()
        connector.sync_point = MagicMock()
        connector.sync_point.read_sync_point = AsyncMock(return_value={})
        result = await connector._get_user_meeting_sync_point("u1")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_user_meeting_sync_point_bad_date_returns_none(self) -> None:
        connector = _make_connector()
        connector.sync_point = MagicMock()
        connector.sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_date": "not-a-date"}
        )
        result = await connector._get_user_meeting_sync_point("u1")
        assert result is None

    @pytest.mark.asyncio
    async def test_update_user_meeting_sync_point_writes_correct_key(self) -> None:
        connector = _make_connector()
        connector.sync_point = MagicMock()
        connector.sync_point.read_sync_point = AsyncMock(return_value={})
        connector.sync_point.update_sync_point = AsyncMock()

        await connector._update_user_meeting_sync_point("u-xyz", date(2026, 3, 30))

        connector.sync_point.update_sync_point.assert_awaited_once_with(
            "zoom_report_last_sync/u-xyz",
            {"last_sync_date": "2026-03-30"},
        )


# ============================================================================
# _calculate_sync_chunks
# ============================================================================

class TestCalculateSyncChunks:
    def test_incremental_has_one_day_overlap(self) -> None:
        today = date(2026, 3, 31)
        last = date(2026, 3, 20)
        chunks = ZoomConnector._calculate_sync_chunks(
            user_created_at=None, last_sync_date=last, today=today
        )
        # start = 2026-03-19  → 12 days < 30 → single chunk
        assert len(chunks) == 1
        assert chunks[0][0] == "2026-03-19"
        assert chunks[0][1] == "2026-03-31"

    def test_no_chunks_when_start_equals_today(self) -> None:
        today = date(2026, 3, 31)
        # last_sync = today → start = today - 1, still < today, so 1 chunk
        last = today + timedelta(days=1)  # last is in the future
        chunks = ZoomConnector._calculate_sync_chunks(
            user_created_at=None, last_sync_date=last, today=today
        )
        assert chunks == []

    def test_first_sync_respects_six_month_limit(self) -> None:
        today = date(2026, 3, 31)
        # user created 2 years ago — must be capped at 180 days ago
        chunks = ZoomConnector._calculate_sync_chunks(
            user_created_at="2020-01-01T00:00:00Z",
            last_sync_date=None,
            today=today,
        )
        # 180 days / 30 days per chunk = exactly 6 chunks
        assert len(chunks) == 6
        assert chunks[0][0] == (today - timedelta(days=180)).isoformat()

    def test_first_sync_uses_user_created_at_if_recent(self) -> None:
        today = date(2026, 3, 31)
        user_date = today - timedelta(days=10)
        chunks = ZoomConnector._calculate_sync_chunks(
            user_created_at=f"{user_date.isoformat()}T00:00:00Z",
            last_sync_date=None,
            today=today,
        )
        assert len(chunks) == 1
        assert chunks[0][0] == user_date.isoformat()

    def test_first_sync_falls_back_on_invalid_created_at(self) -> None:
        today = date(2026, 3, 31)
        chunks = ZoomConnector._calculate_sync_chunks(
            user_created_at="not-a-date",
            last_sync_date=None,
            today=today,
        )
        assert len(chunks) == 6
        assert chunks[0][0] == (today - timedelta(days=180)).isoformat()

    def test_chunks_are_at_most_30_days_each(self) -> None:
        today = date(2026, 3, 31)
        chunks = ZoomConnector._calculate_sync_chunks(
            user_created_at="2020-01-01T00:00:00Z",
            last_sync_date=None,
            today=today,
        )
        for from_str, to_str in chunks:
            from_d = date.fromisoformat(from_str)
            to_d = date.fromisoformat(to_str)
            assert (to_d - from_d).days <= 30

    def test_consecutive_chunks_are_contiguous(self) -> None:
        today = date(2026, 3, 31)
        chunks = ZoomConnector._calculate_sync_chunks(
            user_created_at="2020-01-01T00:00:00Z",
            last_sync_date=None,
            today=today,
        )
        for i in range(len(chunks) - 1):
            assert chunks[i][1] == chunks[i + 1][0]


# ============================================================================
# API wrappers
# ============================================================================

class TestZoomApiWrappers:
    @pytest.mark.asyncio
    async def test_list_users_paginates_and_collects_all(self) -> None:
        connector = _make_connector()
        page1 = MagicMock(success=True, data={
            "users": [{"id": "u1"}, {"id": "u2"}],
            "next_page_token": "tok1",
        })
        page2 = MagicMock(success=True, data={
            "users": [{"id": "u3"}],
            "next_page_token": None,
        })
        ds = MagicMock()
        ds.users = AsyncMock(side_effect=[page1, page2])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        users = await connector._list_users()

        assert len(users) == 3
        assert ds.users.await_count == 2

    @pytest.mark.asyncio
    async def test_list_users_breaks_on_failure(self) -> None:
        connector = _make_connector()
        fail = MagicMock(success=False, data=None, message="401")
        ds = MagicMock()
        ds.users = AsyncMock(return_value=fail)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        users = await connector._list_users()
        assert users == []
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_list_users_keeps_the_pages_read_before_a_failure(self) -> None:
        connector = _make_connector()
        page1 = MagicMock(success=True, data={"users": [{"id": "u1"}], "next_page_token": "tok1"})
        fail = MagicMock(success=False, data=None, message="429")
        ds = MagicMock()
        ds.users = AsyncMock(side_effect=[page1, fail])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        users = await connector._list_users()

        assert [u.id for u in users] == ["u1"]
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_list_users_read_in_full_keeps_the_run_complete(self) -> None:
        connector = _make_connector()
        page = MagicMock(success=True, data={"users": [{"id": "u1"}], "next_page_token": None})
        ds = MagicMock()
        ds.users = AsyncMock(return_value=page)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        await connector._list_users()

        assert connector.full_sync_coverage().complete is True

    @pytest.mark.asyncio
    async def test_list_report_meetings_paginates(self) -> None:
        connector = _make_connector()
        page1 = MagicMock(success=True, data={
            "meetings": [{"uuid": "m1"}, {"uuid": "m2"}],
            "next_page_token": "tok",
        })
        page2 = MagicMock(success=True, data={
            "meetings": [{"uuid": "m3"}],
            "next_page_token": None,
        })
        ds = MagicMock()
        ds.report_meetings = AsyncMock(side_effect=[page1, page2])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        meetings = await connector._list_report_meetings("u1", "2026-03-01", "2026-03-31")
        assert [m.uuid for m in meetings] == ["m1", "m2", "m3"]

    @pytest.mark.asyncio
    async def test_list_report_meetings_raises_on_failure(self) -> None:
        connector = _make_connector()
        page1 = MagicMock(success=True, data={"meetings": [{"uuid": "m1"}], "next_page_token": "tok"})
        fail = MagicMock(
            success=False,
            data={"code": 124, "message": "Access token is expired."},
            message="Failed with status 500",
        )
        ds = MagicMock()
        ds.report_meetings = AsyncMock(side_effect=[page1, fail])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="zoom_code=124"):
            await connector._list_report_meetings("u1", "2026-03-01", "2026-03-31")

    @pytest.mark.asyncio
    async def test_list_report_meetings_raises_on_a_success_with_no_body(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.report_meetings = AsyncMock(side_effect=[
            ZoomResponse(success=True, data={"meetings": [{"uuid": "a", "id": 1}], "next_page_token": "t"}),
            ZoomResponse(success=True, data=None, status_code=200),
        ])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="returned no body"):
            await connector._list_report_meetings("u1", "2026-03-01", "2026-03-31")

    @pytest.mark.asyncio
    async def test_list_report_meetings_with_an_empty_list_returns_nothing(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.report_meetings = AsyncMock(
            return_value=ZoomResponse(success=True, data={"meetings": [], "next_page_token": ""})
        )
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        meetings = await connector._list_report_meetings("u1", "2026-03-01", "2026-03-31")
        assert meetings == []

    @pytest.mark.asyncio
    async def test_list_meeting_participants_paginates(self) -> None:
        connector = _make_connector()
        page1 = MagicMock(success=True, data={
            "participants": [{"user_email": "a@x.com"}],
            "next_page_token": "t",
        })
        page2 = MagicMock(success=True, data={
            "participants": [{"user_email": "b@x.com"}],
            "next_page_token": None,
        })
        ds = MagicMock()
        ds.report_meeting_participants = AsyncMock(side_effect=[page1, page2])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._list_meeting_participants("encoded-uuid")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_get_meeting_detail_returns_none_on_failure(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.meeting = AsyncMock(return_value=MagicMock(success=False, data=None, message="404"))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._get_meeting_detail("999")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_meeting_detail_returns_none_on_exception(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.meeting = AsyncMock(side_effect=Exception("network error"))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._get_meeting_detail("999")
        assert result is None


# ============================================================================
# _fetch_transcript branches
# ============================================================================

class TestFetchTranscript:
    def _make_ds(self) -> MagicMock:
        return MagicMock()

    @pytest.mark.asyncio
    async def test_empty_uuid_returns_none(self) -> None:
        connector = _make_connector()
        ds = self._make_ds()
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        result = await connector._fetch_transcript("")
        assert result is None
        ds.meeting_transcript_metadata.assert_not_called()

    @pytest.mark.asyncio
    async def test_code_3322_returns_none_silently(self) -> None:
        connector = _make_connector()
        ds = self._make_ds()
        ds.meeting_transcript_metadata = AsyncMock(return_value=MagicMock(
            success=False,
            data={"code": 3322},
            message="no transcript",
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._fetch_transcript("some-uuid")
        assert result is None

    @pytest.mark.asyncio
    async def test_code_3001_meeting_not_found_returns_none(self) -> None:
        connector = _make_connector()
        ds = self._make_ds()
        ds.meeting_transcript_metadata = AsyncMock(return_value=MagicMock(
            success=False,
            data={"code": 3001},
            message="not found",
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._fetch_transcript("some-uuid")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_download_url_returns_none(self) -> None:
        connector = _make_connector()
        ds = self._make_ds()
        ds.meeting_transcript_metadata = AsyncMock(return_value=MagicMock(
            success=True,
            data={"download_url": None},
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._fetch_transcript("some-uuid")
        assert result is None

    @pytest.mark.asyncio
    async def test_download_failure_raises_with_source_status(self) -> None:
        """A blocked download must not read as "meeting had no transcript"."""
        connector = _make_connector()
        ds = self._make_ds()
        ds.meeting_transcript_metadata = AsyncMock(return_value=MagicMock(
            success=True,
            data={"download_url": "https://zoom.us/dl/transcript"},
        ))
        ds.meeting_transcript_download = AsyncMock(return_value=MagicMock(
            success=False, message="403", status_code=403,
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        with pytest.raises(HTTPException) as ei:
            await connector._fetch_transcript("some-uuid")
        assert ei.value.status_code == HttpStatusCode.FORBIDDEN.value

    @pytest.mark.asyncio
    async def test_successful_transcript_returned(self) -> None:
        connector = _make_connector()
        ds = self._make_ds()
        ds.meeting_transcript_metadata = AsyncMock(return_value=MagicMock(
            success=True,
            data={"download_url": "https://zoom.us/dl/transcript"},
        ))
        ds.meeting_transcript_download = AsyncMock(return_value=MagicMock(
            success=True,
            data={"transcript_text": "Hello world"},
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._fetch_transcript("some-uuid")
        assert result == "Hello world"

    @pytest.mark.asyncio
    async def test_exception_during_fetch_is_mapped(self) -> None:
        connector = _make_connector()
        ds = self._make_ds()
        ds.meeting_transcript_metadata = AsyncMock(side_effect=RuntimeError("crash"))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        with pytest.raises(HTTPException) as ei:
            await connector._fetch_transcript("some-uuid")
        assert ei.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value


# ============================================================================
# _build_app_users
# ============================================================================

class TestBuildAppUsers:
    def test_maps_users_with_display_name(self) -> None:
        connector = _make_connector()
        users = [
            ZoomUser(
                id="u1",
                email="User@Example.com",
                display_name="Display Name",
                first_name="First",
                last_name="Last",
                created_at="2026-01-01T00:00:00Z",
            )
        ]
        result = connector._build_app_users(users)
        assert len(result) == 1
        assert result[0].email == "user@example.com"
        assert result[0].full_name == "Display Name"

    def test_falls_back_to_first_last_name(self) -> None:
        connector = _make_connector()
        users = [ZoomUser(id="u1", email="a@b.com", first_name="Joe", last_name="Smith")]
        result = connector._build_app_users(users)
        assert result[0].full_name == "Joe Smith"

    def test_skips_users_without_email(self) -> None:
        connector = _make_connector()
        users = [ZoomUser(id="u1", email="")]
        result = connector._build_app_users(users)
        assert result == []

    def test_skips_users_without_id(self) -> None:
        connector = _make_connector()
        users = [ZoomUser(id="", email="a@b.com")]
        result = connector._build_app_users(users)
        assert result == []

    def test_multiple_users_all_mapped(self) -> None:
        connector = _make_connector()
        users = [
            ZoomUser(id="u1", email="a@b.com", first_name="A", last_name="B"),
            ZoomUser(id="u2", email="c@d.com", first_name="C", last_name="D"),
        ]
        result = connector._build_app_users(users)
        assert len(result) == 2


# ============================================================================
# _encode_uuid
# ============================================================================

class TestEncodeUuid:
    def test_simple_uuid_single_encoded(self) -> None:
        uuid = "WJx2ow0jRU2wFut0EeIrEA=="
        encoded = ZoomConnector._encode_uuid(uuid)
        assert "==" not in encoded
        assert "%3D%3D" in encoded

    def test_uuid_starting_with_slash_double_encoded(self) -> None:
        uuid = "/Mn/RVBn=="
        encoded = ZoomConnector._encode_uuid(uuid)
        # Double encoded: / → %25 2F
        assert "%252F" in encoded

    def test_uuid_containing_double_slash_double_encoded(self) -> None:
        uuid = "abc//def"
        encoded = ZoomConnector._encode_uuid(uuid)
        assert "%252F" in encoded


# ============================================================================
# _zoom_iso_to_ms
# ============================================================================

class TestZoomIsoToMs:
    def test_valid_iso_z_suffix(self) -> None:
        result = ZoomConnector._zoom_iso_to_ms("2026-03-30T18:00:00Z")
        assert isinstance(result, int)
        assert result > 0

    def test_none_returns_none(self) -> None:
        assert ZoomConnector._zoom_iso_to_ms(None) is None

    def test_empty_returns_none(self) -> None:
        assert ZoomConnector._zoom_iso_to_ms("") is None

    def test_invalid_string_returns_none(self) -> None:
        assert ZoomConnector._zoom_iso_to_ms("not-a-date") is None

    def test_non_string_returns_none(self) -> None:
        assert ZoomConnector._zoom_iso_to_ms(12345) is None  # type: ignore[arg-type]


# ============================================================================
# init / test_connection_and_access
# ============================================================================

class TestZoomConnectorInit:
    @pytest.mark.asyncio
    async def test_init_success(self) -> None:
        connector = _make_connector()
        mock_client = MagicMock()
        mock_client.get_client.return_value = MagicMock()

        with patch(
            "app.connectors.sources.zoom.connector.ZoomClient"
        ) as MockClient, patch(
            "app.connectors.sources.zoom.connector.ZoomDataSource"
        ):
            MockClient.build_from_services = AsyncMock(return_value=mock_client)
            result = await connector.init()

        assert result is True
        assert connector.external_client is mock_client

    @pytest.mark.asyncio
    async def test_init_failure_returns_false(self) -> None:
        connector = _make_connector()
        with patch(
            "app.connectors.sources.zoom.connector.ZoomClient"
        ) as MockClient:
            MockClient.build_from_services = AsyncMock(
                side_effect=Exception("bad creds")
            )
            result = await connector.init()

        assert result is False

    @pytest.mark.asyncio
    async def test_test_connection_and_access_success(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        ds = MagicMock()
        ds.users = AsyncMock(return_value=MagicMock(success=True))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_test_connection_and_access_failure(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        ds = MagicMock()
        ds.users = AsyncMock(return_value=MagicMock(success=False, message="401"))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector.test_connection_and_access()
        assert result is False


def _make_meeting_record(**kwargs: object) -> MeetingRecord:
    defaults = {
        "id": "mr-1",
        "org_id": "org-1",
        "record_name": "Test Meeting",
        "record_type": RecordType.MEETING,
        "external_record_id": "uuid-1",
        "version": 1,
        "origin": OriginTypes.CONNECTOR,
        "connector_name": Connectors.ZOOM,
        "connector_id": "zoom-conn-1",
        "mime_type": MimeTypes.BLOCKS.value,
        "weburl": "https://zoom.us/recording/meeting/transcript",
    }
    defaults.update(kwargs)
    return MeetingRecord(**defaults)


def _make_generic_record(**kwargs: object) -> Record:
    defaults = {
        "id": "r-1",
        "org_id": "org-1",
        "record_name": "Generic",
        "record_type": RecordType.MESSAGE,
        "external_record_id": "ext-1",
        "version": 1,
        "origin": OriginTypes.CONNECTOR,
        "connector_name": Connectors.ZOOM,
        "connector_id": "zoom-conn-1",
    }
    defaults.update(kwargs)
    return Record(**defaults)


async def _read_streaming_response(response: object) -> bytes:
    chunks: list[bytes] = []
    async for chunk in response.body_iterator:  # type: ignore[attr-defined]
        chunks.append(chunk)
    return b"".join(chunks)


class TestZoomConnectorUtilities:
    def test_today_returns_utc_date(self) -> None:
        fixed = datetime(2026, 5, 21, 12, 0, 0, tzinfo=timezone.utc)
        with patch(
            "app.connectors.sources.zoom.connector.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = fixed
            mock_dt.fromisoformat = datetime.fromisoformat
            assert ZoomConnector._today() == date(2026, 5, 21)

    @pytest.mark.asyncio
    async def test_load_filters(self) -> None:
        connector = _make_connector()
        sync_filters = FilterCollection()
        indexing_filters = FilterCollection()

        with patch(
            "app.connectors.sources.zoom.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(sync_filters, indexing_filters),
        ) as mock_load:
            await connector._load_filters()

        mock_load.assert_awaited_once_with(
            connector.config_service, "zoom", connector.connector_id, connector.logger
        )
        assert connector.sync_filters is sync_filters
        assert connector.indexing_filters is indexing_filters

    def test_get_signed_url_returns_none(self) -> None:
        connector = _make_connector()
        assert connector.get_signed_url(MagicMock()) is None

    def test_handle_webhook_notification_is_noop(self) -> None:
        connector = _make_connector()
        connector.handle_webhook_notification({"event": "meeting.ended"})

    @pytest.mark.asyncio
    async def test_get_filter_options_returns_empty(self) -> None:
        connector = _make_connector()

        def _filter_options_response(**kwargs: object) -> FilterOptionsResponse:
            return FilterOptionsResponse(
                success=bool(kwargs.get("success", True)),
                options=list(kwargs.get("options", [])),
                page=int(kwargs.get("page", 1)),
                limit=int(kwargs.get("limit", 20)),
                has_more=bool(kwargs.get("has_more", False)),
            )

        with patch(
            "app.connectors.sources.zoom.connector.FilterOptionsResponse",
            side_effect=_filter_options_response,
        ):
            result = await connector.get_filter_options("meetings", page=1, limit=10)

        assert result.options == []
        assert result.has_more is False
        assert result.success is True


class TestGetFreshDatasourceErrors:
    @pytest.mark.asyncio
    async def test_raises_when_data_source_not_initialized(self) -> None:
        connector = _make_connector()
        connector.external_client = MagicMock()
        connector.data_source = None

        with pytest.raises(HTTPException) as ei:
            await connector._get_fresh_datasource()
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value

    @pytest.mark.asyncio
    async def test_raises_when_config_missing(self) -> None:
        connector = _make_connector()
        connector.external_client = MagicMock()
        connector.data_source = MagicMock()
        connector.config_service.get_config = AsyncMock(return_value=None)

        with pytest.raises(HTTPException) as ei:
            await connector._get_fresh_datasource()
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value


class TestRunSyncInitAndAppUsers:
    @pytest.mark.asyncio
    async def test_run_sync_initializes_and_syncs_app_users(self) -> None:
        connector = _make_connector()
        connector.data_source = None
        connector.init = AsyncMock(
            side_effect=lambda: setattr(connector, "data_source", MagicMock()) or True
        )
        connector._load_filters = AsyncMock()  # type: ignore[method-assign]
        connector._today = MagicMock(return_value=date(2026, 3, 31))  # type: ignore[method-assign]
        connector._list_users = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomUser(id="u1", email="user@example.com", first_name="A", last_name="B")]
        )
        connector._sync_meetings_for_user = AsyncMock()  # type: ignore[method-assign]

        await connector.run_sync()

        connector.init.assert_awaited_once()
        connector._load_filters.assert_awaited_once()
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()
        connector._sync_meetings_for_user.assert_awaited_once()


class TestBuildRecordGroup:
    def test_builds_group_with_owner_permission(self) -> None:
        connector = _make_connector()
        zoom_user = ZoomUser(
            id="user-123",
            email="Host@Example.com",
            first_name="Jane",
            last_name="Doe",
        )

        group, perms = connector._build_record_group(zoom_user)

        assert group.external_group_id == "user-123"
        assert group.name == "Jane Doe"
        assert group.group_type == RecordGroupType.USER_GROUP
        assert len(perms) == 1
        assert perms[0].email == "host@example.com"
        assert perms[0].type == PermissionType.OWNER
        assert perms[0].external_id == "user-123"     # names the account, not just its address

    def test_builds_group_without_email(self) -> None:
        connector = _make_connector()
        zoom_user = ZoomUser(id="user-456", email="", first_name="", last_name="")

        group, perms = connector._build_record_group(zoom_user)

        assert group.name == ""
        assert perms == []


class TestBuildMeetingRecordEdgeCases:
    def test_invalid_start_time_does_not_set_source_ts(self) -> None:
        connector = _make_connector()
        meeting = ZoomMeetingReport(
            id=1,
            uuid="uuid-1",
            topic="Bad Date Meeting",
            host_id="host-1",
            start_time="not-a-valid-date",
            end_time="2026-03-30T19:00:00Z",
        )

        rec = connector._build_meeting_record(
            meeting_obj=meeting,
            meeting_uuid="uuid-1",
            meeting_detail=None,
            host_email="host@example.com",
            record_group_id="rg-1",
        )

        assert rec.source_created_at is None
        assert rec.record_name == "Bad Date Meeting (not-a-valid-date)"

    def test_indexing_disabled_sets_auto_index_off(self) -> None:
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=False)

        meeting = ZoomMeetingReport(
            id=1,
            uuid="uuid-1",
            topic="Indexed Off",
            host_id="host-1",
            start_time="2026-03-30T18:00:00Z",
        )

        rec = connector._build_meeting_record(
            meeting_obj=meeting,
            meeting_uuid="uuid-1",
            meeting_detail=None,
            host_email="host@example.com",
            record_group_id="rg-1",
        )

        assert rec.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestBuildMeetingPermissionsEdgeCases:
    @pytest.mark.asyncio
    async def test_skips_owner_when_host_email_empty(self) -> None:
        connector = _make_connector()
        connector._list_meeting_participants = AsyncMock(return_value=[])  # type: ignore[method-assign]

        perms, participants_read = await connector._build_meeting_permissions(
            meeting_detail=None,
            encoded_uuid="encoded",
            host_email="",
        )

        assert perms == []
        assert participants_read is True


class TestApiWrapperEdgeCases:
    @pytest.mark.asyncio
    async def test_list_meeting_participants_breaks_on_failure(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.report_meeting_participants = AsyncMock(
            return_value=MagicMock(success=False, data=None, message="403")
        )
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._list_meeting_participants("encoded-uuid")
        assert result == []

    @pytest.mark.asyncio
    async def test_get_meeting_detail_success(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.meeting = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "id": 123,
                "join_url": "https://zoom.us/j/123",
                "settings": {"alternative_hosts": "alt@example.com"},
            },
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        detail = await connector._get_meeting_detail("123")

        assert detail is not None
        assert detail.join_url == "https://zoom.us/j/123"
        assert detail.settings.alternative_hosts == "alt@example.com"


class TestFetchTranscriptEdgeCases:
    @pytest.mark.asyncio
    async def test_unknown_zoom_code_logs_warning_and_raises(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.meeting_transcript_metadata = AsyncMock(return_value=MagicMock(
            success=False,
            data={"code": 9999},
            message="unexpected",
            status_code=401,
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        with pytest.raises(HTTPException) as ei:
            await connector._fetch_transcript("uuid-1")
        # An expired token is a reconnect prompt, not "no transcript".
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value
        connector.logger.warning.assert_called_once_with(
            "Zoom: transcript metadata call failed for %s "
            "(zoom_code=%s, message=%s)",
            "uuid-1",
            9999,
            "unexpected",
        )

    @pytest.mark.asyncio
    async def test_non_dict_metadata_data_returns_none(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.meeting_transcript_metadata = AsyncMock(return_value=MagicMock(
            success=True,
            data="not-a-dict",
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        result = await connector._fetch_transcript("uuid-1")
        assert result is None


class TestProcessOneMeetingBranches:
    @pytest.mark.asyncio
    async def test_skips_recording_fetch_when_meeting_id_missing(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.recording_get = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._build_meeting_permissions = AsyncMock(return_value=([], True))  # type: ignore[method-assign]

        sem = asyncio.Semaphore(1)
        result = await connector._process_one_meeting(
            sem,
            ZoomMeetingReport(id=None, uuid="uuid-no-id"),
            "host@example.com",
            "rg-1",
        )

        assert result is not None
        rec, _ = result
        assert rec.recording_url is None
        ds.recording_get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recording_fetch_unsuccessful_keeps_recording_url_none(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.recording_get = AsyncMock(return_value=MagicMock(success=False, data=None))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._build_meeting_permissions = AsyncMock(return_value=([], True))  # type: ignore[method-assign]

        sem = asyncio.Semaphore(1)
        result = await connector._process_one_meeting(
            sem,
            ZoomMeetingReport(id=123, uuid="uuid-1"),
            "host@example.com",
            "rg-1",
        )

        assert result is not None
        rec, _ = result
        assert rec.recording_url is None


class TestBuildParticipantsMarkdown:
    def test_empty_participants_returns_empty_string(self) -> None:
        assert ZoomConnector._build_participants_markdown([]) == ""

    def test_renders_participant_table(self) -> None:
        participants = [
            ZoomParticipant(
                name="Alice",
                user_email="alice@example.com",
                duration=120,
                join_time="2026-03-30T18:00:00Z",
                leave_time="2026-03-30T18:02:00Z",
            ),
            ZoomParticipant(name="", user_email="", duration=0, join_time="", leave_time=""),
        ]
        md = ZoomConnector._build_participants_markdown(participants)

        assert "| Name | Email | Duration (min) | Joined | Left |" in md
        assert "Alice" in md
        assert "alice@example.com" in md
        assert "2.0" in md
        assert "—" in md


class TestStreamRecord:
    @pytest.mark.asyncio
    async def test_stream_record_with_transcript_and_participants(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._fetch_transcript = AsyncMock(return_value="Hello transcript")  # type: ignore[method-assign]
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomParticipant(name="Bob", user_email="bob@example.com", duration=60)]
        )

        record = _make_meeting_record(
            id="rec-1",
            external_record_id="meeting-uuid",
        )

        response = await connector.stream_record(record)
        body = await _read_streaming_response(response)
        payload = json.loads(body.decode("utf-8"))

        assert response.media_type is not None
        assert len(payload["block_groups"]) == 2
        assert payload["block_groups"][0]["data"] == "Hello transcript"
        assert "Bob" in payload["block_groups"][1]["data"]

    @pytest.mark.asyncio
    async def test_stream_record_without_external_id(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._fetch_transcript = AsyncMock()  # type: ignore[method-assign]
        connector._list_meeting_participants = AsyncMock()  # type: ignore[method-assign]

        record = _make_meeting_record(id="rec-2", external_record_id="")

        await connector.stream_record(record)

        connector._fetch_transcript.assert_not_awaited()
        connector._list_meeting_participants.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stream_record_participants_fetch_failure_propagates(self) -> None:
        """A failed participants call must not be served as an empty section."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._fetch_transcript = AsyncMock(return_value="")  # type: ignore[method-assign]
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            side_effect=HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail="expired")
        )

        record = _make_meeting_record(id="rec-3")

        with pytest.raises(HTTPException) as ei:
            await connector.stream_record(record)
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value

    @pytest.mark.asyncio
    async def test_stream_record_without_data_source_raises(self) -> None:
        connector = _make_connector()
        connector.data_source = None

        with pytest.raises(HTTPException) as ei:
            await connector.stream_record(_make_meeting_record(id="rec-4"))
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value


class TestConnectionAndAccess:
    @pytest.mark.asyncio
    async def test_initializes_when_data_source_missing(self) -> None:
        connector = _make_connector()
        connector.data_source = None
        connector.init = AsyncMock(
            side_effect=lambda: setattr(connector, "data_source", MagicMock()) or True
        )
        ds = MagicMock()
        ds.users = AsyncMock(return_value=MagicMock(success=True))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        assert await connector.test_connection_and_access() is True
        connector.init.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_fresh_datasource = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

        assert await connector.test_connection_and_access() is False


class TestCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_closes_client(self) -> None:
        connector = _make_connector()
        internal = MagicMock()
        internal.close = AsyncMock()
        external = MagicMock()
        external.get_client.return_value = internal
        connector.external_client = external
        connector.data_source = MagicMock()

        await connector.cleanup()

        internal.close.assert_awaited_once()
        assert connector.external_client is None
        assert connector.data_source is None

    @pytest.mark.asyncio
    async def test_cleanup_handles_close_error(self) -> None:
        connector = _make_connector()
        internal = MagicMock()
        internal.close = AsyncMock(side_effect=RuntimeError("already closed"))
        external = MagicMock()
        external.get_client.return_value = internal
        connector.external_client = external
        connector.data_source = MagicMock()

        await connector.cleanup()

        assert connector.external_client is None
        assert connector.data_source is None

    @pytest.mark.asyncio
    async def test_cleanup_without_external_client(self) -> None:
        connector = _make_connector()
        connector.external_client = None
        connector.data_source = MagicMock()

        await connector.cleanup()

        assert connector.data_source is None

    @pytest.mark.asyncio
    async def test_cleanup_skips_close_when_not_available(self) -> None:
        connector = _make_connector()
        internal = MagicMock(spec=[])
        external = MagicMock()
        external.get_client.return_value = internal
        connector.external_client = external
        connector.data_source = MagicMock()

        await connector.cleanup()

        assert connector.external_client is None
        assert connector.data_source is None

    @pytest.mark.asyncio
    async def test_cleanup_outer_exception_logged(self) -> None:
        connector = _make_connector()
        connector.logger.info.side_effect = [None, RuntimeError("log failed")]

        await connector.cleanup()

        connector.logger.warning.assert_called_once()
        warning_args = connector.logger.warning.call_args[0]
        assert warning_args[0] == "Error during Zoom cleanup: %s"
        assert str(warning_args[1]) == "log failed"


class TestReindexRecords:
    @pytest.mark.asyncio
    async def test_empty_list_returns_early(self) -> None:
        connector = _make_connector()
        await connector.reindex_records([])
        connector.data_entities_processor.reindex_existing_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reindexes_meeting_records(self) -> None:
        connector = _make_connector()
        record = _make_meeting_record()

        await connector.reindex_records([record])

        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with([record])

    @pytest.mark.asyncio
    async def test_skips_non_meeting_records(self) -> None:
        connector = _make_connector()
        generic = _make_generic_record()

        await connector.reindex_records([generic])

        connector.data_entities_processor.reindex_existing_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handles_not_implemented_error(self) -> None:
        connector = _make_connector()
        connector.data_entities_processor.reindex_existing_records = AsyncMock(
            side_effect=NotImplementedError("kafka not wired")
        )

        await connector.reindex_records([_make_meeting_record()])

        connector.logger.warning.assert_called_once()
        warning_args = connector.logger.warning.call_args[0]
        assert warning_args[0] == "Cannot reindex records - to_kafka_record not implemented: %s"
        assert isinstance(warning_args[1], NotImplementedError)
        assert str(warning_args[1]) == "kafka not wired"

    @pytest.mark.asyncio
    async def test_mixed_records_only_reindexes_meetings(self) -> None:
        connector = _make_connector()
        meeting = _make_meeting_record(id="mr-2")
        generic = _make_generic_record(id="r-2", record_name="Other")

        await connector.reindex_records([meeting, generic])

        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with([meeting])

    @pytest.mark.asyncio
    async def test_reraises_on_unexpected_error(self) -> None:
        connector = _make_connector()
        connector.data_entities_processor.reindex_existing_records = AsyncMock(
            side_effect=RuntimeError("reindex failed")
        )

        with pytest.raises(RuntimeError, match="reindex failed"):
            await connector.reindex_records([_make_meeting_record()])


class TestCreateConnector:
    @pytest.mark.asyncio
    async def test_create_connector_builds_instance(self) -> None:
        logger = MagicMock()
        data_store_provider = MagicMock()
        config_service = AsyncMock()
        processor = MagicMock()
        processor.org_id = "org-1"

        connector = await ZoomConnector.create_connector(
            logger=logger,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id="zoom-new",
            scope="team",
            created_by="creator-1",
            data_entities_processor=processor,
        )

        assert isinstance(connector, ZoomConnector)
        assert connector.connector_id == "zoom-new"


class TestBuildAppUsersTimestamps:
    def test_uses_user_created_at_and_last_login(self) -> None:
        connector = _make_connector()
        users = [
            ZoomUser(
                id="u1",
                email="a@b.com",
                user_created_at="2026-01-01T00:00:00Z",
                last_login_time="2026-02-01T00:00:00Z",
            )
        ]

        result = connector._build_app_users(users)

        assert len(result) == 1
        assert result[0].created_at == result[0].source_created_at
        assert result[0].updated_at == result[0].source_updated_at
        assert result[0].updated_at != result[0].created_at


def _reads(connector: ZoomConnector, **answers: object) -> MagicMock:
    ds = MagicMock(**{name: AsyncMock(return_value=answer) for name, answer in answers.items()})
    connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
    return ds


def _answer(data: object = None, *, success: bool = True, status: int | None = 200) -> MagicMock:
    return MagicMock(success=success, data=data, message=f"HTTP {status}", error=None, status_code=status)


class TestListingsThatAreNotWhole:
    """An answer that cannot be the whole list is never taken for one."""

    def test_the_incomplete_run_reached_its_end(self) -> None:
        assert issubclass(ZoomIncompleteSyncError, IncompleteSyncError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data", [{"users": []}, {"users": None}, {"page_size": 30}, {"users": "x"}])
    async def test_a_user_list_that_lists_no_one_makes_the_run_incomplete(self, data: object) -> None:
        connector = _make_connector()
        _reads(connector, users=_answer(data))
        assert await connector._list_users() == []
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_a_user_page_without_a_list_keeps_the_pages_before_it(self) -> None:
        connector = _make_connector()
        ds = MagicMock()
        ds.users = AsyncMock(side_effect=[
            _answer({"users": [{"id": "u1"}], "next_page_token": "t"}), _answer({"next_page_token": ""}),
        ])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]
        assert [u.id for u in await connector._list_users()] == ["u1"]
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data", [{"meetings": None}, {"next_page_token": ""}, {"meetings": "x"}])
    async def test_a_report_without_a_meeting_list_is_not_an_empty_report(self, data: object) -> None:
        connector = _make_connector()
        _reads(connector, report_meetings=_answer(data))
        with pytest.raises(RuntimeError, match="no meeting list"):
            await connector._list_report_meetings("u1", "2026-03-01", "2026-03-31")

    @pytest.mark.asyncio
    async def test_a_participants_page_without_a_list_adds_the_grants_read(self) -> None:
        connector = _make_connector()
        _reads(connector, report_meeting_participants=_answer({"participants": None}))
        _, participants_read = await connector._build_meeting_permissions(None, "u", "host@example.com")
        assert participants_read is False

    @pytest.mark.asyncio
    async def test_a_page_token_that_comes_back_ends_the_listing(self) -> None:
        connector = _make_connector()
        ds = _reads(connector, report_meetings=_answer({"meetings": [], "next_page_token": "t"}))
        with pytest.raises(ZoomReadError, match="page token"):
            await connector._list_report_meetings("u1", "2026-03-01", "2026-03-31")
        assert ds.report_meetings.await_count == 2

    @pytest.mark.asyncio
    async def test_a_user_page_token_that_comes_back_makes_the_run_incomplete(self) -> None:
        connector = _make_connector()
        ds = _reads(connector, users=_answer({"users": [{"id": "u1"}], "next_page_token": "t"}))
        assert [u.id for u in await connector._list_users()] == ["u1"]
        assert ds.users.await_count == 2
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_a_participants_page_token_that_comes_back_adds_the_grants_read(self) -> None:
        connector = _make_connector()
        _reads(connector, report_meeting_participants=_answer(
            {"participants": [{"user_email": "p@x.io"}], "next_page_token": "t"}))
        perms, participants_read = await connector._build_meeting_permissions(None, "u", "host@example.com")
        assert participants_read is False
        assert {p.email for p in perms} == {"host@example.com", "p@x.io"}


class TestMeetingBuild:
    def test_a_checkpoint_older_than_six_months_asks_for_six_months(self) -> None:
        today = date(2026, 11, 20)
        chunks = ZoomConnector._calculate_sync_chunks(None, today - timedelta(days=400), today)
        assert chunks[0][0] == (today - timedelta(days=180)).isoformat()

    @pytest.mark.asyncio
    async def test_the_meeting_is_filed_under_the_user_whose_report_lists_it(self) -> None:
        connector = _make_connector()
        connector._get_user_meeting_sync_point = AsyncMock(return_value=date(2026, 3, 30))  # type: ignore[method-assign]
        connector._update_user_meeting_sync_point = AsyncMock()  # type: ignore[method-assign]
        _reads(connector, report_meetings=_answer({"meetings": [{"uuid": "u", "id": 1}]}), meeting=_answer({}),
               recording_get=_answer({}), report_meeting_participants=_answer({"participants": []}))
        await connector._sync_meetings_for_user(ZoomUser(id="host-id", email="host@example.com"), date(2026, 3, 31))
        [(record, _)] = connector.data_entities_processor.on_new_records.await_args.args[0]
        assert (record.external_record_group_id, record.host_id) == ("host-id", "host-id")

    @pytest.mark.asyncio
    async def test_the_recording_is_read_for_the_instance(self) -> None:
        connector = _make_connector()
        ds = _reads(connector, meeting=_answer({}), recording_get=_answer({"share_url": "https://zoom.us/rec/1"}),
                    report_meeting_participants=_answer({"participants": []}))
        record, _ = await connector._process_one_meeting(
            asyncio.Semaphore(1), ZoomMeetingReport(uuid="/u//1", id=7), "host@example.com", "rg")
        ds.recording_get.assert_awaited_once_with("%252Fu%252F%252F1")
        assert record.recording_url == "https://zoom.us/rec/1"

    @pytest.mark.asyncio
    async def test_run_sync_knows_each_listed_users_address_by_id(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._load_filters = AsyncMock()  # type: ignore[method-assign]
        connector._list_users = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomUser(id="zid", email=" Alt@Example.com "), ZoomUser(id="", email="x@example.com")]
        )
        connector._build_app_users = MagicMock(return_value=[])  # type: ignore[method-assign]
        connector._sync_meetings_for_user = AsyncMock()  # type: ignore[method-assign]
        await connector.run_sync()
        assert connector._user_emails == {"zid": "alt@example.com"}

    @pytest.mark.asyncio
    async def test_an_alternative_host_listed_by_user_id_reads_the_meeting(self) -> None:
        connector = _make_connector()
        connector._user_emails = {"zid": "alt@example.com"}
        _reads(connector, report_meeting_participants=_answer({"participants": []}))
        detail = ZoomMeetingDetail.model_validate({"settings": {"alternative_hosts": "zid; unknown ;B@x.io"}})
        perms, _ = await connector._build_meeting_permissions(detail, "u", "host@example.com")
        assert [p.email for p in perms] == ["host@example.com", "alt@example.com", "b@x.io"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("cut", "whole"), [(True, False), (False, True)])
    async def test_an_alternative_host_id_unresolved_after_a_cut_listing_keeps_the_stored_grants(
        self, cut: bool, whole: bool
    ) -> None:
        connector = _make_connector()
        connector._user_listing = SourceUserListing(includes_inactive=False)
        if cut:
            connector._user_listing.cut("users() failed")
        _reads(connector, report_meeting_participants=_answer({"participants": []}))
        detail = ZoomMeetingDetail.model_validate({"settings": {"alternative_hosts": "zid"}})
        perms, read_in_full = await connector._build_meeting_permissions(detail, "u", "host@example.com")
        assert [p.email for p in perms] == ["host@example.com"]
        assert read_in_full is whole

    @pytest.mark.asyncio
    async def test_a_page_token_that_comes_back_after_another_stops_the_listing(self) -> None:
        connector = _make_connector()
        pages = [{"users": [{"id": f"u{i}"}], "next_page_token": t} for i, t in enumerate(["A", "B", "A"])]
        ds = MagicMock()
        ds.users = AsyncMock(side_effect=[ZoomResponse(success=True, data=d) for d in pages])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)  # type: ignore[method-assign]

        users = await connector._list_users()

        assert [u.id for u in users] == ["u0", "u1"]
        assert ds.users.await_count == 3
        assert connector.full_sync_coverage().complete is False

    def test_a_pipe_or_line_break_in_a_name_stays_in_its_cell(self) -> None:
        table = ZoomConnector._build_participants_markdown(
            [ZoomParticipant(name="A | B\nC", user_email="a@x.io", duration=60)])
        assert "A \\| B C" in table and len(table.splitlines()) == 3

    def test_a_backslash_before_a_pipe_in_a_name_stays_in_its_cell(self) -> None:
        table = ZoomConnector._build_participants_markdown(
            [ZoomParticipant(name="A \\| B", user_email="a@x.io", duration=60)])
        assert "| A \\\\\\| B | a@x.io |" in table

    def test_a_backtick_in_a_name_opens_no_code_span(self) -> None:
        table = ZoomConnector._build_participants_markdown(
            [ZoomParticipant(name="`a\\b`", user_email="a@x.io", duration=60)])
        assert "| \\`a\\\\b\\` | a@x.io |" in table


class TestMeetingGrantsNameTheZoomAccount:
    """A grant to a re-used address is written only when it names the account holding it now by its Zoom user id."""

    @pytest.mark.asyncio
    async def test_host_and_signed_in_participants_carry_their_user_id_and_others_none(self) -> None:
        connector = _make_connector()
        connector._user_emails = {"zu-alt2": "alt2@example.com"}
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ZoomParticipant(user_email="p1@example.com"),                                   # joined first signed out
                ZoomParticipant(user_email="P1@example.com", participant_user_id="zu-p1"),      # then signed in
                ZoomParticipant(user_email="guest@else.com"),                                   # never signed in
                ZoomParticipant(user_email="alt@example.com", participant_user_id="zu-alt"),
            ]
        )
        meeting_detail = ZoomMeetingDetail.model_validate({
            "settings": {"alternative_hosts": "alt@example.com;zu-alt2;byaddr@example.com",
                         "meeting_invitees": [{"email": "inv@example.com"}]},
        })

        perms, _ = await connector._build_meeting_permissions(
            meeting_detail=meeting_detail, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host",
        )

        assert {(p.email, p.external_id) for p in perms} == {
            ("host@example.com", "zu-host"), ("p1@example.com", "zu-p1"), ("alt@example.com", "zu-alt"),
            ("alt2@example.com", "zu-alt2"), ("byaddr@example.com", None),
            ("guest@else.com", None), ("inv@example.com", None),
        }

    @pytest.mark.asyncio
    async def test_an_alternative_host_named_by_id_upgrades_a_signed_out_participants_grant(self) -> None:
        """A participant who joined signed out took the address with no id; the alternative host's id names the
        account, so the one grant to that address carries it. A signed-in participant's id is kept."""
        connector = _make_connector()
        connector._user_emails = {"zu-alt": "alt@example.com", "zu-other": "p1@example.com"}
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ZoomParticipant(user_email="Alt@example.com"),
                # Signed in as the listed user's own account (the listing gives this address to zu-other).
                ZoomParticipant(user_email="p1@example.com", participant_user_id="zu-other"),
            ]
        )
        detail = ZoomMeetingDetail.model_validate({"settings": {"alternative_hosts": "zu-alt;zu-other"}})

        perms, _ = await connector._build_meeting_permissions(
            meeting_detail=detail, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host",
        )

        assert sorted((p.email, p.external_id, p.type) for p in perms if p.email != "host@example.com") == [
            ("alt@example.com", "zu-alt", PermissionType.READ), ("p1@example.com", "zu-other", PermissionType.READ),
        ]

    @pytest.mark.asyncio
    async def test_a_meeting_is_granted_to_the_host_by_the_listed_users_id(self) -> None:
        connector = _make_connector()
        connector._get_meeting_detail = AsyncMock(return_value=None)  # type: ignore[method-assign]
        connector._get_fresh_datasource = AsyncMock(side_effect=Exception("no recording"))  # type: ignore[method-assign]
        connector._list_meeting_participants = AsyncMock(return_value=[])  # type: ignore[method-assign]

        result = await connector._process_one_meeting(
            asyncio.Semaphore(1), ZoomMeetingReport(id=1, uuid="m-1"), "host@example.com", "rg-1", "zu-host",
        )

        assert result is not None
        assert [(p.email, p.external_id) for p in result[1]] == [("host@example.com", "zu-host")]


class TestOutsideParticipantsGoThroughTheAccountCheck:
    """A signed-in participant from another Zoom account is never listed; its participant_user_id is checked."""

    @pytest.mark.asyncio
    async def test_an_outsiders_address_handed_to_another_account_loses_the_earlier_accounts_grants(self) -> None:
        import logging

        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )
        from tests.support.in_memory_config import InMemoryConfigService

        connector = _make_connector()
        dep = connector.data_entities_processor
        dep.get_app_user_links = AsyncMock(return_value=[])
        dep.remove_user_access_to_connector = AsyncMock(return_value=1)
        dep.owe_full_sync = AsyncMock()
        accounts = SourceAccounts(dep, "zoom-conn-1", InMemoryConfigService(), logging.getLogger("t"))
        dep.source_accounts = MagicMock(return_value=accounts)
        listing = SourceUserListing(includes_inactive=False)
        listing.add_row("host@example.com", "zu-host")
        listing.finish()
        connector._user_listing = listing
        connector._user_emails = {"zu-host": "host@example.com"}

        async def meeting(participant_id: str, joined: str) -> list:
            connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
                return_value=[ZoomParticipant(user_email="guest@example.org", participant_user_id=participant_id,
                                              join_time=joined),
                              ZoomParticipant(user_email="host@example.com", participant_user_id="zu-host")])
            perms, _ = await connector._build_meeting_permissions(
                meeting_detail=None, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host")
            return perms

        await meeting("zu-guest-1", "2026-03-01T10:00:00Z")
        dep.remove_user_access_to_connector.assert_not_awaited()
        perms = await meeting("zu-guest-2", "2026-06-01T10:00:00Z")

        dep.remove_user_access_to_connector.assert_awaited_once()
        assert dep.owe_full_sync.await_args_list == [call("zoom-conn-1")] * 2     # before the save and after it
        await meeting("zu-guest-2", "2026-06-01T10:00:00Z")
        await meeting("zu-guest-1", "2026-03-01T10:00:00Z")
        assert dep.owe_full_sync.await_count == 2     # the full sync reads both again and owes no other
        assert dep.remove_user_access_to_connector.await_args.args[:2] == ("zoom-conn-1", "guest@example.org")
        assert ("guest@example.org", "zu-guest-2") in {(p.email, p.external_id) for p in perms}
        await accounts.ensure_loaded()
        assert accounts.holds("guest@example.org", "zu-guest-2") and not accounts.holds("guest@example.org", "zu-guest-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", ["present_first", "past_first"])
    async def test_a_past_meeting_read_after_a_later_one_does_not_hand_the_address_back(self, order: str) -> None:
        """Past meetings of many hosts are read in no set order. The report names a participant's account as it was at
        the meeting, so the account seen at the later meeting keeps the address: the earlier one's meeting is not
        granted to the address, the later one's is, in either order."""
        import logging

        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )
        from tests.support.in_memory_config import InMemoryConfigService

        connector = _make_connector()
        dep = connector.data_entities_processor
        dep.get_app_user_links = AsyncMock(return_value=[])
        dep.remove_user_access_to_connector = AsyncMock(return_value=1)
        dep.owe_full_sync = AsyncMock()
        accounts = SourceAccounts(dep, "zoom-conn-1", InMemoryConfigService(), logging.getLogger("t"))
        dep.source_accounts = MagicMock(return_value=accounts)
        listing = SourceUserListing(includes_inactive=False)
        listing.add_row("host@example.com", "zu-host")
        listing.finish()
        connector._user_listing = listing
        connector._user_emails = {"zu-host": "host@example.com"}

        async def meeting(participant_id: str, joined: str) -> None:
            connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
                return_value=[ZoomParticipant(user_email="guest@example.org", participant_user_id=participant_id,
                                              join_time=joined)])
            await connector._build_meeting_permissions(
                meeting_detail=None, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host")

        past, present = ("zu-guest-old", "2026-03-01T10:00:00Z"), ("zu-guest-new", "2026-06-01T10:00:00Z")
        for participant_id, joined in ((present, past) if order == "present_first" else (past, present)):
            await meeting(participant_id, joined)

        dep.remove_user_access_to_connector.assert_awaited_once()
        await accounts.ensure_loaded()
        assert accounts.holds("guest@example.org", "zu-guest-new")
        assert not accounts.holds("guest@example.org", "zu-guest-old")
        # The holder's own grants went when the later meeting was read first, else the earlier account's, whose person may have
        # another address by now: a full sync writes them again.
        assert dep.owe_full_sync.await_args_list == [call("zoom-conn-1")] * 2     # before the save and after it


    @pytest.mark.asyncio
    @pytest.mark.parametrize("unreadable", ["present", "past"])
    async def test_an_unreadable_join_time_hands_the_address_to_nobody(self, unreadable: str) -> None:
        """Without a time the two accounts cannot be ordered: neither keeps the address, so no meeting of either is
        granted to it, in either order of reading."""
        import logging

        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )
        from tests.support.in_memory_config import InMemoryConfigService

        connector = _make_connector()
        dep = connector.data_entities_processor
        dep.get_app_user_links = AsyncMock(return_value=[])
        dep.remove_user_access_to_connector = AsyncMock(return_value=1)
        accounts = SourceAccounts(dep, "zoom-conn-1", InMemoryConfigService(), logging.getLogger("t"))
        dep.source_accounts = MagicMock(return_value=accounts)
        listing = SourceUserListing(includes_inactive=False)
        listing.add_row("host@example.com", "zu-host")
        listing.finish()
        connector._user_listing = listing
        connector._user_emails = {"zu-host": "host@example.com"}
        joined = {"present": "2026-06-01T10:00:00Z", "past": "2026-03-01T10:00:00Z"}
        joined[unreadable] = ""
        ids = {"present": "zu-guest-new", "past": "zu-guest-old"}

        for which in ("present", "past"):
            connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
                return_value=[ZoomParticipant(user_email="guest@example.org", participant_user_id=ids[which],
                                              join_time=joined[which])])
            await connector._build_meeting_permissions(
                meeting_detail=None, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host")

        dep.remove_user_access_to_connector.assert_awaited_once()
        await accounts.ensure_loaded()
        assert not accounts.holds("guest@example.org", "zu-guest-new")
        assert not accounts.holds("guest@example.org", "zu-guest-old")
        assert not accounts.holds("guest@example.org", None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("readable", [True, False])
    async def test_a_new_outside_participant_is_granted_and_an_unread_state_stops_the_meeting(self, readable: bool) -> None:
        """An address nothing is known about yet is granted as before. When the saved state cannot be read, no grants
        are built for the meeting."""
        import logging

        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )
        from tests.support.in_memory_config import InMemoryConfigService

        connector = _make_connector()
        dep = connector.data_entities_processor
        dep.get_app_user_links = AsyncMock(return_value=[])
        config = InMemoryConfigService()
        if not readable:
            config.get_config = AsyncMock(side_effect=ConnectionError("down"))  # type: ignore[method-assign]
        accounts = SourceAccounts(dep, "zoom-conn-1", config, logging.getLogger("t"))
        dep.source_accounts = MagicMock(return_value=accounts)
        listing = SourceUserListing(includes_inactive=False)
        listing.add_row("host@example.com", "zu-host")
        listing.finish()
        connector._user_listing = listing
        connector._user_emails = {"zu-host": "host@example.com"}
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomParticipant(user_email="new@example.org", participant_user_id="zu-new",
                                          join_time="2026-06-01T10:00:00Z")])
        build = connector._build_meeting_permissions(
            meeting_detail=None, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host")
        if not readable:
            with pytest.raises((RuntimeError, ConnectionError)):
                await build
            return
        perms, _ = await build
        assert ("new@example.org", "zu-new") in {(p.email, p.external_id) for p in perms}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read_first", ["zu-guest-old", "zu-guest-new"])
    @pytest.mark.parametrize("holder", ["zu-guest-new", None])
    async def test_two_accounts_of_one_address_in_one_meeting_grant_it_to_the_holder(
        self, holder: str | None, read_first: str,
    ) -> None:
        """Whichever is read first, the entry that holds the address is the one kept; where nobody holds it, the entry
        kept is one the processor does not write."""
        import logging

        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )
        from tests.support.in_memory_config import InMemoryConfigService

        connector = _make_connector()
        dep = connector.data_entities_processor
        dep.get_app_user_links = AsyncMock(return_value=[])
        dep.remove_user_access_to_connector = AsyncMock(return_value=1)
        dep.owe_full_sync = AsyncMock()
        accounts = SourceAccounts(dep, "zoom-conn-1", InMemoryConfigService(), logging.getLogger("t"))
        dep.source_accounts = MagicMock(return_value=accounts)
        listing = SourceUserListing(includes_inactive=False)
        listing.add_row("host@example.com", "zu-host")
        listing.finish()
        connector._user_listing = listing
        connector._user_emails = {"zu-host": "host@example.com"}
        joined = {"zu-guest-old": "2026-06-01T10:00:00Z",
                  "zu-guest-new": "2026-06-01T10:30:00Z" if holder else "2026-06-01T10:00:00Z"}
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[ZoomParticipant(user_email="Guest@example.org", participant_user_id=account, join_time=joined[account])
                          for account in sorted(joined, key=lambda a: a != read_first)])

        perms, _ = await connector._build_meeting_permissions(
            meeting_detail=None, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host")

        [kept] = [p.external_id for p in perms if p.email == "guest@example.org"]
        assert kept == holder if holder else not accounts.holds("guest@example.org", kept)
        assert not accounts.holds("guest@example.org", "zu-guest-old") and not accounts.holds("guest@example.org", None)

    @pytest.mark.asyncio
    async def test_another_accounts_participant_with_a_listed_address_is_granted_nothing(self) -> None:
        """The listing says which Zoom account holds a listed address now. A participant signed in under another account
        with that address (the one that had it before) is not granted the meeting; the listed user's own entry, a
        signed-out entry by address, and other participants are."""
        connector = _make_connector()
        connector.data_entities_processor.source_accounts = MagicMock(return_value=MagicMock(
            before_grants=AsyncMock(return_value=True)))
        listing = SourceUserListing(includes_inactive=False)
        for email, uid in (("host@example.com", "zu-host"), ("ana@example.com", "zu-ana"), ("ben@example.com", "zu-ben")):
            listing.add_row(email, uid)
        listing.finish()
        connector._user_listing = listing
        connector._user_emails = {"zu-host": "host@example.com", "zu-ana": "ana@example.com", "zu-ben": "ben@example.com"}
        connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ZoomParticipant(user_email="Ana@example.com", participant_user_id="zu-ana-earlier"),
                ZoomParticipant(user_email="ben@example.com", participant_user_id="zu-ben"),
                ZoomParticipant(user_email="cal@example.com"),
                ZoomParticipant(user_email="dee@example.org", participant_user_id="zu-dee"),
            ]
        )

        perms, _ = await connector._build_meeting_permissions(
            meeting_detail=None, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host",
        )

        assert sorted((p.email, p.external_id) for p in perms if p.email != "host@example.com") == [
            ("ben@example.com", "zu-ben"), ("cal@example.com", None), ("dee@example.org", "zu-dee"),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("listing", ["whole", "cut", "empty"])
    async def test_someone_who_left_the_account_is_granted_the_meetings_joined_under_their_own(self, listing: str) -> None:
        """A listed person's account leaves the company's Zoom; they join a later meeting under their own account with
        the same address. After a whole user list that meeting is granted to them, sync after sync, until the company's
        account is listed again. A list that was cut short, or lists nobody, does not say who left: nothing is taken."""
        import logging
        from collections.abc import Iterator
        from contextlib import contextmanager
        from types import SimpleNamespace

        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )
        from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
        from app.connectors.core.sync.run_context import (
            reset_run_sync_id,
            set_run_sync_id,
        )
        from app.utils.time_conversion import get_epoch_timestamp_in_ms
        from tests.support.in_memory_config import InMemoryConfigService

        connector = _make_connector()
        dep = connector.data_entities_processor
        links: dict[str, str] = {}
        dep.get_app_user_links = AsyncMock(side_effect=lambda _connector_id: [
            SimpleNamespace(id=email, email=email, source_user_id=account) for email, account in links.items()])
        dep.remove_user_access_to_connector = AsyncMock(return_value=1)
        dep.owe_full_sync = AsyncMock()
        accounts = SourceAccounts(dep, "zoom-conn-1", InMemoryConfigService(), logging.getLogger("t"))
        dep.source_accounts = MagicMock(return_value=accounts)

        async def link(users: list) -> None:
            async def write() -> None:
                links.update({u.email: u.source_user_id for u in users})
            assert await accounts.before_link(users, write=write)

        @contextmanager
        def run(name: str, *, full: bool) -> Iterator[None]:
            token = set_run_sync_id(name)
            dep._full_sync_run = lambda _connector_id: FullSyncSeen() if full else None
            try:
                yield
            finally:
                reset_run_sync_id(token)

        dep.on_new_app_users = AsyncMock(side_effect=link)
        connector.data_source = MagicMock()
        connector._load_filters = AsyncMock()  # type: ignore[method-assign]
        connector._register_authenticated_identity = AsyncMock()  # type: ignore[method-assign]
        connector._sync_meetings_for_user = AsyncMock()  # type: ignore[method-assign]
        host = {"id": "zu-host", "email": "host@example.com"}
        ana = {"id": "zu-ana", "email": "ana@example.com"}

        _reads(connector, users=_answer({"users": [host, ana]}))
        await connector.run_sync()
        ds = _reads(connector, users=_answer({"users": [host]}))
        if listing != "whole":
            ds.users.side_effect = ([_answer({"users": []})] if listing == "empty" else
                                    [_answer({"users": [host], "next_page_token": "p2"}), _answer(success=False, status=500)])
            with pytest.raises(ZoomIncompleteSyncError):
                await connector.run_sync()
        else:
            await connector.run_sync()

        async def meeting(participant_id: str, at_ms: int) -> set:
            joined = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).isoformat()
            connector._list_meeting_participants = AsyncMock(  # type: ignore[method-assign]
                return_value=[ZoomParticipant(user_email="ana@example.com", participant_user_id=participant_id, join_time=joined)])
            await connector._build_meeting_permissions(
                meeting_detail=None, encoded_uuid="u", host_email="host@example.com", host_user_id="zu-host")
            await accounts.ensure_loaded()
            return {a for a in ("zu-ana", "zu-ana-own") if accounts.admits("ana@example.com", a)}

        now = get_epoch_timestamp_in_ms()
        if listing != "whole":
            assert not accounts._seen_of("ana@example.com")     # not noted as gone
            if listing == "cut":        # with nobody listed no meeting is read
                # Nothing is judged, so the address stays open to a grant naming either account, as before.
                assert await meeting("zu-ana-own", now + 60_000) == {"zu-ana", "zu-ana-own"}
            dep.remove_user_access_to_connector.assert_not_awaited()
            return
        await connector.run_sync()                      # the next sync, before the later meeting is read
        assert await meeting("zu-ana-own", now + 60_000) == {"zu-ana-own"}
        dep.remove_user_access_to_connector.assert_awaited_once()

        _reads(connector, users=_answer({"users": [host, ana]}))
        dep.owe_full_sync.reset_mock()
        with run("incremental", full=False):            # the company's account is back
            await connector.run_sync()
        assert dep.owe_full_sync.await_args_list == [call("zoom-conn-1")] * 2     # before the save and after it
        with run("full", full=True):
            await connector.run_sync()
            await accounts.settle()
            assert await meeting("zu-ana-own", now + 120_000) == {"zu-ana"}
        assert dep.owe_full_sync.await_count == 2

        _reads(connector, users=_answer({"users": [host]}))
        await connector.run_sync()                      # and gone again
        assert await meeting("zu-ana-own", get_epoch_timestamp_in_ms() + 180_000) == {"zu-ana-own"}

    @pytest.mark.asyncio
    async def test_a_failed_note_of_who_left_ends_the_sync_incomplete_after_the_meetings(self) -> None:
        connector = _make_connector()
        connector.data_entities_processor.source_accounts = MagicMock(return_value=MagicMock(
            note_unlisted=AsyncMock(side_effect=RuntimeError("store down"))))
        connector.data_source = MagicMock()
        connector._load_filters = AsyncMock()  # type: ignore[method-assign]
        connector._register_authenticated_identity = AsyncMock()  # type: ignore[method-assign]
        connector._sync_meetings_for_user = AsyncMock()  # type: ignore[method-assign]
        _reads(connector, users=_answer({"users": [{"id": "zu-host", "email": "host@example.com"}]}))

        with pytest.raises(ZoomIncompleteSyncError):
            await connector.run_sync()
        connector._sync_meetings_for_user.assert_awaited_once()


class TestMeetingHostIsOwner:
    """The host becomes the meeting's owner, so record_people writes OWNED_BY to them."""

    @staticmethod
    def _build(host_id: str, host_user_id: str = "") -> MeetingRecord:
        meeting = ZoomMeetingReport(
            id=1, uuid="uuid-1", topic="Weekly sync", host_id=host_id, start_time="2026-03-30T18:00:00Z",
        )
        return _make_connector()._build_meeting_record(
            meeting_obj=meeting,
            meeting_uuid="uuid-1",
            meeting_detail=None,
            host_email="host@example.com",
            record_group_id="rg-1",
            host_user_id=host_user_id,
        )

    def test_host_is_the_owner(self) -> None:
        rec = self._build("host-1")

        assert rec.owners == [SourcePerson(source_id="host-1", email="host@example.com")]
        assert [(link.edge_type, link.source_id, link.email) for link in person_links(rec)] == [
            (EntityRelations.OWNED_BY, "host-1", "host@example.com"),
        ]

    def test_report_without_host_id_names_the_user_whose_report_it_is(self) -> None:
        rec = self._build("", host_user_id="user-7")

        assert rec.owners == [SourcePerson(source_id="user-7", email="host@example.com")]
