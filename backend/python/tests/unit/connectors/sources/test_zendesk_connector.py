"""Tests for Zendesk connector."""

# Factory helpers below return several mock and record types by scenario.
# ruff: noqa: ANN201, ANN202, ANN205

import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    SavedRecords,
)
from app.connectors.core.registry.filters import (
    FilterCollection,
    IndexingFilterKey,
    SyncFilterKey,
)
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
from app.connectors.sources.zendesk.connector import (
    ALL_TICKETS_GROUP_ID,
    ARTICLE_CONTENT_MODEL,
    ARTICLES_SYNC_POINT_KEY,
    DEFAULT_INCREMENTAL_START_TIME,
    MAX_INLINE_IMAGE_BYTES,
    PAGE_SIZE,
    SYNC_POINT_KEY,
    TICKET_GRANT_MODEL,
    UNASSIGNED_GROUP_ID,
    ZendeskAuthError,
    ZendeskConnector,
)
from app.models.blocks import BlockGroup, DataFormat, GroupSubType, GroupType
from app.models.entities import (
    AppUser,
    AppUserGroup,
    ItemType,
    OriginTypes,
    RecordGroup,
    RecordGroupType,
    RecordType,
    Status,
    TicketRecord,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.models.work_state import StateCategory
from app.services.notification.types import NotificationSeverity, NotificationType
from tests.support.data_store import runs_in_its_transaction

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.zendesk")


@pytest.fixture()
def mock_data_entities_processor(mock_tx_store):
    proc = MagicMock()
    proc.org_id = "org-zd-1"
    proc.on_new_app_users = AsyncMock()
    proc.get_app_user_links = AsyncMock(return_value=[])
    proc.withdraw_app_user_access = AsyncMock()
    proc.withdraw_reported_unusable = AsyncMock()
    proc.skips_permission_writes = AsyncMock(return_value=False)
    proc.on_new_record_groups = AsyncMock()
    # Saved as sent: the processor returns the records it wrote.
    proc.on_new_records = AsyncMock(side_effect=_saved_as_sent)
    proc.on_new_user_groups = AsyncMock()
    proc.on_external_app_users = AsyncMock()
    proc.reap_external_app_users = AsyncMock()
    proc.ensure_team_app_edge = AsyncMock()
    proc.on_user_group_deleted = AsyncMock(return_value=True)
    proc.note_kept_user_group = AsyncMock()
    proc.on_records_deleted_cascade = AsyncMock(return_value={"success": True, "deleted_records": [], "failed_records": []})
    proc.on_record_group_deleted = AsyncMock(return_value=True)
    proc.on_updated_record_permissions = AsyncMock()
    proc.reindex_existing_records = AsyncMock()
    proc.get_records_by_parent = AsyncMock(return_value=[])
    proc.get_record_group_by_external_id = AsyncMock(return_value=None)
    proc.get_groups_with_permission_to_node = AsyncMock(return_value=[])
    proc.clear_projected_properties = AsyncMock(return_value=0)
    proc.get_user_group_by_external_id = AsyncMock(return_value=None)

    async def _get_record_by_external_id(connector_id, external_record_id):
        return await mock_tx_store.get_record_by_external_id(
            connector_id=connector_id, external_id=external_record_id
        )

    # Mirrors the real wrapper, which opens a transaction and delegates to the store.
    proc.get_record_by_external_id = AsyncMock(side_effect=_get_record_by_external_id)
    return proc


@pytest.fixture()
def mock_tx_store():
    tx = MagicMock()
    tx.get_record_by_external_id = AsyncMock(return_value=None)
    tx.get_user_groups = AsyncMock(return_value=[])
    tx.get_record_group_by_external_id = AsyncMock(return_value=None)
    tx.get_edges_from_node = AsyncMock(return_value=[])
    tx.get_edges_to_node = AsyncMock(return_value=[])
    tx.get_records_by_status = AsyncMock(return_value=[])
    tx.get_records_by_record_type = AsyncMock(return_value=[])
    tx.delete_edge = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=tx)
    tx.__aexit__ = AsyncMock(return_value=None)
    return tx


@pytest.fixture()
def mock_data_store_provider(mock_tx_store):
    provider = runs_in_its_transaction(MagicMock())
    provider.transaction.return_value = mock_tx_store
    return provider


@pytest.fixture()
def mock_config_service():
    svc = AsyncMock()
    svc.get_config = AsyncMock(return_value={
        "auth": {
            "authType": "OAUTH",
            "subdomain": "acme",
            "clientId": "cid",
            "clientSecret": "secret",
            "redirectUri": "https://cb",
        },
        "credentials": {"access_token": "tok"},
    })
    return svc


@pytest.fixture()
def zendesk_connector(mock_logger, mock_data_entities_processor,
                      mock_data_store_provider, mock_config_service):
    with patch("app.connectors.sources.zendesk.connector.ZendeskApp"):
        connector = ZendeskConnector(
            logger=mock_logger,
            data_entities_processor=mock_data_entities_processor,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="zd-conn-1",
            scope="team",
            created_by="test-user",
        )
    # The admin check and status lookup have their own tests; run_sync tests assume an
    # admin connection on an account without custom statuses.
    connector._ensure_admin_account = AsyncMock()
    connector._fetch_custom_status_labels = AsyncMock(return_value={})
    # Groups sync before tickets, so the cache is populated by then.
    connector._group_id_to_data = {"7": {"id": 7, "name": "Technical Support"}}
    connector.source_accounts = MagicMock(before_grants=AsyncMock(return_value=True))  # the account check has its own tests
    # Tickets and articles each keep their own checkpoint; tests that assert on one
    # override these.
    _stateful_sync_points(connector)
    return connector


def _attachment_lookup(datasource, content_url) -> None:
    """Attachment URLs are resolved per download, not read off the record."""
    datasource.show_attachment = AsyncMock(
        return_value=_make_response(data={"attachment": {"content_url": content_url}})
    )


def _disabled_filters(*keys):
    """A FilterCollection where the named indexing filters are switched off."""
    return FilterCollection.from_dict(
        {
            key.value: {"value": False, "operator": "is", "type": "boolean"}
            for key in keys
        }
    )


def _make_response(success=True, data=None, error=None, status_code=None, headers=None):
    resp = MagicMock()
    resp.success = success
    resp.data = data
    resp.error = error
    resp.status_code = status_code
    resp.headers = headers or {}
    return resp


# ===========================================================================
# Init
# ===========================================================================


class TestZendeskConnectorInit:
    @patch("app.connectors.sources.zendesk.connector.ZendeskDataSource")
    @patch("app.connectors.sources.zendesk.connector.ZendeskClient.build_from_services",
           new_callable=AsyncMock)
    async def test_init_success(self, mock_build, mock_ds_cls, zendesk_connector) -> None:
        mock_client = MagicMock()
        mock_client.get_base_url.return_value = "https://acme.zendesk.com/api/v2"
        mock_build.return_value = mock_client

        assert await zendesk_connector.init() is True
        assert zendesk_connector.external_client is mock_client
        assert zendesk_connector.base_url == "https://acme.zendesk.com/api/v2"

    @patch("app.connectors.sources.zendesk.connector.ZendeskClient.build_from_services",
           new_callable=AsyncMock)
    async def test_init_returns_false_on_failure(self, mock_build, zendesk_connector) -> None:
        mock_build.side_effect = Exception("bad credentials")
        assert await zendesk_connector.init() is False


# ===========================================================================
# Pagination helper
# ===========================================================================


class TestFetchPaginatedList:
    async def test_asks_for_a_cursor_page_first(self, zendesk_connector) -> None:
        """Offset pagination 400s past 10,000 records; cursor has no ceiling."""
        api = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 1}],
            "meta": {"has_more": False, "after_cursor": None},
        }))
        result = await zendesk_connector._fetch_paginated_list(api, "groups")
        assert len(result) == 1
        api.assert_awaited_once_with(page_size=PAGE_SIZE, page_after=None)

    async def test_follows_the_cursor_to_the_end(self, zendesk_connector) -> None:
        api = AsyncMock(side_effect=[
            _make_response(data={
                "groups": [{"id": 1}],
                "meta": {"has_more": True, "after_cursor": "c2"},
            }),
            _make_response(data={
                "groups": [{"id": 2}],
                "meta": {"has_more": False, "after_cursor": None},
            }),
        ])

        result = await zendesk_connector._fetch_paginated_list(api, "groups")

        assert [g["id"] for g in result] == [1, 2]
        assert api.await_args_list[1].kwargs["page_after"] == "c2"

    async def test_no_ceiling_on_a_cursor_walk(self, zendesk_connector) -> None:
        """The offset walk stopped at page 100. This one keeps going."""
        pages = [
            _make_response(data={
                "group_memberships": [{"id": n}],
                "meta": {"has_more": True, "after_cursor": f"c{n + 1}"},
            })
            for n in range(150)
        ]
        pages.append(_make_response(data={
            "group_memberships": [{"id": 150}], "meta": {"has_more": False},
        }))
        api = AsyncMock(side_effect=pages)

        items, complete = await zendesk_connector._fetch_paginated_list_checked(
            api, "group_memberships"
        )

        assert (len(items), complete) == (151, True)

    async def test_falls_back_to_offset_when_cursor_is_ignored(self, zendesk_connector) -> None:
        """Endpoints without cursor support serve page 1 offset-style and no meta
        block; that page is already collected, so the walk continues by number."""
        api = AsyncMock(side_effect=[
            _make_response(data={"groups": [{"id": i} for i in range(PAGE_SIZE)]}),
            _make_response(data={"groups": [{"id": 999}]}),
            _make_response(data={"groups": []}),
        ])

        result = await zendesk_connector._fetch_paginated_list(api, "groups")

        assert len(result) == PAGE_SIZE + 1
        assert api.await_args_list[0].kwargs == {"page_size": PAGE_SIZE, "page_after": None}
        assert api.await_args_list[1].kwargs == {"page": 2, "per_page": PAGE_SIZE}

    async def test_follows_multiple_pages(self, zendesk_connector) -> None:
        full = {"groups": [{"id": i} for i in range(PAGE_SIZE)], "next_page": "p2"}
        api = AsyncMock(side_effect=[
            _make_response(data=full),
            _make_response(data={"groups": [{"id": 999}], "next_page": "p3"}),
            _make_response(data={"groups": [], "next_page": None}),
        ])
        result = await zendesk_connector._fetch_paginated_list(api, "groups")
        assert len(result) == PAGE_SIZE + 1
        assert api.await_count == 3

    async def test_offset_fallback_handles_endpoints_with_a_smaller_page_size(
        self, zendesk_connector
    ) -> None:
        api = AsyncMock(side_effect=[
            _make_response(data={"groups": [{"id": i} for i in range(30)], "next_page": "p2"}),
            _make_response(data={"groups": [{"id": i} for i in range(30, 40)], "next_page": None}),
        ])

        result = await zendesk_connector._fetch_paginated_list(api, "groups")

        assert [group["id"] for group in result] == list(range(40))
        assert api.await_args_list[1].kwargs["page"] == 2

    async def test_offset_walk_without_next_page_stops_on_a_short_page(
        self, zendesk_connector
    ) -> None:
        """Items with no id cannot be de-duplicated, so an endpoint that repeats them
        must not be walked until memory runs out."""
        api = AsyncMock(return_value=_make_response(data={"groups": [{"name": "x"}] * 5}))

        items, complete = await zendesk_connector._fetch_paginated_list_checked(api, "groups")

        assert (len(items), complete, api.await_count) == (5, True, 1)

    async def test_offset_only_never_sends_cursor_params(self, zendesk_connector) -> None:
        api = AsyncMock(return_value=_make_response(
            data={"articles": [{"id": 1}], "next_page": None}
        ))

        items, complete = await zendesk_connector._fetch_paginated_list_checked(
            api, "articles", offset_only=True
        )

        assert (len(items), complete) == (1, True)
        api.assert_awaited_once_with(page=1, per_page=PAGE_SIZE)

    async def test_stops_on_failed_response(self, zendesk_connector) -> None:
        api = AsyncMock(return_value=_make_response(success=False))
        assert await zendesk_connector._fetch_paginated_list(api, "groups") == []

    async def test_reports_incomplete_on_failed_page(self, zendesk_connector) -> None:
        """Callers that rebuild state from the full list must not treat a truncated
        one as authoritative."""
        api = AsyncMock(return_value=_make_response(success=False, error="400"))

        items, complete = await zendesk_connector._fetch_paginated_list_checked(
            api, "group_memberships"
        )

        assert (items, complete) == ([], False)

    async def test_missing_list_is_not_treated_as_an_empty_complete_export(
        self, zendesk_connector
    ) -> None:
        api = AsyncMock(return_value=_make_response(data={"meta": {"has_more": False}}))

        items, complete = await zendesk_connector._fetch_paginated_list_checked(
            api, "groups"
        )

        assert items == []
        assert complete is False

    async def test_caches_sideloaded_users(self, zendesk_connector) -> None:
        """include= sideloads ride in the same payload; dropping them makes comment
        headers render the raw author id."""
        api = AsyncMock(return_value=_make_response(data={
            "comments": [{"id": 1, "author_id": 9}],
            "users": [{"id": 9, "name": "Sarah"}],
        }))

        await zendesk_connector._fetch_paginated_list(api, "comments")

        assert zendesk_connector._user_data(9)["name"] == "Sarah"
        # Not staff: never promoted into the map the all-tickets group is built from.
        assert zendesk_connector._user_id_to_data == {}

    async def test_retries_a_rate_limited_page(self, zendesk_connector) -> None:
        """Zendesk's incremental export allows 10 req/min, so 429s are routine. The
        data source folds them into a ZendeskResponse instead of raising, so they
        have to be re-raised for the shared retry helper to see them."""
        api = AsyncMock(side_effect=[
            _make_response(success=False, error="Too Many Requests", status_code=429),
            _make_response(data={"groups": [{"id": 1}], "meta": {"has_more": False}}),
        ])
        api.__name__ = "list_groups"

        result = await zendesk_connector._fetch_paginated_list(api, "groups")

        assert api.await_count == 2
        assert result == [{"id": 1}]

    async def test_retry_after_survives_the_synthesised_exception(
        self, zendesk_connector
    ) -> None:
        """The incremental exports allow 10 req/min, so a 429 wants ~a minute. Without
        the header the helper backs off 0.5s and gives up in under two seconds."""
        api = AsyncMock(side_effect=[
            _make_response(
                success=False, error="Too Many Requests", status_code=429,
                headers={"Retry-After": "42"},
            ),
            _make_response(data={"groups": [{"id": 1}], "meta": {"has_more": False}}),
        ])
        api.__name__ = "list_groups"
        slept: list[float] = []

        async def _record(seconds) -> None:
            slept.append(seconds)

        with patch("app.sources.client.http.http_retry.asyncio.sleep", _record):
            result = await zendesk_connector._fetch_paginated_list(api, "groups")

        assert result == [{"id": 1}]
        assert slept == [42.0]

    async def test_auth_failure_that_cannot_refresh_fails_the_sync(self, zendesk_connector) -> None:
        """A swallowed 401 reads as a short page and the sync ends "completed"."""
        api = AsyncMock(return_value=_make_response(
            success=False, error="Unauthorized", status_code=401,
        ))
        api.__name__ = "list_groups"
        zendesk_connector._refresh_after_unauthorized = AsyncMock(return_value=False)

        with pytest.raises(ZendeskAuthError):
            await zendesk_connector._fetch_paginated_list_checked(api, "groups")
        assert api.await_count == 1

    async def test_auth_failure_refreshes_the_token_and_retries(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        client = zendesk_connector.external_client.get_client.return_value
        zendesk_connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"access_token": "tok", "refresh_token": "rt"},
        })
        refresh_service = MagicMock()
        refresh_service.refresh_now = AsyncMock(return_value=MagicMock(access_token="new"))
        api = AsyncMock(side_effect=[
            _make_response(success=False, error="Unauthorized", status_code=401),
            _make_response(data={"groups": [{"id": 1}], "meta": {"has_more": False}}),
        ])
        api.__name__ = "list_groups"

        with patch(
            "app.connectors.sources.zendesk.connector.startup_service"
        ) as startup:
            startup.get_token_refresh_service.return_value = refresh_service
            result = await zendesk_connector._fetch_paginated_list(api, "groups")

        assert result == [{"id": 1}]
        refresh_service.refresh_now.assert_awaited_once()
        client.set_access_token.assert_called_once_with("new")


# ===========================================================================
# Ticket transformation
# ===========================================================================


class TestTicketToRecord:
    async def test_builds_ticket_record(self, zendesk_connector) -> None:
        zendesk_connector._user_id_to_data = {
            "10": {"email": "req@acme.com", "name": "Req User"},
            "20": {"email": "agent@acme.com", "name": "Agent User"},
        }
        result = await zendesk_connector._ticket_to_record({
            "id": 555,
            "subject": "Printer on fire",
            "group_id": 7,
            "requester_id": 10,
            "assignee_id": 20,
            "status": "open",
            "priority": "urgent",
            "tags": ["hardware"],
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-02T00:00:00Z",
        })
        assert result is not None
        record, permissions = result
        assert isinstance(record, TicketRecord)
        assert record.record_type == RecordType.TICKET
        assert record.external_record_id == "555"
        assert record.record_name == "Printer on fire"
        assert record.external_record_group_id == "group_7"
        assert record.record_group_type == RecordGroupType.PROJECT
        assert record.mime_type == MimeTypes.BLOCKS.value
        assert record.version == 0
        assert record.reporter_email == "req@acme.com"
        assert permissions

    async def test_returns_none_without_id(self, zendesk_connector) -> None:
        assert await zendesk_connector._ticket_to_record({"subject": "no id"}) is None

    @pytest.mark.parametrize(("sent", "stored"), [
        (None, None), ("", None), ("low", "LOW"), ("normal", "MEDIUM"), ("high", "HIGH"), ("urgent", "HIGHEST"),
    ])
    async def test_priority_as_stored_today(self, zendesk_connector, sent, stored) -> None:
        """Zendesk's priority is optional (null when unset): a ticket without one stores no value, as every other source
        stores no priority, so it counts under ``priority missing: true``, never as UNKNOWN."""
        result = await zendesk_connector._ticket_to_record({
            "id": 556, "subject": "s", "group_id": 7, "requester_id": 10, "status": "open", "priority": sent,
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z",
        })
        assert result is not None
        assert result[0].to_arango_record()["priority"] == stored

    async def test_org_grant_attached_when_zendesk_shares_tickets(self, zendesk_connector) -> None:
        """Only when Zendesk shares the org's tickets may the grant be written."""
        zendesk_connector._org_id_to_data = {"21": {"id": 21, "shared_tickets": True}}

        _, permissions = await zendesk_connector._ticket_to_record({
            "id": 555, "subject": "Printer", "group_id": 7, "organization_id": 21,
        })

        group_ids = {p.external_id for p in permissions if p.entity_type == EntityType.GROUP}
        assert group_ids == {"group_7", "org_21", "orgagents_21", "role_all_tickets"}

    @pytest.mark.parametrize("org", [{"id": 21, "shared_tickets": False}, {"id": 21}])
    async def test_org_grant_kept_when_tickets_are_not_shared(self, zendesk_connector, org) -> None:
        """Regression: withheld here, turning sharing on never reached existing
        tickets. The org group is emptied while sharing is off, so the edge is inert.
        The organization's agents are granted either way: sharing is an end-user rule."""
        zendesk_connector._org_id_to_data = {"21": org}

        _, permissions = await zendesk_connector._ticket_to_record({
            "id": 555, "subject": "Printer", "group_id": 7, "organization_id": 21,
        })

        group_ids = {p.external_id for p in permissions if p.entity_type == EntityType.GROUP}
        assert group_ids == {"group_7", "org_21", "orgagents_21", "role_all_tickets"}

    async def test_org_grant_withheld_when_org_is_absent_from_the_export(self, zendesk_connector) -> None:
        """An org we never fetched is one we cannot justify sharing — fail closed."""
        zendesk_connector._org_id_to_data = {}

        _, permissions = await zendesk_connector._ticket_to_record({
            "id": 555, "subject": "Printer", "group_id": 7, "organization_id": 21,
        })

        assert {p.external_id for p in permissions if p.entity_type == EntityType.GROUP} == {"group_7", "role_all_tickets"}

    async def test_skips_unchanged_ticket(self, zendesk_connector, mock_tx_store) -> None:
        existing = MagicMock()
        existing.id = "rec-1"
        existing.version = 3
        existing.source_updated_at = 1767312000000  # 2026-01-02T00:00:00Z in ms
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)

        result = await zendesk_connector._ticket_to_record({
            "id": 555,
            "subject": "Unchanged",
            "updated_at": "2026-01-02T00:00:00Z",
        })
        assert result is None

    async def test_unchanged_ticket_is_rebuilt_typed_when_included(self, zendesk_connector, mock_tx_store) -> None:
        """The stored node comes back as a base Record, which the Neo4j upsert rejects."""
        existing = MagicMock()
        existing.id = "rec-1"
        existing.version = 3
        existing.source_updated_at = 1767312000000
        existing.indexing_status = ProgressStatus.COMPLETED.value
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)

        record, _ = await zendesk_connector._ticket_to_record(
            {"id": 555, "subject": "Unchanged", "updated_at": "2026-01-02T00:00:00Z"},
            include_unchanged=True,
        )
        assert isinstance(record, TicketRecord)
        assert record.version == 3
        assert record.indexing_status == ProgressStatus.COMPLETED.value

    async def test_unchanged_article_is_rebuilt_typed_when_included(self, zendesk_connector, mock_tx_store) -> None:
        existing = MagicMock()
        existing.id = "rec-2"
        existing.version = 2
        existing.source_updated_at = 1767312000000
        existing.indexing_status = ProgressStatus.COMPLETED.value
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)

        record, _ = await zendesk_connector._article_to_record(
            {"id": 9, "title": "Unchanged", "updated_at": "2026-01-02T00:00:00Z"},
            include_unchanged=True,
        )
        assert isinstance(record, WebpageRecord)
        assert record.version == 2

    async def test_title_edit_keeps_the_revision_and_comment_edit_changes_it(self, zendesk_connector) -> None:
        comments = [{"id": 1, "body": "hello", "attachments": [{"id": 5}]}]
        base = {"id": 555, "subject": "Old", "updated_at": "2026-01-02T00:00:00Z"}
        renamed = {**base, "subject": "New", "updated_at": "2026-01-03T00:00:00Z"}
        edited = [{"id": 1, "body": "hello again", "attachments": [{"id": 5}]}]

        def revision(ticket, ticket_comments):
            return zendesk_connector._ticket_content_revision(ticket, ticket_comments)

        assert revision(base, comments) == revision(renamed, comments)
        assert revision(base, comments) != revision(base, edited)
        assert revision(base, comments) != revision(base, [*comments, {"id": 2, "body": "later"}])

    def test_article_revision_ignores_the_title(self) -> None:
        assert ZendeskConnector._content_revision("<p>body</p>") == ZendeskConnector._content_revision("<p>body</p>")
        assert ZendeskConnector._content_revision("<p>body</p>") != ZendeskConnector._content_revision("<p>new</p>")

    @pytest.mark.parametrize("content_type,file_name,expected", [
        ("application/unknown", "pixel.png", "image/png"),
        (None, "notes.txt", "text/plain"),
        ("application/pdf", "x.bin", "application/pdf"),
        ("application/unknown", "noext", "application/unknown"),
    ])
    def test_attachment_mime_type(self, content_type, file_name, expected) -> None:
        assert ZendeskConnector._attachment_mime_type(
            {"content_type": content_type, "file_name": file_name}
        ) == expected

    async def test_bumps_version_on_changed_ticket(self, zendesk_connector, mock_tx_store) -> None:
        existing = MagicMock()
        existing.id = "rec-1"
        existing.version = 3
        existing.source_updated_at = 1  # differs from the payload
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)

        result = await zendesk_connector._ticket_to_record({
            "id": 555,
            "subject": "Changed",
            "updated_at": "2026-01-02T00:00:00Z",
        })
        assert result is not None
        record, _ = result
        assert record.id == "rec-1"
        assert record.version == 4

    async def test_an_agent_who_filed_the_ticket_for_a_customer_is_not_stored(self, zendesk_connector) -> None:
        """Zendesk's submitter is not the requester when an agent files the ticket for a
        customer; the requester reads the ticket and is not shown that agent, so neither
        the creator fields nor the CREATED_BY edge carry them."""
        zendesk_connector._user_id_to_data = {
            "10": {"email": "customer@acme.com", "name": "Customer"},
            "30": {"email": "agent@acme.com", "name": "Support Agent"},
        }

        record, _ = await zendesk_connector._ticket_to_record({
            "id": 555,
            "subject": "Printer on fire",
            "group_id": 7,
            "requester_id": 10,
            "submitter_id": 30,
            "created_at": "2026-01-01T00:00:00Z",
        })

        assert (record.creator_email, record.creator_name) == (None, None)
        assert record.reporter_email == "customer@acme.com"

    async def test_no_creator_when_submitter_absent(self, zendesk_connector) -> None:
        record, _ = await zendesk_connector._ticket_to_record({
            "id": 555, "subject": "No submitter", "group_id": 7,
        })
        assert record.creator_email is None

    async def test_group_filter_excludes_ticket(self, zendesk_connector) -> None:
        group_filter = MagicMock()
        group_filter.get_value.return_value = ["7"]
        group_filter.get_operator.return_value = "in"
        zendesk_connector.sync_filters = {SyncFilterKey.GROUP_IDS: group_filter}
        result = await zendesk_connector._ticket_to_record({
            "id": 1, "subject": "other group", "group_id": 99,
        })
        assert result is None


# ===========================================================================
# Deletion at source
# ===========================================================================


class TestDeletedTickets:
    """A ticket deleted in Zendesk stays in the export with status "deleted" while it
    sits in the trash. Ignoring that left it indexed and answerable forever — no later
    sync revisits it, and a full sync re-created it from the same export."""

    @staticmethod
    def _page(connector, tickets):
        datasource = _ready(connector)
        datasource.incremental_tickets = AsyncMock(
            return_value=_make_response(data={"tickets": tickets, "end_of_stream": True})
        )
        _stateful_sync_points(connector)
        return datasource

    async def test_deleted_ticket_is_not_rebuilt_as_a_record(self, zendesk_connector) -> None:
        assert await zendesk_connector._ticket_to_record({
            "id": 16, "subject": "PIPESHUB TEST - Database Connection Error",
            "status": "deleted",
        }) is None

    async def test_deleted_ticket_cascades(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """Cascade, not on_record_deleted — attachments hang off the ticket as child
        records and only the cascade path purges the vectors."""
        existing = MagicMock()
        existing.id = "rec-16"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._page(zendesk_connector, [{"id": 16, "subject": "Gone", "status": "deleted"}])

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-16"], "zd-conn-1", include_trashed_roots=True
        )
        mock_data_entities_processor.on_new_records.assert_not_awaited()

    async def test_unknown_deleted_ticket_is_ignored(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """Never synced, so there is nothing to remove."""
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._page(zendesk_connector, [{"id": 99, "status": "deleted"}])

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.on_records_deleted_cascade.assert_not_awaited()

    async def test_live_tickets_on_the_same_page_still_sync(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        existing = MagicMock()
        existing.id = "rec-16"
        mock_tx_store.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_id: (
                existing if external_id == "16" else None
            )
        )
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._page(zendesk_connector, [
            {"id": 16, "subject": "Gone", "status": "deleted"},
            {"id": 17, "subject": "Alive", "status": "open", "group_id": 7},
        ])

        synced = await zendesk_connector._sync_tickets()

        assert synced == 1
        published = mock_data_entities_processor.on_new_records.await_args.args[0]
        assert [r.external_record_id for r, _ in published] == ["17"]

    async def test_status_check_is_case_insensitive(self, zendesk_connector) -> None:
        assert zendesk_connector._is_deleted_ticket({"status": "Deleted"}) is True
        assert zendesk_connector._is_deleted_ticket({"status": "open"}) is False
        assert zendesk_connector._is_deleted_ticket({}) is False


class TestFilterNarrowing:
    """Narrowing a sync filter marks the connector pendingFullSync, so the next export
    replays every ticket. Skipping the now-excluded ones left them in the graph: the UI
    count dropped because a full sync had deleted their edges, but the records stayed in
    the vector store and kept answering queries."""

    @staticmethod
    def _only_group(connector, group_ids) -> None:
        group_filter = MagicMock()
        group_filter.get_value.return_value = group_ids
        group_filter.get_operator.return_value = "in"
        connector.sync_filters = {SyncFilterKey.GROUP_IDS: group_filter}

    async def test_ticket_dropped_from_filter_is_removed_not_skipped(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        existing = MagicMock()
        existing.id = "rec-99"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._only_group(zendesk_connector, ["7"])
        TestDeletedTickets._page(zendesk_connector, [
            {"id": 99, "subject": "Excluded group", "group_id": 42, "status": "open"},
        ])

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-99"], "zd-conn-1", include_trashed_roots=True
        )
        mock_data_entities_processor.on_new_records.assert_not_awaited()

    async def test_dropped_ticket_takes_its_attachments_without_edges(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """A full sync wipes the ATTACHMENT edges the cascade would follow."""
        existing = MagicMock()
        existing.id = "rec-99"
        existing.external_record_id = "99"
        attachment = MagicMock()
        attachment.id = "file-1"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        mock_data_entities_processor.get_records_by_parent = AsyncMock(return_value=[attachment])
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._only_group(zendesk_connector, ["7"])
        TestDeletedTickets._page(zendesk_connector, [
            {"id": 99, "subject": "Excluded group", "group_id": 42, "status": "open"},
        ])

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.get_records_by_parent.assert_awaited_once_with(
            "zd-conn-1", "99", record_type=RecordType.FILE.value
        )
        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-99", "file-1"], "zd-conn-1", include_trashed_roots=True
        )

    async def test_ticket_still_in_filter_survives(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._only_group(zendesk_connector, ["7"])
        TestDeletedTickets._page(zendesk_connector, [
            {"id": 7, "subject": "Kept", "group_id": 7, "status": "open"},
        ])

        synced = await zendesk_connector._sync_tickets()

        assert synced == 1
        mock_data_entities_processor.on_records_deleted_cascade.assert_not_awaited()

    async def test_ticket_outside_date_filter_is_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """Same trap on the date filters — narrowing the range must evict, not skip."""
        existing = MagicMock()
        existing.id = "rec-old"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        date_filter = MagicMock()
        date_filter.get_value.return_value = (1767312000000, None)
        zendesk_connector.sync_filters = {SyncFilterKey.CREATED: date_filter}
        TestDeletedTickets._page(zendesk_connector, [
            {"id": 5, "subject": "Too old", "group_id": 7,
             "status": "open", "created_at": "2020-01-01T00:00:00Z"},
        ])

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-old"], "zd-conn-1", include_trashed_roots=True
        )

    def test_scope_predicate_covers_all_three_reasons(self, zendesk_connector) -> None:
        self._only_group(zendesk_connector, ["7"])
        assert zendesk_connector._is_ticket_in_scope({"id": 1, "group_id": 7}) is True
        assert zendesk_connector._is_ticket_in_scope({"id": 1, "group_id": 42}) is False
        assert zendesk_connector._is_ticket_in_scope(
            {"id": 1, "group_id": 7, "status": "deleted"}
        ) is False

    def test_groupless_ticket_follows_the_filter_operator(self, zendesk_connector) -> None:
        group_filter = MagicMock()
        group_filter.get_value.return_value = ["7"]
        group_filter.get_operator.return_value = "in"
        zendesk_connector.sync_filters = {SyncFilterKey.GROUP_IDS: group_filter}
        assert zendesk_connector._is_ticket_in_scope({"id": 1, "group_id": None}) is False

        group_filter.get_operator.return_value = "not_in"
        assert zendesk_connector._is_ticket_in_scope({"id": 1, "group_id": None}) is True


# ===========================================================================
# Full-sync edge rebuild (third-review blockers)
# ===========================================================================


class TestFullSyncEdgeRebuild:
    """A full sync deletes every edge but keeps the nodes, so every record has to be
    re-emitted to get its edges back — without re-running the indexing pipeline."""

    @staticmethod
    def _one_ticket(zendesk_connector, *, rebuild_edges):
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(
            return_value=_make_response(data={
                "tickets": [{"id": 7, "subject": "a", "group_id": 7, "status": "open"}],
                "end_of_stream": True,
            })
        )
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [{"id": 5, "public": True, "attachments": [{
                "id": 88, "file_name": "trace.log",
                "content_url": "https://acme.zendesk.com/attachments/88",
            }]}],
        }))
        _stateful_sync_points(zendesk_connector)
        zendesk_connector._rebuild_ticket_edges = rebuild_edges
        return datasource

    async def test_full_sync_reemits_ticket_and_attachment_edges(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._one_ticket(zendesk_connector, rebuild_edges=True)

        await zendesk_connector._sync_tickets()

        published = [
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        ]
        assert published == ["7", "ticket_7_comment_5_attachment_88"]

    async def test_full_sync_does_not_force_a_reindex(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Re-emitting rebuilds the edges on its own. Forcing a reindex on top would
        publish a second event per changed record and re-embed the unchanged ones."""
        self._one_ticket(zendesk_connector, rebuild_edges=True)
        mock_data_entities_processor.reindex_existing_records = AsyncMock()

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.reindex_existing_records.assert_not_awaited()

    async def test_incremental_sync_does_not_force_reindex(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._one_ticket(zendesk_connector, rebuild_edges=False)
        mock_data_entities_processor.reindex_existing_records = AsyncMock()

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.reindex_existing_records.assert_not_awaited()

    async def test_attachment_declares_its_parent_type(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Without it the processor writes PARENT_CHILD, so anything filtering on
        relationshipType == ATTACHMENT misses Zendesk files."""
        parent = TestAttachmentChildRecords._parent()
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "trace.log",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        await zendesk_connector._build_attachment_child_records(comment, parent, [])

        file_record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        assert file_record.parent_record_type == RecordType.TICKET


class TestRestrictedArticleRemoval:
    """An article restricted after publication keeps its ORG grant unless removed."""

    @staticmethod
    def _page(connector, articles):
        datasource = _ready(connector)
        datasource.list_sections = AsyncMock(
            return_value=_make_response(data={"sections": [{"id": 31, "name": "S"}]})
        )
        datasource.incremental_articles = AsyncMock(
            return_value=_make_response(
                data={"articles": articles, "end_of_stream": True}
            )
        )
        return datasource

    async def test_article_restricted_to_a_segment_is_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        existing = MagicMock()
        existing.id = "rec-art"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._page(zendesk_connector, [
            {"id": 55, "title": "Now internal", "section_id": 31, "user_segment_id": 7},
        ])

        await zendesk_connector._sync_help_center_articles()

        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-art"], "zd-conn-1", include_trashed_roots=True
        )

    async def test_article_unpublished_to_draft_is_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        existing = MagicMock()
        existing.id = "rec-art"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._page(zendesk_connector, [
            {"id": 55, "title": "Back to draft", "section_id": 31, "draft": True},
        ])

        await zendesk_connector._sync_help_center_articles()

        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-art"], "zd-conn-1", include_trashed_roots=True
        )

    async def test_published_article_is_left_alone(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=_DELETED)
        self._page(zendesk_connector, [
            {"id": 55, "title": "Public", "section_id": 31},
        ])

        count = await zendesk_connector._sync_help_center_articles()

        assert count == 1
        mock_data_entities_processor.on_records_deleted_cascade.assert_not_awaited()


class TestTruncatedExportGating:
    """If the AppUserGroups were skipped the grant is dropped, and the advanced sync
    point stops any later run repairing it."""

    @staticmethod
    def _stub(connector, users_complete=True, memberships_complete=True) -> None:
        _ready(connector)
        user = _app_user()
        connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 1767312000}
        )
        connector._fetch_users = AsyncMock(
            return_value=([user], {"1": user}, users_complete)
        )
        connector._fetch_groups = AsyncMock(
            return_value=([(_ticket_folder("group_1"), [])], [(_user_group("group_1"), [])], memberships_complete)
        )
        connector._fetch_organizations = AsyncMock(return_value=([], True))
        connector._sync_tickets = AsyncMock(return_value=3)
        connector._sync_help_center_articles = AsyncMock(return_value=4)

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_ticket_sync_skipped_when_membership_truncated(self, _f, zendesk_connector) -> None:
        self._stub(zendesk_connector, memberships_complete=False)

        await zendesk_connector.run_sync()

        zendesk_connector._sync_tickets.assert_not_awaited()

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_ticket_sync_skipped_when_user_export_truncated(self, _f, zendesk_connector) -> None:
        self._stub(zendesk_connector, users_complete=False)

        await zendesk_connector.run_sync()

        zendesk_connector._sync_tickets.assert_not_awaited()

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_articles_still_sync_when_groups_truncated(self, _f, zendesk_connector) -> None:
        """Articles are org-granted, so group truncation cannot mis-scope them."""
        self._stub(zendesk_connector, memberships_complete=False)

        await zendesk_connector.run_sync()

        zendesk_connector._sync_help_center_articles.assert_awaited_once()

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_complete_exports_sync_tickets(self, _f, zendesk_connector) -> None:
        self._stub(zendesk_connector)

        await zendesk_connector.run_sync()

        zendesk_connector._sync_tickets.assert_awaited_once()


class TestUnknownGroupIsNotInvented:
    async def test_ticket_in_unsynced_group_goes_to_unassigned(self, zendesk_connector) -> None:
        """The processor would auto-create it unnamed, org-less and App-less."""
        zendesk_connector._group_id_to_data = {}

        record, permissions = await zendesk_connector._ticket_to_record({
            "id": 555, "subject": "Orphan group", "group_id": 999, "status": "closed",
        })

        assert record.external_record_group_id == UNASSIGNED_GROUP_ID
        assert record.record_group_type == RecordGroupType.PROJECT
        # Unassigned's grants include public-groups agents, who must not see a closed
        # ticket of a deleted group.
        assert record.inherit_permissions is False
        assert [p.external_id for p in permissions if p.external_id] == [ALL_TICKETS_GROUP_ID, "group_999"]


class TestWhatARequesterReads:
    """A ticket's requester, CCs and sharing organization get READ on it, so its one stored copy holds only what
    Zendesk shows them as well as staff: no tags, the custom status's end-user label, no assignee, no submitting
    agent, and staff named as end users see them."""

    TICKET = {
        "id": 700, "subject": "Laptop will not boot", "group_id": 7, "status": "open", "custom_status_id": 501,
        "requester_id": 10, "submitter_id": 30, "assignee_id": 20, "collaborator_ids": [11], "organization_id": 21,
        "tags": ["vip_customer", "churn_risk"], "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
    }
    HIDDEN = (
        "vip_customer", "churn_risk", "Escalated to tier 3", "Agent Smith", "agent.smith@acme.com",
        "Phone Agent", "phone.agent@acme.com",
    )

    @pytest.fixture()
    def connector(self, zendesk_connector):
        zendesk_connector._user_id_to_data = {
            "20": {"id": 20, "role": "agent", "email": "agent.smith@acme.com", "name": "Agent Smith"},
            "30": {"id": 30, "role": "agent", "email": "phone.agent@acme.com", "name": "Phone Agent"},
        }
        zendesk_connector._sideloaded_users.update({
            "10": {"id": 10, "role": "end-user", "email": "requester@customer.example", "name": "Rae Quester"},
            "11": {"id": 11, "role": "end-user", "email": "cc@customer.example", "name": "Cee Cee"},
        })
        zendesk_connector._org_id_to_data = {"21": {"id": 21, "shared_tickets": True}}
        zendesk_connector._custom_status_labels = {"501": "Being worked on"}
        return zendesk_connector

    async def test_the_requester_and_cc_are_granted_and_read_nothing_zendesk_hides_from_them(self, connector) -> None:
        from app.config.constants.arangodb import EntityRelations
        from app.connectors.core.base.data_processor.record_people import person_links
        from app.modules.record_metadata.builtin import ticket_metadata

        record, permissions = await connector._ticket_to_record(self.TICKET)

        readers = {p.email for p in permissions if p.entity_type == EntityType.USER}
        assert readers == {"requester@customer.example", "cc@customer.example"}
        assert "org_21" in {p.external_id for p in permissions}
        stored = record.to_arango_record()
        read_back = TicketRecord.from_arango_record(stored, record.to_arango_base_record())
        surfaces = {
            "stored ticket": json.dumps(stored),
            "model context": read_back.to_llm_context(),
            "projected values": ticket_metadata(read_back).model_dump_json(),
        }
        for surface, text in surfaces.items():
            for hidden in self.HIDDEN:
                assert hidden not in text, f"{hidden!r} reaches the requester through the {surface}"
        assert not read_back.labels
        assert read_back.source_status == "Being worked on"
        assert (read_back.assignee, read_back.assignee_email, read_back.assignee_source_id) == (None, None, [])
        assert (read_back.creator_name, read_back.creator_email) == (None, None)
        # A link with neither an email nor a source id writes no edge.
        assert not [
            link for link in person_links(read_back)
            if link.edge_type in (EntityRelations.ASSIGNED_TO, EntityRelations.CREATED_BY) and (link.email or link.source_id)
        ]

    async def test_an_agents_public_comment_names_them_by_their_alias(self, connector) -> None:
        connector._user_id_to_data["20"]["alias"] = "Sam from Support"
        comments = [
            {"id": 1, "public": True, "author_id": 10, "body": "Laptop will not boot"},
            {"id": 2, "public": True, "author_id": 20, "body": "Try holding the power button"},
        ]
        record, _ = await connector._ticket_to_record(self.TICKET, comments=comments)
        connector._fetch_public_comments = AsyncMock(return_value=comments)

        blocks = (await connector._process_ticket_blockgroups_for_streaming(record)).decode()

        assert "Comment by Sam from Support" in blocks
        assert "Agent Smith" not in blocks

    COMMENTS = [
        {"id": 1, "public": True, "author_id": 10, "body": "Laptop will not boot"},
        {"id": 2, "public": True, "author_id": 20, "body": "Try holding the power button"},
    ]
    # What a ticket indexed before aliases were shown was stored with: its headings named the agent.
    INDEXED_REVISION = ZendeskConnector._content_revision([
        (comment["id"], comment["body"], []) for comment in COMMENTS
    ])

    @staticmethod
    def _saved_over_indexed(record):
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        stored = record.model_copy(update={
            "external_revision_id": TestWhatARequesterReads.INDEXED_REVISION,
            "indexing_status": ProgressStatus.COMPLETED.value,
        })
        return DataSourceEntitiesProcessor._saved_indexing(record, stored, reindex_restored=False)

    async def test_a_ticket_indexed_under_an_agents_name_is_indexed_again_once_it_shows_their_alias(
        self, connector
    ) -> None:
        """Indexing stored the "Comment by" headings, and the model refresh rewrites a ticket whose source time did not
        move: only a new revision re-queues the content that still names the agent."""
        connector._user_id_to_data["20"]["alias"] = "Sam from Support"

        record, _ = await connector._ticket_to_record(self.TICKET, comments=self.COMMENTS)
        saved = self._saved_over_indexed(record)

        assert record.external_revision_id != self.INDEXED_REVISION
        assert (saved.keeps, saved.status) == (False, ProgressStatus.NOT_STARTED.value)

    async def test_a_ticket_whose_headings_show_no_alias_keeps_its_index(self, connector) -> None:
        record, _ = await connector._ticket_to_record(self.TICKET, comments=self.COMMENTS)
        saved = self._saved_over_indexed(record)

        assert record.external_revision_id == self.INDEXED_REVISION
        assert (saved.keeps, saved.status) == (True, ProgressStatus.COMPLETED.value)

    async def test_a_ticket_described_by_an_aliased_agent_keeps_its_index(self, connector) -> None:
        """The first comment is headed "Description", which names nobody, so its author's alias is no content."""
        connector._user_id_to_data["20"]["alias"] = "Sam from Support"
        comments = [{**self.COMMENTS[0], "author_id": 20}]

        record, _ = await connector._ticket_to_record(self.TICKET, comments=comments)

        assert record.external_revision_id == ZendeskConnector._content_revision([
            (comments[0]["id"], comments[0]["body"], []),
        ])

    async def test_a_requester_who_submitted_is_the_creator_by_name_only(self, connector) -> None:
        record, _ = await connector._ticket_to_record({**self.TICKET, "submitter_id": 10})

        assert (record.creator_name, record.creator_email) == ("Rae Quester", None)

    async def test_an_agent_with_an_alias_who_files_their_own_ticket_is_named_by_the_alias(self, connector) -> None:
        """The ticket's CCs and sharing organization read it, and Zendesk shows them the alias."""
        connector._user_id_to_data["20"]["alias"] = "Sam from Support"

        record, _ = await connector._ticket_to_record({**self.TICKET, "requester_id": 20, "submitter_id": 20})

        assert (record.creator_name, record.reporter_name) == ("Sam from Support", "Sam from Support")
        assert "Agent Smith" not in json.dumps(record.to_arango_record()) + record.to_llm_context()

    async def test_an_on_hold_ticket_reads_on_hold(self, connector) -> None:
        """The Requests API, Zendesk's end-user view of a ticket, lists "hold" among a request's states, so every reader
        of the ticket may see it: https://developer.zendesk.com/api-reference/ticketing/tickets/ticket-requests/"""
        record, _ = await connector._ticket_to_record({**self.TICKET, "status": "hold", "custom_status_id": None})

        assert record.source_status == "hold"
        assert record.status == Status.BLOCKED
        assert record.state_category == StateCategory.IN_PROGRESS

    async def test_the_staff_grant_still_follows_the_assignee(self, connector) -> None:
        _, permissions = await connector._ticket_to_record(self.TICKET)

        assert "assigned_20" in {p.external_id for p in permissions}


class TestTicketStatusAndType:
    """``status`` is only the category a custom status sits in; the label is what end users see."""

    async def test_a_custom_status_label_is_the_source_status(self, zendesk_connector) -> None:
        zendesk_connector._custom_status_labels = {"501": "In Progress"}

        record, _ = await zendesk_connector._ticket_to_record({
            "id": 600, "subject": "Working", "group_id": 7, "status": "open", "custom_status_id": 501,
        })

        assert record.status == Status.OPEN
        assert record.source_status == "In Progress"
        assert "(Zendesk: In Progress)" in record.to_llm_context()

    @pytest.mark.parametrize(("status", "category"), [
        ("new", StateCategory.NOT_STARTED),
        ("open", StateCategory.IN_PROGRESS),
        ("pending", StateCategory.IN_PROGRESS),
        ("hold", StateCategory.IN_PROGRESS),
        ("solved", StateCategory.DONE),
        ("closed", StateCategory.DONE),
    ])
    async def test_the_status_category_is_the_sources_category(
        self, zendesk_connector, status: str, category: StateCategory,
    ) -> None:
        # A custom status sits in one of these six, so its label never changes the category.
        zendesk_connector._custom_status_labels = {"501": "Waiting on engineering"}

        record, _ = await zendesk_connector._ticket_to_record({
            "id": 602, "subject": "Category", "group_id": 7, "status": status, "custom_status_id": 501,
        })

        assert record.state_category == category

    async def test_without_custom_statuses_the_category_is_kept(self, zendesk_connector) -> None:
        record, _ = await zendesk_connector._ticket_to_record({
            "id": 601, "subject": "Parked", "group_id": 7, "status": "pending", "custom_status_id": 999,
        })

        assert record.source_status == "pending"

    async def test_without_custom_statuses_on_hold_is_stored_on_hold(self, zendesk_connector) -> None:
        record, _ = await zendesk_connector._ticket_to_record({
            "id": 601, "subject": "Parked", "group_id": 7, "status": "hold", "custom_status_id": 999,
        })

        assert (record.status, record.source_status) == (Status.BLOCKED, "hold")
        assert record.state_category == StateCategory.IN_PROGRESS

    def test_a_deleted_ticket_is_read_by_the_status_zendesk_documents(self, zendesk_connector) -> None:
        """"You can exclude these tickets after getting all the results by filtering out any tickets with a `status`
        of "deleted"": https://developer.zendesk.com/documentation/api-basics/working-with-data/using-the-incremental-export-api/"""
        assert zendesk_connector._is_deleted_ticket({"id": 1, "status": "deleted"})
        assert not zendesk_connector._is_deleted_ticket({"id": 1, "status": "hold"})

    @pytest.mark.parametrize("zendesk_type, stored", [
        ("problem", ItemType.PROBLEM),
        ("incident", ItemType.INCIDENT),
        ("question", ItemType.QUESTION),
        ("task", ItemType.TASK),
        (None, ItemType.UNKNOWN),
    ])
    async def test_every_zendesk_ticket_type_maps_to_an_item_type(
        self, zendesk_connector, zendesk_type, stored
    ) -> None:
        record, _ = await zendesk_connector._ticket_to_record({
            "id": 602, "subject": "Typed", "group_id": 7, "status": "new", "type": zendesk_type,
        })

        assert record.type == stored

    @pytest.mark.parametrize("response, labels", [
        (_make_response(data={"custom_statuses": [
            {"id": 501, "agent_label": "Escalated to tier 3", "end_user_label": "In Progress"},
            {"id": 502, "agent_label": "Waiting on vendor", "end_user_label": ""},
        ]}), {"501": "In Progress"}),
        (_make_response(success=False, status_code=403, error="Forbidden"), {}),
    ])
    async def test_custom_status_labels(self, zendesk_connector, response, labels) -> None:
        """A plan without custom statuses is not an error: tickets keep their category."""
        _ready(zendesk_connector)
        del zendesk_connector._fetch_custom_status_labels
        zendesk_connector._call_api_with_retry = AsyncMock(return_value=response)

        assert await zendesk_connector._fetch_custom_status_labels() == labels


class TestUnassignedTickets:
    async def test_ticket_without_group_is_filed_under_unassigned(self, zendesk_connector) -> None:
        record, permissions = await zendesk_connector._ticket_to_record({
            "id": 556, "subject": "Untriaged", "group_id": None, "status": "new",
        })

        assert record.external_record_group_id == UNASSIGNED_GROUP_ID
        assert record.record_group_type == RecordGroupType.PROJECT
        assert record.inherit_permissions is False
        assert [p.external_id for p in permissions if p.external_id] == [
            ALL_TICKETS_GROUP_ID, "role_public_groups",
        ]

    def test_unassigned_record_group_is_granted_to_all_and_public_groups_agents_only(self, zendesk_connector) -> None:
        record_group, permissions = zendesk_connector._build_unassigned_record_group()

        assert record_group.external_group_id == UNASSIGNED_GROUP_ID
        assert record_group.group_type == RecordGroupType.PROJECT
        assert [p.external_id for p in permissions] == [ALL_TICKETS_GROUP_ID, "role_public_groups"]


# ===========================================================================
# Ticket-to-ticket links
# ===========================================================================


class TestTicketLinks:
    """Without these the graph holds no Record→Record edge, so "which ticket is
    related to this problem" has nothing to traverse."""

    def test_problem_id_becomes_a_caused_by_link(self, zendesk_connector) -> None:
        related = zendesk_connector._parse_ticket_links({"id": 2, "problem_id": 9})

        assert len(related) == 1
        assert related[0].external_record_id == "9"
        # The edge runs incident -> problem, so the relation has to be the
        # inverse: CAUSES here would assert the incident caused the problem.
        assert related[0].relation_type == RecordRelations.CAUSED_BY
        assert related[0].record_type == RecordType.TICKET

    def test_followups_become_related_links(self, zendesk_connector) -> None:
        related = zendesk_connector._parse_ticket_links({"id": 2, "followup_ids": [11, 12]})

        assert [r.external_record_id for r in related] == ["11", "12"]
        assert {r.relation_type for r in related} == {RecordRelations.RELATED}

    def test_via_source_links_back_to_the_original(self, zendesk_connector) -> None:
        related = zendesk_connector._parse_ticket_links({
            "id": 2,
            "via": {"channel": "follow_up", "source": {"from": {"ticket_id": 3}}},
        })

        assert related[0].external_record_id == "3"
        assert related[0].relation_type == RecordRelations.RELATED

    def test_no_links_yields_empty_list(self, zendesk_connector) -> None:
        assert zendesk_connector._parse_ticket_links({"id": 2}) == []

    def test_malformed_via_is_tolerated(self, zendesk_connector) -> None:
        assert zendesk_connector._parse_ticket_links({"id": 2, "via": None}) == []
        assert zendesk_connector._parse_ticket_links({"id": 2, "via": {"source": None}}) == []

    def test_self_link_is_dropped(self, zendesk_connector) -> None:
        """An edge from a ticket to itself is one a traversal never leaves."""
        assert zendesk_connector._parse_ticket_links({"id": 2, "problem_id": 2}) == []

    def test_duplicate_target_emitted_once(self, zendesk_connector) -> None:
        related = zendesk_connector._parse_ticket_links({
            "id": 2, "problem_id": 9, "followup_ids": [9],
        })

        assert len(related) == 1
        assert related[0].relation_type == RecordRelations.CAUSED_BY

    async def test_links_reach_the_record(self, zendesk_connector) -> None:
        record, _ = await zendesk_connector._ticket_to_record({
            "id": 2, "subject": "Incident", "group_id": 7, "problem_id": 9,
        })

        assert [r.external_record_id for r in record.related_external_records] == ["9"]


# ===========================================================================
# Article transformation
# ===========================================================================


class TestArticleToRecord:
    async def test_builds_webpage_record(self, zendesk_connector) -> None:
        result = await zendesk_connector._article_to_record({
            "id": 42,
            "title": "How to reset",
            "html_url": "https://acme.zendesk.com/hc/en-us/articles/42",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-02T00:00:00Z",
        })
        assert result is not None
        record, permissions = result
        assert isinstance(record, WebpageRecord)
        assert record.record_type == RecordType.WEBPAGE
        assert record.external_record_id == "article_42"
        assert record.weburl == "https://acme.zendesk.com/hc/en-us/articles/42"
        assert permissions[0].entity_type == EntityType.ORG

    async def test_returns_none_without_id(self, zendesk_connector) -> None:
        assert await zendesk_connector._article_to_record({"title": "no id"}) is None

    async def test_draft_is_not_published_org_wide(self, zendesk_connector) -> None:
        assert await zendesk_connector._article_to_record({
            "id": 42, "title": "Unfinished runbook", "draft": True,
        }) is None

    async def test_segment_restricted_article_is_not_published_org_wide(
        self, zendesk_connector
    ) -> None:
        assert await zendesk_connector._article_to_record({
            "id": 42, "title": "Agents only", "user_segment_id": 7,
        }) is None
        assert await zendesk_connector._article_to_record({
            "id": 43, "title": "Agents only", "user_segment_ids": [7],
        }) is None


# ===========================================================================
# Permissions
# ===========================================================================


class TestRecordPermissions:
    def test_group_and_requester(self, zendesk_connector) -> None:
        perms = zendesk_connector._record_permissions(7, {"email": "req@acme.com"})
        assert {p.entity_type for p in perms} == {EntityType.GROUP, EntityType.USER}
        group_perm = next(p for p in perms if p.external_id == "group_7")
        assert group_perm.type == PermissionType.READ

    def test_all_tickets_group_is_always_granted(self, zendesk_connector) -> None:
        perms = zendesk_connector._record_permissions(7, {"email": "req@acme.com"})
        assert any(
            p.external_id == "role_all_tickets" and p.entity_type == EntityType.GROUP
            for p in perms
        )

    def test_never_falls_back_to_org_when_nothing_known(self, zendesk_connector) -> None:
        # Fail closed: only agents Zendesk lets read unassigned tickets see one with no requester.
        perms = zendesk_connector._record_permissions(None, {})
        assert [p.external_id for p in perms] == ["role_all_tickets", "role_public_groups"]

    def test_a_grouped_ticket_is_not_opened_to_public_groups_agents_directly(self, zendesk_connector) -> None:
        perms = zendesk_connector._record_permissions(7, {})
        assert "role_public_groups" not in {p.external_id for p in perms}


class TestGroupVisibility:
    """Private groups are Enterprise: members and "all" agents read them, nobody else."""

    @staticmethod
    def _groups(zendesk_connector, groups, memberships) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(
            data={"groups": groups, "meta": {"has_more": False}}
        ))
        datasource.list_group_memberships = AsyncMock(return_value=_make_response(
            data={"group_memberships": memberships, "meta": {"has_more": False}}
        ))

    async def test_private_group_members_keep_access(self, zendesk_connector) -> None:
        self._groups(zendesk_connector, [{"id": 7, "name": "VIP", "is_public": False}],
                     [{"group_id": 7, "user_id": 1}])
        zendesk_connector._role_ticket_access = {"10": "within-groups"}
        zendesk_connector._user_id_to_data = {"1": {"id": 1, "role": "agent", "custom_role_id": 10}}

        _, user_groups, _ = await zendesk_connector._fetch_groups({"1": _app_user("1")})

        assert [m.source_user_id for m in user_groups[0][1]] == ["1"]

    async def test_public_groups_agents_join_public_groups_only(self, zendesk_connector) -> None:
        self._groups(
            zendesk_connector,
            [{"id": 7, "name": "Support", "is_public": True}, {"id": 8, "name": "VIP", "is_public": False}],
            [],
        )
        zendesk_connector._role_ticket_access = {"10": "within-groups-and-public-groups"}
        zendesk_connector._user_id_to_data = {"1": {"id": 1, "role": "agent", "custom_role_id": 10}}

        _, user_groups, _ = await zendesk_connector._fetch_groups({"1": _app_user("1")})

        members = {g.source_user_group_id: [m.source_user_id for m in ms] for g, ms in user_groups}
        assert members == {"group_7": ["1"], "group_8": []}

    def test_public_groups_agents_read_unassigned_tickets(self, zendesk_connector) -> None:
        zendesk_connector._role_ticket_access = {"10": "within-groups-and-public-groups", "11": "within-groups"}
        zendesk_connector._user_id_to_data = {
            "1": {"id": 1, "role": "agent", "custom_role_id": 10},
            "2": {"id": 2, "role": "agent", "custom_role_id": 11},
            "3": {"id": 3, "role": "agent", "custom_role_id": 10, "suspended": True},
        }
        zendesk_connector._user_id_to_app_user = {uid: _app_user(uid) for uid in ("1", "2", "3")}

        group, members = zendesk_connector._build_public_groups_group()

        assert group.source_user_group_id == "role_public_groups"
        assert [m.source_user_id for m in members] == ["1"]
        _, grants = zendesk_connector._build_unassigned_record_group()
        assert "role_public_groups" in {p.external_id for p in grants}

    def test_within_organization_role_gets_org_access(self, zendesk_connector) -> None:
        zendesk_connector._role_ticket_access = {"10": "within-organization"}
        user = {"id": 1, "role": "agent", "custom_role_id": 10}

        assert zendesk_connector._effective_ticket_access(user, zendesk_connector._role_ticket_access) == "organization"


# ===========================================================================
# reindex_records — must not widen ACLs
# ===========================================================================


class TestAllTicketsAccess:
    """Zendesk admins and all-access agents read every ticket regardless of group."""

    ROLES = {"10": "all", "11": "within-groups", "12": "assigned-only"}

    @pytest.mark.parametrize("user, expected", [
        ({"id": 1, "role": "admin"}, True),
        ({"id": 2, "role": "agent", "custom_role_id": None}, True),
        ({"id": 3, "role": "agent", "custom_role_id": 10}, True),
        ({"id": 4, "role": "agent", "custom_role_id": 11}, False),
        ({"id": 5, "role": "agent", "custom_role_id": 12}, False),
        ({"id": 6, "role": "agent", "custom_role_id": 99}, False),
        ({"id": 7, "role": "end-user"}, False),
        ({"id": 8, "role": "admin", "active": False}, False),
        ({"id": 9, "role": "agent", "suspended": True}, False),
    ])
    def test_role_resolution(self, zendesk_connector, user, expected) -> None:
        assert zendesk_connector._has_all_tickets_access(user, self.ROLES) is expected

    async def test_group_contains_only_all_access_users(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        zendesk_connector.data_source.list_custom_roles = AsyncMock(
            return_value=_make_response(data={"custom_roles": [
                {"id": 10, "configuration": {"ticket_access": "all"}},
                {"id": 11, "configuration": {"ticket_access": "within-groups"}},
            ]})
        )
        users = {
            "1": {"id": 1, "role": "admin"},
            "2": {"id": 2, "role": "agent", "custom_role_id": 11},
            "3": {"id": 3, "role": "agent", "custom_role_id": 10},
            "4": {"id": 4, "role": "end-user"},
        }
        zendesk_connector._user_id_to_data = users
        zendesk_connector._user_id_to_app_user = {
            uid: _app_user(uid, f"u{uid}@acme.com") for uid in users
        }

        (group, members), complete = await zendesk_connector._build_all_tickets_group()

        assert complete is True
        assert group.source_user_group_id == "role_all_tickets"
        assert sorted(m.source_user_id for m in members) == ["1", "3"]

    async def test_group_membership_respects_ticket_access_level(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Support"}], "meta": {"has_more": False},
        }))
        datasource.list_group_memberships = AsyncMock(return_value=_make_response(data={
            "group_memberships": [
                {"group_id": 7, "user_id": 1},
                {"group_id": 7, "user_id": 2},
                {"group_id": 7, "user_id": 3},
            ],
            "meta": {"has_more": False},
        }))
        zendesk_connector._role_ticket_access = {"10": "within-groups", "11": "assigned-only"}
        zendesk_connector._user_id_to_data = {
            "1": {"id": 1, "role": "agent", "custom_role_id": 10},
            "2": {"id": 2, "role": "agent", "custom_role_id": 11},
            "3": {"id": 3, "role": "agent", "custom_role_id": 10, "suspended": True},
        }
        users = {str(i): _app_user(str(i), f"agent{i}@acme.com") for i in (1, 2, 3)}

        _, groups, complete = await zendesk_connector._fetch_groups(users)

        assert complete is True
        assert [member.source_user_id for member in groups[0][1]] == ["1"]

    async def test_plan_without_custom_roles_is_complete(self, zendesk_connector) -> None:
        _ready(zendesk_connector)  # list_custom_roles answers 403

        access, complete = await zendesk_connector._fetch_custom_role_ticket_access()

        assert (access, complete) == ({}, True)

    async def test_failed_role_export_is_incomplete(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        zendesk_connector.data_source.list_custom_roles = AsyncMock(
            return_value=_make_response(success=False, status_code=400, error="bad")
        )

        _, complete = await zendesk_connector._fetch_custom_role_ticket_access()

        assert complete is False

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_failed_role_export_keeps_group_access_but_never_grants_all(
        self, _f, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """An unreadable role defaults to its explicit Zendesk groups only."""
        _ready(zendesk_connector)
        zendesk_connector.data_source.list_custom_roles = AsyncMock(
            return_value=_make_response(success=False, status_code=400, error="bad")
        )
        user = _app_user()
        zendesk_connector._fetch_users = AsyncMock(return_value=([user], {"1": user}, True))
        zendesk_connector._fetch_groups = AsyncMock(return_value=([], [], True))
        zendesk_connector._fetch_organizations = AsyncMock(return_value=([], True))
        zendesk_connector._sync_tickets = AsyncMock(return_value=3)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)

        await zendesk_connector.run_sync()

        mock_data_entities_processor.on_new_user_groups.assert_awaited()
        zendesk_connector._sync_tickets.assert_awaited_once()

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_failed_role_export_keeps_existing_members(
        self, _f, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Regression: rebuilt from a failed role export, the all-tickets group lost
        every agent on an all-access custom role until the next good sync."""
        datasource = _ready(zendesk_connector)
        datasource.list_custom_roles = AsyncMock(
            return_value=_make_response(success=False, status_code=400, error="bad")
        )
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Support"}], "meta": {"has_more": False},
        }))
        datasource.list_group_memberships = AsyncMock(return_value=_make_response(data={
            "group_memberships": [{"group_id": 7, "user_id": 1}, {"group_id": 7, "user_id": 2}],
            "meta": {"has_more": False},
        }))
        users = {"1": _app_user("1", "plain@acme.com"), "2": _app_user("2", "custom@acme.com")}

        async def _users():
            zendesk_connector._user_id_to_data = {
                "1": {"id": 1, "role": "agent", "custom_role_id": None},
                "2": {"id": 2, "role": "agent", "custom_role_id": 10},
            }
            zendesk_connector._user_id_to_app_user = dict(users)
            return list(users.values()), users, True

        zendesk_connector._fetch_users = AsyncMock(side_effect=_users)
        zendesk_connector._fetch_organizations = AsyncMock(return_value=([], True))
        zendesk_connector._sync_tickets = AsyncMock(return_value=0)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)

        await zendesk_connector.run_sync()

        calls = mock_data_entities_processor.on_new_user_groups.await_args_list
        # Who may sign in needs no roles, so those groups are still rebuilt.
        role_free = [
            c for c in calls
            if all(g.source_user_group_id.startswith(("named_", "staff_")) for g, _ in c.args[0])
        ]
        assert role_free and all(c.kwargs.get("replace_members") is True for c in role_free)
        assert all(c.kwargs.get("replace_members") is False for c in calls if c not in role_free)
        support = next(
            members for c in calls for group, members in c.args[0]
            if group.source_user_group_id == "group_7"
        )
        assert [m.source_user_id for m in support] == ["1"]

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    @pytest.mark.parametrize("complete", [True, False])
    async def test_a_suspended_or_deleted_user_is_not_linked(
        self, _f, zendesk_connector, mock_data_entities_processor, complete: bool
    ) -> None:
        """Neither can sign in; linked, one sharing an active agent's address would take that address. One linked
        before is withdrawn, as is one the export no longer lists (4: deleted or demoted), unless it was truncated."""
        from types import SimpleNamespace

        _ready(zendesk_connector)
        users = {k: _app_user(k, "maya@acme.com") for k in ("1", "2", "3")}
        mock_data_entities_processor.get_app_user_links = AsyncMock(return_value=[
            SimpleNamespace(id=f"n-{k}", source_user_id=k, email=None) for k in ("1", "2", "3", "4")
        ])

        async def _users():
            zendesk_connector._user_id_to_data = {
                "1": {"id": 1, "role": "agent", "active": True},
                "2": {"id": 2, "role": "agent", "active": True, "suspended": True},
                "3": {"id": 3, "role": "agent", "active": False},
            }
            zendesk_connector._user_id_to_app_user = dict(users)
            return list(users.values()), users, complete

        zendesk_connector._fetch_users = AsyncMock(side_effect=_users)
        zendesk_connector._fetch_groups = AsyncMock(return_value=([], [], True))
        zendesk_connector._fetch_organizations = AsyncMock(return_value=([], True))
        zendesk_connector._sync_tickets = AsyncMock(return_value=0)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)

        await zendesk_connector.run_sync()

        linked = mock_data_entities_processor.on_new_app_users.await_args.args[0]
        assert [u.source_user_id for u in linked] == ["1"]
        withdraw = mock_data_entities_processor.withdraw_app_user_access
        if complete:
            assert sorted(u.source_user_id for u in withdraw.await_args.args[1]) == ["2", "3", "4"]
        else:
            # A cut export takes nobody for gone (4 stays), but withdraws whom its pages reported suspended or deleted.
            withdraw.assert_not_awaited()
            mock_data_entities_processor.withdraw_reported_unusable.assert_awaited_once_with(
                zendesk_connector.connector_id, {"2", "3"})

    async def test_record_groups_grant_all_tickets_group(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(
            data={"groups": [{"id": 7, "name": "Support"}], "meta": {"has_more": False}}
        ))
        datasource.list_group_memberships = AsyncMock(return_value=_make_response(
            data={"group_memberships": [], "meta": {"has_more": False}}
        ))

        record_groups, _, _ = await zendesk_connector._fetch_groups({})

        granted = {p.external_id for p in record_groups[0][1]}
        assert granted == {"group_7", "role_all_tickets"}


class TestStaleGrantReplacement:
    """on_new_records only adds permission edges, so a moved ticket kept its old grants."""

    @staticmethod
    def _record(version):
        rec = TestAttachmentChildRecords._parent()
        rec.version = version
        return rec

    async def test_existing_ticket_gets_its_grants_replaced(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        zendesk_connector._rebuild_ticket_edges = False
        perms = [object()]

        await zendesk_connector._replace_changed_record_permissions(
            [(self._record(version=3), perms)]
        )

        mock_data_entities_processor.on_updated_record_permissions.assert_awaited_once()
        assert mock_data_entities_processor.on_updated_record_permissions.await_args.args[1] is perms

    async def test_new_ticket_is_left_alone(self, zendesk_connector, mock_data_entities_processor) -> None:
        zendesk_connector._rebuild_ticket_edges = False

        await zendesk_connector._replace_changed_record_permissions(
            [(self._record(version=0), [])]
        )

        mock_data_entities_processor.on_updated_record_permissions.assert_not_awaited()

    async def test_replaced_in_a_rebuild_too(self, zendesk_connector, mock_data_entities_processor) -> None:
        """A run with no sync point need not be a full sync: a first run cut short before its first checkpoint, or a
        full sync stopped early, leaves stored tickets whose old grants an add would keep."""
        zendesk_connector._rebuild_ticket_edges = True
        perms = [object()]

        await zendesk_connector._replace_changed_record_permissions(
            [(self._record(version=3), perms)]
        )

        mock_data_entities_processor.on_updated_record_permissions.assert_awaited_once()
        assert mock_data_entities_processor.on_updated_record_permissions.await_args.args[1] is perms

    async def test_existing_attachment_follows_its_moved_ticket(
        self, zendesk_connector, mock_data_entities_processor, mock_tx_store
    ) -> None:
        stored = MagicMock()
        stored.id = "file-1"
        stored.version = 0
        stored.external_record_group_id = "group_OLD"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        zendesk_connector._rebuild_ticket_edges = False
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "a.txt",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        await zendesk_connector._build_attachment_child_records(
            comment, TestAttachmentChildRecords._parent(), []
        )

        published, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        assert published.external_record_group_id == "group_7"

    async def test_unmoved_attachment_is_not_resent(
        self, zendesk_connector, mock_data_entities_processor, mock_tx_store
    ) -> None:
        stored = MagicMock()
        stored.id = "file-1"
        stored.version = 0
        stored.external_record_group_id = "group_7"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        zendesk_connector._rebuild_ticket_edges = False
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "a.txt",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        await zendesk_connector._build_attachment_child_records(
            comment, TestAttachmentChildRecords._parent(), []
        )

        mock_data_entities_processor.on_new_records.assert_not_awaited()


class TestDeletedUserGrants:
    """Deleting a user drops their CCs without moving the ticket's updated_at."""

    async def test_a_deleted_user_triggers_a_grant_refresh(self, zendesk_connector) -> None:
        ds = _ready(zendesk_connector)
        _stateful_sync_points(zendesk_connector, {"zendesk_users_incremental": {"lastEndTime": 100}})
        ds.incremental_users = AsyncMock(return_value=_make_response(data={
            "users": [{"id": 5, "email": None, "active": False}], "end_of_stream": True,
        }))

        refresh, checkpoint = await zendesk_connector._users_revoked_since_last_sync()

        assert refresh is True
        assert checkpoint is not None
        assert ds.incremental_users.await_args.kwargs["start_time"] == 100

    async def test_a_suspended_user_triggers_a_grant_refresh(self, zendesk_connector) -> None:
        """Suspension leaves the user active and their tickets unchanged."""
        ds = _ready(zendesk_connector)
        _stateful_sync_points(zendesk_connector, {"zendesk_users_incremental": {"lastEndTime": 100}})
        ds.incremental_users = AsyncMock(return_value=_make_response(data={
            "users": [{"id": 5, "email": "c@customer.com", "active": True, "suspended": True}],
            "end_of_stream": True,
        }))

        refresh, checkpoint = await zendesk_connector._users_revoked_since_last_sync()

        assert refresh is True
        assert checkpoint is not None

    async def test_no_deletion_means_no_refresh(self, zendesk_connector) -> None:
        ds = _ready(zendesk_connector)
        _stateful_sync_points(zendesk_connector, {"zendesk_users_incremental": {"lastEndTime": 100}})
        ds.incremental_users = AsyncMock(return_value=_make_response(data={
            "users": [{"id": 5, "email": "a@acme.com", "active": True}], "end_of_stream": True,
        }))

        assert (await zendesk_connector._users_revoked_since_last_sync())[0] is False

    async def test_failed_check_keeps_the_checkpoint(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        _stateful_sync_points(zendesk_connector, {"zendesk_users_incremental": {"lastEndTime": 100}})
        zendesk_connector._call_incremental = AsyncMock(return_value=None)

        assert await zendesk_connector._users_revoked_since_last_sync() == (False, None)

    async def test_first_run_only_sets_the_checkpoint(self, zendesk_connector) -> None:
        ds = _ready(zendesk_connector)
        _stateful_sync_points(zendesk_connector)

        refresh, checkpoint = await zendesk_connector._users_revoked_since_last_sync()

        assert refresh is False and checkpoint is not None
        ds.incremental_users.assert_not_awaited()

    async def test_refresh_rereads_every_ticket_and_replaces_unchanged_grants(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        ds = _ready(zendesk_connector)
        _stateful_sync_points(zendesk_connector, {
            "zendesk_incremental": {"lastEndTime": 1767312000, "lastCursor": "stale"},
        })
        zendesk_connector._rebuild_ticket_edges = False
        zendesk_connector._refresh_ticket_grants = True
        ds.incremental_tickets = AsyncMock(return_value=_make_response(data={
            "tickets": [], "end_of_stream": True,
        }))

        await zendesk_connector._sync_tickets()

        kwargs = ds.incremental_tickets.await_args.kwargs
        assert kwargs["start_time"] == 1 and kwargs["cursor"] is None

        await zendesk_connector._replace_changed_record_permissions(
            [(TestStaleGrantReplacement._record(version=0), [])]
        )
        mock_data_entities_processor.on_updated_record_permissions.assert_awaited_once()

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_checkpoint_waits_for_the_ticket_stage(self, _filters, zendesk_connector) -> None:
        _ready(zendesk_connector)
        states = _stateful_sync_points(zendesk_connector, {
            "zendesk_incremental": {"lastEndTime": 1767312000},
            "zendesk_articles_incremental": {"lastEndTime": 1767312000},
            "zendesk_users_incremental": {"lastEndTime": 100},
        })
        TestRunSync._stub_stages(zendesk_connector, _app_user())
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(
            side_effect=lambda key: dict(states.get(key, {}))
        )
        zendesk_connector._users_revoked_since_last_sync = AsyncMock(return_value=(True, 500))

        async def _incomplete() -> int:
            zendesk_connector._ticket_sync_complete = False
            return 0
        zendesk_connector._sync_tickets = AsyncMock(side_effect=_incomplete)
        await zendesk_connector.run_sync()
        assert states["zendesk_users_incremental"]["lastEndTime"] == 100

        async def _complete() -> int:
            zendesk_connector._ticket_sync_complete = True
            return 0
        zendesk_connector._sync_tickets = AsyncMock(side_effect=_complete)
        await zendesk_connector.run_sync()
        assert states["zendesk_users_incremental"]["lastEndTime"] == 500


class TestReindexRecords:
    async def test_republishes_without_touching_permissions(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Regression: routing reindex through on_new_records appended an org-wide
        READ edge to group-scoped tickets."""
        records = [MagicMock(), MagicMock()]
        await zendesk_connector.reindex_records(records)

        mock_data_entities_processor.reindex_existing_records.assert_awaited_once_with(records)
        mock_data_entities_processor.on_new_records.assert_not_awaited()

    async def test_noop_on_empty(self, zendesk_connector, mock_data_entities_processor) -> None:
        await zendesk_connector.reindex_records([])
        mock_data_entities_processor.reindex_existing_records.assert_not_awaited()


# ===========================================================================
# Attachment host guard
# ===========================================================================


class TestAttachmentHostGuard:
    @pytest.mark.parametrize("url", [
        "https://acme.zendesk.com/attachments/1",
        "https://p1.zdusercontent.com/attachment/2",
        "https://foo.zendeskusercontent.com/x",
    ])
    def test_accepts_zendesk_hosts(self, zendesk_connector, url) -> None:
        _ready(zendesk_connector)
        assert zendesk_connector._is_safe_zendesk_asset_url(url) is True

    @pytest.mark.parametrize("url", [
        "https://evil.com/steal",
        "https://zendesk.com.evil.com/steal",
        "https://notzendesk.com/x",
        # Another tenant's subdomain must not qualify as ours.
        "https://other-tenant.zendesk.com/attachments/1",
        # Plaintext would expose the credential in transit.
        "http://acme.zendesk.com/attachments/1",
    ])
    def test_rejects_foreign_hosts(self, zendesk_connector, url) -> None:
        _ready(zendesk_connector)
        assert zendesk_connector._is_safe_zendesk_asset_url(url) is False

    async def test_download_refuses_untrusted_host(self, zendesk_connector) -> None:
        """Regression: credentials must never be sent to an API-supplied foreign host."""
        datasource = _ready(zendesk_connector)
        _make_ticket_attachment_public(datasource, attachment_id=3)
        datasource.http = MagicMock()
        datasource.http.execute = AsyncMock()

        _attachment_lookup(datasource, "https://evil.com/payload")
        record = MagicMock()
        record.external_record_id = "ticket_1_comment_2_attachment_3"

        with pytest.raises(ValueError, match="untrusted host"):
            await zendesk_connector._process_file_for_streaming(record)
        datasource.http.execute.assert_not_awaited()

    async def test_download_raises_without_url(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        _make_ticket_attachment_public(datasource, attachment_id=3)
        _attachment_lookup(datasource, None)
        record = MagicMock()
        record.external_record_id = "ticket_1_comment_2_attachment_3"
        with pytest.raises(ValueError):
            await zendesk_connector._process_file_for_streaming(record)

    async def test_download_rejects_unparseable_record_id(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        record = MagicMock()
        record.external_record_id = "not-an-attachment"
        with pytest.raises(ValueError, match="Unrecognised"):
            await zendesk_connector._process_file_for_streaming(record)


# ===========================================================================
# Incremental cursor handling
# ===========================================================================


class TestIncrementalCursor:
    async def test_fetch_users_stops_on_repeated_cursor(self, zendesk_connector) -> None:
        """Regression: a non-advancing cursor used to loop forever."""
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(return_value=_make_response(data={
            "users": [{"id": 1, "email": "a@acme.com", "name": "A", "role": "agent"}],
            "meta": {"has_more": True, "after_cursor": "stuck"},
        }))
        users, _, complete = await zendesk_connector._fetch_users()
        # Second page repeats the first cursor, so the walk stops there.
        assert datasource.list_users.await_count == 2
        # The repeated page carries the same user, kept once.
        assert len(users) == 1
        # The last page was never reached, so group membership must not be rebuilt.
        assert complete is False

    async def test_fetch_users_missing_cursor_before_end_is_incomplete(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(return_value=_make_response(data={
            "users": [{"id": 1, "email": "a@acme.com", "name": "A", "role": "agent"}],
            "meta": {"has_more": True},
        }))
        users, _, complete = await zendesk_connector._fetch_users()
        assert datasource.list_users.await_count == 1
        assert len(users) == 1
        assert complete is False

    async def test_fetch_users_reports_incomplete_on_failed_page(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(
            return_value=_make_response(success=False, error="500 Server Error")
        )

        users, _, complete = await zendesk_connector._fetch_users()

        assert users == []
        assert complete is False

    async def test_fetch_users_lists_only_agents_and_admins(self, zendesk_connector) -> None:
        """A B2C desk has millions of end users; exporting them is hours of the
        10 req/min export limit and a millions-entry dict per sync."""
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(return_value=_make_response(data={
            "users": [], "meta": {"has_more": False},
        }))
        datasource.incremental_users = AsyncMock()

        await zendesk_connector._fetch_users()

        assert datasource.list_users.await_args.kwargs["roles_"] == ["agent", "admin"]
        assert datasource.list_users.await_args.kwargs["page_size"] == PAGE_SIZE
        datasource.incremental_users.assert_not_awaited()

    async def test_fetch_users_follows_the_cursor_to_the_last_page(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(side_effect=[
            _make_response(data={
                "users": [{"id": 1, "email": "a@acme.com", "role": "agent"}],
                "meta": {"has_more": True, "after_cursor": "c2"},
            }),
            _make_response(data={
                "users": [{"id": 2, "email": "b@acme.com", "role": "admin"}],
                "meta": {"has_more": False},
            }),
        ])

        users, user_map, complete = await zendesk_connector._fetch_users()

        assert complete is True
        assert [u.email for u in users] == ["a@acme.com", "b@acme.com"]
        assert datasource.list_users.await_args_list[1].kwargs["page_after"] == "c2"
        assert user_map["1"].email == "a@acme.com"
        assert user_map["b@acme.com"].source_user_id == "2"

    async def test_fetch_users_skips_a_user_without_an_email(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(return_value=_make_response(data={
            "users": [{"id": 1, "name": "No Email", "role": "agent"}],
            "meta": {"has_more": False},
        }))

        users, user_map, _ = await zendesk_connector._fetch_users()

        assert users == []
        assert user_map == {}

    async def test_fetch_users_drops_staff_who_left(self, zendesk_connector) -> None:
        """/users stops listing someone who was deleted or demoted. Merging into last
        sync's map would keep their all-tickets access until the process restarts."""
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(return_value=_make_response(data={
            "users": [{"id": 1, "email": "stay@acme.com", "role": "agent"}],
            "meta": {"has_more": False},
        }))
        zendesk_connector._user_id_to_data = {"2": {"id": 2, "role": "admin"}}
        zendesk_connector._user_id_to_app_user = {"2": _app_user()}

        await zendesk_connector._fetch_users()

        assert list(zendesk_connector._user_id_to_data) == ["1"]
        assert list(zendesk_connector._user_id_to_app_user) == ["1"]

    async def test_fetch_users_retries_a_rate_limited_page(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_users = AsyncMock(side_effect=[
            _make_response(success=False, error="Too Many Requests", status_code=429),
            _make_response(data={
                "users": [{"id": 1, "email": "a@acme.com", "name": "A", "role": "agent"}],
                "meta": {"has_more": False},
            }),
        ])
        datasource.list_users.__name__ = "list_users"

        users, _, complete = await zendesk_connector._fetch_users()

        assert datasource.list_users.await_count == 2
        assert complete is True
        assert len(users) == 1

    async def test_truncated_ticket_export_leaves_sync_point_alone(self, zendesk_connector) -> None:
        """Advancing past a failed page skips every ticket it held, permanently."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(side_effect=[
            _make_response(data={
                "tickets": [{"id": 1, "subject": "a", "updated_at": "2026-01-01T00:00:00Z"}],
                "after_cursor": "page2",
                "end_of_stream": False,
            }),
            _make_response(success=False, status_code=400, error="400 Bad Request"),
        ])
        states = _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        # Resumes from the finished page; the window end never moves past the failure.
        assert states[SYNC_POINT_KEY]["lastCursor"] == "page2"
        assert all(
            call.args[1].get("lastCursor") is not None or "lastEndTime" not in call.args[1]
            for call in zendesk_connector.records_sync_point.update_sync_point.await_args_list
            if call.args[0] == SYNC_POINT_KEY
        )

    async def test_non_advancing_ticket_cursor_leaves_sync_point_alone(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(data={
            "tickets": [{"id": 1, "subject": "a", "updated_at": "2026-01-01T00:00:00Z"}],
            "end_of_stream": False,
        }))
        _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        assert not any(
            call.args[1].get("lastCursor") or call.args[1].get("lastEndTime")
            for call in zendesk_connector.records_sync_point.update_sync_point.await_args_list
        )

    async def test_sync_tickets_persists_end_time(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(data={
            "tickets": [
                {"id": 1, "subject": "a", "updated_at": "2026-01-01T00:00:00Z"},
                {"id": 2, "subject": "b", "updated_at": "2026-01-02T00:00:00Z"},
            ],
            "end_of_stream": True,
        }))
        _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        args = zendesk_connector.records_sync_point.update_sync_point.await_args
        assert args.args[0] == SYNC_POINT_KEY
        assert args.args[1]["lastEndTime"] == 1767312000

    async def test_a_ticket_export_superseded_midway_is_reported_unread(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(side_effect=[
            _make_response(data={"tickets": [{"id": 1}], "end_of_stream": False, "after_cursor": "c1"}),
            _make_response(data={"tickets": [{"id": 2}], "end_of_stream": True}),
        ])
        _stateful_sync_points(zendesk_connector)
        zendesk_connector._sync_reset_is_current = AsyncMock(return_value=False)
        zendesk_connector._process_ticket_batch = AsyncMock(return_value=(1, 0, []))

        synced = await zendesk_connector._sync_tickets()

        assert synced == 1
        assert zendesk_connector.full_sync_coverage().complete is False
        assert "tickets" in zendesk_connector._skipped_this_sync

    async def test_a_ticket_export_superseded_after_the_last_page_reads_everything(
        self, zendesk_connector
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(
            return_value=_make_response(data={"tickets": [{"id": 1}], "end_of_stream": True})
        )
        _stateful_sync_points(zendesk_connector)
        zendesk_connector._sync_reset_is_current = AsyncMock(return_value=False)
        zendesk_connector._process_ticket_batch = AsyncMock(return_value=(1, 0, []))

        await zendesk_connector._sync_tickets()

        assert zendesk_connector.full_sync_coverage().complete is True
        assert zendesk_connector._skipped_this_sync == []


# ===========================================================================
# Sideload caching
# ===========================================================================


class TestCacheSideloads:
    async def test_ignores_entries_without_id(self, zendesk_connector) -> None:
        await zendesk_connector._cache_sideloads({"users": [{"email": "x@acme.com"}]})
        assert zendesk_connector._user_id_to_data == {}


# ===========================================================================
# Small helpers
# ===========================================================================


class TestHelpers:
    def test_parse_iso_datetime_to_ms(self, zendesk_connector) -> None:
        assert zendesk_connector._parse_datetime("2026-01-02T00:00:00Z") == 1767312000000

    @pytest.mark.parametrize("value", [
        "2026-01-02T00:00:00",
        "2026-01-02T05:30:00+05:30",
        "2026-01-01T19:00:00-05:00",
    ])
    def test_parse_datetime_is_utc_whatever_the_host_zone(self, zendesk_connector, value, monkeypatch) -> None:
        monkeypatch.setenv("TZ", "Asia/Kolkata")
        time.tzset()
        try:
            assert zendesk_connector._parse_datetime(value) == 1767312000000
        finally:
            monkeypatch.delenv("TZ")
            time.tzset()

    def test_parse_datetime_none(self, zendesk_connector) -> None:
        assert zendesk_connector._parse_datetime(None) is None

    def test_parse_datetime_invalid(self, zendesk_connector) -> None:
        assert zendesk_connector._parse_datetime("not-a-date") is None

    def test_parse_epoch_seconds_promoted_to_ms(self, zendesk_connector) -> None:
        assert zendesk_connector._parse_datetime(1767312000) == 1767312000000

    def test_extension(self, zendesk_connector) -> None:
        assert zendesk_connector._extension("report.PDF") == "pdf"

    def test_extension_none_when_absent(self, zendesk_connector) -> None:
        assert zendesk_connector._extension("README") is None

    def test_extract_list_from_dict(self, zendesk_connector) -> None:
        assert zendesk_connector._extract_list({"groups": [{"id": 1}]}, "groups") == [{"id": 1}]

    def test_extract_list_from_bare_list(self, zendesk_connector) -> None:
        assert zendesk_connector._extract_list([{"id": 1}], "groups") == [{"id": 1}]

    def test_extract_list_missing_key(self, zendesk_connector) -> None:
        assert zendesk_connector._extract_list({"other": []}, "groups") == []

    def test_no_filters_leaves_the_default_indexing_status(self, zendesk_connector) -> None:
        zendesk_connector.indexing_filters = None
        record = MagicMock()
        record.indexing_status = "QUEUED"

        zendesk_connector._apply_indexing_filter(record, IndexingFilterKey.TICKETS)

        assert record.indexing_status == "QUEUED"

    def test_group_filter_allows_all_mode(self, zendesk_connector) -> None:
        zendesk_connector.sync_filters = None
        assert zendesk_connector._is_group_allowed_by_filter("7") is True


def _app_user(source_user_id="1", email="a@acme.com", name="A"):
    return AppUser(
        app_name=Connectors.ZENDESK,
        connector_id="zd-conn-1",
        source_user_id=source_user_id,
        email=email,
        full_name=name,
        org_id="org-zd-1",
    )


def _user_group(source_user_group_id, name="G"):
    return AppUserGroup(
        app_name=Connectors.ZENDESK,
        connector_id="zd-conn-1",
        source_user_group_id=source_user_group_id,
        name=name,
        org_id="org-zd-1",
    )


def _ticket_folder(external_group_id, name="G"):
    return RecordGroup(
        org_id="org-zd-1",
        name=name,
        external_group_id=external_group_id,
        connector_name=Connectors.ZENDESK,
        connector_id="zd-conn-1",
        group_type=RecordGroupType.PROJECT,
    )


_DELETED = {"success": True, "deleted_records": [], "failed_records": []}


def _saved_as_sent(batch, *, report=False, quarantined=(), **_):
    """What ``on_new_records`` answers when it writes every record but those in ``quarantined``."""
    saved = [record for record, _ in batch if record.id not in quarantined]
    if not report:
        return saved
    return SavedRecords(saved, [record.id for record, _ in batch if record.id in quarantined])


def _ready(connector):
    """Mark the connector initialised so `_get_fresh_datasource` succeeds.

    The in-use token has to match the one `mock_config_service` stores, or every call
    looks like a rotation and rebuilds the client.
    """
    connector.external_client = MagicMock()
    connector.external_client.get_subdomain.return_value = "acme"
    connector.external_client.get_client.return_value.access_token = "tok"
    connector.data_source = MagicMock()
    # Attachments are published during the sync now, so both sync paths reach these.
    # Tests that care about attachments override them.
    connector.data_source.list_comments = AsyncMock(
        return_value=_make_response(data={"comments": []})
    )
    connector.data_source.list_article_attachments = AsyncMock(
        return_value=_make_response(data={"article_attachments": []})
    )
    connector.data_source.incremental_articles = AsyncMock(
        return_value=_make_response(data={"articles": [], "end_of_stream": True})
    )
    # The Help Center tree is category -> section -> subsection now.
    connector.data_source.list_categories = AsyncMock(
        return_value=_make_response(data={"categories": []})
    )
    # A plan without custom roles: only the built-in admin and agent roles apply.
    connector.data_source.list_custom_roles = AsyncMock(
        return_value=_make_response(success=False, status_code=403, error="Forbidden")
    )
    connector.data_source.show_section = AsyncMock(
        return_value=_make_response(success=False, error="not stubbed")
    )
    connector.data_source.list_article_comments = AsyncMock(
        return_value=_make_response(data={"comments": []})
    )
    connector.data_source.list_articles = AsyncMock(
        return_value=_make_response(data={"articles": [], "next_page": None})
    )
    connector.data_source.list_organization_users = AsyncMock(
        return_value=_make_response(data={"users": [], "next_page": None})
    )
    connector.data_source.incremental_users = AsyncMock(
        return_value=_make_response(data={"users": [], "end_of_stream": True})
    )
    return connector.data_source


def _stateful_sync_points(connector, initial=None):
    states = dict(initial or {})

    async def _read(key):
        return dict(states.get(key, {}))

    async def _update(key, value):
        states[key] = dict(value)
        return states[key]

    connector.records_sync_point.read_sync_point = AsyncMock(side_effect=_read)
    connector.records_sync_point.update_sync_point = AsyncMock(side_effect=_update)
    return states


def _make_ticket_attachment_public(datasource, attachment_id=9, comment_id=2) -> None:
    datasource.list_comments = AsyncMock(return_value=_make_response(data={
        "comments": [{
            "id": comment_id,
            "public": True,
            "attachments": [{"id": attachment_id}],
        }],
    }))


# ===========================================================================
# run_sync orchestration
# ===========================================================================


class TestRunSync:
    @staticmethod
    def _stub_stages(connector, user) -> None:
        connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 1767312000}
        )
        connector._fetch_users = AsyncMock(return_value=([user], {"1": user}, True))
        connector._fetch_groups = AsyncMock(
            return_value=([(_ticket_folder("group_1"), [])], [(_user_group("group_1"), [])], True)
        )
        connector._fetch_organizations = AsyncMock(
            return_value=([(_user_group("org_9"), [])], True)
        )
        connector._sync_tickets = AsyncMock(return_value=3)
        connector._sync_help_center_articles = AsyncMock(return_value=4)

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_emits_user_groups_before_record_groups(
        self, _filters, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Order is load-bearing: permission edges need the user group to exist first."""
        _ready(zendesk_connector)
        self._stub_stages(zendesk_connector, _app_user())

        order: list[str] = []
        mock_data_entities_processor.on_new_app_users.side_effect = (
            lambda *a: order.append("users")
        )
        mock_data_entities_processor.on_new_user_groups.side_effect = (
            lambda *a, **k: order.append("user_groups")
        )
        mock_data_entities_processor.on_new_record_groups.side_effect = (
            lambda *a: order.append("record_groups")
        )

        await zendesk_connector.run_sync()

        assert order[0] == "users"
        assert order.index("user_groups") < order.index("record_groups")

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_folders_are_written_with_their_staff_grants_only(
        self, _filters, zendesk_connector, mock_data_entities_processor
    ) -> None:
        _ready(zendesk_connector)
        self._stub_stages(zendesk_connector, _app_user())

        await zendesk_connector.run_sync()

        (folder, grants), = mock_data_entities_processor.on_new_record_groups.await_args.args[0]
        assert folder.external_group_id == "group_1"
        assert grants == []

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_ticket_stage_crash_fails_the_run_after_help_center(
        self, _filters, zendesk_connector
    ) -> None:
        """Regression: swallowed, the run reported "completed" with no tickets."""
        _ready(zendesk_connector)
        self._stub_stages(zendesk_connector, _app_user())
        zendesk_connector._sync_tickets = AsyncMock(side_effect=RuntimeError("graph down"))

        with pytest.raises(RuntimeError, match="graph down"):
            await zendesk_connector.run_sync()

        zendesk_connector._sync_help_center_articles.assert_awaited_once()

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_failed_or_partial_runs_notify_the_admin(self, _filters, zendesk_connector) -> None:
        _ready(zendesk_connector)
        self._stub_stages(zendesk_connector, _app_user())
        zendesk_connector.notify = AsyncMock()

        zendesk_connector._fetch_users = AsyncMock(side_effect=ZendeskAuthError("re-auth"))
        with pytest.raises(ZendeskAuthError):
            await zendesk_connector.run_sync()
        assert zendesk_connector.notify.await_args.kwargs["type"] == (
            NotificationType.CONNECTOR_AUTH_ERROR
        )

        self._stub_stages(zendesk_connector, _app_user())
        user = _app_user()
        zendesk_connector._fetch_users = AsyncMock(return_value=([user], {"1": user}, False))
        await zendesk_connector.run_sync()
        kwargs = zendesk_connector.notify.await_args.kwargs
        assert kwargs["severity"] == NotificationSeverity.WARNING
        assert "tickets" in kwargs["message"]

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_a_non_admin_connection_fails_the_run_before_any_export(
        self, _filters, zendesk_connector
    ) -> None:
        """Regression: an agent's token got a 403 per export and the run "completed"."""
        ds = _ready(zendesk_connector)
        self._stub_stages(zendesk_connector, _app_user())
        del zendesk_connector._ensure_admin_account
        zendesk_connector.notify = AsyncMock()
        ds.show_current_user = AsyncMock(return_value=_make_response(
            data={"user": {"id": 9, "email": "agent@acme.com", "role": "agent"}}
        ))

        with pytest.raises(ZendeskAuthError, match="agent@acme.com, whose role is agent"):
            await zendesk_connector.run_sync()

        zendesk_connector._fetch_users.assert_not_awaited()
        assert zendesk_connector.notify.await_args.kwargs["type"] == (
            NotificationType.CONNECTOR_AUTH_ERROR
        )

    @pytest.mark.parametrize("response, raises", [
        (_make_response(data={"user": {"id": 1, "email": "a@acme.com", "role": "admin"}}), False),
        (_make_response(data={"user": {"id": 2, "email": "c@acme.com", "role": "end-user"}}), True),
        (_make_response(success=False, status_code=503, error="down"), False),
    ])
    async def test_admin_check(self, zendesk_connector, response, raises) -> None:
        """Only a confirmed non-admin stops the run; a failed lookup syncs anyway."""
        ds = _ready(zendesk_connector)
        del zendesk_connector._ensure_admin_account
        zendesk_connector._call_api_with_retry = AsyncMock(return_value=response)

        if raises:
            with pytest.raises(ZendeskAuthError, match="reconnect it with a Zendesk admin"):
                await zendesk_connector._ensure_admin_account()
        else:
            await zendesk_connector._ensure_admin_account()
        assert zendesk_connector._call_api_with_retry.await_args.args[0] is ds.show_current_user

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_truncated_user_export_skips_membership_sync(
        self, _filters, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """on_new_user_groups rebuilds membership from scratch, so a partial user
        list would silently revoke access for everyone it missed."""
        _ready(zendesk_connector)
        self._stub_stages(zendesk_connector, _app_user())
        user = _app_user()
        zendesk_connector._fetch_users = AsyncMock(return_value=([user], {"1": user}, False))

        await zendesk_connector.run_sync()

        # Only the customer writes may run: an organization holds customers, while
        # group membership and the all-tickets group need the whole staff list.
        written_ids = [
            group.source_user_group_id
            for call in mock_data_entities_processor.on_new_user_groups.await_args_list
            for group, _ in call.args[0]
        ]
        assert written_ids == ["org_9"]
        # Record groups are unaffected — only membership rebuilds are destructive.
        mock_data_entities_processor.on_new_record_groups.assert_awaited()

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_truncated_membership_export_skips_membership_sync(
        self, _filters, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """A 400 past Zendesk's 10,000-record offset cap truncates the membership
        list; rebuilding groups from it revokes whoever fell off the end."""
        _ready(zendesk_connector)
        self._stub_stages(zendesk_connector, _app_user())
        zendesk_connector._fetch_groups = AsyncMock(
            return_value=([(_ticket_folder("group_1"), [])], [(_user_group("group_1"), [])], False)
        )

        await zendesk_connector.run_sync()

        assert all(
            group.source_user_group_id != "group_1"
            for call in mock_data_entities_processor.on_new_user_groups.await_args_list
            for group, _ in call.args[0]
        )

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_skips_empty_collections(
        self, _filters, zendesk_connector, mock_data_entities_processor
    ) -> None:
        _ready(zendesk_connector)
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(return_value={})
        zendesk_connector._fetch_users = AsyncMock(return_value=([], {}, True))
        zendesk_connector._fetch_groups = AsyncMock(return_value=([], [], True))
        zendesk_connector._fetch_organizations = AsyncMock(return_value=([], True))
        zendesk_connector._sync_tickets = AsyncMock(return_value=0)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)

        await zendesk_connector.run_sync()

        mock_data_entities_processor.on_new_app_users.assert_not_awaited()
        # Only the role groups: always written so ticket grants never dangle.
        written = [
            ug.source_user_group_id
            for call in mock_data_entities_processor.on_new_user_groups.await_args_list
            for ug, _ in call.args[0]
        ]
        assert written == ["role_all_tickets", "role_public_groups"]
        mock_data_entities_processor.on_new_record_groups.assert_not_awaited()

    async def test_incremental_sync_delegates_to_full_sync(self, zendesk_connector) -> None:
        zendesk_connector.run_sync = AsyncMock()
        await zendesk_connector.run_incremental_sync()
        zendesk_connector.run_sync.assert_awaited_once()


# ===========================================================================
# Groups
# ===========================================================================


class TestFetchGroups:
    async def test_builds_record_group_and_user_group_per_group(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Technical Support",
                        "created_at": "2026-01-01T00:00:00Z"}],
        }))
        datasource.list_group_memberships = AsyncMock(return_value=_make_response(data={
            "group_memberships": [{"group_id": 7, "user_id": 1}],
        }))
        user = _app_user()

        record_groups, user_groups, _ = await zendesk_connector._fetch_groups(
            {"1": user}
        )

        assert [rg.external_group_id for rg, _ in record_groups] == [
            "group_7", UNASSIGNED_GROUP_ID,
        ]
        record_group, permissions = record_groups[0]
        assert record_group.external_group_id == "group_7"
        assert record_group.group_type == RecordGroupType.PROJECT
        assert permissions[0].entity_type == EntityType.GROUP

        assert len(user_groups) == 1
        user_group, members = user_groups[0]
        assert user_group.source_user_group_id == "group_7"
        assert members == [user]

    async def test_caches_group_data_for_later_lookups(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Billing"}],
        }))
        datasource.list_group_memberships = AsyncMock(
            return_value=_make_response(data={"group_memberships": []})
        )

        await zendesk_connector._fetch_groups({})

        assert zendesk_connector._group_id_to_data["7"]["name"] == "Billing"

    async def test_only_selected_groups_become_groups(self, zendesk_connector) -> None:
        group_filter = MagicMock()
        group_filter.get_value.return_value = ["7"]
        group_filter.get_operator.return_value = "in"
        zendesk_connector.sync_filters = {SyncFilterKey.GROUP_IDS: group_filter}
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Billing"}, {"id": 99, "name": "Sales"}],
        }))
        datasource.list_group_memberships = AsyncMock(
            return_value=_make_response(data={"group_memberships": []})
        )

        record_groups, user_groups, _ = await zendesk_connector._fetch_groups({})

        assert [rg.external_group_id for rg, _ in record_groups] == ["group_7"]
        assert [ug.source_user_group_id for ug, _ in user_groups] == ["group_7"]

    async def test_excluding_filter_keeps_unassigned_folder(self, zendesk_connector) -> None:
        group_filter = MagicMock()
        group_filter.get_value.return_value = ["99"]
        group_filter.get_operator.return_value = "not_in"
        zendesk_connector.sync_filters = {SyncFilterKey.GROUP_IDS: group_filter}
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Billing"}, {"id": 99, "name": "Sales"}],
        }))
        datasource.list_group_memberships = AsyncMock(
            return_value=_make_response(data={"group_memberships": []})
        )

        record_groups, _, _ = await zendesk_connector._fetch_groups({})

        assert [rg.external_group_id for rg, _ in record_groups] == [
            "group_7", UNASSIGNED_GROUP_ID,
        ]

    async def test_deselected_group_is_still_cached(self, zendesk_connector) -> None:
        """_ticket_to_record needs it to tell a deselected group from an unknown one."""
        group_filter = MagicMock()
        group_filter.get_value.return_value = ["7"]
        group_filter.get_operator.return_value = "in"
        zendesk_connector.sync_filters = {SyncFilterKey.GROUP_IDS: group_filter}
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 99, "name": "Sales"}],
        }))
        datasource.list_group_memberships = AsyncMock(
            return_value=_make_response(data={"group_memberships": []})
        )

        await zendesk_connector._fetch_groups({})

        assert zendesk_connector._group_id_to_data["99"]["name"] == "Sales"

    async def test_membership_for_unknown_user_is_dropped(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Sales"}],
        }))
        datasource.list_group_memberships = AsyncMock(return_value=_make_response(data={
            "group_memberships": [{"group_id": 7, "user_id": 999}],
        }))

        _, user_groups, _ = await zendesk_connector._fetch_groups({})

        assert user_groups[0][1] == []

    async def test_falls_back_to_synthetic_name(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7}],
        }))
        datasource.list_group_memberships = AsyncMock(
            return_value=_make_response(data={"group_memberships": []})
        )

        record_groups, _, _ = await zendesk_connector._fetch_groups({})

        assert record_groups[0][0].name == "Group 7"


# ===========================================================================
# Organizations
# ===========================================================================


class TestFetchOrganizations:
    """Organizations are user groups only. They are not RecordGroups: nothing files
    a record under one, so they would render permanently empty."""

    async def test_builds_user_group(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_organizations = AsyncMock(
            return_value=_make_response(data={
                "organizations": [{"id": 21, "name": "Acme Corp",
                                   "details": "Enterprise account"}],
                "end_of_stream": True,
            })
        )

        user_groups, _ = await zendesk_connector._fetch_organizations()

        assert user_groups[0][0].source_user_group_id == "org_21"
        assert user_groups[0][0].name == "Acme Corp"

    async def test_sharing_org_members_are_read_in_the_same_sync(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """A colleague who never raised a ticket is never sideloaded by a ticket page."""
        datasource = _ready(zendesk_connector)
        datasource.list_organization_users = AsyncMock(return_value=_make_response(data={
            "users": [
                {"id": 5, "email": "colleague@cust.com", "name": "C", "role": "end-user"},
                {"id": 6, "email": "gone@cust.com", "role": "end-user", "suspended": True},
            ],
            "next_page": None,
        }))

        await zendesk_connector._sync_shared_org_members([_user_group("org_21")])

        groups = mock_data_entities_processor.on_new_user_groups.await_args
        assert groups.kwargs["replace_members"] is True
        (group, members), = groups.args[0]
        assert [m.email for m in members] == ["colleague@cust.com"]
        assert datasource.list_organization_users.await_args.kwargs["organization_id"] == 21
        mock_data_entities_processor.on_external_app_users.assert_awaited_once_with(
            ["colleague@cust.com"], "zd-conn-1"
        )

    async def test_truncated_member_list_only_adds(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_organization_users = AsyncMock(
            return_value=_make_response(success=False, error="500")
        )

        await zendesk_connector._sync_shared_org_members([_user_group("org_21")])

        assert (
            mock_data_entities_processor.on_new_user_groups.await_args.kwargs["replace_members"]
            is False
        )

    def test_deleted_org_does_not_share_tickets(self, zendesk_connector) -> None:
        """The incremental export keeps deleted organizations with shared_tickets set."""
        zendesk_connector._org_id_to_data = {
            "21": {"id": 21, "shared_tickets": True, "deleted_at": "2026-10-01T00:00:00Z"},
            "22": {"id": 22, "shared_tickets": True, "deleted_at": None},
        }

        assert zendesk_connector._org_shares_tickets(21) is False
        assert zendesk_connector._org_shares_tickets(22) is True

    async def test_pages_on_end_time(self, zendesk_connector) -> None:
        """The time-based export has no cursor — the next window starts at end_time."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_organizations = AsyncMock(side_effect=[
            _make_response(data={
                "organizations": [{"id": 21, "name": "Acme"}],
                "end_time": 1767312000,
                "end_of_stream": False,
            }),
            _make_response(data={
                "organizations": [{"id": 22, "name": "Beta"}],
                "end_time": 1767398400,
                "end_of_stream": True,
            }),
        ])

        user_groups, _ = await zendesk_connector._fetch_organizations()

        assert datasource.incremental_organizations.await_count == 2
        assert datasource.incremental_organizations.await_args_list[1].kwargs[
            "start_time"
        ] == 1767312000
        assert [ug.source_user_group_id for ug, _ in user_groups] == ["org_21", "org_22"]

    async def test_stops_on_non_advancing_end_time(self, zendesk_connector) -> None:
        """A repeated end_time would page over the same window forever."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_organizations = AsyncMock(
            return_value=_make_response(data={
                "organizations": [{"id": 21, "name": "Acme"}],
                "end_time": DEFAULT_INCREMENTAL_START_TIME,
                "end_of_stream": False,
            })
        )

        _, complete = await zendesk_connector._fetch_organizations()

        assert datasource.incremental_organizations.await_count == 1
        # A stalled window left organizations unread; partial membership revokes access.
        assert complete is False

    async def test_reaching_end_of_stream_is_complete(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_organizations = AsyncMock(
            return_value=_make_response(data={
                "organizations": [{"id": 21, "name": "Acme"}],
                "end_time": DEFAULT_INCREMENTAL_START_TIME,
                "end_of_stream": True,
            })
        )

        _, complete = await zendesk_connector._fetch_organizations()

        assert complete is True

    async def test_truncated_org_export_still_writes_what_it_has(
        self, zendesk_connector, mock_data_entities_processor, caplog
    ) -> None:
        """Org groups are only added to, never rebuilt, so a short list cannot revoke
        anyone; skipping it would leave the organizations it did read without a group."""
        _ready(zendesk_connector)
        zendesk_connector._fetch_users = AsyncMock(return_value=([], {}, True))
        zendesk_connector._fetch_groups = AsyncMock(return_value=([], [], True))

        async def _orgs():
            zendesk_connector._org_id_to_data["9"] = {"id": 9, "shared_tickets": True}
            return [(_user_group("org_9"), [])], False

        zendesk_connector._fetch_organizations = AsyncMock(side_effect=_orgs)
        zendesk_connector._sync_tickets = AsyncMock(return_value=0)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 1767312000}
        )

        with patch("app.connectors.sources.zendesk.connector.load_connector_filters",
                   new_callable=AsyncMock, return_value=({}, {})), \
                caplog.at_level(logging.ERROR):
            await zendesk_connector.run_sync()

        written_ids = [
            group.source_user_group_id
            for call in mock_data_entities_processor.on_new_user_groups.await_args_list
            for group, _ in call.args[0]
        ]
        assert "org_9" in written_ids
        assert "organization export was truncated" in caplog.text

    async def test_logs_and_stops_on_failure(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_organizations = AsyncMock(
            return_value=_make_response(success=False, error="401 Unauthorized")
        )

        assert await zendesk_connector._fetch_organizations() == ([], False)

    async def test_skips_org_without_id(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_organizations = AsyncMock(
            return_value=_make_response(data={
                "organizations": [{"name": "No ID"}],
                "end_of_stream": True,
            })
        )

        assert await zendesk_connector._fetch_organizations() == ([], True)


# ===========================================================================
# Help Center
# ===========================================================================


class TestHelpCenterSync:
    async def test_sections_become_kb_record_groups(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_sections = AsyncMock(return_value=_make_response(data={
            "sections": [{"id": 31, "name": "Billing & Subscriptions",
                          "description": "Money things",
                          "html_url": "https://acme.zendesk.com/hc/s/31"}],
        }))

        await zendesk_connector._sync_help_center_sections()

        record_groups = mock_data_entities_processor.on_new_record_groups.await_args.args[0]
        record_group, permissions = record_groups[0]
        assert record_group.external_group_id == "section_31"
        assert record_group.group_type == RecordGroupType.KB
        assert permissions[0].entity_type == EntityType.ORG

    async def test_section_without_id_skipped(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_sections = AsyncMock(
            return_value=_make_response(data={"sections": [{"name": "Orphan"}]})
        )

        await zendesk_connector._sync_help_center_sections()

        mock_data_entities_processor.on_new_record_groups.assert_not_awaited()

    async def test_articles_synced_after_sections(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """A record with no record group is unreachable from the App in the graph."""
        datasource = _ready(zendesk_connector)
        datasource.list_sections = AsyncMock(
            return_value=_make_response(data={"sections": [{"id": 31, "name": "S"}]})
        )
        datasource.incremental_articles = AsyncMock(return_value=_make_response(data={
            "articles": [{"id": 55, "title": "How to reset", "section_id": 31,
                          "html_url": "https://acme.zendesk.com/hc/a/55"}],
            "end_of_stream": True,
        }))

        order: list[str] = []
        mock_data_entities_processor.on_new_record_groups.side_effect = (
            lambda *a: order.append("sections")
        )
        mock_data_entities_processor.on_new_records.side_effect = (
            lambda *a: order.append("articles")
        )

        count = await zendesk_connector._sync_help_center_articles()

        assert count == 1
        assert order == ["sections", "articles"]

    async def test_disabled_knowledge_base_still_syncs_articles(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Turning a type off stops it indexing, not syncing — dropping the record
        would strand everything already pointing at it."""
        datasource = _ready(zendesk_connector)
        datasource.list_sections = AsyncMock(
            return_value=_make_response(data={"sections": [{"id": 9, "name": "S"}]})
        )
        datasource.incremental_articles = AsyncMock(return_value=_make_response(data={
            "articles": [{"id": 55, "title": "How to reset", "section_id": 9}],
            "end_of_stream": True,
        }))
        zendesk_connector.indexing_filters = _disabled_filters(
            IndexingFilterKey.KNOWLEDGE_BASE
        )

        count = await zendesk_connector._sync_help_center_articles()

        assert count == 1
        record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestStreamRecord:
    async def test_ticket_description_is_first_block_group(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [
                {"id": 1, "author_id": 9, "html_body": "<p>First</p>", "public": True},
                {"id": 2, "author_id": 9, "body": "Second", "public": True},
            ],
        }))
        zendesk_connector._user_id_to_data = {"9": {"name": "Sarah"}}
        record = MagicMock()
        record.record_type = RecordType.TICKET
        record.external_record_id = "23"
        record.record_name = "Latency"
        record.weburl = "https://acme.zendesk.com/agent/tickets/23"

        payload = await zendesk_connector._process_ticket_blockgroups_for_streaming(record)
        body = payload.decode()

        assert '"name": "Description"' in body
        assert "Comment by Sarah" in body

    async def test_streaming_does_not_create_a_second_attachment_record(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """The sync path owns attachment records; streaming only links existing ones."""
        datasource = _ready(zendesk_connector)
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [{"id": 1, "author_id": 9, "body": "see file", "public": True,
                          "attachments": [{
                              "id": 88, "file_name": "a.txt",
                              "content_url": "https://acme.zendesk.com/attachments/88",
                          }]}],
        }))
        datasource.show_ticket = AsyncMock(return_value=_make_response(data={
            "ticket": {"id": 23, "group_id": None, "requester_id": 9},
        }))
        zendesk_connector._user_id_to_data = {"9": {"email": "req@acme.com"}}
        record = TestAttachmentChildRecords._parent()

        await zendesk_connector._process_ticket_blockgroups_for_streaming(record)

        mock_data_entities_processor.on_new_records.assert_not_awaited()

    async def test_internal_notes_are_not_indexed(self, zendesk_connector) -> None:
        """The record carries a requester grant, so an internal note here leaks
        agent-only text to the customer who opened the ticket."""
        datasource = _ready(zendesk_connector)
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [
                {"id": 1, "author_id": 9, "body": "Customer visible", "public": True},
                {"id": 2, "author_id": 9, "body": "Refund risk, escalate", "public": False},
            ],
        }))
        record = MagicMock()
        record.record_type = RecordType.TICKET
        record.external_record_id = "23"
        record.record_name = "Latency"
        record.weburl = None

        body = (
            await zendesk_connector._process_ticket_blockgroups_for_streaming(record)
        ).decode()

        assert "Customer visible" in body
        assert "Refund risk, escalate" not in body

    async def test_comment_without_public_flag_is_not_indexed(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [
                {"id": 1, "body": "No visibility flag"},
                {"id": 2, "body": "Private note", "public": False},
                {"id": 3, "body": "Public reply", "public": True},
            ],
        }))
        record = MagicMock()
        record.record_type = RecordType.TICKET
        record.external_record_id = "23"
        record.record_name = "Latency"
        record.weburl = None

        body = (await zendesk_connector._process_ticket_blockgroups_for_streaming(record)).decode()

        assert "Public reply" in body
        assert "No visibility flag" not in body
        assert "Private note" not in body

    async def test_ticket_without_comments_gets_placeholder_block(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_comments = AsyncMock(
            return_value=_make_response(data={"comments": []})
        )
        record = MagicMock()
        record.record_type = RecordType.TICKET
        record.external_record_id = "23"
        record.record_name = "Empty ticket"
        record.weburl = None

        body = (
            await zendesk_connector._process_ticket_blockgroups_for_streaming(record)
        ).decode()

        assert "Empty ticket" in body

    async def test_unsupported_record_type_raises(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        record = MagicMock()
        record.record_type = RecordType.MAIL

        with pytest.raises(ValueError, match="Unsupported Zendesk record type"):
            await zendesk_connector.stream_record(record)

    @staticmethod
    def _download_via(status, body, seen):
        real_client = httpx.AsyncClient

        def handler(request):
            seen.append(request)
            return httpx.Response(status, content=body)

        def factory(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        return patch("app.connectors.sources.zendesk.connector.guarded_async_client", side_effect=factory)

    async def _download(self, zendesk_connector, url, status=200, body=b"filebytes"):
        datasource = _ready(zendesk_connector)
        _make_ticket_attachment_public(datasource)
        datasource.http = MagicMock()
        datasource.http.headers = {"Authorization": "Bearer secret"}
        datasource.http.execute = AsyncMock()
        _attachment_lookup(datasource, url)
        record = MagicMock()
        record.external_record_id = "ticket_1_comment_2_attachment_9"
        seen = []
        with self._download_via(status, body, seen):
            chunks = await zendesk_connector._process_file_for_streaming(record)
            data = b"".join([chunk async for chunk in chunks])
        return data, seen, datasource

    async def test_tenant_download_streams_with_the_token(self, zendesk_connector) -> None:
        data, seen, _ = await self._download(
            zendesk_connector, "https://acme.zendesk.com/attachments/9"
        )
        assert data == b"filebytes"
        assert seen[0].headers["Authorization"] == "Bearer secret"

    async def test_cdn_download_never_carries_the_token(self, zendesk_connector) -> None:
        """Regression: headers={} did not withhold the credential — HTTPClient merges
        its own — so the token reached the shared CDN."""
        data, seen, datasource = await self._download(
            zendesk_connector, "https://p1.zdusercontent.com/attachment/9"
        )
        assert data == b"filebytes"
        assert "Authorization" not in seen[0].headers
        datasource.http.execute.assert_not_awaited()

    @pytest.mark.parametrize("status,expected", [(404, 404), (401, 409), (503, 502)])
    async def test_file_download_maps_source_status(self, zendesk_connector, status, expected) -> None:
        with pytest.raises(HTTPException) as exc:
            await self._download(
                zendesk_connector, "https://acme.zendesk.com/attachments/9", status=status
            )
        assert exc.value.status_code == expected

    async def test_placeholder_is_refused(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        zendesk_connector._process_ticket_blockgroups_for_streaming = AsyncMock()
        record = MagicMock()
        record.record_type = RecordType.TICKET
        record.is_placeholder = True
        with pytest.raises(HTTPException) as exc:
            await zendesk_connector.stream_record(record)
        assert exc.value.status_code == 404
        zendesk_connector._process_ticket_blockgroups_for_streaming.assert_not_awaited()

    async def test_auth_failure_while_streaming_asks_to_reconnect(self, zendesk_connector) -> None:
        """A 401 would log the PipesHub user out; the frontend renders 409 as 'reconnect'."""
        _ready(zendesk_connector)
        zendesk_connector._process_ticket_blockgroups_for_streaming = AsyncMock(
            side_effect=ZendeskAuthError("expired")
        )
        record = MagicMock()
        record.record_type = RecordType.TICKET
        with pytest.raises(HTTPException) as exc:
            await zendesk_connector.stream_record(record)
        assert exc.value.status_code == 409
        assert "Reconnect" in exc.value.detail


# ===========================================================================
# Attachment child records
# ===========================================================================


PARENT_GRANT = Permission(
    email="req@acme.com", type=PermissionType.READ, entity_type=EntityType.USER
)


class TestAttachmentChildRecords:
    @staticmethod
    def _parent():
        return TicketRecord(
            id="rec-1",
            org_id="org-zd-1",
            record_name="Latency",
            record_type=RecordType.TICKET,
            external_record_id="23",
            external_record_group_id="group_7",
            record_group_type=RecordGroupType.PROJECT,
            version=0,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.ZENDESK,
            connector_id="zd-conn-1",
            mime_type=MimeTypes.BLOCKS.value,
        )

    async def test_builds_child_record_and_publishes_file(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "trace.LOG", "content_type": "text/plain",
            "size": 120, "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        children = await zendesk_connector._build_attachment_child_records(
            comment, self._parent(), []
        )

        assert len(children) == 1
        assert children[0].child_name == "trace.LOG"
        file_record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        assert file_record.extension == "log"
        assert file_record.external_record_group_id == "group_7"
        assert file_record.parent_external_record_id == "23"

    async def test_attachment_carries_the_parents_grants(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """The record group holds only the group grant; the requester and shared-org
        grants live on the ticket, so inheritance alone locks an end user out."""
        parent = self._parent()
        parent_permissions = [
            Permission(external_id="group_7", type=PermissionType.READ, entity_type=EntityType.GROUP),
            Permission(email="req@acme.com", type=PermissionType.READ, entity_type=EntityType.USER),
        ]
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "a.txt",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        await zendesk_connector._build_attachment_child_records(
            comment, parent, parent_permissions
        )

        record, permissions = (
            mock_data_entities_processor.on_new_records.await_args.args[0][0]
        )
        assert permissions == parent_permissions
        assert record.inherit_permissions is True
        assert record.external_record_group_id == "group_7"

    async def test_pasted_screenshot_is_not_also_a_record(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """It is already base64 in the comment body; a record would index it twice."""
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "screenshot.png", "inline": True,
            "content_type": "image/png",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        children = await zendesk_connector._build_attachment_child_records(
            comment, self._parent(), []
        )

        assert children == []
        mock_data_entities_processor.on_new_records.assert_not_awaited()

    async def test_real_attachment_alongside_a_screenshot_survives(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        comment = {"id": 5, "public": True, "attachments": [
            {"id": 88, "file_name": "screenshot.png", "inline": True,
             "content_type": "image/png",
             "content_url": "https://acme.zendesk.com/attachments/88"},
            {"id": 89, "file_name": "server.log", "inline": False,
             "content_type": "text/plain",
             "content_url": "https://acme.zendesk.com/attachments/89"},
        ]}

        children = await zendesk_connector._build_attachment_child_records(
            comment, self._parent(), []
        )

        assert [child.child_name for child in children] == ["server.log"]

    async def test_internal_note_attachments_are_skipped(self, zendesk_connector) -> None:
        comment = {"id": 5, "public": False, "attachments": [{
            "id": 88, "file_name": "internal.pdf",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        assert await zendesk_connector._build_attachment_child_records(
            comment, self._parent(), []
        ) == []

    async def test_skips_attachment_without_content_url(self, zendesk_connector) -> None:
        comment = {"id": 5, "attachments": [{"id": 88, "file_name": "x.txt"}]}
        assert await zendesk_connector._build_attachment_child_records(
            comment, self._parent(), []
        ) == []

    @staticmethod
    def _existing(mock_tx_store):
        existing = MagicMock()
        existing.id = "rec-att"
        existing.version = 4
        existing.external_record_group_id = "group_7"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        return existing

    @staticmethod
    def _comment():
        return {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "a.txt",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

    async def test_existing_attachment_is_not_republished_on_incremental(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        self._existing(mock_tx_store)
        zendesk_connector._rebuild_ticket_edges = False

        children = await zendesk_connector._build_attachment_child_records(
            self._comment(), self._parent(), []
        )

        assert children[0].child_id == "rec-att"
        mock_data_entities_processor.on_new_records.assert_not_awaited()

    async def test_revision_changes_when_the_attachment_changes_group(self, zendesk_connector, mock_data_entities_processor) -> None:
        """The processor only rewrites a stored record on a revision change."""
        revisions = []
        for group in ("group_7", "group_9"):
            parent = self._parent()
            parent.external_record_group_id = group
            await zendesk_connector._build_attachment_child_records(
                self._comment(), parent, []
            )
            record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
            revisions.append(record.external_revision_id)

        assert revisions[0] != revisions[1]

    async def test_sync_replaces_grants_of_existing_attachment(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """on_new_records only adds edges: without a replace, a ticket moved to
        another group leaves the old group able to read its attachment."""
        self._existing(mock_tx_store)
        zendesk_connector._rebuild_ticket_edges = False

        await zendesk_connector._build_attachment_child_records(
            self._comment(), self._parent(), [PARENT_GRANT], refresh_permissions=True
        )

        mock_data_entities_processor.on_updated_record_permissions.assert_awaited_once()
        file_record, permissions = (
            mock_data_entities_processor.on_updated_record_permissions.await_args.args
        )
        assert file_record.id == "rec-att"
        assert permissions == [PARENT_GRANT]

    async def test_a_rebuild_replaces_grants_of_existing_attachment_in_its_upsert(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """A run with no sync point need not be a full sync, so the resent attachment's old grants are replaced in
        the upsert that re-links it, not added to."""
        self._existing(mock_tx_store)
        zendesk_connector._rebuild_ticket_edges = True

        await zendesk_connector._build_attachment_child_records(
            self._comment(), self._parent(), [PARENT_GRANT], refresh_permissions=True
        )

        (record, permissions), = mock_data_entities_processor.on_new_records.await_args.args[0]
        assert record.id == "rec-att" and record.rewrite_permissions
        assert permissions == [PARENT_GRANT]
        mock_data_entities_processor.on_updated_record_permissions.assert_awaited_once()

    async def test_streaming_leaves_existing_attachment_grants_alone(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        self._existing(mock_tx_store)
        zendesk_connector._rebuild_ticket_edges = False

        await zendesk_connector._build_attachment_child_records(
            self._comment(), self._parent(), []
        )

        mock_data_entities_processor.on_updated_record_permissions.assert_not_awaited()

    async def test_existing_attachment_reemitted_on_full_sync(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """Regression: publishing only new attachments left existing ones orphaned."""
        self._existing(mock_tx_store)
        zendesk_connector._rebuild_ticket_edges = True

        await zendesk_connector._build_attachment_child_records(
            self._comment(), self._parent(), [PARENT_GRANT]
        )

        published = mock_data_entities_processor.on_new_records.await_args.args[0]
        record, permissions = published[0]
        assert record.id == "rec-att"
        assert record.version == 4
        assert permissions == [PARENT_GRANT]

    async def test_disabled_attachments_still_create_the_record(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        zendesk_connector.indexing_filters = _disabled_filters(
            IndexingFilterKey.ATTACHMENTS
        )
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "a.txt",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        children = await zendesk_connector._build_attachment_child_records(
            comment, self._parent(), []
        )

        assert [child.child_name for child in children] == ["a.txt"]
        record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestGetFilterOptions:
    async def test_lists_groups(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Technical Support"},
                       {"id": 8, "name": "Billing"}],
        }))

        result = await zendesk_connector.get_filter_options(
            SyncFilterKey.GROUP_IDS.value
        )

        assert result.success is True
        assert [o.label for o in result.options] == [
            "Technical Support", "Billing", "Unassigned (tickets with no group)",
        ]
        assert result.options[-1].id == UNASSIGNED_GROUP_ID

    async def test_search_narrows_options(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Technical Support"},
                       {"id": 8, "name": "Billing"}],
        }))

        result = await zendesk_connector.get_filter_options(
            SyncFilterKey.GROUP_IDS.value, search="bill"
        )

        assert [o.id for o in result.options] == ["8"]

    async def test_pagination_reports_has_more(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": i, "name": f"G{i}"} for i in range(1, 4)],
        }))

        result = await zendesk_connector.get_filter_options(
            SyncFilterKey.GROUP_IDS.value, page=1, limit=2
        )

        assert len(result.options) == 2
        assert result.has_more is True

    async def test_group_without_name_skipped(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(
            return_value=_make_response(data={"groups": [{"id": 7}]})
        )

        result = await zendesk_connector.get_filter_options(
            SyncFilterKey.GROUP_IDS.value
        )

        assert [o.id for o in result.options] == [UNASSIGNED_GROUP_ID]

    async def test_searching_for_unassigned_finds_it(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Technical Support"}],
        }))

        result = await zendesk_connector.get_filter_options(
            SyncFilterKey.GROUP_IDS.value, search="unassig"
        )

        assert [o.id for o in result.options] == [UNASSIGNED_GROUP_ID]

    @pytest.mark.parametrize("selected, kept", [
        (["7"], False),
        (["7", UNASSIGNED_GROUP_ID], True),
    ])
    def test_an_in_filter_keeps_ungrouped_tickets_only_when_unassigned_is_chosen(
        self, zendesk_connector, selected, kept
    ) -> None:
        group_filter = MagicMock()
        group_filter.get_value.return_value = selected
        group_filter.get_operator.return_value = "in"
        zendesk_connector.sync_filters = MagicMock()
        zendesk_connector.sync_filters.get.side_effect = (
            lambda key: group_filter if key == SyncFilterKey.GROUP_IDS else None
        )

        assert zendesk_connector._is_ticket_in_scope({"id": 1, "group_id": None}) is kept

    async def test_unknown_filter_key_returns_no_options(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        result = await zendesk_connector.get_filter_options("not_a_filter")
        assert result.options == []


# ===========================================================================
# Connection test, lifecycle, stubs
# ===========================================================================


class TestConnectionAndLifecycle:
    def _token_info(self, connector, response) -> None:
        _ready(connector)
        connector._show_current_token = AsyncMock(return_value=response)

    async def test_connection_ok(self, zendesk_connector) -> None:
        self._token_info(zendesk_connector, _make_response(
            data={"token": {"scopes": ["read"]}}, status_code=200,
        ))
        assert await zendesk_connector.test_connection_and_access() is True

    async def test_connection_names_the_missing_scope(self, zendesk_connector) -> None:
        self._token_info(zendesk_connector, _make_response(
            data={"token": {"scopes": ["tickets:write"]}}, status_code=200,
        ))
        with pytest.raises(ConnectorInitError, match="missing the required scope.*read"):
            await zendesk_connector.test_connection_and_access()

    async def test_connection_token_without_read_scope(self, zendesk_connector) -> None:
        """Zendesk 403s token introspection itself when "read" is missing (seen live)."""
        self._token_info(zendesk_connector, _make_response(
            success=False, status_code=403,
            error='{"error":"Forbidden","description":"You are missing the following '
                  'required scopes: read"}',
        ))
        with pytest.raises(
            ConnectorInitError,
            match=r"^Zendesk: You are missing the following required scopes: read\. Re-authorize",
        ):
            await zendesk_connector.test_connection_and_access()

    async def test_connection_unknown_subdomain(self, zendesk_connector) -> None:
        self._token_info(zendesk_connector, _make_response(
            success=False, error="Not Found", status_code=404,
        ))
        with pytest.raises(ConnectorInitError, match="No Zendesk account found at acme"):
            await zendesk_connector.test_connection_and_access()

    async def test_connection_rejected_credentials(self, zendesk_connector) -> None:
        self._token_info(zendesk_connector, _make_response(
            success=False, error="invalid_token", status_code=401,
        ))
        zendesk_connector._refresh_after_unauthorized = AsyncMock(return_value=False)
        with pytest.raises(ConnectorInitError, match="Re-authorize"):
            await zendesk_connector.test_connection_and_access()

    async def test_connection_unreachable(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        zendesk_connector._show_current_token = AsyncMock(
            side_effect=httpx.ConnectError("dns failure")
        )
        with pytest.raises(ConnectorInitError, match="Could not reach acme.zendesk.com"):
            await zendesk_connector.test_connection_and_access()

    async def test_cleanup_closes_client(self, zendesk_connector) -> None:
        inner = MagicMock()
        inner.close = AsyncMock()
        client = MagicMock()
        client.get_client.return_value = inner
        zendesk_connector.external_client = client

        await zendesk_connector.cleanup()

        inner.close.assert_awaited_once()

    async def test_cleanup_noop_without_client(self, zendesk_connector) -> None:
        zendesk_connector.external_client = None
        await zendesk_connector.cleanup()

    async def test_cleanup_tolerates_client_without_close(self, zendesk_connector) -> None:
        client = MagicMock()
        client.get_client.return_value = object()
        zendesk_connector.external_client = client
        await zendesk_connector.cleanup()

    async def test_signed_url_is_empty(self, zendesk_connector) -> None:
        assert await zendesk_connector.get_signed_url(MagicMock()) is None

    async def test_webhook_notification_is_noop(self, zendesk_connector) -> None:
        assert await zendesk_connector.handle_webhook_notification({"a": 1}) is None

    async def test_create_connector_takes_the_processor_from_the_factory(
        self, mock_logger, mock_data_store_provider, mock_config_service,
        mock_data_entities_processor
    ) -> None:
        """The factory builds and passes the processor; building a second one broke
        connector creation after the registry change."""
        with patch("app.connectors.sources.zendesk.connector.ZendeskApp"):
            connector = await ZendeskConnector.create_connector(
                logger=mock_logger,
                data_store_provider=mock_data_store_provider,
                config_service=mock_config_service,
                connector_id="zd-conn-9",
                scope="team",
                created_by="user-1",
                data_entities_processor=mock_data_entities_processor,
            )

        assert isinstance(connector, ZendeskConnector)
        assert connector.connector_id == "zd-conn-9"
        assert connector.data_entities_processor is mock_data_entities_processor


# ===========================================================================
# Date filters
# ===========================================================================


class TestDateFilters:
    @staticmethod
    def _range_filter(value):
        f = MagicMock()
        f.get_value.return_value = value
        return f

    def test_allows_all_without_filters(self, zendesk_connector) -> None:
        zendesk_connector.sync_filters = None
        assert zendesk_connector._is_allowed_by_date_filters(1, 2) is True

    def test_created_outside_range_rejected(self, zendesk_connector) -> None:
        zendesk_connector.sync_filters = {
            SyncFilterKey.CREATED: self._range_filter((100, 200)),
        }
        assert zendesk_connector._is_allowed_by_date_filters(50, None) is False

    def test_modified_outside_range_rejected(self, zendesk_connector) -> None:
        zendesk_connector.sync_filters = {
            SyncFilterKey.MODIFIED: self._range_filter((100, 200)),
        }
        assert zendesk_connector._is_allowed_by_date_filters(None, 500) is False

    def test_non_tuple_filter_value_ignored(self, zendesk_connector) -> None:
        zendesk_connector.sync_filters = {
            SyncFilterKey.CREATED: self._range_filter("not-a-range"),
        }
        assert zendesk_connector._is_allowed_by_date_filters(1, 1) is True

    def test_missing_timestamp_passes_range_check(self, zendesk_connector) -> None:
        assert zendesk_connector._timestamp_in_range(None, (100, 200)) is True

    def test_open_ended_range(self, zendesk_connector) -> None:
        assert zendesk_connector._timestamp_in_range(500, (None, None)) is True

    def test_above_upper_bound_rejected(self, zendesk_connector) -> None:
        assert zendesk_connector._timestamp_in_range(500, (None, 200)) is False


# ===========================================================================
# URL helpers and block-group wiring
# ===========================================================================


class TestUrlHelpersAndBlockGroups:
    def test_ticket_url_uses_subdomain(self, zendesk_connector) -> None:
        client = MagicMock()
        client.get_subdomain.return_value = "acme"
        zendesk_connector.external_client = client
        assert zendesk_connector._ticket_web_url(23) == (
            "https://acme.zendesk.com/agent/tickets/23"
        )

    def test_group_url_uses_subdomain(self, zendesk_connector) -> None:
        client = MagicMock()
        client.get_subdomain.return_value = "acme"
        zendesk_connector.external_client = client
        assert zendesk_connector._agent_group_url("7") == (
            "https://acme.zendesk.com/admin/people/team/groups/7"
        )

    def test_urls_none_without_client(self, zendesk_connector) -> None:
        zendesk_connector.external_client = None
        assert zendesk_connector._ticket_web_url(23) is None
        assert zendesk_connector._agent_group_url("7") is None

    def test_subdomain_none_when_client_raises(self, zendesk_connector) -> None:
        client = MagicMock()
        client.get_subdomain.side_effect = Exception("no config")
        zendesk_connector.external_client = client
        assert zendesk_connector._subdomain() is None

    def test_children_wired_from_parent_index(self, zendesk_connector) -> None:
        parent = BlockGroup(id="a", index=0, name="Description",
                            type=GroupType.TEXT_SECTION, parent_index=None)
        child = BlockGroup(id="b", index=1, name="Comment",
                           type=GroupType.TEXT_SECTION, parent_index=0)

        zendesk_connector._populate_block_group_children([parent, child])

        assert parent.children is not None
        assert child.children is None


# ===========================================================================
# Article streaming and sync-point start time
# ===========================================================================


class TestArticleStreaming:
    @staticmethod
    def _record():
        record = MagicMock()
        record.record_type = RecordType.WEBPAGE
        record.external_record_id = "article_55"
        record.record_name = "How to reset"
        record.weburl = "https://acme.zendesk.com/hc/a/55"
        return record

    @staticmethod
    def _no_attachments(datasource) -> None:
        datasource.list_article_attachments = AsyncMock(
            return_value=_make_response(data={"article_attachments": []})
        )

    async def test_converts_html_body_to_markdown(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        self._no_attachments(datasource)
        datasource.show_article = AsyncMock(return_value=_make_response(data={
            "article": {"id": 55, "title": "How to reset", "body": "<h1>Steps</h1><p>Click it</p>"},
        }))

        body = (
            await zendesk_connector._process_article_blockgroups_for_streaming(self._record())
        ).decode()

        assert "Steps" in body
        assert "<h1>" not in body

    async def test_strips_article_prefix_from_external_id(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        self._no_attachments(datasource)
        datasource.show_article = AsyncMock(
            return_value=_make_response(data={"article": {"id": 55, "title": "T", "body": ""}})
        )

        await zendesk_connector._process_article_blockgroups_for_streaming(self._record())

        assert datasource.show_article.await_args.kwargs["article_id"] == 55

    async def test_raises_when_article_fetch_fails(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.show_article = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="Not found")
        )

        with pytest.raises(Exception, match="Failed to fetch Zendesk article"):
            await zendesk_connector._process_article_blockgroups_for_streaming(self._record())

    async def test_raises_when_the_article_comments_cannot_all_be_read(self, zendesk_connector) -> None:
        """A failed comment list must not stream the body alone as if the article had no comments."""
        datasource = _ready(zendesk_connector)
        self._no_attachments(datasource)
        datasource.show_article = AsyncMock(return_value=_make_response(data={
            "article": {"id": 55, "title": "T", "body": "<p>Body</p>"}}))
        walk = zendesk_connector._fetch_paginated_list_checked

        async def checked(api_method, key, **kwargs):
            return ([], False) if key == "comments" else await walk(api_method, key, **kwargs)

        zendesk_connector._fetch_paginated_list_checked = checked

        with pytest.raises(RuntimeError, match="every comment for Zendesk article 55"):
            await zendesk_connector._process_article_blockgroups_for_streaming(self._record())

    async def test_stream_record_dispatches_webpage(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        zendesk_connector._process_article_blockgroups_for_streaming = AsyncMock(
            return_value=b"{}"
        )

        response = await zendesk_connector.stream_record(self._record())

        assert response.media_type == MimeTypes.BLOCKS.value

    async def test_stream_record_serves_file_with_its_own_mime_type(
        self, zendesk_connector
    ) -> None:
        """Labelling attachment bytes as a BlocksContainer makes every download an
        unopenable JSON blob."""
        _ready(zendesk_connector)
        record = MagicMock()
        record.record_type = RecordType.FILE
        record.record_name = "trace.log"
        record.mime_type = "text/plain"
        record.external_record_id = "att-9"
        zendesk_connector._process_file_for_streaming = AsyncMock(return_value=b"bytes")

        response = await zendesk_connector.stream_record(record)

        assert response.media_type == "text/plain"


class TestArticleAttachments:
    @staticmethod
    def _parent():
        return WebpageRecord(
            id="rec-a1",
            org_id="org-zd-1",
            record_name="How to reset",
            record_type=RecordType.WEBPAGE,
            external_record_id="article_55",
            external_record_group_id="section_9",
            record_group_type=RecordGroupType.KB,
            version=0,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.ZENDESK,
            connector_id="zd-conn-1",
            mime_type=MimeTypes.BLOCKS.value,
            weburl="https://acme.zendesk.com/hc/a/55",
        )

    @staticmethod
    def _attachments(datasource, attachments) -> None:
        datasource.list_article_attachments = AsyncMock(
            return_value=_make_response(data={"article_attachments": attachments})
        )

    async def test_non_inline_attachment_becomes_a_file_record(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        self._attachments(datasource, [{
            "id": 77, "file_name": "spec.PDF", "content_type": "application/pdf",
            "size": 4096, "inline": False,
            "content_url": "https://acme.zendesk.com/hc/article_attachments/77",
        }])

        children = await zendesk_connector._build_article_attachment_child_records(
            "55", self._parent(), []
        )

        assert [child.child_name for child in children] == ["spec.PDF"]
        file_record, permissions = (
            mock_data_entities_processor.on_new_records.await_args.args[0][0]
        )
        assert file_record.external_record_id == "article_55_attachment_77"
        assert file_record.parent_external_record_id == "article_55"
        # Without this the processor writes PARENT_CHILD instead of ATTACHMENT.
        assert file_record.parent_record_type == RecordType.WEBPAGE
        assert file_record.external_record_group_id == "section_9"
        assert file_record.record_group_type == RecordGroupType.KB
        assert file_record.extension == "pdf"
        assert file_record.size_in_bytes == 4096
        # Inherits the section record group's org-wide grant; no explicit copy.
        assert permissions == []
        assert file_record.inherit_permissions is True

    async def test_inline_image_is_left_to_the_body(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """_inline_images_as_base64 already embeds these; a record would index twice."""
        datasource = _ready(zendesk_connector)
        self._attachments(datasource, [{
            "id": 78, "file_name": "diagram.png", "inline": True,
            "content_type": "image/png",
            "content_url": "https://acme.zendesk.com/hc/article_attachments/78",
        }])

        children = await zendesk_connector._build_article_attachment_child_records(
            "55", self._parent(), []
        )

        assert children == []
        mock_data_entities_processor.on_new_records.assert_not_awaited()

    async def test_inline_non_image_still_becomes_a_record(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """A PDF linked from the body is referenced, not embedded — nothing else would
        carry it."""
        datasource = _ready(zendesk_connector)
        self._attachments(datasource, [{
            "id": 79, "file_name": "terms.pdf", "inline": True,
            "content_type": "application/pdf",
            "content_url": "https://acme.zendesk.com/hc/article_attachments/79",
        }])

        children = await zendesk_connector._build_article_attachment_child_records(
            "55", self._parent(), []
        )

        assert [child.child_name for child in children] == ["terms.pdf"]

    async def test_attachments_reach_the_block_group(self, zendesk_connector, mock_tx_store) -> None:
        datasource = _ready(zendesk_connector)
        datasource.show_article = AsyncMock(return_value=_make_response(data={
            "article": {"id": 55, "title": "How to reset", "body": "<p>hi</p>"},
        }))
        self._attachments(datasource, [{
            "id": 77, "file_name": "spec.pdf", "inline": False,
            "content_url": "https://acme.zendesk.com/hc/article_attachments/77",
        }])
        # The sync made the record; the download only links it.
        stored = MagicMock()
        stored.id = "rec-77"
        stored.version = 0
        stored.external_record_group_id = "section_9"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)

        body = (
            await zendesk_connector._process_article_blockgroups_for_streaming(self._parent())
        ).decode()

        assert "spec.pdf" in body

    async def test_attachments_follow_the_attachment_filter_not_the_article_one(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        self._attachments(datasource, [{
            "id": 77, "file_name": "spec.pdf", "inline": False,
            "content_type": "application/pdf",
            "content_url": "https://acme.zendesk.com/hc/article_attachments/77",
        }])
        zendesk_connector.indexing_filters = _disabled_filters(
            IndexingFilterKey.ATTACHMENTS
        )

        children = await zendesk_connector._build_article_attachment_child_records(
            "55", self._parent(), []
        )

        assert [child.child_name for child in children] == ["spec.pdf"]
        record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


    async def test_download_resolves_through_the_article_endpoint(self, zendesk_connector) -> None:
        """/attachments/{id}.json is the ticket endpoint and 404s for article ids."""
        datasource = _ready(zendesk_connector)
        datasource.show_article_attachment = AsyncMock(
            return_value=_make_response(data={
                "article_attachment": {
                    "content_url": "https://acme.zendesk.com/hc/article_attachments/77",
                },
            })
        )
        record = MagicMock()
        record.external_record_id = "article_55_attachment_77"

        url = await zendesk_connector._resolve_attachment_url(record)

        assert url == "https://acme.zendesk.com/hc/article_attachments/77"
        assert datasource.show_article_attachment.await_args.kwargs["attachment_id"] == 77

    async def test_ticket_download_still_uses_the_ticket_endpoint(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        _attachment_lookup(datasource, "https://acme.zendesk.com/attachments/9")
        record = MagicMock()
        record.external_record_id = "ticket_1_comment_2_attachment_9"

        url = await zendesk_connector._resolve_attachment_url(record)

        assert url == "https://acme.zendesk.com/attachments/9"
        assert datasource.show_attachment.await_args.kwargs["attachment_id"] == 9


class TestAttachmentsCreatedAtSyncTime:
    """Attachments are records in their own right; waiting for the parent to be
    streamed leaves them missing whenever indexing never runs."""

    async def test_ticket_attachments_published_during_sync(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(
            return_value=_make_response(data={
                "tickets": [{"id": 7, "subject": "a", "group_id": 7, "status": "open"}],
                "end_of_stream": True,
            })
        )
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [{"id": 5, "public": True, "attachments": [{
                "id": 88, "file_name": "trace.log",
                "content_url": "https://acme.zendesk.com/attachments/88",
            }]}],
        }))
        _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        published = [
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        ]
        assert "ticket_7_comment_5_attachment_88" in published

    async def test_internal_note_attachments_stay_out_of_the_sync(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(
            return_value=_make_response(data={
                "tickets": [{"id": 7, "subject": "a", "group_id": 7, "status": "open"}],
                "end_of_stream": True,
            })
        )
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [{"id": 5, "public": False, "attachments": [{
                "id": 88, "file_name": "internal.log",
                "content_url": "https://acme.zendesk.com/attachments/88",
            }]}],
        }))
        _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        published = [
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        ]
        assert published == ["7"]

    async def test_article_attachments_published_during_sync(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_sections = AsyncMock(return_value=_make_response(data={
            "sections": [{"id": 9, "name": "Billing"}],
        }))
        datasource.incremental_articles = AsyncMock(return_value=_make_response(data={
            "articles": [{"id": 55, "title": "How to reset", "section_id": 9}],
            "end_of_stream": True,
        }))
        datasource.list_article_attachments = AsyncMock(return_value=_make_response(data={
            "article_attachments": [{
                "id": 77, "file_name": "spec.pdf", "inline": False,
                "content_url": "https://acme.zendesk.com/hc/article_attachments/77",
            }],
        }))

        await zendesk_connector._sync_help_center_articles()

        published = [
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        ]
        assert published == ["article_55", "article_55_attachment_77"]

    async def test_disabled_attachments_still_sync_them(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(
            return_value=_make_response(data={
                "tickets": [{"id": 7, "subject": "a", "group_id": 7, "status": "open"}],
                "end_of_stream": True,
            })
        )
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [{"id": 5, "public": True, "attachments": [{
                "id": 88, "file_name": "trace.log",
                "content_url": "https://acme.zendesk.com/attachments/88",
            }]}],
        }))
        zendesk_connector.indexing_filters = _disabled_filters(
            IndexingFilterKey.ATTACHMENTS
        )

        await zendesk_connector._sync_tickets()

        statuses = {
            record.external_record_id: record.indexing_status
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        }
        assert statuses["ticket_7_comment_5_attachment_88"] == (
            ProgressStatus.AUTO_INDEX_OFF.value
        )
        assert statuses["7"] != ProgressStatus.AUTO_INDEX_OFF.value


class TestArticleSyncPoint:
    @staticmethod
    def _one_article(zendesk_connector, *, end_time=None, success=True):
        datasource = _ready(zendesk_connector)
        datasource.list_sections = AsyncMock(
            return_value=_make_response(data={"sections": [{"id": 9, "name": "S"}]})
        )
        payload = {
            "articles": [{"id": 55, "title": "How to reset", "section_id": 9}],
            "end_of_stream": True,
        }
        if end_time is not None:
            payload["end_time"] = end_time
        datasource.incremental_articles = AsyncMock(
            return_value=_make_response(success=success, data=payload if success else None)
        )
        return datasource

    async def test_resumes_from_the_article_checkpoint(self, zendesk_connector) -> None:
        datasource = self._one_article(zendesk_connector)
        _stateful_sync_points(
            zendesk_connector,
            {ARTICLES_SYNC_POINT_KEY: {"lastEndTime": 1700000000, "articleModel": ARTICLE_CONTENT_MODEL}},
        )

        await zendesk_connector._sync_help_center_articles()

        assert datasource.incremental_articles.await_args.kwargs["start_time"] == 1700000000

    async def test_articles_an_older_model_indexed_are_read_again_once(self, zendesk_connector) -> None:
        """Their comment headings were stored naming staff by name; an unchanged article is not in an incremental read."""
        datasource = self._one_article(zendesk_connector, end_time=1700000500)
        states = _stateful_sync_points(
            zendesk_connector, {ARTICLES_SYNC_POINT_KEY: {"lastEndTime": 1700000000}},
        )

        await zendesk_connector._sync_help_center_articles()

        assert datasource.incremental_articles.await_args.kwargs["start_time"] == DEFAULT_INCREMENTAL_START_TIME
        assert states[ARTICLES_SYNC_POINT_KEY]["articleModel"] == ARTICLE_CONTENT_MODEL

    async def test_an_article_model_re_read_whose_date_filter_removal_failed_stays_owed(
        self, zendesk_connector
    ) -> None:
        self._one_article(zendesk_connector, end_time=1700000500)
        states = _stateful_sync_points(
            zendesk_connector, {ARTICLES_SYNC_POINT_KEY: {"lastEndTime": 1700000000}},
        )
        zendesk_connector._remove_records_outside_date_filters = AsyncMock(return_value=None)

        await zendesk_connector._sync_help_center_articles()

        assert states[ARTICLES_SYNC_POINT_KEY]["lastEndTime"] == 1700000000
        assert "articleModel" not in states[ARTICLES_SYNC_POINT_KEY]
        assert zendesk_connector.full_sync_coverage().complete is False

    async def test_an_article_indexed_by_an_older_model_is_queued_again(
        self, zendesk_connector, mock_tx_store
    ) -> None:
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        article = {"id": 9, "title": "Unchanged", "body": "<p>body</p>", "updated_at": "2026-01-02T00:00:00Z"}
        stored = MagicMock()
        stored.id, stored.version, stored.source_updated_at = "rec-2", 2, 1767312000000
        stored.indexing_status = ProgressStatus.COMPLETED.value
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)

        record, _ = await zendesk_connector._article_to_record(article, include_unchanged=True)
        indexed = record.model_copy(update={
            "external_revision_id": ZendeskConnector._content_revision("<p>body</p>"),
            "indexing_status": ProgressStatus.COMPLETED.value,
        })
        saved = DataSourceEntitiesProcessor._saved_indexing(record, indexed, reindex_restored=False)

        assert (saved.keeps, saved.status) == (False, ProgressStatus.NOT_STARTED.value)

    async def test_articles_use_their_own_key_not_the_ticket_one(self, zendesk_connector) -> None:
        self._one_article(zendesk_connector, end_time=1700000500)
        _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_help_center_articles()

        key, payload = next(
            call.args
            for call in zendesk_connector.records_sync_point.update_sync_point.await_args_list
            if call.args[0] == ARTICLES_SYNC_POINT_KEY
            and call.args[1].get("lastEndTime") is not None
        )
        assert key == ARTICLES_SYNC_POINT_KEY
        assert payload["lastEndTime"] == 1700000500

    async def test_failed_article_holds_the_checkpoint(self, zendesk_connector) -> None:
        self._one_article(zendesk_connector, end_time=1700000500)
        _stateful_sync_points(zendesk_connector)
        zendesk_connector._article_to_record = AsyncMock(side_effect=ValueError("bad"))

        await zendesk_connector._sync_help_center_articles()

        assert not any(
            call.args[1].get("lastEndTime")
            for call in zendesk_connector.records_sync_point.update_sync_point.await_args_list
        )

    async def test_truncated_export_leaves_the_checkpoint_alone(self, zendesk_connector) -> None:
        """Advancing past a failed window would skip those articles permanently, and a
        short list would read as deletions to the removal pass."""
        self._one_article(zendesk_connector, success=False)
        _stateful_sync_points(zendesk_connector)

        count = await zendesk_connector._sync_help_center_articles()

        assert count == 0
        assert not any(
            call.args[1].get("lastEndTime")
            for call in zendesk_connector.records_sync_point.update_sync_point.await_args_list
        )

    async def test_non_advancing_article_window_leaves_checkpoint_alone(self, zendesk_connector) -> None:
        datasource = self._one_article(zendesk_connector)
        datasource.incremental_articles = AsyncMock(return_value=_make_response(data={
            "articles": [{"id": 55, "title": "How to reset", "section_id": 9}],
            "end_time": DEFAULT_INCREMENTAL_START_TIME,
            "end_of_stream": False,
        }))
        _stateful_sync_points(zendesk_connector)

        count = await zendesk_connector._sync_help_center_articles()

        assert count == 0
        assert not any(
            call.args[1].get("lastEndTime")
            for call in zendesk_connector.records_sync_point.update_sync_point.await_args_list
        )

    async def test_ticket_checkpoint_does_not_gate_article_reemission(
        self, zendesk_connector
    ) -> None:
        """Tickets disabled by filter never write their key. Deriving one flag from it
        would re-emit every article on every run, forever."""
        _ready(zendesk_connector)
        TestRunSync._stub_stages(zendesk_connector, _app_user())
        _stateful_sync_points(
            zendesk_connector,
            {ARTICLES_SYNC_POINT_KEY: {"lastEndTime": 1700000000}},
        )

        with patch(
            "app.connectors.sources.zendesk.connector.load_connector_filters",
            new_callable=AsyncMock, return_value=({}, {}),
        ):
            await zendesk_connector.run_sync()

        assert zendesk_connector._rebuild_ticket_edges is True
        assert zendesk_connector._rebuild_article_edges is False


class TestNoHelpCenter:
    """Zendesk answers 404 for the Help Center of an account that has none."""

    @staticmethod
    def _refused(zendesk_connector, processor, status, stored_groups, stored_articles=()) -> None:
        _ready(zendesk_connector).list_categories = AsyncMock(
            return_value=_make_response(success=False, status_code=status, error="refused")
        )
        processor.get_nodes_by_filters = AsyncMock(
            return_value=[{"externalGroupId": g} for g in stored_groups]
        )
        processor.get_records_by_record_type = AsyncMock(return_value=list(stored_articles))

    async def test_an_account_without_one_was_read_in_full(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._refused(zendesk_connector, mock_data_entities_processor, 404, ["7"])

        assert await zendesk_connector._sync_help_center_articles() == 0

        assert zendesk_connector.full_sync_coverage().complete is True
        assert zendesk_connector._skipped_this_sync == []

    @pytest.mark.parametrize(("status", "stored_groups"), [
        (404, ["7", "category_5"]),
        (404, ["section_9"]),
        (403, []),
    ])
    async def test_anything_less_certain_counts_as_unread(
        self, zendesk_connector, mock_data_entities_processor, status, stored_groups
    ) -> None:
        # Counted as read, a full sync would remove every stored article.
        self._refused(zendesk_connector, mock_data_entities_processor, status, stored_groups)

        assert await zendesk_connector._sync_help_center_articles() == 0

        assert zendesk_connector.full_sync_coverage().complete is False
        assert zendesk_connector._skipped_this_sync == ["Help Center"]

    async def test_an_article_stored_without_a_section_counts_as_unread(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._refused(zendesk_connector, mock_data_entities_processor, 404, ["7"], [MagicMock()])

        assert await zendesk_connector._sync_help_center_articles() == 0

        assert zendesk_connector.full_sync_coverage().complete is False
        assert zendesk_connector._skipped_this_sync == ["Help Center"]
        mock_data_entities_processor.get_records_by_record_type.assert_awaited_once_with(
            zendesk_connector.connector_id, RecordType.WEBPAGE
        )

    async def test_a_404_after_a_page_of_categories_counts_as_unread(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._refused(zendesk_connector, mock_data_entities_processor, 404, [])
        zendesk_connector.data_source.list_categories.side_effect = [
            _make_response(data={"categories": [{"id": 5}], "next_page": "p2"}),
            _make_response(success=False, status_code=404, error="refused"),
        ]

        assert await zendesk_connector._sync_help_center_articles() == 0

        assert zendesk_connector.full_sync_coverage().complete is False
        assert zendesk_connector._skipped_this_sync == ["Help Center"]


class TestHelpCenterHierarchy:
    """Zendesk nests up to five section levels under a flat top-level category. Filed
    flat, a subsection's articles land under a group with no App edge and vanish."""

    @staticmethod
    def _tree(zendesk_connector, sections, categories=None):
        datasource = _ready(zendesk_connector)
        datasource.list_categories = AsyncMock(return_value=_make_response(data={
            "categories": categories if categories is not None else [
                {"id": 5, "name": "Billing"},
            ],
        }))
        datasource.list_sections = AsyncMock(
            return_value=_make_response(data={"sections": sections})
        )
        return datasource

    @staticmethod
    def _groups(mock_data_entities_processor):
        return {
            rg.external_group_id: rg
            for call in mock_data_entities_processor.on_new_record_groups.await_args_list
            for rg, _ in call.args[0]
        }

    async def test_category_is_a_root_group(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._tree(zendesk_connector, [])

        await zendesk_connector._sync_help_center_sections()

        groups = self._groups(mock_data_entities_processor)
        assert groups["category_5"].name == "Billing"
        assert groups["category_5"].parent_external_group_id is None
        assert groups["category_5"].group_type == RecordGroupType.KB

    async def test_top_level_section_hangs_off_its_category(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._tree(zendesk_connector, [
            {"id": 9, "name": "Invoices", "category_id": 5},
        ])

        await zendesk_connector._sync_help_center_sections()

        groups = self._groups(mock_data_entities_processor)
        assert groups["section_9"].parent_external_group_id == "category_5"

    async def test_subsection_hangs_off_its_parent_section(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._tree(zendesk_connector, [
            {"id": 9, "name": "Invoices", "category_id": 5},
            {"id": 12, "name": "Refunds", "category_id": 5, "parent_section_id": 9},
        ])

        await zendesk_connector._sync_help_center_sections()

        groups = self._groups(mock_data_entities_processor)
        # parent_section_id wins over category_id, or the tree flattens to one level.
        assert groups["section_12"].parent_external_group_id == "section_9"

    async def test_section_with_no_category_has_no_parent(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        self._tree(zendesk_connector, [{"id": 9, "name": "Orphan"}], categories=[])

        await zendesk_connector._sync_help_center_sections()

        groups = self._groups(mock_data_entities_processor)
        assert groups["section_9"].parent_external_group_id is None

    async def test_unlisted_subsection_is_resolved_from_its_article(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """list_sections does not always return subsections; without this the article
        is filed under a group the processor invents, with no edge to the App."""
        datasource = self._tree(zendesk_connector, [
            {"id": 9, "name": "Invoices", "category_id": 5},
        ])
        datasource.show_section = AsyncMock(return_value=_make_response(data={
            "section": {"id": 12, "name": "Refunds", "category_id": 5,
                        "parent_section_id": 9},
        }))
        await zendesk_connector._sync_help_center_sections()

        await zendesk_connector._resolve_missing_sections([{"id": 55, "section_id": 12}])

        groups = self._groups(mock_data_entities_processor)
        assert groups["section_12"].parent_external_group_id == "section_9"
        assert datasource.show_section.await_args.kwargs["section_id"] == 12

    async def test_resolution_walks_up_unlisted_parents(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = self._tree(zendesk_connector, [])
        datasource.show_section = AsyncMock(side_effect=[
            _make_response(data={"section": {"id": 12, "name": "Refunds",
                                             "parent_section_id": 9}}),
            _make_response(data={"section": {"id": 9, "name": "Invoices",
                                             "category_id": 5}}),
        ])
        await zendesk_connector._sync_help_center_sections()

        await zendesk_connector._resolve_missing_sections([{"id": 55, "section_id": 12}])

        groups = self._groups(mock_data_entities_processor)
        assert groups["section_12"].parent_external_group_id == "section_9"
        assert groups["section_9"].parent_external_group_id == "category_5"

    async def test_known_section_is_not_refetched(self, zendesk_connector) -> None:
        datasource = self._tree(zendesk_connector, [
            {"id": 9, "name": "Invoices", "category_id": 5},
        ])
        await zendesk_connector._sync_help_center_sections()

        await zendesk_connector._resolve_missing_sections([{"id": 55, "section_id": 9}])

        datasource.show_section.assert_not_awaited()

    async def test_article_in_an_unknown_section_gets_no_record_group(
        self, zendesk_connector
    ) -> None:
        """Better no group than one the processor invents org-less and App-less."""
        _ready(zendesk_connector)

        result = await zendesk_connector._article_to_record(
            {"id": 55, "title": "How to reset", "section_id": 999}
        )

        record, _ = result
        assert record.external_record_group_id is None
        assert record.record_group_type is None

    async def test_truncated_category_list_skips_the_pass(self, zendesk_connector) -> None:
        """Sections would be filed under a parent that does not exist yet."""
        datasource = _ready(zendesk_connector)
        datasource.list_categories = AsyncMock(
            return_value=_make_response(success=False, error="500")
        )

        assert await zendesk_connector._sync_help_center_sections() is False


class TestArticleComments:
    """An article body is a real field, so comments hang off it the way ticket comments
    hang off the description (which is itself comment zero)."""

    @staticmethod
    def _record():
        record = MagicMock()
        record.record_type = RecordType.WEBPAGE
        record.external_record_id = "article_55"
        record.record_name = "How to reset"
        record.weburl = "https://acme.zendesk.com/hc/a/55"
        return record

    @staticmethod
    def _article(zendesk_connector, comments):
        datasource = _ready(zendesk_connector)
        datasource.show_article = AsyncMock(return_value=_make_response(data={
            "article": {"id": 55, "title": "How to reset", "body": "<p>Turn it off</p>"},
        }))
        datasource.list_article_comments = AsyncMock(
            return_value=_make_response(data={"comments": comments})
        )
        return datasource

    async def _groups(self, zendesk_connector, comments):
        self._article(zendesk_connector, comments)
        raw = await zendesk_connector._process_article_blockgroups_for_streaming(
            self._record()
        )
        return json.loads(raw.decode())["block_groups"]

    async def test_body_is_the_root_and_comments_are_its_children(
        self, zendesk_connector
    ) -> None:
        groups = await self._groups(zendesk_connector, [
            {"id": 1, "body": "<p>Did not work</p>", "author_id": 9},
            {"id": 2, "body": "<p>Works now</p>", "author_id": 9},
        ])

        assert [g["index"] for g in groups] == [0, 1, 2]
        assert groups[0]["parent_index"] is None
        assert [g["parent_index"] for g in groups[1:]] == [0, 0]
        assert groups[0]["sub_type"] == GroupSubType.CONTENT.value
        assert [g["sub_type"] for g in groups[1:]] == [
            GroupSubType.COMMENT.value, GroupSubType.COMMENT.value,
        ]

    async def test_comment_html_becomes_markdown(self, zendesk_connector) -> None:
        groups = await self._groups(zendesk_connector, [
            {"id": 1, "body": "<h2>Heading</h2><p>text</p>", "author_id": 9},
        ])

        assert "<h2>" not in groups[1]["data"]
        assert "Heading" in groups[1]["data"]
        assert groups[1]["format"] == DataFormat.MARKDOWN.value
        assert groups[1]["requires_processing"] is True

    async def test_author_name_comes_from_the_user_cache(self, zendesk_connector) -> None:
        zendesk_connector._user_id_to_data = {"9": {"id": 9, "name": "Sarah"}}

        groups = await self._groups(zendesk_connector, [
            {"id": 1, "body": "hi", "author_id": 9},
        ])

        assert groups[1]["name"] == "Comment by Sarah"

    async def test_unknown_author_falls_back_to_the_id(self, zendesk_connector) -> None:
        groups = await self._groups(zendesk_connector, [
            {"id": 1, "body": "hi", "author_id": 9},
        ])

        assert groups[1]["name"] == "Comment by 9"

    async def test_children_are_wired_from_parent_index(self, zendesk_connector) -> None:
        groups = await self._groups(zendesk_connector, [
            {"id": 1, "body": "a", "author_id": 9},
            {"id": 2, "body": "b", "author_id": 9},
        ])

        ranges = groups[0]["children"]["block_group_ranges"]
        assert [(r["start"], r["end"]) for r in ranges] == [(1, 2)]

    async def test_article_with_no_comments_is_a_single_group(self, zendesk_connector) -> None:
        groups = await self._groups(zendesk_connector, [])

        assert len(groups) == 1
        assert groups[0]["children"] is None

    async def test_comments_are_fetched_oldest_first(self, zendesk_connector) -> None:
        datasource = self._article(zendesk_connector, [])

        await zendesk_connector._process_article_blockgroups_for_streaming(self._record())

        kwargs = datasource.list_article_comments.await_args.kwargs
        assert kwargs["article_id"] == 55
        assert kwargs["sort_order"] == "asc"


class TestStartTime:
    async def test_uses_epoch_default_without_sync_point(self, zendesk_connector) -> None:
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(return_value={})
        zendesk_connector.sync_filters = None

        assert await zendesk_connector._get_start_time() == DEFAULT_INCREMENTAL_START_TIME

    async def test_resumes_from_stored_end_time(self, zendesk_connector) -> None:
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 1767312000}
        )
        zendesk_connector.sync_filters = None

        assert await zendesk_connector._get_start_time() == 1767312000

    async def test_modified_filter_can_only_move_start_forward(self, zendesk_connector) -> None:
        """A filter start earlier than the checkpoint must not re-pull old tickets."""
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 1767312000}
        )
        modified = MagicMock()
        modified.get_value.return_value = (1000000000000, None)  # ms → 1000000000 s
        zendesk_connector.sync_filters = {SyncFilterKey.MODIFIED: modified}

        assert await zendesk_connector._get_start_time() == 1767312000

    async def test_modified_filter_advances_start_when_later(self, zendesk_connector) -> None:
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 100}
        )
        modified = MagicMock()
        modified.get_value.return_value = (1767312000000, None)
        zendesk_connector.sync_filters = {SyncFilterKey.MODIFIED: modified}

        assert await zendesk_connector._get_start_time() == 1767312000


class TestExtractObject:
    def test_returns_nested_object(self, zendesk_connector) -> None:
        assert zendesk_connector._extract_object({"article": {"id": 1}}, "article") == {"id": 1}

    def test_falls_back_to_whole_payload(self, zendesk_connector) -> None:
        assert zendesk_connector._extract_object({"id": 1}, "article") == {"id": 1}

    def test_non_dict_payload_returns_empty(self, zendesk_connector) -> None:
        assert zendesk_connector._extract_object([1, 2], "article") == {}


# ===========================================================================
# Inline image embedding
# ===========================================================================


def _img_response(status=200, body=b"\x89PNG\r\n", content_type="image/png"):
    resp = MagicMock()
    resp.status = status
    resp.bytes.return_value = body
    resp.content_type = content_type
    return resp


class TestInlineImages:
    LISTED = [{"id": 1, "content_url": "https://acme.zendesk.com/attachments/token/a/?name=s.png"}]

    @staticmethod
    def _ds(connector, response=None):
        datasource = _ready(connector)
        datasource.http = MagicMock()
        datasource.http.headers = {"Authorization": "Basic secret"}
        datasource.http.execute = AsyncMock(return_value=response or _img_response())
        return datasource

    async def test_tenant_image_becomes_data_uri(self, zendesk_connector) -> None:
        self._ds(zendesk_connector)
        html = '<p>x</p><img src="https://acme.zendesk.com/attachments/token/a/?name=s.png">'

        out = await zendesk_connector._inline_images_as_base64(html, self.LISTED)

        assert "data:image/png;base64," in out
        assert "attachments/token" not in out

    @pytest.mark.parametrize("url", [
        "https://acme.zendesk.com/attachments/token/other/?name=s.png",
        "https://acme.zendesk.com/hc/article_attachments/999/plan.png",
        "https://acme.zendesk.com/api/v2/users/1/photo.png",
    ])
    async def test_an_image_zendesk_does_not_list_is_fetched_without_the_credential(
        self, zendesk_connector, url: str
    ) -> None:
        """Whoever wrote the text chose the address; the connector may open more than its readers."""
        datasource = self._ds(zendesk_connector)
        with patch("httpx.AsyncClient") as client_cls:
            answer = MagicMock(status_code=200, content=b"<html>", headers={"content-type": "text/html"})
            client_cls.return_value.__aenter__.return_value.get = AsyncMock(return_value=answer)
            html = f'<img src="{url}">'
            assert await zendesk_connector._inline_images_as_base64(html, self.LISTED) == html
        datasource.http.execute.assert_not_awaited()

    async def test_a_listed_image_is_fetched_by_the_address_zendesk_gave(self, zendesk_connector) -> None:
        datasource = self._ds(zendesk_connector)
        listed = [{"id": 77, "content_url": "https://acme.zendesk.com/hc/article_attachments/77/s.png"}]
        out = await zendesk_connector._inline_images_as_base64(
            '<img src="https://acme.zendesk.com/hc/en-us/article_attachments/77">', listed)
        assert "data:image/png;base64," in out
        assert datasource.http.execute.await_args.args[0].url == listed[0]["content_url"]

    async def test_cdn_image_is_embedded_without_credentials(self, zendesk_connector) -> None:
        """Skipping the CDN would lose the image outright, since an embedded image is
        deliberately given no FileRecord."""
        datasource = _ready(zendesk_connector)
        datasource.http = MagicMock()
        datasource.http.headers = {"Authorization": "Bearer secret"}
        datasource.http.execute = AsyncMock()
        html = '<img src="https://p1.zdusercontent.com/a/9.png">'

        with patch("httpx.AsyncClient") as client_cls:
            client = client_cls.return_value.__aenter__.return_value
            response = MagicMock()
            response.status_code = 200
            response.content = b"png-bytes"
            response.headers = {"content-type": "image/png"}
            client.get = AsyncMock(return_value=response)

            out = await zendesk_connector._inline_images_as_base64(html, self.LISTED)

        assert "data:image/png;base64," in out
        datasource.http.execute.assert_not_awaited()

    async def test_untrusted_host_is_left_alone_and_never_fetched(self, zendesk_connector) -> None:
        """Credentials must never reach a host the API happened to return."""
        datasource = self._ds(zendesk_connector)
        html = '<img src="https://zendesk.com.evil.com/steal.png">'

        out = await zendesk_connector._inline_images_as_base64(html, self.LISTED)

        assert out == html
        datasource.http.execute.assert_not_awaited()

    async def test_oversized_image_is_skipped(self, zendesk_connector) -> None:
        big = _img_response(body=b"x" * (MAX_INLINE_IMAGE_BYTES + 1))
        self._ds(zendesk_connector, big)
        html = '<img src="https://acme.zendesk.com/attachments/token/a/?name=s.png">'

        assert await zendesk_connector._inline_images_as_base64(html, self.LISTED) == html

    async def test_non_image_content_type_is_skipped(self, zendesk_connector) -> None:
        self._ds(zendesk_connector, _img_response(content_type="text/html"))
        html = '<img src="https://acme.zendesk.com/attachments/token/a/?name=s.png">'

        assert await zendesk_connector._inline_images_as_base64(html, self.LISTED) == html

    async def test_fetch_failure_leaves_url_for_the_pipeline(self, zendesk_connector) -> None:
        """A URL we cannot fetch stays put so the unauthenticated pipeline can retry."""
        self._ds(zendesk_connector, _img_response(status=404))
        html = '<img src="https://acme.zendesk.com/attachments/token/a/?name=s.png">'

        assert await zendesk_connector._inline_images_as_base64(html, self.LISTED) == html

    async def test_repeated_url_fetched_once(self, zendesk_connector) -> None:
        datasource = self._ds(zendesk_connector)
        url = "https://acme.zendesk.com/attachments/token/a/?name=s.png"
        html = f'<img src="{url}"><p>y</p><img src="{url}">'

        out = await zendesk_connector._inline_images_as_base64(html, self.LISTED)

        assert datasource.http.execute.await_count == 1
        assert out.count("data:image/png;base64,") == 2

    async def test_no_img_tag_skips_datasource_entirely(self, zendesk_connector) -> None:
        zendesk_connector.data_source = None
        zendesk_connector.external_client = None
        assert await zendesk_connector._inline_images_as_base64("<p>text only</p>", self.LISTED) == "<p>text only</p>"

    async def test_existing_data_uri_untouched(self, zendesk_connector) -> None:
        datasource = self._ds(zendesk_connector)
        html = '<img src="data:image/png;base64,AAAA">'

        assert await zendesk_connector._inline_images_as_base64(html, self.LISTED) == html
        datasource.http.execute.assert_not_awaited()


# ===========================================================================
# OAuth token rotation
# ===========================================================================


class TestOAuthTokenRotation:
    @staticmethod
    def _oauth_ready(connector, in_use="old-token"):
        inner = MagicMock()
        inner.access_token = in_use
        client = MagicMock()
        client.get_client.return_value = inner
        connector.external_client = client
        connector.data_source = MagicMock()
        return connector

    async def test_swaps_the_token_in_place_when_stored_token_changed(self, zendesk_connector) -> None:
        """Regression: the refresh service rotates the token in config every ~20 min but
        cannot reach this object, so the cached client kept 401ing. Rebuilding the
        client instead leaked its connection pool on every rotation."""
        self._oauth_ready(zendesk_connector, in_use="old-token")
        zendesk_connector.config_service.get_config = AsyncMock(
            return_value={"credentials": {"access_token": "new-token"}}
        )
        zendesk_connector.init = AsyncMock(return_value=True)
        datasource = zendesk_connector.data_source

        assert await zendesk_connector._get_fresh_datasource() is datasource

        inner = zendesk_connector.external_client.get_client.return_value
        inner.set_access_token.assert_called_once_with("new-token")
        zendesk_connector.init.assert_not_awaited()

    async def test_does_not_rebuild_when_token_unchanged(self, zendesk_connector) -> None:
        self._oauth_ready(zendesk_connector, in_use="same-token")
        zendesk_connector.config_service.get_config = AsyncMock(
            return_value={"credentials": {"access_token": "same-token"}}
        )
        zendesk_connector.init = AsyncMock(return_value=True)

        await zendesk_connector._get_fresh_datasource()

        zendesk_connector.init.assert_not_awaited()

    async def test_api_token_auth_never_rebuilds(self, zendesk_connector) -> None:
        """API-token clients carry no access_token, so there is nothing to rotate."""
        inner = MagicMock(spec=[])  # no access_token attribute
        client = MagicMock()
        client.get_client.return_value = inner
        zendesk_connector.external_client = client
        zendesk_connector.data_source = MagicMock()
        zendesk_connector.config_service.get_config = AsyncMock()
        zendesk_connector.init = AsyncMock()

        await zendesk_connector._get_fresh_datasource()

        zendesk_connector.init.assert_not_awaited()
        zendesk_connector.config_service.get_config.assert_not_awaited()

    async def test_config_read_failure_keeps_serving_cached_client(self, zendesk_connector) -> None:
        """A config blip must not take the sync down; the cached token may still be valid."""
        self._oauth_ready(zendesk_connector)
        zendesk_connector.config_service.get_config = AsyncMock(side_effect=Exception("redis down"))
        zendesk_connector.init = AsyncMock()

        assert await zendesk_connector._get_fresh_datasource() is zendesk_connector.data_source
        zendesk_connector.init.assert_not_awaited()

    async def test_raises_when_uninitialised(self, zendesk_connector) -> None:
        zendesk_connector.external_client = None
        zendesk_connector.data_source = None

        with pytest.raises(RuntimeError, match="not initialized"):
            await zendesk_connector._get_fresh_datasource()

    async def test_token_rechecked_per_page_not_per_stage(self, zendesk_connector) -> None:
        """Incremental exports run at 10 req/min, so a large one outlives the ~30 minute
        token. Resolving once per stage left the rest of the export 401ing."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_organizations = AsyncMock(side_effect=[
            _make_response(data={
                "organizations": [], "end_time": 1767312000, "end_of_stream": False,
            }),
            _make_response(data={"organizations": [], "end_of_stream": True}),
        ])

        with patch.object(
            zendesk_connector, "_get_fresh_datasource",
            new=AsyncMock(return_value=datasource),
        ) as resolve:
            await zendesk_connector._fetch_organizations()

        assert resolve.await_count == 2


# ===========================================================================
# Full-sync re-emission
# ===========================================================================


class TestFullSyncEdgeRebuildFlags:
    """A full sync deletes the sync point and every BELONGS_TO edge with it. Skipping
    unchanged records then leaves them orphaned — present but unreachable from the App,
    which is what made the UI report zero records after every full sync."""

    @staticmethod
    def _unchanged(mock_tx_store, updated_ms=1767398400000):
        existing = MagicMock()
        existing.id = "rec-1"
        existing.version = 3
        existing.source_updated_at = updated_ms
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        return existing

    async def test_unchanged_ticket_reemitted_without_sync_point(
        self, zendesk_connector, mock_tx_store
    ) -> None:
        self._unchanged(mock_tx_store)
        zendesk_connector._rebuild_ticket_edges = True

        result = await zendesk_connector._ticket_to_record({
            "id": 7,
            "subject": "PIPESHUB TEST - Password Reset",
            "group_id": 1,
            "updated_at": "2026-01-03T00:00:00Z",
        })

        assert result is not None

    async def test_unchanged_article_reemitted_without_sync_point(
        self, zendesk_connector, mock_tx_store
    ) -> None:
        self._unchanged(mock_tx_store)
        zendesk_connector._rebuild_article_edges = True

        result = await zendesk_connector._article_to_record({
            "id": 55,
            "title": "How to reset",
            "section_id": 31,
            "updated_at": "2026-01-03T00:00:00Z",
        })

        assert result is not None

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_missing_sync_point_enables_reemission(self, _f, zendesk_connector) -> None:
        _ready(zendesk_connector)
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(return_value={})
        zendesk_connector._fetch_users = AsyncMock(return_value=([], {}, True))
        zendesk_connector._fetch_groups = AsyncMock(return_value=([], [], True))
        zendesk_connector._fetch_organizations = AsyncMock(return_value=([], True))
        zendesk_connector._sync_tickets = AsyncMock(return_value=0)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)

        await zendesk_connector.run_sync()

        assert zendesk_connector._rebuild_ticket_edges is True

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_existing_sync_point_keeps_skip_optimisation(self, _f, zendesk_connector) -> None:
        _ready(zendesk_connector)
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 1767312000}
        )
        zendesk_connector._fetch_users = AsyncMock(return_value=([], {}, True))
        zendesk_connector._fetch_groups = AsyncMock(return_value=([], [], True))
        zendesk_connector._fetch_organizations = AsyncMock(return_value=([], True))
        zendesk_connector._sync_tickets = AsyncMock(return_value=0)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)

        await zendesk_connector.run_sync()

        assert zendesk_connector._rebuild_ticket_edges is False


# ===========================================================================
# OAuth token rotation
# ===========================================================================


class TestFreshDatasource:
    async def test_uninitialised_connector_raises(self, zendesk_connector) -> None:
        with pytest.raises(RuntimeError, match="not initialized"):
            await zendesk_connector._get_fresh_datasource()

    async def test_unchanged_token_keeps_the_client(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        zendesk_connector.init = AsyncMock()

        assert await zendesk_connector._get_fresh_datasource() is datasource
        zendesk_connector.init.assert_not_awaited()

    async def test_rotated_token_keeps_the_same_client(self, zendesk_connector, mock_config_service) -> None:
        datasource = _ready(zendesk_connector)
        mock_config_service.get_config.return_value = {"credentials": {"access_token": "new"}}
        zendesk_connector.init = AsyncMock()

        assert await zendesk_connector._get_fresh_datasource() is datasource
        zendesk_connector.external_client.get_client.return_value.set_access_token.assert_called_once_with(
            "new"
        )
        zendesk_connector.init.assert_not_awaited()

    async def test_unreadable_config_keeps_the_client(self, zendesk_connector, mock_config_service) -> None:
        datasource = _ready(zendesk_connector)
        mock_config_service.get_config.side_effect = Exception("etcd down")
        zendesk_connector.init = AsyncMock()

        assert await zendesk_connector._get_fresh_datasource() is datasource
        zendesk_connector.init.assert_not_awaited()


# ===========================================================================
# End users come from the ticket pages
# ===========================================================================


class TestEndUsersComeFromTheTicketPages:
    """End users are never exported: a B2C desk has millions. What the grants need of
    them — the requester's email and org membership — rides on the ticket pages."""

    @staticmethod
    def _page(connector, tickets, users=()):
        datasource = _ready(connector)
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(data={
            "tickets": tickets, "users": list(users), "end_of_stream": True,
        }))
        _stateful_sync_points(connector)
        return datasource

    @staticmethod
    def _ticket(**overrides):
        return {
            "id": 5, "subject": "Help", "group_id": 7, "requester_id": 900,
            "updated_at": "2026-01-01T00:00:00Z", **overrides,
        }

    async def test_requester_grant_comes_from_the_sideload(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = self._page(
            zendesk_connector,
            [self._ticket()],
            users=[{"id": 900, "email": "end@customer.com", "name": "End",
                    "role": "end-user"}],
        )
        # The requester is granted only once the ticket has a public comment.
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [{"id": 1, "public": True, "body": "hi"}],
        }))

        await zendesk_connector._sync_tickets()

        record, permissions = mock_data_entities_processor.on_new_records.await_args_list[
            0
        ].args[0][0]
        assert record.reporter_email == "end@customer.com"
        assert "end@customer.com" in {p.email for p in permissions}
        # Not written as a user, and not held where the all-tickets group is built from.
        mock_data_entities_processor.on_new_app_users.assert_not_awaited()
        assert zendesk_connector._user_id_to_data == {}

    @pytest.mark.parametrize("clearing", [True, False])
    async def test_the_projections_of_rewritten_tickets_are_cleared_after_they_are_stored(
        self, zendesk_connector, mock_data_entities_processor, clearing
    ) -> None:
        order: list[str] = []
        def store(batch, **kwargs):
            order.append("stored")
            return _saved_as_sent(batch, **kwargs)

        mock_data_entities_processor.on_new_records.side_effect = store
        mock_data_entities_processor.clear_projected_properties.side_effect = lambda ids: order.append("cleared")
        datasource = self._page(zendesk_connector, [self._ticket()])
        datasource.list_comments = AsyncMock(return_value=_make_response(data={"comments": []}))
        zendesk_connector._clear_ticket_projections = clearing

        await zendesk_connector._sync_tickets()

        record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        if clearing:
            mock_data_entities_processor.clear_projected_properties.assert_awaited_once_with([record.id])
            assert order == ["stored", "cleared"]
        else:
            mock_data_entities_processor.clear_projected_properties.assert_not_awaited()

    async def test_a_retried_ticket_has_its_projection_cleared_after_the_model_was_recorded(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Set aside during the refresh, it is retried once the new model is recorded, when
        the refresh no longer clears; its projection still holds the old values."""
        datasource = _ready(zendesk_connector)
        datasource.show_ticket = AsyncMock(return_value=_make_response(data={"ticket": self._ticket()}))
        datasource.list_comments = AsyncMock(return_value=_make_response(data={"comments": []}))
        zendesk_connector._clear_ticket_projections = False

        assert await zendesk_connector._retry_pending_tickets(["1"]) == set()

        record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
        mock_data_entities_processor.clear_projected_properties.assert_awaited_once_with([record.id])

    async def test_a_failed_clear_fails_the_page_so_the_refresh_runs_again(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        mock_data_entities_processor.clear_projected_properties.side_effect = RuntimeError("store down")
        datasource = self._page(zendesk_connector, [self._ticket()])
        datasource.list_comments = AsyncMock(return_value=_make_response(data={"comments": []}))
        zendesk_connector._clear_ticket_projections = True

        with pytest.raises(RuntimeError):
            await zendesk_connector._sync_tickets()

        assert zendesk_connector._ticket_sync_complete is False

    async def test_ticket_page_feeds_shared_org_membership(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        zendesk_connector._org_id_to_data = {
            "21": {"id": 21, "name": "Acme", "shared_tickets": True}
        }
        self._page(
            zendesk_connector,
            [self._ticket(organization_id=21)],
            users=[{"id": 900, "email": "end@acme.com", "organization_id": 21, "role": "end-user"}],
        )

        await zendesk_connector._sync_tickets()

        groups = mock_data_entities_processor.on_new_user_groups.await_args.args[0]
        assert groups[0][0].source_user_group_id == "org_21"
        assert [m.email for m in groups[0][1]] == ["end@acme.com"]
        assert (
            mock_data_entities_processor.on_new_user_groups.await_args.kwargs
            == {"replace_members": False}
        )

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_org_that_stops_sharing_is_emptied(
        self, _f, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Tickets keep their org grant either way; this emptying is what revokes it."""
        _ready(zendesk_connector)
        zendesk_connector._fetch_users = AsyncMock(return_value=([], {}, True))
        zendesk_connector._fetch_groups = AsyncMock(return_value=([], [], True))

        async def _orgs():
            zendesk_connector._org_id_to_data["21"] = {"id": 21, "shared_tickets": False}
            return [(_user_group("org_21"), [])], True

        zendesk_connector._fetch_organizations = AsyncMock(side_effect=_orgs)
        zendesk_connector._append_empty_removed_user_groups = AsyncMock(
            side_effect=lambda groups, **_: groups
        )
        zendesk_connector._sync_tickets = AsyncMock(return_value=0)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=0)

        await zendesk_connector.run_sync()

        emptied = [
            c for c in mock_data_entities_processor.on_new_user_groups.await_args_list
            if [g.source_user_group_id for g, _ in c.args[0]] == ["org_21"]
        ]
        assert len(emptied) == 1
        assert emptied[0].args[0][0][1] == []
        assert emptied[0].kwargs == {"replace_members": True}

    async def test_unshared_org_gets_no_members(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """No other org's group is ever granted on a ticket, so filling it is waste."""
        zendesk_connector._org_id_to_data = {
            "21": {"id": 21, "name": "Acme", "shared_tickets": False}
        }

        await zendesk_connector._add_sideloaded_org_members({
            "users": [{"id": 900, "email": "end@acme.com", "organization_id": 21}],
        })

        mock_data_entities_processor.on_new_user_groups.assert_not_awaited()

    async def test_org_that_was_never_exported_gets_no_members(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        await zendesk_connector._add_sideloaded_org_members({
            "users": [{"id": 900, "email": "end@acme.com", "organization_id": 99}],
        })

        mock_data_entities_processor.on_new_user_groups.assert_not_awaited()

    async def test_users_without_org_or_email_are_skipped(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        zendesk_connector._org_id_to_data = {
            "21": {"id": 21, "name": "Acme", "shared_tickets": True}
        }

        await zendesk_connector._add_sideloaded_org_members({"users": [
            {"id": 1, "email": "no-org@acme.com"},
            {"id": 2, "organization_id": 21},
        ]})

        mock_data_entities_processor.on_new_user_groups.assert_not_awaited()

    async def test_each_org_is_written_once_per_page(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        zendesk_connector._org_id_to_data = {
            "21": {"id": 21, "name": "Acme", "shared_tickets": True},
            "22": {"id": 22, "name": "Beta", "shared_tickets": True},
        }

        await zendesk_connector._add_sideloaded_org_members({"users": [
            {"id": 1, "email": "a@acme.com", "organization_id": 21, "role": "end-user"},
            {"id": 2, "email": "b@acme.com", "organization_id": 21, "role": "end-user"},
            {"id": 3, "email": "c@beta.com", "organization_id": 22, "role": "end-user"},
        ]})

        mock_data_entities_processor.on_new_user_groups.assert_awaited_once()
        written = {
            group.source_user_group_id: [m.email for m in members]
            for group, members in
            mock_data_entities_processor.on_new_user_groups.await_args.args[0]
        }
        assert written == {
            "org_21": ["a@acme.com", "b@acme.com"], "org_22": ["c@beta.com"],
        }

    @pytest.mark.parametrize("user", [
        {"role": "agent"},
        {"role": "admin"},
        {"role": "end-user", "suspended": True},
        {"role": "end-user", "active": False},
    ])
    async def test_only_customers_who_can_sign_in_join(
        self, zendesk_connector, mock_data_entities_processor, user
    ) -> None:
        """Sharing is an end-user rule: an agent in the organization keeps the access
        their own level gives, and a suspended customer cannot sign in."""
        zendesk_connector._org_id_to_data = {
            "21": {"id": 21, "name": "Acme", "shared_tickets": True}
        }

        await zendesk_connector._add_sideloaded_org_members({"users": [
            {"id": 900, "email": "x@acme.com", "organization_id": 21, **user},
        ]})

        mock_data_entities_processor.on_new_user_groups.assert_not_awaited()

    async def test_streamed_attachment_finds_an_uncached_requester(self, zendesk_connector) -> None:
        """The streaming path runs between syncs, when the end user is not held. The
        ticket's own sideload has to supply the requester or the attachment is born
        without their grant."""
        datasource = _ready(zendesk_connector)
        datasource.show_ticket = AsyncMock(return_value=_make_response(data={
            "ticket": {"id": 23, "group_id": 7, "requester_id": 900},
            "users": [{"id": 900, "email": "end@customer.com", "role": "end-user"}],
        }))
        assert zendesk_connector._user_data(900) == {}

        permissions = await zendesk_connector._fetch_ticket_permissions("23")

        assert datasource.show_ticket.await_args.kwargs["include"] == "users"
        assert "end@customer.com" in {p.email for p in permissions}

    async def test_sideload_cache_is_bounded(self, zendesk_connector) -> None:
        with patch("app.connectors.sources.zendesk.connector.SIDELOADED_USER_CACHE_SIZE", 3):
            for user_id in range(1, 6):
                await zendesk_connector._cache_sideloads({"users": [{"id": user_id}]})

        assert list(zendesk_connector._sideloaded_users) == ["3", "4", "5"]

    async def test_a_user_seen_again_is_kept_over_an_older_one(self, zendesk_connector) -> None:
        with patch("app.connectors.sources.zendesk.connector.SIDELOADED_USER_CACHE_SIZE", 3):
            for user_id in (1, 2, 3, 1, 4):
                await zendesk_connector._cache_sideloads({"users": [{"id": user_id}]})

        assert list(zendesk_connector._sideloaded_users) == ["3", "1", "4"]

    async def test_staff_record_wins_over_a_sideload(self, zendesk_connector) -> None:
        zendesk_connector._user_id_to_data = {"1": {"id": 1, "role": "admin"}}
        await zendesk_connector._cache_sideloads({"users": [{"id": 1, "role": "end-user"}]})

        assert zendesk_connector._user_data(1)["role"] == "admin"

    def test_unknown_user_is_an_empty_record(self, zendesk_connector) -> None:
        assert zendesk_connector._user_data(None) == {}
        assert zendesk_connector._user_data(404) == {}


# ===========================================================================
# Live-audit regressions
# ===========================================================================


class TestAgentTicketRestriction:
    """Zendesk reports an agent's own limit as ticket_restriction, not ticket_access."""

    def test_assigned_only_agent_without_custom_role_is_not_all_access(
        self, zendesk_connector
    ) -> None:
        agent = {"id": 1, "role": "agent", "custom_role_id": None,
                 "ticket_restriction": "assigned", "restricted_agent": True}

        assert zendesk_connector._effective_ticket_access(agent, {}) == "assigned"
        assert zendesk_connector._has_all_tickets_access(agent, {}) is False
        assert zendesk_connector._has_group_ticket_access(agent, {}) is False

    @pytest.mark.parametrize("user, named, assigned", [
        ({"ticket_restriction": "assigned"}, True, True),
        ({"ticket_restriction": "groups"}, True, False),
        ({"ticket_restriction": None}, True, False),
        ({"ticket_restriction": "assigned", "suspended": True}, False, False),
        ({"ticket_restriction": "groups", "active": False}, False, False),
    ])
    def test_every_staff_member_gets_both_person_groups(
        self, zendesk_connector, user, named, assigned
    ) -> None:
        """Written for everyone, members or not, so a ticket's grant always lands and
        only membership changes when the person does."""
        zendesk_connector._user_id_to_data = {"1": {"id": 1, "role": "agent", "name": "Ann", **user}}
        zendesk_connector._user_id_to_app_user = {"1": _app_user()}

        groups = {
            group.source_user_group_id: [m.email for m in members]
            for group, members in zendesk_connector._build_person_groups()
        }

        assert groups == {
            "named_1": ["a@acme.com"] if named else [],
            "assigned_1": ["a@acme.com"] if assigned else [],
        }

    def test_unrestricted_agent_keeps_all_access(self, zendesk_connector) -> None:
        agent = {"id": 1, "role": "agent", "custom_role_id": None, "ticket_restriction": None}

        assert zendesk_connector._has_all_tickets_access(agent, {}) is True


class TestSetAsideTickets:
    @staticmethod
    def _page(connector, ticket_ids):
        datasource = _ready(connector)
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(data={
            "tickets": [
                {"id": tid, "subject": "s", "group_id": 7, "status": "open",
                 "updated_at": "2026-01-01T00:00:00Z"}
                for tid in ticket_ids
            ],
            "end_of_stream": True,
        }))
        return datasource

    async def test_failed_comments_set_one_ticket_aside_and_the_sync_continues(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = self._page(zendesk_connector, [1, 2])

        async def _comments(ticket_id, **_):
            if ticket_id == 1:
                return _make_response(success=False, error="500")
            return _make_response(data={"comments": []})

        datasource.list_comments = AsyncMock(side_effect=_comments)
        states = _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        published = [
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        ]
        assert published == ["2"]
        assert states[SYNC_POINT_KEY]["pendingTicketIds"] == ["1"]
        assert zendesk_connector._ticket_sync_complete is True

    async def test_set_aside_ticket_is_retried_next_sync(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = self._page(zendesk_connector, [])
        datasource.show_ticket = AsyncMock(return_value=_make_response(data={
            "ticket": {"id": 1, "subject": "s", "group_id": 7, "status": "open"},
        }))
        states = _stateful_sync_points(
            zendesk_connector, {SYNC_POINT_KEY: {"pendingTicketIds": ["1"]}}
        )

        await zendesk_connector._sync_tickets()

        published = [
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        ]
        assert published == ["1"]
        assert states[SYNC_POINT_KEY]["pendingTicketIds"] == []

    async def test_set_aside_ticket_deleted_at_source_is_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        datasource = self._page(zendesk_connector, [])
        datasource.show_ticket = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="Not Found")
        )
        existing = MagicMock()
        existing.id = "rec-1"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        states = _stateful_sync_points(
            zendesk_connector, {SYNC_POINT_KEY: {"pendingTicketIds": ["1"]}}
        )

        await zendesk_connector._sync_tickets()

        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-1"], "zd-conn-1", include_trashed_roots=True
        )
        assert states[SYNC_POINT_KEY]["pendingTicketIds"] == []

    async def test_ticket_that_fails_to_convert_is_set_aside(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Regression: one bad ticket raised out of the page and pinned the cursor."""
        datasource = self._page(zendesk_connector, [1, 2])
        datasource.list_comments = AsyncMock(return_value=_make_response(data={"comments": []}))
        original = zendesk_connector._ticket_to_record

        async def _convert(ticket, **kwargs):
            if ticket["id"] == 1:
                raise ValueError("malformed")
            return await original(ticket, **kwargs)

        zendesk_connector._ticket_to_record = _convert
        states = _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        published = [
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        ]
        assert published == ["2"]
        assert states[SYNC_POINT_KEY]["pendingTicketIds"] == ["1"]
        assert zendesk_connector._ticket_sync_complete is True

    async def test_rejected_cursor_restarts_from_the_last_end_time(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Regression: Zendesk 400s a cursor it no longer accepts, and keeping it
        failed every later run."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(side_effect=[
            _make_response(success=False, status_code=400, error='{"errors":[{"error":"InvalidCursor"}]}'),
            _make_response(data={"tickets": [], "end_of_stream": True}),
        ])
        zendesk_connector.notify = AsyncMock()
        states = _stateful_sync_points(
            zendesk_connector,
            {SYNC_POINT_KEY: {"lastEndTime": 1700000000, "lastCursor": "stale"}},
        )

        await zendesk_connector._sync_tickets()

        retry = datasource.incremental_tickets.await_args_list[1].kwargs
        assert retry["cursor"] is None and retry["start_time"] == 1700000000
        zendesk_connector.notify.assert_awaited_once()
        assert states[SYNC_POINT_KEY]["lastCursor"] is None
        assert zendesk_connector._ticket_sync_complete is True


class TestRedactedAttachment:
    async def test_redaction_placeholder_is_not_stored(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        comment = {"id": 5, "public": True, "attachments": [{
            "id": 88, "file_name": "redacted.txt",
            "content_url": "https://acme.zendesk.com/attachments/88",
        }]}

        children = await zendesk_connector._build_attachment_child_records(
            comment, TestAttachmentChildRecords._parent(), []
        )

        assert children == []
        mock_data_entities_processor.on_new_records.assert_not_awaited()


class TestDeletedTicketGroupFolder:
    async def test_empty_folder_of_a_deleted_group_is_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        states = _stateful_sync_points(zendesk_connector, {
            "zendesk_ticket_groups": {"groupIds": ["group_7", "group_8"]},
        })
        zendesk_connector._current_ticket_group_ids = ["group_7"]
        group = MagicMock()
        group.id = "rg-8"

        async def lookup(connector_id, external_id):
            return group

        mock_tx_store.get_record_group_by_external_id = AsyncMock(side_effect=lookup)

        await zendesk_connector._delete_removed_ticket_group_folders()

        mock_data_entities_processor.on_record_group_deleted.assert_awaited_once_with(
            "group_8", "zd-conn-1"
        )
        mock_data_entities_processor.on_user_group_deleted.assert_awaited_once_with(
            "customers_group_8", "zd-conn-1"
        )
        assert states["zendesk_ticket_groups"]["groupIds"] == ["group_7"]

    async def test_help_center_folders_have_no_customer_group(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        mock_tx_store.get_record_group_by_external_id = AsyncMock(
            return_value=MagicMock(id="rg-31")
        )

        await zendesk_connector._delete_empty_record_groups(["section_31"])

        mock_data_entities_processor.on_record_group_deleted.assert_awaited_once()
        mock_data_entities_processor.on_user_group_deleted.assert_not_awaited()

    async def test_folder_still_holding_tickets_is_kept_for_next_sync(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        states = _stateful_sync_points(zendesk_connector, {
            "zendesk_ticket_groups": {"groupIds": ["group_8"]},
        })
        zendesk_connector._current_ticket_group_ids = []
        group = MagicMock()
        group.id = "rg-8"
        mock_tx_store.get_record_group_by_external_id = AsyncMock(return_value=group)
        mock_tx_store.get_records_by_status = AsyncMock(return_value=[MagicMock()])

        await zendesk_connector._delete_removed_ticket_group_folders()

        mock_data_entities_processor.on_record_group_deleted.assert_not_awaited()
        mock_data_entities_processor.on_user_group_deleted.assert_not_awaited()
        assert states["zendesk_ticket_groups"]["groupIds"] == ["group_8"]

    async def test_deselected_folders_are_removed_after_full_sync_wiped_state(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        states = _stateful_sync_points(zendesk_connector, {})
        group_filter = MagicMock()
        group_filter.get_value.return_value = ["7"]
        group_filter.get_operator.return_value = "in"
        zendesk_connector.sync_filters = {SyncFilterKey.GROUP_IDS: group_filter}
        zendesk_connector._group_id_to_data = {"7": {"id": 7}, "8": {"id": 8}}
        zendesk_connector._current_ticket_group_ids = ["group_7"]
        group = MagicMock()
        group.id = "rg"
        mock_tx_store.get_record_group_by_external_id = AsyncMock(return_value=group)

        await zendesk_connector._delete_removed_ticket_group_folders()

        deleted = sorted(
            call.args[0]
            for call in mock_data_entities_processor.on_record_group_deleted.await_args_list
        )
        assert deleted == ["group_8", UNASSIGNED_GROUP_ID]
        assert states["zendesk_ticket_groups"]["groupIds"] == ["group_7"]

    async def test_deleted_groups_are_marked_and_not_synced(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Billing"}, {"id": 8, "name": "Old", "deleted": True}],
        }))
        datasource.list_group_memberships = AsyncMock(
            return_value=_make_response(data={"group_memberships": []})
        )

        record_groups, _, _ = await zendesk_connector._fetch_groups({})

        assert datasource.list_groups.await_args.kwargs.get("exclude_deleted") is False
        assert zendesk_connector._deleted_ticket_group_ids == {"group_8"}
        assert "8" not in zendesk_connector._group_id_to_data
        assert all(rg.external_group_id != "group_8" for rg, _ in record_groups)

    async def test_deleted_group_tickets_are_refiled_before_folder_removal(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        states = _stateful_sync_points(zendesk_connector, {})
        zendesk_connector._deleted_ticket_group_ids = {"group_8"}
        zendesk_connector._current_ticket_group_ids = []
        group = MagicMock()
        group.id = "rg-8"
        mock_tx_store.get_record_group_by_external_id = AsyncMock(return_value=group)
        ticket = MagicMock(id="rec-55", external_record_id="55", record_type=RecordType.TICKET)
        refiled = []
        mock_tx_store.get_records_by_status = AsyncMock(
            side_effect=lambda **kw: [] if refiled else [ticket]
        )

        async def retry(ids) -> None:
            refiled.extend(ids)

        zendesk_connector._retry_pending_tickets = AsyncMock(side_effect=retry)

        await zendesk_connector._delete_removed_ticket_group_folders()

        assert refiled == ["55"]
        mock_data_entities_processor.on_record_group_deleted.assert_awaited_once_with(
            "group_8", "zd-conn-1"
        )
        assert states["zendesk_ticket_groups"]["groupIds"] == []


class TestFolderReaders:
    """A ticket folder is a Zendesk agent group, whose name end users are not shown, so only
    staff read it. A ticket's requester, CCs and sharing organization read the ticket by its
    own grants; tickets never inherit from their folder."""

    @staticmethod
    async def _page(connector, *, public_comment=True) -> None:
        datasource = _ready(connector)
        comments = [{"id": 1, "public": True, "body": "hi"}] if public_comment else []
        datasource.list_comments = AsyncMock(
            return_value=_make_response(data={"comments": comments})
        )
        connector._user_id_to_data = {
            "1": {"id": 1, "role": "agent", "email": "agent@acme.com"},
        }
        await connector._cache_sideloads({"users": [
            {"id": 900, "email": "end@customer.com", "role": "end-user"},
            {"id": 901, "email": "cc@customer.com", "role": "end-user"},
        ]})

    @staticmethod
    def _ticket(**overrides):
        return {
            "id": 5, "subject": "Help", "group_id": 7, "requester_id": 900,
            "collaborator_ids": [901, 1], "organization_id": 21, "updated_at": "2026-01-01T00:00:00Z",
            **overrides,
        }

    async def test_each_folder_is_written_with_its_staff_grants_only(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Written as is every sync, so the customer and organization grants older syncs put
        on a folder are replaced."""
        written = await zendesk_connector._prepare_ticket_folders([
            (_ticket_folder("group_7", "Support"), [zendesk_connector._all_tickets_permission()]),
            (_ticket_folder(UNASSIGNED_GROUP_ID, "Unassigned"), [zendesk_connector._public_groups_permission()]),
        ])

        assert [[p.external_id for p in grants] for _, grants in written] == [
            [ALL_TICKETS_GROUP_ID], ["role_public_groups"],
        ]
        mock_data_entities_processor.on_new_user_groups.assert_not_awaited()
        mock_data_entities_processor.get_groups_with_permission_to_node.assert_not_awaited()

    @pytest.mark.parametrize("stored, stored_groups, removed", [
        ({"lastEndTime": 100, "grantModel": 2}, True, True),
        ({"lastEndTime": 100}, True, True),
        # A reset sync point (an edge rebuild) forgot the model: the groups may still be there.
        ({}, True, True),
        # A first sync, or groups already gone: nothing to delete.
        ({}, False, False),
        ({"lastEndTime": 100, "grantModel": TICKET_GRANT_MODEL}, True, False),
    ])
    async def test_the_customer_groups_earlier_models_wrote_are_removed_once(
        self, zendesk_connector, mock_data_entities_processor, stored, stored_groups, removed
    ) -> None:
        """Named after the agent group, with the folder's end users in them; until the model is
        recorded, so a sync cut short removes them again."""
        _stateful_sync_points(zendesk_connector, {SYNC_POINT_KEY: stored})
        mock_data_entities_processor.get_user_group_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_id, **_: _user_group(external_id) if stored_groups else None
        )

        await zendesk_connector._prepare_ticket_folders([
            (_ticket_folder("group_7", "Tier 3 escalations"), [zendesk_connector._all_tickets_permission()]),
            (_ticket_folder(UNASSIGNED_GROUP_ID, "Unassigned"), [zendesk_connector._public_groups_permission()]),
        ])

        deleted = [c.args for c in mock_data_entities_processor.on_user_group_deleted.await_args_list]
        assert deleted == (
            [("customers_group_7", "zd-conn-1"), (f"customers_{UNASSIGNED_GROUP_ID}", "zd-conn-1")] if removed else []
        )
        if stored.get("grantModel") != TICKET_GRANT_MODEL:
            assert all(
                c.kwargs == {"raise_on_error": True}
                for c in mock_data_entities_processor.get_user_group_by_external_id.await_args_list
            )

    async def test_a_ticket_gives_its_customers_and_organization_the_ticket_and_not_its_folder(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        zendesk_connector._org_id_to_data = {"21": {"id": 21, "shared_tickets": True}}
        await zendesk_connector._prepare_ticket_folders([
            (_ticket_folder("group_7", "Tier 3 escalations"), [zendesk_connector._all_tickets_permission()]),
        ])
        await self._page(zendesk_connector)

        await zendesk_connector._process_ticket_batch([self._ticket()])

        (record, grants), = mock_data_entities_processor.on_new_records.await_args.args[0]
        assert record.inherit_permissions is False
        assert {p.email for p in grants if p.email} >= {"end@customer.com", "cc@customer.com"}
        assert "org_21" in {p.external_id for p in grants}
        mock_data_entities_processor.on_new_user_groups.assert_not_awaited()
        mock_data_entities_processor.on_new_record_groups.assert_not_awaited()


class TestNarrowedDateFilter:
    @staticmethod
    def _modified_after(connector, start_ms) -> None:
        modified = MagicMock()
        modified.get_value.return_value = (start_ms, None)
        connector.sync_filters = {SyncFilterKey.MODIFIED: modified}

    async def test_records_last_changed_before_the_filter_are_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        self._modified_after(zendesk_connector, 2_000)
        old = MagicMock(id="rec-old", external_record_id="1",
                        source_created_at=500, source_updated_at=1_000)
        recent = MagicMock(id="rec-new", external_record_id="2",
                           source_created_at=500, source_updated_at=3_000)
        mock_tx_store.get_records_by_record_type = AsyncMock(return_value=[old, recent])
        mock_data_entities_processor.get_records_by_parent = AsyncMock(return_value=[])

        removed = await zendesk_connector._remove_records_outside_date_filters(
            RecordType.TICKET
        )

        assert removed == 1
        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-old"], "zd-conn-1", include_trashed_roots=True
        )

    @pytest.mark.parametrize("answer", [
        pytest.param({"success": False, "reason": "store down"}, id="failed"),
        pytest.param({"success": True, "failed_records": [{"record_id": "rec-old"}]}, id="partly-failed"),
    ])
    async def test_a_failed_removal_is_not_counted_as_done(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor, answer
    ) -> None:
        """The processor answers a failed delete instead of raising."""
        self._modified_after(zendesk_connector, 2_000)
        old = MagicMock(id="rec-old", external_record_id="1",
                        source_created_at=500, source_updated_at=1_000)
        mock_tx_store.get_records_by_record_type = AsyncMock(return_value=[old])
        mock_data_entities_processor.get_records_by_parent = AsyncMock(return_value=[])
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value=answer)

        assert await zendesk_connector._remove_records_outside_date_filters(RecordType.TICKET) is None

    async def test_a_ticket_refresh_whose_date_filter_removal_failed_stays_owed(
        self, zendesk_connector
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(
            data={"tickets": [], "end_of_stream": True}
        ))
        states = _stateful_sync_points(
            zendesk_connector, {SYNC_POINT_KEY: {"lastEndTime": 100, "grantModel": 2}}
        )
        zendesk_connector._refresh_ticket_grants = True
        zendesk_connector._remove_records_outside_date_filters = AsyncMock(return_value=None)

        await zendesk_connector._sync_tickets()

        assert states[SYNC_POINT_KEY]["grantModel"] == 2
        assert states[SYNC_POINT_KEY]["lastEndTime"] == 100
        assert zendesk_connector._ticket_sync_complete is False

    async def test_nothing_is_read_without_a_date_filter(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        zendesk_connector.sync_filters = {}

        assert await zendesk_connector._remove_records_outside_date_filters(
            RecordType.TICKET
        ) == 0
        mock_tx_store.get_records_by_record_type.assert_not_awaited()


class TestVanishedArticles:
    async def test_article_zendesk_confirms_deleted_is_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.show_article = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="Not Found")
        )
        existing = MagicMock()
        existing.id = "rec-55"
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        states = _stateful_sync_points(zendesk_connector, {
            "zendesk_article_ids": {"articleIds": ["55"]},
        })

        await zendesk_connector._remove_vanished_articles()

        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-55"], "zd-conn-1", include_trashed_roots=True
        )
        assert states["zendesk_article_ids"]["articleIds"] == []

    async def test_an_article_whose_delete_failed_is_looked_at_again(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """The processor answers a failed delete instead of raising; dropped from the list, the article would never be
        compared again."""
        datasource = _ready(zendesk_connector)
        datasource.show_article = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="Not Found")
        )
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="rec-55"))
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(
            return_value={"success": False, "reason": "store down"}
        )
        states = _stateful_sync_points(zendesk_connector, {
            "zendesk_article_ids": {"articleIds": ["55"]},
        })

        await zendesk_connector._remove_vanished_articles()

        assert states["zendesk_article_ids"]["articleIds"] == ["55"]

    async def test_article_archived_before_full_sync_is_still_removed(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.show_article = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="Not Found")
        )
        held = MagicMock(id="rec-55", external_record_id="article_55")
        mock_tx_store.get_records_by_record_type = AsyncMock(return_value=[held])
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=held)
        states = _stateful_sync_points(zendesk_connector, {})

        await zendesk_connector._remove_vanished_articles()

        datasource.show_article.assert_awaited_once()
        mock_data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-55"], "zd-conn-1", include_trashed_roots=True
        )
        assert states["zendesk_article_ids"]["articleIds"] == []

    async def test_unconfirmed_article_is_kept(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.show_article = AsyncMock(
            return_value=_make_response(success=False, status_code=500, error="boom")
        )
        states = _stateful_sync_points(zendesk_connector, {
            "zendesk_article_ids": {"articleIds": ["55"]},
        })

        await zendesk_connector._remove_vanished_articles()

        mock_data_entities_processor.on_records_deleted_cascade.assert_not_awaited()
        assert states["zendesk_article_ids"]["articleIds"] == ["55"]

    async def test_truncated_list_changes_nothing(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_articles = AsyncMock(
            return_value=_make_response(success=False, error="500")
        )
        datasource.show_article = AsyncMock()
        states = _stateful_sync_points(zendesk_connector, {
            "zendesk_article_ids": {"articleIds": ["55"]},
        })

        await zendesk_connector._remove_vanished_articles()

        datasource.show_article.assert_not_awaited()
        assert states["zendesk_article_ids"]["articleIds"] == ["55"]


class TestGroupPickerFailure:
    async def test_failed_group_list_is_reported_not_shown_as_empty(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(success=False, error="500"))

        response = await zendesk_connector.get_filter_options(SyncFilterKey.GROUP_IDS.value)

        assert response.success is False
        assert response.message


class TestStreamingFilters:
    async def test_first_download_after_restart_loads_the_filters(self, zendesk_connector) -> None:
        zendesk_connector.indexing_filters = None
        zendesk_connector._process_file_for_streaming = AsyncMock(return_value=b"x")
        record = MagicMock()
        record.record_type = RecordType.FILE
        record.record_name = "a.txt"
        record.mime_type = "text/plain"
        record.external_record_id = "ticket_1_comment_2_attachment_3"
        loaded = _disabled_filters(IndexingFilterKey.ATTACHMENTS)

        with patch(
            "app.connectors.sources.zendesk.connector.load_connector_filters",
            new_callable=AsyncMock, return_value=({}, loaded),
        ) as load:
            await zendesk_connector.stream_record(record)

        load.assert_awaited_once()
        assert zendesk_connector.indexing_filters is loaded


class TestDownloadLinksOnlyWhatTheSyncMade:
    async def test_an_attachment_the_sync_has_not_made_yet_is_not_linked(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Indexing can stream a ticket while the sync is still creating its files: a
        link to a record that does not exist yet would point at nothing."""
        children = await zendesk_connector._emit_attachment_records(
            [{"id": 88, "file_name": "a.txt", "content_url": "https://acme.zendesk.com/a/88"}],
            TestArticleAttachments._parent(), "article_55", [],
            rebuild_edges=False, publish_records=False,
        )

        assert children == []
        mock_data_entities_processor.on_new_records.assert_not_awaited()


async def test_an_attachment_inherits_only_when_its_ticket_does(
    zendesk_connector, mock_data_entities_processor
) -> None:
    parent = TestArticleAttachments._parent()
    parent.inherit_permissions = False

    await zendesk_connector._emit_attachment_records(
        [{"id": 88, "file_name": "a.txt", "content_url": "https://acme.zendesk.com/a/88"}],
        parent, "ticket_5", [], rebuild_edges=False,
    )

    file_record, _ = mock_data_entities_processor.on_new_records.await_args.args[0][0]
    assert file_record.inherit_permissions is False


class TestTicketGrantsFollowThePerson:
    """A ticket grants the group of each person it names; the group's members are
    rewritten every sync, so suspension or a new access level reaches tickets that
    never change again."""

    @staticmethod
    def _people(connector) -> None:
        connector._user_id_to_data = {
            "20": {"id": 20, "role": "agent", "email": "agent@acme.com"},
            "21": {"id": 21, "role": "agent", "email": "follower@acme.com"},
        }
        for user in (
            {"id": 900, "role": "end-user", "email": "req@customer.com"},
            {"id": 901, "role": "end-user", "email": "cc@customer.com"},
            {"id": 902, "role": "end-user", "email": "gone@customer.com", "suspended": True},
            {"id": 903, "role": "end-user", "email": "deleted@customer.com", "active": False},
        ):
            connector._sideloaded_users[str(user["id"])] = user

    @staticmethod
    def _grants(permissions):
        return (
            sorted(p.external_id for p in permissions if p.entity_type == EntityType.GROUP),
            sorted(p.email for p in permissions if p.email),
        )

    def test_staff_named_on_a_ticket_are_granted_through_their_groups(self, zendesk_connector) -> None:
        self._people(zendesk_connector)

        groups, emails = self._grants(zendesk_connector._record_permissions(
            7, zendesk_connector._user_data(900), collaborators=[21, 901],
            assignee_id=20, requester_id=900,
        ))

        assert groups == ["assigned_20", "group_7", "named_21", "role_all_tickets"]
        assert emails == ["cc@customer.com", "req@customer.com"]

    def test_a_staff_cc_works_the_ticket_even_without_a_public_comment(self, zendesk_connector) -> None:
        self._people(zendesk_connector)

        groups, emails = self._grants(zendesk_connector._record_permissions(
            7, zendesk_connector._user_data(900), collaborators=[21, 901],
            include_customer_access=False, requester_id=900,
        ))

        assert "named_21" in groups and emails == []

    @pytest.mark.parametrize("public", [True, False])
    def test_an_agent_who_only_requested_sees_it_as_an_end_user_would(self, zendesk_connector, public) -> None:
        self._people(zendesk_connector)

        groups, _ = self._grants(zendesk_connector._record_permissions(
            7, zendesk_connector._user_data(20), requester_id=20, include_customer_access=public,
        ))

        assert ("named_20" in groups) is public

    def test_customers_who_cannot_sign_in_get_nothing(self, zendesk_connector) -> None:
        """Even when the ticket changes: they are re-read with it, still suspended."""
        self._people(zendesk_connector)

        _, emails = self._grants(zendesk_connector._record_permissions(
            7, zendesk_connector._user_data(902), collaborators=[903], requester_id=902,
        ))

        assert emails == []

    @pytest.mark.parametrize("shared", [True, False])
    def test_an_organization_ticket_grants_the_organizations_agents(self, zendesk_connector, shared) -> None:
        """Zendesk's "tickets in their organization" ignores the organization's ticket
        sharing, which is for end users."""
        zendesk_connector._org_id_to_data = {"21": {"id": 21, "shared_tickets": shared}}

        groups, _ = self._grants(zendesk_connector._record_permissions(7, {}, 21))

        assert "orgagents_21" in groups


class TestPersonGroupMembership:
    @staticmethod
    def _staff(connector, **users) -> None:
        connector._user_id_to_data = {
            uid: {"id": int(uid), "role": "agent", "name": uid, **user} for uid, user in users.items()
        }
        connector._user_id_to_app_user = {
            uid: _app_user(uid, f"{uid}@acme.com") for uid in users
        }

    def test_organization_agents_are_grouped_by_their_organization(self, zendesk_connector) -> None:
        self._staff(
            zendesk_connector,
            **{
                "1": {"ticket_restriction": "organization", "organization_id": 21},
                "2": {"ticket_restriction": "organization", "organization_id": 22},
                "3": {"ticket_restriction": "organization", "organization_id": 21, "suspended": True},
                "4": {"ticket_restriction": "groups", "organization_id": 21},
            },
        )
        zendesk_connector._org_id_to_data = {"21": {"id": 21, "name": "Acme"}, "22": {"id": 22}}

        groups = {
            group.source_user_group_id: [m.email for m in members]
            for group, members in zendesk_connector._build_org_agent_groups(["21", "22", "23"])
        }

        assert groups == {
            "orgagents_21": ["1@acme.com"],
            "orgagents_22": ["2@acme.com"],
            "orgagents_23": [],
        }

    def test_an_agent_keeps_their_group_when_their_organization_is_not_exported(self, zendesk_connector) -> None:
        """Members come from the user export alone, so a cut-short organization export
        must not leave a suspended or moved agent in their old group."""
        self._staff(zendesk_connector, **{"1": {"ticket_restriction": "organization", "organization_id": 21}})
        zendesk_connector._org_id_to_data = {}

        groups = {
            group.source_user_group_id: [m.email for m in members]
            for group, members in zendesk_connector._build_org_agent_groups([])
        }

        assert groups == {"orgagents_21": ["1@acme.com"]}

    @pytest.mark.parametrize("own, expected", [("groups", "public_groups"), (None, "public_groups")])
    def test_a_public_groups_role_is_not_narrowed_by_groups(self, zendesk_connector, own, expected) -> None:
        """The agent's own field has no public-groups value, so Zendesk reports "groups"."""
        agent = {"role": "agent", "custom_role_id": 9, "ticket_restriction": own}

        assert zendesk_connector._effective_ticket_access(
            agent, {"9": "within-groups-and-public-groups"}
        ) == expected


class TestOrganizationsMissingFromTheExport:
    @staticmethod
    def _stored(mock_tx_store, *external_ids) -> None:
        mock_tx_store.get_user_groups = AsyncMock(
            return_value=[_user_group(external_id) for external_id in external_ids]
        )

    async def test_one_zendesk_still_has_is_synced_like_the_rest(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """Absence is not deletion: emptying it would cut its customers off."""
        datasource = _ready(zendesk_connector)
        self._stored(mock_tx_store, "org_21", "orgagents_21")
        datasource.show_organization = AsyncMock(return_value=_make_response(
            data={"organization": {"id": 21, "name": "Acme", "shared_tickets": True}}, status_code=200,
        ))

        groups = await zendesk_connector._add_organizations_missing_from_export([])

        assert [g.source_user_group_id for g, _ in groups] == ["org_21"]
        assert zendesk_connector._org_id_to_data["21"]["shared_tickets"] is True
        mock_data_entities_processor.on_user_group_deleted.assert_not_awaited()
        mock_data_entities_processor.note_kept_user_group.assert_not_awaited()

    async def test_one_zendesk_no_longer_has_loses_its_groups(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        self._stored(mock_tx_store, "org_21", "orgagents_21")
        datasource.show_organization = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="RecordNotFound")
        )

        assert await zendesk_connector._add_organizations_missing_from_export([]) == []

        deleted = [c.args[0] for c in mock_data_entities_processor.on_user_group_deleted.await_args_list]
        assert deleted == ["org_21", "orgagents_21"]
        mock_data_entities_processor.note_kept_user_group.assert_not_awaited()

    async def test_one_zendesk_does_not_answer_about_is_left_alone(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        datasource = _ready(zendesk_connector)
        self._stored(mock_tx_store, "org_21")
        datasource.show_organization = AsyncMock(
            return_value=_make_response(success=False, status_code=403, error="Forbidden")
        )

        assert await zendesk_connector._add_organizations_missing_from_export([]) == []
        mock_data_entities_processor.on_user_group_deleted.assert_not_awaited()
        mock_data_entities_processor.note_kept_user_group.assert_awaited_once_with(
            "zd-conn-1", "org_21"
        )

    async def test_one_whose_lookup_raises_is_kept(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        _ready(zendesk_connector)
        self._stored(mock_tx_store, "org_21", "orgagents_21")
        zendesk_connector._call_api_with_retry = AsyncMock(side_effect=RuntimeError("boom"))

        assert await zendesk_connector._add_organizations_missing_from_export([]) == []
        mock_data_entities_processor.on_user_group_deleted.assert_not_awaited()
        mock_data_entities_processor.note_kept_user_group.assert_awaited_once_with(
            "zd-conn-1", "org_21"
        )

    @pytest.mark.parametrize("unanswered", ["lookup_raises", "unreadable"])
    async def test_one_whose_group_cannot_be_kept_leaves_the_run_incomplete(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor, unanswered
    ) -> None:
        """Nothing is unlinked then, and the sync goes on to the next organization."""
        datasource = _ready(zendesk_connector)
        self._stored(mock_tx_store, "org_21", "org_22")
        if unanswered == "lookup_raises":
            zendesk_connector._call_api_with_retry = AsyncMock(side_effect=RuntimeError("boom"))
        else:
            datasource.show_organization = AsyncMock(
                return_value=_make_response(success=False, status_code=403, error="Forbidden")
            )
        mock_data_entities_processor.note_kept_user_group = AsyncMock(
            side_effect=RuntimeError("store unavailable")
        )

        assert await zendesk_connector._add_organizations_missing_from_export([]) == []

        assert [
            c.args for c in mock_data_entities_processor.note_kept_user_group.await_args_list
        ] == [("zd-conn-1", "org_21"), ("zd-conn-1", "org_22")]
        mock_data_entities_processor.on_user_group_deleted.assert_not_awaited()
        assert zendesk_connector.full_sync_coverage().complete is False

    async def test_exported_organizations_are_not_asked_about(self, zendesk_connector, mock_tx_store) -> None:
        datasource = _ready(zendesk_connector)
        self._stored(mock_tx_store, "org_21", "orgagents_21", "group_7", "named_1")
        datasource.show_organization = AsyncMock()

        await zendesk_connector._add_organizations_missing_from_export([(_user_group("org_21"), [])])

        datasource.show_organization.assert_not_awaited()


class TestHelpCenterExportPaging:
    async def test_every_page_is_read(self, zendesk_connector) -> None:
        """The Help Center export has no end_of_stream: a null next_page ends it."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_articles = AsyncMock(side_effect=[
            _make_response(data={"articles": [{"id": 1}], "end_time": 100, "next_page": "p2"}),
            _make_response(data={"articles": [{"id": 2}], "end_time": 200, "next_page": "p3"}),
            _make_response(data={"articles": [{"id": 3}], "end_time": 300, "next_page": None}),
        ])

        articles, complete, end_time = await zendesk_connector._fetch_incremental_articles(1)

        assert sorted(a["id"] for a in articles) == [1, 2, 3]
        assert (complete, end_time) == (True, 300)
        assert [c.kwargs["start_time"] for c in datasource.incremental_articles.await_args_list] == [1, 100, 200]
        assert zendesk_connector.full_sync_coverage().complete is True

    async def test_a_same_second_article_page_step_is_reported_unread(self, zendesk_connector) -> None:
        """Items of that second past the page are left unwritten, so the run read only part."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_articles = AsyncMock(side_effect=[
            _make_response(data={"articles": [{"id": 1}], "end_time": 1000, "next_page": "x"}),
            _make_response(data={"articles": [{"id": 2}], "end_time": 2000, "next_page": None}),
        ])

        articles, complete, _ = await zendesk_connector._fetch_incremental_articles(1000)

        assert sorted(a["id"] for a in articles) == [1, 2]
        assert complete is True
        assert zendesk_connector.full_sync_coverage().complete is False
        assert "Help Center articles" in zendesk_connector._skipped_this_sync

    async def test_a_page_ending_where_it_began_steps_one_second_on(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_articles = AsyncMock(side_effect=[
            _make_response(data={"articles": [{"id": 1}], "end_time": 100, "next_page": "p2"}),
            _make_response(data={"articles": [{"id": 2}], "end_time": 100, "next_page": "p3"}),
            _make_response(data={"articles": [], "end_time": 101, "next_page": None}),
        ])

        articles, complete, _ = await zendesk_connector._fetch_incremental_articles(1)

        assert complete is True and len(articles) == 2
        assert [c.kwargs["start_time"] for c in datasource.incremental_articles.await_args_list] == [1, 100, 101]

    async def test_an_export_that_stops_moving_is_reported_incomplete(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_articles = AsyncMock(
            return_value=_make_response(data={"articles": [], "end_time": 100, "next_page": "p2"})
        )

        _, complete, _ = await zendesk_connector._fetch_incremental_articles(100)

        assert complete is False


class TestRequestsWithNoAnswer:
    async def test_a_dropped_connection_is_retried(self, zendesk_connector) -> None:
        """The data source reports a reset or a timeout with no status at all."""
        _ready(zendesk_connector)
        api = AsyncMock(side_effect=[
            _make_response(success=False, error="connection reset"),
            _make_response(data={"groups": [{"id": 1}]}, status_code=200),
        ])
        api.__name__ = "list_groups"

        with patch("app.sources.client.http.http_retry.asyncio.sleep", new_callable=AsyncMock):
            response = await zendesk_connector._call_api_with_retry(api, "zendesk/list_groups")

        assert response.data == {"groups": [{"id": 1}]}
        assert api.await_count == 2


class TestRunSyncAdditions:
    @staticmethod
    def _stages(connector):
        _ready(connector)
        connector._fetch_users = AsyncMock(return_value=([], {}, True))
        connector._fetch_groups = AsyncMock(return_value=([], [], True))
        connector._fetch_organizations = AsyncMock(return_value=([], True))
        connector._users_revoked_since_last_sync = AsyncMock(return_value=(False, None))
        seen = {}

        async def _tickets() -> int:
            seen["refresh"] = connector._refresh_ticket_grants
            return 0

        connector._sync_tickets = AsyncMock(side_effect=_tickets)
        connector._sync_help_center_articles = AsyncMock(return_value=0)
        return seen

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_the_workspace_is_not_linked_to_the_app(
        self, _filters, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Only synced Zendesk users reach the app; PipesHub members outside the tenant do not."""
        self._stages(zendesk_connector)
        _stateful_sync_points(zendesk_connector)

        await zendesk_connector.run_sync()

        mock_data_entities_processor.ensure_team_app_edge.assert_not_awaited()

    @pytest.mark.parametrize("stored, refreshed", [
        ({"lastEndTime": 100}, True),
        ({"lastEndTime": 100, "grantModel": 1}, True),
        ({"lastEndTime": 100, "grantModel": 2}, True),
        ({"lastEndTime": 100, "grantModel": TICKET_GRANT_MODEL}, False),
        ({}, False),
    ])
    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_tickets_stored_with_older_grants_are_re_read_once(
        self, _filters, zendesk_connector, stored, refreshed
    ) -> None:
        seen = self._stages(zendesk_connector)
        _stateful_sync_points(zendesk_connector, {SYNC_POINT_KEY: stored})

        await zendesk_connector.run_sync()

        assert seen["refresh"] is refreshed

    @pytest.mark.parametrize("stored, cleared", [
        ({"lastEndTime": 100, "grantModel": 2}, True),
        ({}, True),
        ({"lastEndTime": 100, "grantModel": TICKET_GRANT_MODEL}, False),
    ])
    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_projections_are_cleared_when_every_ticket_is_rewritten_without_moving(
        self, _filters, zendesk_connector, stored, cleared
    ) -> None:
        """An outdated model, or a reset sync point that forgot it; not on an ordinary incremental run."""
        self._stages(zendesk_connector)
        _stateful_sync_points(zendesk_connector, {SYNC_POINT_KEY: stored})

        await zendesk_connector.run_sync()

        assert zendesk_connector._clear_ticket_projections is cleared

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_no_tickets_are_written_while_the_organization_export_is_cut_short(
        self, _filters, zendesk_connector
    ) -> None:
        """Tickets of organizations past the break would lose their organization grants,
        and the advanced sync point would stop later runs repairing them."""
        self._stages(zendesk_connector)
        zendesk_connector._fetch_organizations = AsyncMock(return_value=([], False))
        _stateful_sync_points(zendesk_connector)

        await zendesk_connector.run_sync()

        zendesk_connector._sync_tickets.assert_not_awaited()

    @pytest.mark.parametrize("refreshing, stamped", [(True, 1), (False, TICKET_GRANT_MODEL)])
    async def test_a_refresh_counts_only_once_it_finishes(self, zendesk_connector, refreshing, stamped) -> None:
        """Cut short, a refresh must run again; a first sync cut short just resumes."""
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(side_effect=[
            _make_response(data={"tickets": [], "end_of_stream": False, "after_cursor": "c1"}),
            _make_response(success=False, status_code=400, error="cut short"),
        ])
        states = _stateful_sync_points(
            zendesk_connector, {SYNC_POINT_KEY: {"lastEndTime": 100, "grantModel": 1}}
        )
        zendesk_connector._refresh_ticket_grants = refreshing

        await zendesk_connector._sync_tickets()

        assert states[SYNC_POINT_KEY]["lastCursor"] == "c1"
        assert states[SYNC_POINT_KEY]["grantModel"] == stamped

    @pytest.mark.parametrize("stored_before, on_the_page, stamped", [
        pytest.param("none", False, TICKET_GRANT_MODEL, id="first-sync"),
        pytest.param("never-updated", True, None, id="stored-at-version-0-on-the-page"),
        pytest.param("updated", True, None, id="stored-and-updated-on-the-page"),
        pytest.param("never-updated", False, None, id="stored-only-on-a-later-page"),
        pytest.param("unreadable", False, None, id="store-unreadable"),
    ])
    async def test_a_rebuild_over_stored_tickets_counts_only_once_it_finishes(
        self, zendesk_connector, mock_tx_store, stored_before, on_the_page, stamped
    ) -> None:
        """A reset sync point forgot which model the stored tickets were written by. Cut short, the next run must
        re-read them all and clear their projections, not resume as if they were current; a first sync just resumes.
        A ticket never updated in Zendesk is stored at version 0, and a stored ticket may sit only on a later page."""
        datasource = _ready(zendesk_connector)
        ticket = {"id": 5, "subject": "Stored", "status": "open", "updated_at": "2026-01-02T00:00:00Z"}
        datasource.incremental_tickets = AsyncMock(side_effect=[
            _make_response(data={"tickets": [ticket], "end_of_stream": False, "after_cursor": "c1"}),
            _make_response(success=False, status_code=400, error="cut short"),
        ])
        stored = MagicMock()
        stored.id, stored.external_record_id = "rec-5", "5"
        stored.version = 0 if stored_before == "never-updated" else 3
        stored.source_updated_at = 1767312000000
        stored.indexing_status = ProgressStatus.COMPLETED.value
        if stored_before == "unreadable":
            mock_tx_store.get_records_by_record_type = AsyncMock(side_effect=RuntimeError("store down"))
        elif stored_before != "none":
            mock_tx_store.get_records_by_record_type = AsyncMock(return_value=[stored])
        if on_the_page:
            mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        states = _stateful_sync_points(zendesk_connector)
        zendesk_connector._rebuild_ticket_edges = True

        await zendesk_connector._sync_tickets()

        assert states[SYNC_POINT_KEY]["lastCursor"] == "c1"
        assert states[SYNC_POINT_KEY].get("grantModel") == stamped
        assert await zendesk_connector._ticket_grants_outdated() is (stamped is None)

    async def test_a_trashed_ticket_gone_at_the_source_is_removed_not_kept_pending(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """The stored-ticket listing includes records in the trash, and a cascade delete refuses a trashed root unless
        told the source no longer has it: refused every run, the ticket would stay pending for ever."""
        datasource = _ready(zendesk_connector)
        datasource.show_ticket = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="Not Found")
        )
        mock_tx_store.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(id="rec-5", external_record_id="5")
        )

        async def cascade(record_ids, connector_id, *, include_trashed_roots=False, **_):
            if include_trashed_roots:
                return {"success": True, "deleted_records": [{"record_id": "rec-5"}], "failed_records": []}
            return {"success": True, "deleted_records": [], "failed_records": [{"record_id": "rec-5"}]}

        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(side_effect=cascade)

        assert await zendesk_connector._retry_pending_tickets(["5"]) == set()

    async def test_a_ticket_deleted_at_the_source_whose_delete_failed_is_set_aside(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """Counted as removed, it would keep what the older model stored with no retry."""
        _ready(zendesk_connector)
        mock_tx_store.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(id="rec-16", external_record_id="16")
        )
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(
            return_value={"success": False, "reason": "store down"}
        )

        result = await zendesk_connector._process_ticket_batch([{"id": 16, "subject": "Gone", "status": "deleted"}])

        assert result == (0, 0, ["16"])

    async def test_a_ticket_the_processor_did_not_save_is_neither_counted_nor_cleared(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """A record quarantined after a schema rejection is left out of what the processor saved. Cleared, its
        projection would be rebuilt from the copy the older model stored."""
        _ready(zendesk_connector)
        mock_data_entities_processor.on_new_records = AsyncMock(return_value=SavedRecords([], []))

        result = await zendesk_connector._process_ticket_batch(
            [{"id": 7, "subject": "Rejected", "status": "open"}], clear_projections=True
        )

        assert result == (0, 0, [])
        mock_data_entities_processor.clear_projected_properties.assert_not_awaited()

    async def test_removed_attachments_whose_delete_failed_fail_the_ticket(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """Raised to the batch, which sets the ticket aside for a retry by id."""
        _ready(zendesk_connector)
        stale = MagicMock(id="file-old")
        mock_data_entities_processor.get_records_by_parent = AsyncMock(return_value=[stale])
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(
            return_value={"success": False, "reason": "store down"}
        )
        ticket_record = MagicMock(external_record_id="7")

        with pytest.raises(RuntimeError):
            await zendesk_connector._sync_ticket_attachments(ticket_record, [], comments=[])

    async def test_a_retried_ticket_gone_at_the_source_stays_pending_while_its_delete_fails(
        self, zendesk_connector, mock_tx_store, mock_data_entities_processor
    ) -> None:
        """The processor answers a failed delete instead of raising; dropped from the retry list, the ticket would
        stay stored with what the older model kept."""
        datasource = _ready(zendesk_connector)
        datasource.show_ticket = AsyncMock(
            return_value=_make_response(success=False, status_code=404, error="Not Found")
        )
        stored = MagicMock(id="rec-5", external_record_id="5")
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        mock_data_entities_processor.on_records_deleted_cascade = AsyncMock(
            return_value={"success": False, "reason": "store down"}
        )

        assert await zendesk_connector._retry_pending_tickets(["5"]) == {"5"}

    async def test_a_retried_ticket_that_raises_does_not_stop_the_others(self, zendesk_connector) -> None:
        """One ticket whose write or projection clear keeps failing must not stop the tickets after it, nor the
        export, on every sync."""
        datasource = _ready(zendesk_connector)
        tickets = {5: {"id": 5, "subject": "Stuck", "status": "open"}, 6: {"id": 6, "subject": "Fine", "status": "open"}}
        datasource.show_ticket = AsyncMock(
            side_effect=lambda ticket_id, **_: _make_response(data={"ticket": tickets[ticket_id]})
        )

        async def process(batch, **_):
            if batch[0]["id"] == 5:
                raise RuntimeError("projection clear failed")
            return 1, 0, []

        zendesk_connector._process_ticket_batch = AsyncMock(side_effect=process)

        assert await zendesk_connector._retry_pending_tickets(["5", "6"]) == {"5"}
        assert [call.args[0][0]["id"] for call in zendesk_connector._process_ticket_batch.await_args_list] == [5, 6]

    async def test_a_retried_ticket_whose_clear_fails_stays_pending_and_the_run_is_incomplete(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """The export still runs; the ticket stays pending and no model is recorded while it may hold what the older
        model stored."""
        datasource = _ready(zendesk_connector)
        datasource.show_ticket = AsyncMock(return_value=_make_response(
            data={"ticket": {"id": 5, "subject": "Stuck", "status": "open"}}
        ))
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(data={
            "tickets": [{"id": 6, "subject": "New", "status": "open", "updated_at": "2026-01-02T00:00:00Z"}],
            "end_of_stream": True,
        }))
        mock_data_entities_processor.clear_projected_properties = AsyncMock(side_effect=RuntimeError("store down"))
        states = _stateful_sync_points(zendesk_connector, {
            SYNC_POINT_KEY: {"lastEndTime": 100, "grantModel": 2, "pendingTicketIds": ["5"]},
        })
        zendesk_connector._refresh_ticket_grants = True

        await zendesk_connector._sync_tickets()

        written = {
            record.external_record_id
            for call in mock_data_entities_processor.on_new_records.await_args_list
            for record, _ in call.args[0]
        }
        assert "6" in written
        assert states[SYNC_POINT_KEY]["pendingTicketIds"] == ["5"]
        assert states[SYNC_POINT_KEY]["grantModel"] == 2
        assert zendesk_connector._ticket_sync_complete is False
        assert zendesk_connector.full_sync_coverage().complete is False

    async def test_a_ticket_set_aside_has_its_grants_replaced_when_retried(self, zendesk_connector) -> None:
        """It missed the grant changes of the run it failed in, and an unchanged ticket's
        grants are otherwise only added to."""
        datasource = _ready(zendesk_connector)
        ticket = {"id": 5, "subject": "Retried", "status": "open"}
        datasource.show_ticket = AsyncMock(return_value=_make_response(data={"ticket": ticket}))
        zendesk_connector._process_ticket_batch = AsyncMock(return_value=(1, 0, []))

        assert await zendesk_connector._retry_pending_tickets(["5"]) == set()

        zendesk_connector._process_ticket_batch.assert_awaited_once_with(
            [ticket], replace_grants=True, clear_projections=True
        )

    async def test_the_finished_ticket_sync_records_the_grant_model(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(
            data={"tickets": [], "end_of_stream": True}
        ))
        states = _stateful_sync_points(zendesk_connector)

        await zendesk_connector._sync_tickets()

        assert states[SYNC_POINT_KEY]["grantModel"] == TICKET_GRANT_MODEL


class TestConverterReachesTheBlock:
    """Nothing here patches the HTML-to-Markdown helper: the real converter runs."""

    async def test_ticket_comment_keeps_form_and_hidden_text(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_comments = AsyncMock(return_value=_make_response(data={
            "comments": [{
                "id": 1,
                "author_id": 9,
                "public": True,
                "html_body": (
                    "<p>Hello <b>team</b>,</p>"
                    "<form><label>Order number</label> <span>A-1042</span></form>"
                    '<div hidden>Escalated to tier 2</div>'
                    "<ul><li>first</li><li>second</li></ul>"
                ),
            }],
        }))
        zendesk_connector._user_id_to_data = {"9": {"name": "Sarah"}}
        record = MagicMock()
        record.record_type = RecordType.TICKET
        record.external_record_id = "23"
        record.record_name = "Latency"
        record.weburl = None

        payload = json.loads(await zendesk_connector._process_ticket_blockgroups_for_streaming(record))

        assert payload["block_groups"][0]["data"] == (
            "Hello **team**,\n\nOrder number A-1042\n\nEscalated to tier 2\n\n- first\n- second\n"
        )

    async def test_article_body_keeps_header_and_nav_text(self, zendesk_connector) -> None:
        datasource = _ready(zendesk_connector)
        datasource.list_article_attachments = AsyncMock(
            return_value=_make_response(data={"article_attachments": []})
        )
        datasource.show_article = AsyncMock(return_value=_make_response(data={
            "article": {
                "id": 55,
                "title": "How to reset",
                "body": "<header><h2>Before you start</h2></header><nav>See also: SSO</nav><p>Click <i>Reset</i>.</p>",
            },
        }))
        record = MagicMock()
        record.record_type = RecordType.WEBPAGE
        record.external_record_id = "article_55"
        record.record_name = "How to reset"
        record.weburl = None

        payload = json.loads(await zendesk_connector._process_article_blockgroups_for_streaming(record))

        assert payload["block_groups"][0]["data"] == (
            "## Before you start\n\nSee also: SSO\n\nClick *Reset*.\n"
        )


# ===========================================================================
# Without a licence key (app/ee/permission_sync/zendesk.py)
# ===========================================================================


class TestUnlicensedSync:
    """A company-wide connector without a licence key reads no access from Zendesk, and still syncs its content."""

    async def test_a_ticket_is_written_with_no_grants_of_its_own(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        mock_data_entities_processor.skips_permission_writes.return_value = True
        zendesk_connector._user_id_to_data = {"10": {"email": "req@acme.com", "name": "Req User"}}

        record, permissions = await zendesk_connector._ticket_to_record({
            "id": 555, "subject": "Printer on fire", "group_id": 7, "requester_id": 10,
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z",
        })

        # The processor keeps the stored grants; who reads the ticket is the connector's access limit.
        assert permissions == []
        assert record.external_record_id == "555" and record.reporter_email == "req@acme.com"

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_a_sync_reads_no_access_and_still_writes_folders_tickets_and_articles(
        self, _filters, zendesk_connector, mock_data_entities_processor
    ) -> None:
        mock_data_entities_processor.skips_permission_writes.return_value = True
        datasource = _ready(zendesk_connector)
        datasource.list_groups = AsyncMock(return_value=_make_response(data={
            "groups": [{"id": 7, "name": "Technical Support"}],
        }))
        datasource.list_group_memberships = AsyncMock()
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(
            return_value={"lastEndTime": 1767312000, "grantModel": TICKET_GRANT_MODEL}
        )
        user = _app_user()
        zendesk_connector._fetch_users = AsyncMock(return_value=([user], {"1": user}, True))
        zendesk_connector._call_incremental = AsyncMock()
        zendesk_connector._sync_tickets = AsyncMock(return_value=3)
        zendesk_connector._sync_help_center_articles = AsyncMock(return_value=4)

        await zendesk_connector.run_sync()

        # No custom roles, group members, organizations, their people, or revoked users were asked for.
        datasource.list_custom_roles.assert_not_awaited()
        datasource.list_group_memberships.assert_not_awaited()
        datasource.list_organization_users.assert_not_awaited()
        zendesk_connector._call_incremental.assert_not_awaited()
        # The ticket groups are still written as the folders tickets are filed in, and nothing was left unread.
        (folders,), _ = mock_data_entities_processor.on_new_record_groups.await_args
        assert [folder.external_group_id for folder, _ in folders] == ["group_7", UNASSIGNED_GROUP_ID]
        zendesk_connector._sync_tickets.assert_awaited_once()
        zendesk_connector._sync_help_center_articles.assert_awaited_once()
        assert zendesk_connector._skipped_this_sync == []
# What a full sync unlinks when it ends
# ===========================================================================


class _ZendeskTenant:
    """A Zendesk account behind every datasource call a full ``run_sync`` makes.

    ``fail`` names calls that answer 400, which is not retried: the export or list
    reads as cut short.
    """

    def __init__(self) -> None:
        stamp = {"created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z"}
        self.users = [
            {"id": 1, "email": "admin@acme.com", "name": "Admin", "role": "admin"},
            {"id": 2, "email": "agent@acme.com", "name": "Agent", "role": "agent"},
        ]
        self.customer = {
            "id": 50, "email": "cust@client.com", "name": "Cust", "role": "end-user",
            "organization_id": 9,
        }
        self.groups = [{"id": 7, "name": "Support", **stamp}]
        self.memberships = [{"id": 1, "group_id": 7, "user_id": 2}]
        self.orgs = {9: {"id": 9, "name": "Client", "shared_tickets": True, **stamp}}
        self.exported_orgs = {9}
        self.tickets = {
            ticket_id: {
                "id": ticket_id, "subject": f"Ticket {ticket_id}", "group_id": 7,
                "status": "open", "requester_id": 50, "organization_id": 9, **stamp,
            }
            for ticket_id in (101, 102)
        }
        self.comments = {
            101: [{"id": 5, "public": True, "attachments": [{
                "id": 88, "file_name": "trace.log", "content_type": "text/plain",
                "content_url": "https://acme.zendesk.com/attachments/88",
            }]}],
            102: [{"id": 6, "public": True, "attachments": []}],
        }
        self.categories = [{"id": 1, "name": "General", **stamp}]
        self.sections = [{"id": 31, "name": "FAQ", "category_id": 1, **stamp}]
        self.articles = {
            article_id: {
                "id": article_id, "title": f"Article {article_id}", "section_id": 31,
                "body": "<p>Hi</p>", **stamp,
            }
            for article_id in (55, 56)
        }
        self.article_attachments = {
            55: [{
                "id": 77, "file_name": "guide.pdf", "content_type": "application/pdf",
                "content_url": "https://acme.zendesk.com/hc/article_attachments/77",
            }],
            56: [],
        }
        # Changed within the minute before the request: the ticket export leaves them out.
        self.just_changed: set[int] = set()
        # People only the by-id ticket lookup names: no export page or user list does.
        self.named_only_by_id: list[dict] = []
        self.fail: set[str] = set()
        self.fail_comments_of: set[int] = set()
        self.fail_attachments_of: set[int] = set()

    def wire(self, datasource) -> None:
        for name in (
            "list_users", "list_groups", "list_group_memberships", "incremental_organizations",
            "show_organization", "list_organization_users", "incremental_tickets",
            "list_comments", "show_ticket", "show_multiple_tickets", "list_categories", "list_sections",
            "incremental_articles", "list_articles", "show_article", "list_article_attachments",
            "list_custom_roles",
        ):
            setattr(datasource, name, AsyncMock(side_effect=getattr(self, f"_{name}")))

    def _answer(self, name, data, **kwargs):
        if name in self.fail:
            return _make_response(success=False, status_code=400, error=f"{name} failed")
        return _make_response(data=data, **kwargs)

    async def _list_users(self, **_):
        return self._answer("list_users", {"users": self.users, "next_page": None})

    async def _list_groups(self, **_):
        return self._answer("list_groups", {"groups": self.groups, "next_page": None})

    async def _list_group_memberships(self, **_):
        return self._answer(
            "list_group_memberships", {"group_memberships": self.memberships, "next_page": None}
        )

    async def _incremental_organizations(self, **_):
        orgs = [self.orgs[org_id] for org_id in sorted(self.exported_orgs) if org_id in self.orgs]
        return self._answer(
            "incremental_organizations", {"organizations": orgs, "end_of_stream": True}
        )

    async def _show_organization(self, organization_id, **_):
        if organization_id not in self.orgs:
            return _make_response(success=False, status_code=404, error="Not Found")
        return self._answer("show_organization", {"organization": self.orgs[organization_id]})

    async def _list_organization_users(self, organization_id, **_):
        users = [self.customer] if self.customer["organization_id"] == organization_id else []
        return self._answer("list_organization_users", {"users": users, "next_page": None})

    async def _incremental_tickets(self, **_):
        return self._answer("incremental_tickets", {
            "tickets": [
                ticket for ticket_id, ticket in self.tickets.items()
                if ticket_id not in self.just_changed
            ],
            "users": [self.customer],
            "end_of_stream": True,
        })

    async def _show_multiple_tickets(self, ids, **_):
        wanted = [int(ticket_id) for ticket_id in str(ids).split(",") if ticket_id]
        return self._answer("show_multiple_tickets", {
            "tickets": [self.tickets[ticket_id] for ticket_id in wanted if ticket_id in self.tickets],
            "users": [self.customer, *self.named_only_by_id],
        })

    async def _list_comments(self, ticket_id, **_):
        if ticket_id in self.fail_comments_of:
            return _make_response(success=False, status_code=400, error="comments failed")
        return self._answer(
            "list_comments", {"comments": self.comments.get(ticket_id, []), "next_page": None}
        )

    async def _show_ticket(self, ticket_id, **_):
        if ticket_id not in self.tickets:
            return _make_response(success=False, status_code=404, error="Not Found")
        return self._answer("show_ticket", {"ticket": self.tickets[ticket_id], "users": [self.customer]})

    async def _list_categories(self, **_):
        return self._answer("list_categories", {"categories": self.categories, "next_page": None})

    async def _list_sections(self, **_):
        return self._answer("list_sections", {"sections": self.sections, "next_page": None})

    async def _incremental_articles(self, **_):
        return self._answer(
            "incremental_articles", {"articles": list(self.articles.values()), "next_page": None}
        )

    async def _list_articles(self, **_):
        return self._answer(
            "list_articles", {"articles": list(self.articles.values()), "next_page": None}
        )

    async def _show_article(self, article_id, **_):
        if article_id not in self.articles:
            return _make_response(success=False, status_code=404, error="Not Found")
        return self._answer("show_article", {"article": self.articles[article_id]})

    async def _list_custom_roles(self, **_):
        return self._answer("list_custom_roles", {"custom_roles": []})

    async def _list_article_attachments(self, article_id, **_):
        if article_id in self.fail_attachments_of:
            return _make_response(success=False, status_code=400, error="attachments failed")
        return self._answer("list_article_attachments", {
            "article_attachments": self.article_attachments.get(article_id, []),
            "next_page": None,
        })


class _ZendeskGraph:
    """The connector's nodes as the processor stores them, and what one full sync wrote.

    ``full_sync`` runs ``run_sync`` the way a full sync does (sync points deleted first)
    and then the runner's own end-of-sync step, ``_unlink_what_full_sync_missed``,
    against a graph that unlinks every stored node the run did not note as seen.
    Nodes are named ``record:<external id>``, ``recordGroup:<id>``, ``userGroup:<id>``.
    """

    def __init__(self, connector, proc, tx_store, states) -> None:
        self.connector = connector
        self.states = states
        self.records: dict[str, object] = {}
        self.record_groups: set[str] = set()
        self.user_groups: dict[str, AppUserGroup] = {}
        # external record id -> the permissions the last write of it carried
        self.permissions: dict[str, list] = {}
        # record id -> the group external ids its stored permission edges come from
        self.stored_grants: dict[str, set[str]] = {}
        self.seen = FullSyncSeen()

        def note(collection, node_id) -> None:
            self.seen.add(collection, node_id)

        def store_grants(record, permissions) -> None:
            self.permissions[record.external_record_id] = list(permissions)
            self.stored_grants[record.id] = {
                p.external_id for p in permissions
                if p.external_id and p.external_id in self.user_groups
            }

        async def on_new_records(batch, **kwargs):
            for record, permissions in batch:
                self.records[record.external_record_id] = record
                store_grants(record, permissions)
                note(CollectionNames.RECORDS.value, record.id)
                note(CollectionNames.RECORD_GROUPS.value, record.external_record_group_id)
            return _saved_as_sent(batch, **kwargs)

        async def on_updated_record_permissions(record, permissions) -> None:
            store_grants(record, permissions)
            note(CollectionNames.RECORDS.value, record.id)

        async def on_new_record_groups(batch) -> None:
            for group, _ in batch:
                self.record_groups.add(group.external_group_id)
                note(CollectionNames.RECORD_GROUPS.value, group.external_group_id)

        async def on_new_user_groups(batch, replace_members=True) -> None:
            for group, _ in batch:
                self.user_groups[group.source_user_group_id] = group
                note(CollectionNames.GROUPS.value, group.source_user_group_id)

        async def on_records_deleted_cascade(record_ids, _connector_id, **_) -> dict:
            self.records = {
                external_id: record for external_id, record in self.records.items()
                if record.id not in record_ids
            }
            return {"success": True, "deleted_records": [], "failed_records": []}

        async def on_record_group_deleted(external_id, _connector_id) -> bool:
            self.record_groups.discard(external_id)
            return True

        async def on_user_group_deleted(external_id, _connector_id) -> bool:
            self.user_groups.pop(external_id, None)
            return True

        async def get_records_by_parent(_connector_id, parent_external_id, record_type=None):
            return [
                record for record in self.records.values()
                if record.parent_external_record_id == parent_external_id
            ]

        async def get_record_by_external_id(connector_id, external_id):
            return self.records.get(external_id)

        async def get_user_groups(_connector_id, _org_id):
            return list(self.user_groups.values())

        async def get_records_by_record_type(_connector_id, record_type):
            return [
                record for record in self.records.values()
                if getattr(record.record_type, "value", record.record_type) == record_type
            ]

        async def get_record_group_by_external_id(connector_id, external_id):
            return MagicMock(id=external_id) if external_id in self.record_groups else None

        async def get_nodes_by_filters(collection, filters, **_):
            assert collection == CollectionNames.GROUPS.value
            external_id = filters["externalGroupId"]
            return [{"_key": external_id}] if external_id in self.user_groups else []

        async def get_edge(from_id, _from_collection, to_id, _to_collection, collection, **_):
            assert collection == CollectionNames.PERMISSION.value
            return {} if from_id in self.stored_grants.get(to_id, set()) else None

        def note_kept_records(_connector_id, record_ids) -> None:
            for record_id in record_ids:
                note(CollectionNames.RECORDS.value, record_id)

        def note_kept_user_groups(_connector_id, groups) -> None:
            for group in groups:
                note(CollectionNames.GROUPS.value, group.source_user_group_id)

        async def note_kept_user_group(_connector_id, external_id) -> None:
            note(CollectionNames.GROUPS.value, external_id)

        async def note_kept_record_group(_connector_id, external_id) -> None:
            note(CollectionNames.RECORD_GROUPS.value, external_id)

        proc.on_new_records = AsyncMock(side_effect=on_new_records)
        proc.on_updated_record_permissions = AsyncMock(side_effect=on_updated_record_permissions)
        proc.on_new_record_groups = AsyncMock(side_effect=on_new_record_groups)
        proc.on_new_user_groups = AsyncMock(side_effect=on_new_user_groups)
        proc.on_records_deleted_cascade = AsyncMock(side_effect=on_records_deleted_cascade)
        proc.on_record_group_deleted = AsyncMock(side_effect=on_record_group_deleted)
        proc.on_user_group_deleted = AsyncMock(side_effect=on_user_group_deleted)
        proc.get_records_by_parent = AsyncMock(side_effect=get_records_by_parent)
        proc.get_record_group_by_external_id = AsyncMock(side_effect=get_record_group_by_external_id)
        proc.note_kept_records = MagicMock(side_effect=note_kept_records)
        proc.note_kept_user_groups = MagicMock(side_effect=note_kept_user_groups)
        proc.note_kept_user_group = AsyncMock(side_effect=note_kept_user_group)
        proc.note_kept_record_group = AsyncMock(side_effect=note_kept_record_group)
        proc.finish_full_sync_memberships = AsyncMock()
        tx_store.get_record_by_external_id = AsyncMock(side_effect=get_record_by_external_id)
        tx_store.get_user_groups = AsyncMock(side_effect=get_user_groups)
        tx_store.get_records_by_record_type = AsyncMock(side_effect=get_records_by_record_type)
        tx_store.get_record_group_by_external_id = AsyncMock(
            side_effect=get_record_group_by_external_id
        )
        tx_store.get_nodes_by_filters = AsyncMock(side_effect=get_nodes_by_filters)
        tx_store.get_edge = AsyncMock(side_effect=get_edge)

    def _stored(self) -> dict[str, dict[str, str]]:
        """collection -> {node id the run notes: name in these tests}."""
        return {
            CollectionNames.RECORDS.value: {
                record.id: f"record:{external_id}" for external_id, record in self.records.items()
            },
            CollectionNames.RECORD_GROUPS.value: {
                external_id: f"recordGroup:{external_id}" for external_id in self.record_groups
            },
            CollectionNames.GROUPS.value: {
                external_id: f"userGroup:{external_id}" for external_id in self.user_groups
            },
        }

    async def full_sync(self) -> tuple[bool, set[str]]:
        """Returns (whether no further full sync is owed, the nodes unlinked)."""
        self.states.clear()
        self.seen = FullSyncSeen()
        self.permissions = {}
        await self.connector.run_sync()
        stored = self._stored()
        unlinked: set[str] = set()

        async def unlink(_connector_id, seen_by_collection, **_):
            for collection, names in stored.items():
                seen_ids = seen_by_collection.get(collection) or set()
                unlinked.update(name for node_id, name in names.items() if node_id not in seen_ids)
            return len(unlinked), True

        graph_provider = AsyncMock()
        graph_provider.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=unlink)
        done = await sync_runner._unlink_what_full_sync_missed(
            self.connector, "zd-conn-1", graph_provider, logging.getLogger("test.zendesk"), self.seen
        )
        return done, unlinked


def _users_unread(tenant: _ZendeskTenant) -> None:
    tenant.fail.add("list_users")


def _memberships_unread(tenant: _ZendeskTenant) -> None:
    tenant.fail.add("list_group_memberships")


def _organizations_unread(tenant: _ZendeskTenant) -> None:
    tenant.fail.add("incremental_organizations")


def _ticket_export_cut_short(tenant: _ZendeskTenant) -> None:
    tenant.fail.add("incremental_tickets")


def _ticket_set_aside(tenant: _ZendeskTenant) -> None:
    tenant.fail_comments_of.add(101)


def _help_center_categories_unread(tenant: _ZendeskTenant) -> None:
    tenant.fail.add("list_categories")


def _help_center_sections_unread(tenant: _ZendeskTenant) -> None:
    tenant.fail.add("list_sections")


def _article_export_cut_short(tenant: _ZendeskTenant) -> None:
    tenant.fail.add("incremental_articles")


def _article_attachments_unread(tenant: _ZendeskTenant) -> None:
    tenant.fail_attachments_of.add(55)


class TestFullSyncUnlinksOnlyWhatIsGone:
    """After a full sync returns, the runner unlinks every stored node the run did not
    write, unless ``full_sync_coverage()`` says the run read only part of Zendesk.
    Ticket 102 is purged at the source between the syncs; everything else is still there.
    """

    GONE = frozenset({"record:102"})

    @pytest.fixture()
    def graph(
        self, zendesk_connector, mock_data_entities_processor, mock_tx_store, monkeypatch
    ):
        monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
        monkeypatch.setattr(
            "app.connectors.sources.zendesk.connector.load_connector_filters",
            AsyncMock(return_value=({}, {})),
        )
        zendesk_connector.notify = AsyncMock()
        tenant = _ZendeskTenant()
        tenant.wire(_ready(zendesk_connector))
        graph = _ZendeskGraph(
            zendesk_connector,
            mock_data_entities_processor,
            mock_tx_store,
            _stateful_sync_points(zendesk_connector),
        )
        graph.tenant = tenant
        return graph

    async def _seed(self, graph) -> None:
        done, unlinked = await graph.full_sync()
        assert (done, unlinked) == (True, set())
        assert {"record:101", "record:102", "record:article_55", "record:article_56"} <= {
            f"record:{external_id}" for external_id in graph.records
        }
        del graph.tenant.tickets[102]
        graph.tenant.comments.pop(102)

    async def test_a_full_sync_that_read_everything_unlinks_only_what_is_gone(self, graph) -> None:
        await self._seed(graph)

        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])

    @pytest.mark.parametrize("break_source", [
        _users_unread,
        _memberships_unread,
        _organizations_unread,
        _ticket_export_cut_short,
        _ticket_set_aside,
        _help_center_categories_unread,
        _help_center_sections_unread,
        _article_export_cut_short,
        _article_attachments_unread,
    ])
    async def test_a_full_sync_that_read_part_of_zendesk_unlinks_nothing_still_there(
        self, graph, break_source
    ) -> None:
        await self._seed(graph)
        break_source(graph.tenant)

        done, unlinked = await graph.full_sync()

        # wrongly unlinked: still at the source; really gone: left for the retry owed.
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], [])
        assert done is False

        graph.tenant.fail.clear()
        graph.tenant.fail_comments_of.clear()
        graph.tenant.fail_attachments_of.clear()
        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])

    async def test_an_organization_zendesk_does_not_answer_about_keeps_its_group_through_the_unlink(
        self, graph
    ) -> None:
        """Missing from a complete export (edited moments ago) and its lookup fails."""
        await self._seed(graph)
        graph.tenant.exported_orgs.discard(9)
        graph.tenant.fail.add("show_organization")

        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])
        assert "org_9" in graph.user_groups
        # Its ticket is rewritten with the group's grant still on it.
        assert "org_9" in {p.external_id for p in graph.permissions["101"]}

    @pytest.mark.parametrize("unanswered", ["lookup_raises", "unreadable"])
    async def test_an_organization_whose_group_cannot_be_kept_unlinks_nothing(
        self, graph, unanswered
    ) -> None:
        """A failed keep reports the run incomplete instead of stopping the sync."""
        await self._seed(graph)
        graph.tenant.exported_orgs.discard(9)
        if unanswered == "lookup_raises":
            graph.connector.data_source.show_organization = AsyncMock(
                side_effect=RuntimeError("boom")
            )
        else:
            graph.tenant.fail.add("show_organization")
        graph.connector.data_entities_processor.note_kept_user_group = AsyncMock(
            side_effect=RuntimeError("store unavailable")
        )

        done, unlinked = await graph.full_sync()

        assert {"101", "article_55", "article_56"} <= graph.permissions.keys()
        assert graph.connector.full_sync_coverage().complete is False
        assert (done, sorted(unlinked)) == (False, [])
        assert "org_9" in graph.user_groups

    async def test_an_unanswered_organization_does_not_keep_its_grant_once_deleted(
        self, graph
    ) -> None:
        """Unanswered in one sync, then 404 in the next: its tickets lose the grant."""
        await self._seed(graph)
        graph.tenant.exported_orgs.discard(9)
        graph.tenant.fail.add("show_organization")
        await graph.full_sync()
        assert "org_9" in {p.external_id for p in graph.permissions["101"]}

        graph.tenant.fail.discard("show_organization")
        del graph.tenant.orgs[9]
        await graph.full_sync()

        assert "org_9" not in {p.external_id for p in graph.permissions["101"]}

    @staticmethod
    def _add_ticket(graph, ticket_id: int, organization_id: int) -> None:
        graph.tenant.tickets[ticket_id] = {
            **graph.tenant.tickets[101], "id": ticket_id, "subject": f"Ticket {ticket_id}",
            "organization_id": organization_id,
        }
        graph.tenant.comments[ticket_id] = [{"id": ticket_id, "public": True, "attachments": []}]

    @staticmethod
    def _grants(graph, external_id: str) -> set[str]:
        return {p.external_id for p in graph.permissions[external_id]}

    async def test_a_new_ticket_of_an_unanswered_organization_gets_no_org_grant(
        self, graph
    ) -> None:
        """The organization may have stopped sharing tickets: no new access is opened."""
        await self._seed(graph)
        graph.tenant.exported_orgs.discard(9)
        graph.tenant.fail.add("show_organization")
        self._add_ticket(graph, 103, 9)

        await graph.full_sync()

        assert "org_9" in self._grants(graph, "101")
        assert "org_9" not in self._grants(graph, "103")

    async def test_a_ticket_moved_into_an_unanswered_organization_gets_no_org_grant(
        self, graph
    ) -> None:
        """Its stored copy carries another organization's grant, not this one's."""
        graph.tenant.orgs[10] = {**graph.tenant.orgs[9], "id": 10, "name": "Other"}
        graph.tenant.exported_orgs.add(10)
        self._add_ticket(graph, 103, 10)
        await self._seed(graph)
        assert {"org_10"} <= self._grants(graph, "103")
        graph.tenant.exported_orgs.discard(9)
        graph.tenant.fail.add("show_organization")
        graph.tenant.tickets[103] = {
            **graph.tenant.tickets[103], "organization_id": 9,
            "updated_at": "2026-01-03T00:00:00Z",
        }

        await graph.full_sync()

        assert "org_9" in self._grants(graph, "101")
        assert not {"org_9", "org_10"} & self._grants(graph, "103")

    @pytest.mark.parametrize("failing_read", ["get_nodes_by_filters", "get_edge"])
    async def test_a_failed_stored_grant_read_keeps_the_stored_ticket_as_it_is(
        self, graph, mock_tx_store, failing_read
    ) -> None:
        """A store error neither grants nor revokes: the ticket is set aside and retried."""
        await self._seed(graph)
        stored_record = graph.records["101"]
        stored_grants = set(graph.stored_grants[stored_record.id])
        assert "org_9" in stored_grants
        graph.tenant.exported_orgs.discard(9)
        graph.tenant.fail.add("show_organization")
        working = getattr(mock_tx_store, failing_read)

        async def store_down(*args: object, raise_on_error: bool = False, **kwargs: object) -> object:
            # As the real stores: a failed read raises only when asked to, and otherwise reads as absent.
            if raise_on_error:
                raise RuntimeError("store down")
            return [] if failing_read == "get_nodes_by_filters" else None

        setattr(mock_tx_store, failing_read, AsyncMock(side_effect=store_down))

        done, unlinked = await graph.full_sync()

        assert graph.records["101"] is stored_record
        assert graph.stored_grants[stored_record.id] == stored_grants
        assert "101" not in graph.permissions
        assert graph.states[SYNC_POINT_KEY]["pendingTicketIds"] == ["101"]
        assert graph.connector.full_sync_coverage().complete is False
        assert (done, sorted(unlinked)) == (False, [])

        # Once the store answers again the ticket is written with its grant kept.
        setattr(mock_tx_store, failing_read, working)
        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])
        assert "org_9" in self._grants(graph, "101")

    async def test_the_grant_on_any_stored_copy_of_the_org_group_is_kept(
        self, graph, mock_tx_store
    ) -> None:
        """Older syncs left several copies of org_9; only the second has the grant."""
        await self._seed(graph)
        graph.tenant.exported_orgs.discard(9)
        graph.tenant.fail.add("show_organization")
        mock_tx_store.get_nodes_by_filters = AsyncMock(
            return_value=[{"_key": "org_9_stale"}, {"_key": "org_9"}]
        )

        done, _ = await graph.full_sync()

        assert done is True
        assert "org_9" in self._grants(graph, "101")
        assert [call.args[0] for call in mock_tx_store.get_edge.await_args_list] == [
            "org_9_stale", "org_9"
        ]

    async def test_a_new_ticket_of_a_readable_organization_gets_its_org_grant(
        self, graph
    ) -> None:
        await self._seed(graph)
        self._add_ticket(graph, 103, 9)

        await graph.full_sync()

        assert "org_9" in self._grants(graph, "101")
        assert "org_9" in self._grants(graph, "103")

    async def test_an_organization_deleted_at_the_source_loses_its_groups(self, graph) -> None:
        await self._seed(graph)
        del graph.tenant.orgs[9]
        graph.tenant.exported_orgs.discard(9)

        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])
        assert {"org_9", "orgagents_9"}.isdisjoint(graph.user_groups)
        graph.connector.data_entities_processor.note_kept_user_group.assert_not_awaited()

    @pytest.mark.parametrize("unread", ["list_custom_roles", "list_articles"])
    async def test_skips_that_leave_nothing_unwritten_still_unlink_what_is_gone(
        self, graph, unread
    ) -> None:
        """Custom roles only narrow who joins the all-tickets group, which is still
        written; the article list only feeds the vanished-article check."""
        await self._seed(graph)
        graph.tenant.fail.add(unread)
        graph.connector.notify.reset_mock()

        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])
        assert [
            call.kwargs["title"] for call in graph.connector.notify.await_args_list
            if call.kwargs["severity"] == NotificationSeverity.WARNING
        ] == ["Zendesk sync skipped some data"]

    @staticmethod
    def _change_in_the_last_minute(graph, *ticket_ids: int) -> None:
        for ticket_id in ticket_ids:
            graph.tenant.tickets[ticket_id] = {
                **graph.tenant.tickets[ticket_id], "updated_at": "2026-01-03T00:00:00Z",
            }
        graph.tenant.just_changed.update(ticket_ids)

    async def test_a_ticket_changed_in_the_last_minute_keeps_its_links(self, graph) -> None:
        """The export leaves out the last minute; the ticket and its attachment are still there."""
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)

        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])
        assert "org_9" in self._grants(graph, "101")

    async def test_tickets_left_out_of_the_export_are_looked_up_a_hundred_at_a_time(
        self, graph
    ) -> None:
        for ticket_id in range(201, 351):
            self._add_ticket(graph, ticket_id, 9)
        await self._seed(graph)
        self._change_in_the_last_minute(graph, *range(201, 351))

        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])
        assert graph.connector.data_source.show_multiple_tickets.await_count == 2
        graph.connector.data_source.show_ticket.assert_not_awaited()

    async def test_a_failed_lookup_of_a_ticket_left_out_of_the_export_unlinks_nothing_still_there(
        self, graph
    ) -> None:
        await self._seed(graph)
        stored_record = graph.records["101"]
        self._change_in_the_last_minute(graph, 101)
        graph.tenant.fail.update({"show_multiple_tickets", "show_ticket"})

        done, unlinked = await graph.full_sync()

        # 102 was in the same unanswered lookup, so nothing says it is gone yet.
        assert done is True
        assert sorted(unlinked) == []
        assert graph.records["101"] is stored_record

        graph.tenant.fail.clear()
        done, unlinked = await graph.full_sync()

        assert done is True
        assert (sorted(unlinked - self.GONE), sorted(unlinked & self.GONE)) == ([], ["record:102"])

    async def test_a_ticket_left_out_of_the_export_and_unanswered_is_retried_by_id(self, graph) -> None:
        """Kept as stored, it still holds what the model it was written by kept; the retry by id rewrites it (or,
        gone, removes it) and clears its projection, after the model was recorded."""
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        graph.tenant.fail.add("show_multiple_tickets")

        done, unlinked = await graph.full_sync()

        assert (done, sorted(unlinked)) == (True, [])
        assert graph.states[SYNC_POINT_KEY]["grantModel"] == TICKET_GRANT_MODEL
        assert {"101", "102"} <= set(graph.states[SYNC_POINT_KEY]["pendingTicketIds"])

    async def test_a_ticket_looked_up_by_id_grants_the_people_only_that_answer_names(
        self, graph
    ) -> None:
        await self._seed(graph)
        graph.tenant.named_only_by_id.append({
            "id": 60, "email": "cc@client.com", "name": "CC", "role": "end-user",
            "organization_id": 9,
        })
        graph.tenant.tickets[101]["collaborator_ids"] = [60]
        self._change_in_the_last_minute(graph, 101)
        on_new_user_groups = graph.connector.data_entities_processor.on_new_user_groups
        on_new_user_groups.reset_mock()

        done, unlinked = await graph.full_sync()

        assert (done, sorted(unlinked)) == (True, ["record:102"])
        assert {p.email for p in graph.permissions["101"]} >= {"cc@client.com", "cust@client.com"}
        assert "cc@client.com" in {
            user.email
            for call in on_new_user_groups.await_args_list
            if call.kwargs.get("replace_members") is False
            for group, users in call.args[0]
            if group.source_user_group_id == "org_9"
            for user in users
        }

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(lambda ticket: {"users": []}, id="no-tickets-key"),
            pytest.param(lambda ticket: {"tickets": None}, id="tickets-null"),
            pytest.param(lambda ticket: {"tickets": ticket}, id="tickets-not-a-list"),
            pytest.param(lambda ticket: {"tickets": [ticket, None]}, id="null-entry"),
            pytest.param(lambda ticket: {"tickets": [ticket, "102"]}, id="non-object-entry"),
            pytest.param(
                lambda ticket: {"tickets": [ticket, {"subject": "x"}]}, id="entry-without-id"
            ),
            pytest.param(
                lambda ticket: {"tickets": [ticket, {"id": None}]}, id="entry-with-null-id"
            ),
        ],
    )
    async def test_a_malformed_lookup_answer_unlinks_nothing_still_there(
        self, graph, answer
    ) -> None:
        """An answer that cannot be read whole says nothing about the tickets it was asked for."""
        await self._seed(graph)
        stored_record = graph.records["101"]
        self._change_in_the_last_minute(graph, 101)
        graph.connector.data_source.show_multiple_tickets = AsyncMock(
            return_value=_make_response(data=answer(graph.tenant.tickets[101]))
        )

        done, unlinked = await graph.full_sync()

        # 102 is gone at the source, but this answer does not say so.
        assert (done, unlinked) == (True, set())
        assert graph.records["101"] is stored_record

    async def test_an_empty_lookup_answer_means_the_tickets_are_gone(self, graph) -> None:
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        graph.connector.data_source.show_multiple_tickets = AsyncMock(
            return_value=_make_response(data={"tickets": []})
        )

        done, unlinked = await graph.full_sync()

        assert done is True
        assert sorted(unlinked) == [
            "record:101", "record:102", "record:ticket_101_comment_5_attachment_88",
        ]

    async def test_a_pending_ticket_the_retry_rewrote_is_not_looked_up_again(self, graph) -> None:
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        graph.states.clear()
        graph.states[SYNC_POINT_KEY] = {"pendingTicketIds": ["101"]}

        await graph.connector.run_sync()

        assert graph.connector._rebuild_ticket_edges is True
        show_many = graph.connector.data_source.show_multiple_tickets
        assert [call.kwargs["ids"] for call in show_many.await_args_list] == ["102"]

    async def test_a_stored_ticket_with_a_non_numeric_id_is_left_to_the_unlink(
        self, graph
    ) -> None:
        await self._seed(graph)
        graph.records["legacy-1"] = graph.records["101"].model_copy(
            update={"id": "rec-legacy-1", "external_record_id": "legacy-1"}
        )
        self._change_in_the_last_minute(graph, 101)

        done, unlinked = await graph.full_sync()

        assert (done, sorted(unlinked)) == (True, ["record:102", "record:legacy-1"])
        show_many = graph.connector.data_source.show_multiple_tickets
        assert [call.kwargs["ids"] for call in show_many.await_args_list] == ["101,102"]

    async def test_a_ticket_looked_up_by_id_and_now_deleted_is_removed(self, graph) -> None:
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        graph.tenant.tickets[101]["status"] = "deleted"
        graph.connector.data_entities_processor.note_kept_records.reset_mock()

        done, unlinked = await graph.full_sync()

        assert done is True
        assert {"101", "ticket_101_comment_5_attachment_88"}.isdisjoint(graph.records)
        assert sorted(unlinked) == ["record:102"]
        graph.connector.data_entities_processor.note_kept_records.assert_not_called()

    async def test_comments_failing_for_a_ticket_looked_up_by_id_owes_a_full_sync(
        self, graph
    ) -> None:
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        graph.tenant.fail_comments_of.add(101)
        graph.connector.notify.reset_mock()

        done, unlinked = await graph.full_sync()

        assert (done, sorted(unlinked)) == (False, [])
        assert "101" in graph.states[SYNC_POINT_KEY]["pendingTicketIds"]
        assert [
            call.kwargs["title"] for call in graph.connector.notify.await_args_list
            if call.kwargs["severity"] == NotificationSeverity.WARNING
        ] == ["Zendesk sync skipped some data"]

    async def test_a_failed_keep_of_an_unanswered_ticket_unlinks_nothing(self, graph) -> None:
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        graph.tenant.fail.add("show_multiple_tickets")
        graph.connector.data_entities_processor.note_kept_records = MagicMock(
            side_effect=RuntimeError("store unavailable")
        )

        done, unlinked = await graph.full_sync()

        assert graph.connector.full_sync_coverage().complete is False
        assert (done, sorted(unlinked)) == (False, [])

    async def test_an_unreadable_ticket_listing_unlinks_nothing(
        self, graph, mock_tx_store
    ) -> None:
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        working = mock_tx_store.get_records_by_record_type.side_effect

        async def tickets_unreadable(connector_id, record_type):
            if record_type == RecordType.TICKET.value:
                raise RuntimeError("store down")
            return await working(connector_id, record_type)

        mock_tx_store.get_records_by_record_type = AsyncMock(side_effect=tickets_unreadable)

        done, unlinked = await graph.full_sync()

        assert (done, sorted(unlinked)) == (False, [])
        graph.connector.data_source.show_multiple_tickets.assert_not_awaited()
        # Recorded as current, the tickets the export left out would never be looked up again.
        assert graph.states.get(SYNC_POINT_KEY, {}).get("grantModel") != TICKET_GRANT_MODEL
        assert graph.connector._ticket_sync_complete is False

    @pytest.mark.parametrize("before", [
        pytest.param({"grantModel": 2}, id="older-model"),
        pytest.param({"grantModel": None, "lastCursor": "c1"}, id="after-an-interrupted-rebuild"),
    ])
    async def test_a_model_refresh_settles_the_tickets_its_export_left_out(self, graph, before) -> None:
        """A refresh, like a rebuild, must rewrite or remove every stored ticket the older model wrote, and no
        unlink follows it: 101 changed in the last minute is rewritten and cleared, 102 gone at the source is
        deleted."""
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        graph.states[SYNC_POINT_KEY] = {**graph.states[SYNC_POINT_KEY], **before}
        processor = graph.connector.data_entities_processor
        processor.clear_projected_properties.reset_mock()
        record_101 = graph.records["101"].id

        await graph.connector.run_sync()

        assert graph.connector._rebuild_ticket_edges is False
        show_many = graph.connector.data_source.show_multiple_tickets
        assert [call.kwargs["ids"] for call in show_many.await_args_list] == ["101,102"]
        assert "102" not in graph.records and "101" in graph.records
        assert record_101 in {
            record_id for call in processor.clear_projected_properties.await_args_list for record_id in call.args[0]
        }
        assert graph.states[SYNC_POINT_KEY]["grantModel"] == TICKET_GRANT_MODEL

    async def test_a_model_refresh_whose_delete_of_a_gone_ticket_failed_stays_owed(self, graph) -> None:
        """The processor answers a failed delete instead of raising; taken as done, 102 would stay stored and no
        later run would look for it."""
        await self._seed(graph)
        graph.states[SYNC_POINT_KEY] = {**graph.states[SYNC_POINT_KEY], "grantModel": 2}
        processor = graph.connector.data_entities_processor
        processor.on_records_deleted_cascade = AsyncMock(return_value={"success": False, "reason": "store down"})

        await graph.connector.run_sync()

        assert graph.states[SYNC_POINT_KEY]["grantModel"] == 2
        assert "102" in graph.states[SYNC_POINT_KEY]["pendingTicketIds"]
        assert graph.connector._ticket_sync_complete is False

    @staticmethod
    def _schema_refuses(graph, external_id: str, *, quarantine: bool = True) -> None:
        """The processor writes every record but ``external_id``'s: quarantined, or, with ``quarantine`` off,
        skipped as one in the trash or owned elsewhere is."""
        processor = graph.connector.data_entities_processor
        write = processor.on_new_records.side_effect

        async def on_new_records(batch, *, report=False, **kwargs):
            refused = [record.id for record, _ in batch if record.external_record_id == external_id]
            kept = [(record, grants) for record, grants in batch if record.external_record_id != external_id]
            saved = await write(kept, **kwargs) if kept else []
            if not report:
                return saved
            return SavedRecords(saved, refused if quarantine else [])

        processor.on_new_records = AsyncMock(side_effect=on_new_records)

    async def test_a_quarantined_ticket_loses_its_old_copy_and_the_model_is_recorded(self, graph) -> None:
        """Its stored copy was written by the older model; served, it could show what the current one withholds,
        and the refusal repeats every run."""
        await self._seed(graph)
        graph.states[SYNC_POINT_KEY] = {**graph.states[SYNC_POINT_KEY], "grantModel": 2}
        self._schema_refuses(graph, "101")

        await graph.connector.run_sync()

        assert {"101", "ticket_101_comment_5_attachment_88"}.isdisjoint(graph.records)
        assert graph.states[SYNC_POINT_KEY]["grantModel"] == TICKET_GRANT_MODEL
        assert "101" not in graph.states[SYNC_POINT_KEY]["pendingTicketIds"]

    async def test_a_quarantined_ticket_whose_old_copy_cannot_be_deleted_keeps_the_model_owed(
        self, graph
    ) -> None:
        await self._seed(graph)
        graph.states[SYNC_POINT_KEY] = {**graph.states[SYNC_POINT_KEY], "grantModel": 2}
        self._schema_refuses(graph, "101")
        processor = graph.connector.data_entities_processor
        delete = processor.on_records_deleted_cascade.side_effect
        stored_101 = graph.records["101"].id

        async def refuse_101(record_ids, connector_id, **kwargs):
            if stored_101 in record_ids:
                return {"success": False, "reason": "store down"}
            return await delete(record_ids, connector_id, **kwargs)

        processor.on_records_deleted_cascade = AsyncMock(side_effect=refuse_101)

        await graph.connector.run_sync()

        assert "101" in graph.records
        assert graph.states[SYNC_POINT_KEY]["grantModel"] == 2
        assert "101" in graph.states[SYNC_POINT_KEY]["pendingTicketIds"]
        assert graph.connector._ticket_sync_complete is False

    async def test_a_ticket_skipped_on_purpose_is_neither_deleted_nor_retried(self, graph) -> None:
        """In the trash or owned elsewhere: the processor left it out by design, and a retry would skip it again."""
        await self._seed(graph)
        graph.states[SYNC_POINT_KEY] = {**graph.states[SYNC_POINT_KEY], "grantModel": 2}
        self._schema_refuses(graph, "101", quarantine=False)

        await graph.connector.run_sync()

        assert "101" in graph.records
        assert graph.states[SYNC_POINT_KEY]["grantModel"] == TICKET_GRANT_MODEL
        assert "101" not in graph.states[SYNC_POINT_KEY]["pendingTicketIds"]

    async def test_a_model_refresh_that_cannot_list_stored_tickets_stays_owed(
        self, graph, mock_tx_store
    ) -> None:
        await self._seed(graph)
        graph.states[SYNC_POINT_KEY] = {**graph.states[SYNC_POINT_KEY], "grantModel": 2}
        working = mock_tx_store.get_records_by_record_type.side_effect

        async def tickets_unreadable(connector_id, record_type):
            if record_type == RecordType.TICKET.value:
                raise RuntimeError("store down")
            return await working(connector_id, record_type)

        mock_tx_store.get_records_by_record_type = AsyncMock(side_effect=tickets_unreadable)

        await graph.connector.run_sync()

        assert graph.states[SYNC_POINT_KEY]["grantModel"] == 2
        assert await graph.connector._ticket_grants_outdated() is True

        # The next run, with the store readable again, does the refresh it still owes and records the model.
        mock_tx_store.get_records_by_record_type = AsyncMock(side_effect=working)
        await graph.connector.run_sync()

        assert graph.states[SYNC_POINT_KEY]["grantModel"] == TICKET_GRANT_MODEL
        assert await graph.connector._ticket_grants_outdated() is False

    @pytest.mark.parametrize("owed", [True, False])
    async def test_chunk_one_coverage_still_owed_reads_every_ticket(self, graph, owed: bool) -> None:
        """A full read that left a ticket to retry recorded the model as current; once the retries drain, only another
        full read can index the custom fields."""
        await self._seed(graph)
        saved = {**graph.states[SYNC_POINT_KEY], "lastEndTime": 1_700_000_000, "lastCursor": "saved-cursor"}
        graph.states[SYNC_POINT_KEY] = saved
        connector = graph.connector
        connector._ticket_field_coverage_owed = AsyncMock(return_value=owed)
        connector._record_ticket_field_coverage = AsyncMock()
        export = connector.data_source.incremental_tickets
        export.reset_mock()

        await connector.run_sync()

        connector._record_ticket_field_coverage.assert_awaited_once_with(every_ticket_read=owed)
        # Recorded as every ticket read, the export must really start from the beginning, not the saved checkpoint.
        first = export.await_args_list[0].kwargs
        if owed:
            assert (first["start_time"], first["cursor"]) == (DEFAULT_INCREMENTAL_START_TIME, None)
        else:
            assert (first["start_time"], first["cursor"]) == (1_700_000_000, "saved-cursor")

    async def test_a_ticket_left_out_and_gone_at_lookup_is_still_unlinked(self, graph) -> None:
        self._add_ticket(graph, 103, 9)
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101, 103)
        del graph.tenant.tickets[103]
        graph.connector.data_entities_processor.note_kept_records.reset_mock()

        done, unlinked = await graph.full_sync()

        assert done is True
        assert sorted(unlinked) == ["record:102", "record:103"]
        show_many = graph.connector.data_source.show_multiple_tickets
        assert [call.kwargs["ids"] for call in show_many.await_args_list] == ["101,102,103"]
        graph.connector.data_entities_processor.note_kept_records.assert_not_called()

    async def test_tickets_the_export_returned_are_not_looked_up_again(self, graph) -> None:
        assert (await graph.full_sync()) == (True, set())

        done, unlinked = await graph.full_sync()

        assert (done, unlinked) == (True, set())
        graph.connector.data_source.show_multiple_tickets.assert_not_awaited()

    async def test_an_incremental_sync_does_not_look_up_stored_tickets(
        self, graph, mock_tx_store
    ) -> None:
        await self._seed(graph)
        self._change_in_the_last_minute(graph, 101)
        mock_tx_store.get_records_by_record_type.reset_mock()

        await graph.connector.run_sync()

        assert graph.connector._rebuild_ticket_edges is False
        assert RecordType.TICKET.value not in [
            call.args[1] for call in mock_tx_store.get_records_by_record_type.await_args_list
        ]
        graph.connector.data_source.show_multiple_tickets.assert_not_awaited()

    async def test_coverage_resets_each_run(self, graph) -> None:
        graph.tenant.fail.add("list_categories")
        await graph.connector.run_sync()
        assert graph.connector.full_sync_coverage().complete is False

        graph.tenant.fail.clear()
        await graph.connector.run_sync()

        assert graph.connector.full_sync_coverage().complete is True


def test_full_sync_coverage_is_complete_before_any_skip(zendesk_connector) -> None:
    assert zendesk_connector.full_sync_coverage().complete is True

    zendesk_connector._skip("custom role access", left_unread=False)
    assert zendesk_connector.full_sync_coverage().complete is True

    zendesk_connector._skip("tickets")
    assert zendesk_connector.full_sync_coverage().complete is False
    assert zendesk_connector._skipped_this_sync == ["custom role access", "tickets"]


class TestEndUserGrantsNameTheAccount:
    """A grant to a re-used address is written only when it names the account holding it now, so end-user grants
    carry the Zendesk user id the ticket names, and every end user a page names goes through the address check."""

    def test_an_end_user_grant_names_the_zendesk_user_the_ticket_names(self, zendesk_connector) -> None:
        zendesk_connector._user_data = lambda uid: {"id": uid, "email": f"cc{uid}@acme.com"}
        perms = zendesk_connector._record_permissions(
            7, {"email": "req@acme.com"}, requester_id=41, collaborators=[42],
        )
        users = {(p.email, p.external_id) for p in perms if p.entity_type == EntityType.USER}
        assert users == {("req@acme.com", "41"), ("cc42@acme.com", "42")}
        sideloaded = zendesk_connector._record_permissions(7, {"id": 43, "email": "side@acme.com"})
        assert [(p.email, p.external_id) for p in sideloaded if p.entity_type == EntityType.USER] == [
            ("side@acme.com", "43")
        ]

    @staticmethod
    def _accounts(connector, processor):
        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )
        from tests.support.in_memory_config import InMemoryConfigService

        processor.get_app_user_links = AsyncMock(return_value=[])
        processor.remove_user_access_to_connector = AsyncMock(return_value=2)
        connector.source_accounts = SourceAccounts(processor, "zd-conn-1", InMemoryConfigService(), logging.getLogger("t"))
        return connector.source_accounts

    @staticmethod
    def _end_user(user_id: int, email: str = "end@example.com", **extra: object) -> dict:
        return {"users": [{"id": user_id, "email": email, "role": "end-user", **extra}]}

    async def test_an_end_user_who_takes_an_end_users_address_takes_only_its_own_grants(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        accounts = self._accounts(zendesk_connector, mock_data_entities_processor)
        await zendesk_connector._cache_sideloads(self._end_user(900))
        mock_data_entities_processor.remove_user_access_to_connector.assert_not_awaited()

        await zendesk_connector._cache_sideloads(self._end_user(950))       # the address passed to another end user

        mock_data_entities_processor.remove_user_access_to_connector.assert_awaited_once()
        assert mock_data_entities_processor.remove_user_access_to_connector.await_args.args[:2] == (
            "zd-conn-1", "end@example.com")
        assert accounts.holds("end@example.com", "950") and not accounts.holds("end@example.com", "900")
        await zendesk_connector._cache_sideloads(self._end_user(900, active=False))   # deleted: never takes it back
        await zendesk_connector._cache_sideloads(self._end_user(900, suspended=True))
        assert accounts.holds("end@example.com", "950") and not accounts.holds("end@example.com", "900")

    async def test_without_a_licence_a_failed_account_read_does_not_stop_the_page(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        """No grant is written without a licence, so the end-user check is skipped and the page's tickets still sync."""
        zendesk_connector.source_accounts = MagicMock(before_grants=AsyncMock(return_value=False))
        mock_data_entities_processor.skips_permission_writes = AsyncMock(return_value=True)

        await zendesk_connector._cache_sideloads(self._end_user(900))

        zendesk_connector.source_accounts.before_grants.assert_not_awaited()
        assert "900" in zendesk_connector._sideloaded_users

        mock_data_entities_processor.skips_permission_writes = AsyncMock(return_value=False)
        with pytest.raises(RuntimeError, match="stored users could not be read"):
            await zendesk_connector._cache_sideloads(self._end_user(901))

    async def test_an_end_user_who_takes_an_agents_address_gets_its_own_grants_once(
        self, zendesk_connector, mock_data_entities_processor
    ) -> None:
        from app.connectors.core.base.data_processor.source_accounts import (
            SourceAccounts,
        )

        accounts = self._accounts(zendesk_connector, mock_data_entities_processor)
        agent = AppUser(app_name=Connectors.ZENDESK, connector_id="zd-conn-1", source_user_id="1",
                        email="agent@acme.com", full_name="agent")
        assert await accounts.before_link([agent])                           # the agent listing

        await zendesk_connector._cache_sideloads(self._end_user(31, "agent@acme.com"))
        for page in range(3):                                                 # later pages
            await zendesk_connector._cache_sideloads({"users": [
                {"id": 31, "email": "agent@acme.com", "role": "end-user"},
                {"id": 100 + page, "email": f"other{page}@example.com", "role": "end-user"}]})
        zendesk_connector.source_accounts = SourceAccounts(                  # the next run
            mock_data_entities_processor, "zd-conn-1", accounts.config_service, logging.getLogger("t"))
        await zendesk_connector._cache_sideloads(self._end_user(31, "agent@acme.com"))

        mock_data_entities_processor.remove_user_access_to_connector.assert_awaited_once()
        await zendesk_connector.source_accounts.ensure_loaded()
        assert zendesk_connector.source_accounts.holds("agent@acme.com", "31")
        assert not zendesk_connector.source_accounts.holds("agent@acme.com", "1")
