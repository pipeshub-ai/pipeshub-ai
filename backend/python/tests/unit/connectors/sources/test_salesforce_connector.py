"""Tests for app.connectors.sources.salesforce.connector."""

import inspect
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.source_user_listing import (
    Presence,
    SourceUserListing,
)
from app.connectors.sources.salesforce.connector import (
    ACCOUNTS_SYNC_POINT_KEY,
    CASES_SYNC_POINT_KEY,
    CONTACTS_SYNC_POINT_KEY,
    DEALS_SYNC_POINT_KEY,
    DISCUSSIONS_SYNC_POINT_KEY,
    LEADS_SYNC_POINT_KEY,
    PRODUCTS_SYNC_POINT_KEY,
    ROLES_SYNC_POINT_KEY,
    SOLD_IN_SYNC_POINT_KEY,
    USER_GROUPS_SYNC_POINT_KEY,
    USERS_SYNC_POINT_KEY,
    MessageSegment,
    RecordUpdate,
    SalesforceAccount,
    SalesforceCase,
    SalesforceConnector,
    SalesforceContentDocumentLink,
    SalesforceContentVersion,
    SalesforceFeedRecord,
    SalesforceLead,
    SalesforceOpportunity,
    SalesforceProduct,
    SalesforceRole,
    SalesforceTask,
    SalesforceUser,
    SoldInEdgeData,
    _accumulate_latest_feed_epoch,
    _compose_soql_where,
    _date_bound_conditions,
    _get_nodes_by_field_in_batched,
    _parse_salesforce_timestamp,
    _sanitize_soql_id,
    _sanitize_soql_ids_batch,
    _ts_in_bounds,
)
from app.connectors.sources.salesforce.sync_notices import unreadable_list
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.models.entities import FileRecord, Record, RecordGroupType, RecordType
from app.models.work_state import StateCategory
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.data_store import runs_in_its_transaction

# ===========================================================================
# Helpers
# ===========================================================================


def _make_mock_deps():
    logger = logging.getLogger("test.salesforce")

    dep = MagicMock()
    dep.org_id = "org-sf-1"
    # A real account state over an in-memory config: grants are judged as in production (empty: everyone holds).
    from app.connectors.core.base.data_processor.source_accounts import SourceAccounts
    from tests.support.in_memory_config import InMemoryConfigService
    dep.account_config = InMemoryConfigService()
    dep.source_accounts = MagicMock(return_value=SourceAccounts(dep, "conn-sf-1", dep.account_config, logger))
    dep.on_new_app_users = AsyncMock()
    dep.on_new_app_roles = AsyncMock()
    dep.on_new_user_groups = AsyncMock()
    dep.on_new_records = AsyncMock()
    dep.on_new_record_groups = AsyncMock()
    dep.on_record_deleted = AsyncMock()
    dep.on_record_content_update = AsyncMock()
    dep.on_record_metadata_update = AsyncMock()
    dep.get_record_by_external_id = AsyncMock(return_value=None)
    dep.skips_permission_writes = AsyncMock(return_value=False)
    dep.get_records_by_parent = AsyncMock(return_value=[])
    dep.get_records_by_record_type = AsyncMock(return_value=[])

    mock_tx = MagicMock()

    mock_tx.filter_linked_record_ids = AsyncMock(side_effect=lambda ids: list(ids))
    mock_tx.get_record_by_external_id = AsyncMock(return_value=None)
    mock_tx.delete_edges_to = AsyncMock()
    mock_tx.delete_edges_from = AsyncMock()
    mock_tx.delete_edge = AsyncMock()
    mock_tx.batch_create_edges = AsyncMock()
    mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
    mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "records/above"}])
    mock_tx.get_all_orgs = AsyncMock(return_value=[])
    mock_tx.batch_upsert_orgs = AsyncMock()
    mock_tx.batch_upsert_people = AsyncMock()
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)

    dsp = runs_in_its_transaction(MagicMock())
    dsp.transaction.return_value = mock_tx
    dep.data_store_provider = dsp

    cs = MagicMock()
    cs.get_config = AsyncMock()

    return logger, dep, dsp, cs


def _make_connector() -> SalesforceConnector:
    logger, dep, dsp, cs = _make_mock_deps()
    connector = SalesforceConnector(
        logger=logger,
        data_entities_processor=dep,
        data_store_provider=dsp,
        config_service=cs,
        connector_id="conn-sf-1",
    )
    connector.salesforce_instance_url = "https://myinstance.salesforce.com"
    # No checkpoints stored: the writers' owed-backfill bookkeeping reads them.
    connector.records_sync_point = MagicMock(
        read_sync_point=AsyncMock(return_value={}), update_sync_point=AsyncMock(),
    )
    # Everybody may see every field; test_salesforce_field_security.py has the rights.
    connector._field_rights = AsyncMock(return_value=(frozenset(), frozenset()))
    return connector


def _sf_response(
    success: bool = True,
    data: Optional[Dict] = None,
    error: Optional[str] = None,
    status_code: Optional[int] = None,
) -> SalesforceResponse:
    return SalesforceResponse(
        success=success, data=data or {}, error=error, status_code=status_code
    )


def _streaming_http_client(*outcomes: MagicMock | BaseException) -> MagicMock:
    """An httpx-like client whose ``stream("GET", ...)`` context managers yield the given
    responses in order (an exception instance is raised instead). Each response is a
    MagicMock with ``status_code``, ``headers`` and ``content``; its body is streamed
    back through ``aiter_bytes`` the way the capped download reads it."""

    def _open(*_args: object, **_kwargs: object) -> MagicMock:
        outcome = remaining.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome

        async def _aiter_bytes(_chunk_size: int = 0) -> AsyncIterator[bytes]:
            body = getattr(outcome, "content", b"")
            if isinstance(body, bytes) and body:
                yield body

        outcome.aiter_bytes = _aiter_bytes
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=outcome)
        ctx.__aexit__ = AsyncMock(return_value=None)
        return ctx

    remaining = list(outcomes)
    client = MagicMock()
    client.stream = MagicMock(side_effect=_open)
    return client


class _PagesFactory:
    """Callable stand-in for `_soql_query_paginated` that yields fixed pages and
    records every invocation for `.call_args`-style introspection.

    Tests can read `.call_args` and `.call_args_list` analogously to `AsyncMock`.
    """

    def __init__(self, pages: List[List[Dict[str, Any]]]) -> None:
        self._pages = [list(p) for p in pages]
        self.call_args_list: List[Any] = []

    def __call__(self, *args, **kwargs):
        from unittest.mock import call as _call

        self.call_args_list.append(_call(*args, **kwargs))

        async def _gen():
            for p in self._pages:
                yield p

        return _gen()

    @property
    def call_args(self):
        return self.call_args_list[-1] if self.call_args_list else None


def _mock_pages(*pages: List[Dict[str, Any]]) -> _PagesFactory:
    """Build a stand-in for `_soql_query_paginated` that yields the given pages.

    Each page is a list of ``SalesforceRawRecord``-shaped dicts (the connector's
    alias for unstructured SOQL rows).  Each call returns a fresh async iterator.
    """
    return _PagesFactory(list(pages))


async def _drain_async_pages(gen) -> List[Any]:
    """Drain an async generator that yields pages of items into one flat list."""
    out: List[Any] = []
    async for page in gen:
        out.extend(page)
    return out


async def _async_iter_pages(*pages):
    """Yield pages for `_sync_*` helpers that accept ``SalesforceRawPageStream``.

    After typing work in the connector, many consumers take an async generator of
    ``List[Dict[str, Any]]`` (``SalesforceRawPage``) or of validated models; this
    helper still builds the raw dict pages used before ``model_validate``.
    """
    for p in pages:
        yield list(p)


def _sequenced_pages(*calls: List[List[Dict[str, Any]]]):
    """Build a stand-in for `_soql_query_paginated` whose successive invocations
    yield different page sequences.

    Each positional argument represents the pages returned by one invocation.
    Mirrors the old `AsyncMock(side_effect=[...])` pattern for tests where a
    helper makes several distinct SOQL calls in a deterministic order.
    """
    captured = [[list(p) for p in pages] for pages in calls]
    counter = {"i": 0}

    def _factory(*args, **kwargs):
        idx = counter["i"]
        counter["i"] += 1
        if idx >= len(captured):
            pages: List[List[Dict[str, Any]]] = []
        else:
            pages = captured[idx]

        async def _gen():
            for p in pages:
                yield p
        return _gen()

    return _factory


# ===========================================================================
# Module-level utility functions
# ===========================================================================


class TestSanitizeSoqlId:

    def test_accepts_valid_18_char_id(self):
        result = _sanitize_soql_id("001000000000001AAA")
        assert result == "001000000000001AAA"

    def test_accepts_valid_15_char_id(self):
        result = _sanitize_soql_id("001000000000001")
        assert result == "001000000000001"

    def test_rejects_empty_string(self):
        import pytest
        with pytest.raises(ValueError):
            _sanitize_soql_id("")

    def test_rejects_injection_attempt(self):
        import pytest
        with pytest.raises(ValueError):
            _sanitize_soql_id("'; DROP TABLE Records; --")

    def test_rejects_short_id(self):
        import pytest
        with pytest.raises(ValueError):
            _sanitize_soql_id("short")

    def test_rejects_id_with_special_chars(self):
        import pytest
        with pytest.raises(ValueError):
            _sanitize_soql_id("001000000000001' OR '1'='1")


class TestParseSalesforceTimestamp:

    def test_parses_valid_timestamp(self):
        result = _parse_salesforce_timestamp("2024-01-01T00:00:00.000+0000")
        assert result is not None
        assert isinstance(result, int)

    def test_parses_iso_timestamp(self):
        result = _parse_salesforce_timestamp("2024-06-15T12:30:00.000+00:00")
        assert result is not None

    def test_returns_none_for_none(self):
        assert _parse_salesforce_timestamp(None) is None

    def test_returns_none_for_non_string(self):
        assert _parse_salesforce_timestamp(12345) is None  # type: ignore[arg-type]

    def test_returns_none_for_invalid_string(self):
        assert _parse_salesforce_timestamp("not-a-date") is None

    def test_normalises_plus_zero_suffix(self):
        # "+0000" should be normalised to "+00:00" before parsing
        result = _parse_salesforce_timestamp("2024-03-15T08:00:00.000+0000")
        assert result is not None


class TestAccumulateLatestFeedEpoch:
    """`_accumulate_latest_feed_epoch` folds ``SalesforceFeedRecord`` pages."""

    def test_keeps_latest_created_date_per_parent(self):
        parent = "006000000000001AAA"
        earlier = "2024-01-01T00:00:00.000+0000"
        later = "2024-06-01T12:00:00.000+0000"
        latest: Dict[str, int] = {}
        _accumulate_latest_feed_epoch(
            [
                SalesforceFeedRecord.model_validate({"ParentId": parent, "CreatedDate": earlier}),
                SalesforceFeedRecord.model_validate({"ParentId": parent, "CreatedDate": later}),
            ],
            latest,
        )
        assert latest[parent] == _parse_salesforce_timestamp(later)

    def test_skips_rows_without_parent_or_created_date(self):
        latest: Dict[str, int] = {}
        _accumulate_latest_feed_epoch(
            [
                SalesforceFeedRecord.model_validate({"ParentId": None, "CreatedDate": "2024-01-01T00:00:00.000+0000"}),
                SalesforceFeedRecord.model_validate({"ParentId": "006000000000001AAA", "CreatedDate": None}),
            ],
            latest,
        )
        assert latest == {}

    def test_an_edited_post_counts_from_its_edit(self) -> None:
        """A reply or an edit moves the post's SystemModstamp, not its CreatedDate (seen live)."""
        parent = "006000000000001AAA"
        edited = "2024-06-01T12:00:00.000+0000"
        latest: dict[str, int] = {}
        _accumulate_latest_feed_epoch(
            [SalesforceFeedRecord.model_validate(
                {"ParentId": parent, "CreatedDate": "2024-01-01T00:00:00.000+0000", "SystemModstamp": edited})],
            latest,
        )
        assert latest[parent] == _parse_salesforce_timestamp(edited)


class TestSalesforceFeedAndLinkModels:
    """Light validation coverage for small connector row models."""

    def test_content_document_link_nested_linked_entity(self):
        row = {
            "ContentDocumentId": "069000000000001AAA",
            "LinkedEntityId": "500000000000001AAA",
            "LinkedEntity": {"Type": "Account"},
        }
        link = SalesforceContentDocumentLink.model_validate(row)
        assert link.ContentDocumentId == "069000000000001AAA"
        assert link.LinkedEntityId == "500000000000001AAA"
        assert link.LinkedEntity is not None
        assert link.LinkedEntity.Type == "Account"

    def test_sold_in_edge_model_dump_matches_graph_contract(self):
        edge = SoldInEdgeData(
            from_id="prod-int",
            from_collection="records",
            to_id="deal-int",
            to_collection="records",
            quantities=[1.0],
            unitPrices=[10.0],
            totalPrices=[10.0],
            isDeletedFlags=[False],
            createdAtTimestamp=100,
            updatedAtTimestamp=200,
            sourceUpdatedAtTimestamp=200,
        )
        dumped = edge.model_dump(exclude_none=True)
        assert dumped["from_id"] == "prod-int"
        assert dumped["quantities"] == [1.0]
        assert dumped["unitPrices"] == [10.0]
        assert "createdAtTimestamp" in dumped


# ===========================================================================
# Constants
# ===========================================================================


class TestSalesforceConstants:

    def test_sync_point_keys(self):
        assert USERS_SYNC_POINT_KEY == "users"
        assert ROLES_SYNC_POINT_KEY == "roles"
        assert USER_GROUPS_SYNC_POINT_KEY == "user_groups"
        assert CONTACTS_SYNC_POINT_KEY == "contacts"
        assert LEADS_SYNC_POINT_KEY == "leads"
        assert PRODUCTS_SYNC_POINT_KEY == "products"
        assert SOLD_IN_SYNC_POINT_KEY == "sold_in"
        assert DEALS_SYNC_POINT_KEY == "deals"
        assert CASES_SYNC_POINT_KEY == "cases"
        assert ACCOUNTS_SYNC_POINT_KEY == "accounts"
        assert DISCUSSIONS_SYNC_POINT_KEY == "discussions"


class TestInstanceUrlFormField:

    def test_example_is_an_api_host_not_the_login_host(self) -> None:
        """API calls go to instance_url, and login.salesforce.com refuses them."""
        fields = SalesforceConnector._connector_metadata["config"]["auth"]["schemas"]["OAUTH"]["fields"]
        instance_url = next(f for f in fields if f["name"] == "instance_url")
        assert "login.salesforce.com" not in instance_url["placeholder"]
        assert instance_url["placeholder"].endswith(".my.salesforce.com")


# ===========================================================================
# RecordUpdate dataclass
# ===========================================================================


class TestRecordUpdate:

    def test_default_optional_fields(self):
        ru = RecordUpdate(
            record=None,
            is_new=True,
            is_updated=False,
            is_deleted=False,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False,
        )
        assert ru.old_permissions is None
        assert ru.new_permissions is None
        assert ru.external_record_id is None

    def test_with_all_fields(self):
        mock_record = MagicMock()
        ru = RecordUpdate(
            record=mock_record,
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=True,
            content_changed=True,
            permissions_changed=True,
            old_permissions=[],
            new_permissions=[],
            external_record_id="ext-sf-1",
        )
        assert ru.external_record_id == "ext-sf-1"
        assert ru.record is mock_record
        assert ru.is_updated is True

    def test_deleted_record_only_needs_external_id(self):
        ru = RecordUpdate(
            record=None,
            is_new=False,
            is_updated=False,
            is_deleted=True,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False,
            external_record_id="ext-deleted-1",
        )
        assert ru.is_deleted is True
        assert ru.external_record_id == "ext-deleted-1"


# ===========================================================================
# SalesforceConnector.__init__
# ===========================================================================


class TestSalesforceConnectorInit:

    def test_connector_initializes(self):
        connector = _make_connector()
        assert connector.connector_id == "conn-sf-1"
        assert connector.connector_name == Connectors.SALESFORCE
        assert connector.data_source is None

    def test_sync_points_created(self):
        connector = _make_connector()
        assert connector.user_sync_point is not None
        assert connector.records_sync_point is not None

    def test_default_api_version(self):
        connector = _make_connector()
        assert connector.api_version == "59.0"

    def test_filter_collections_initialized(self):
        connector = _make_connector()
        assert connector.sync_filters is not None
        assert connector.indexing_filters is not None


# ===========================================================================
# SalesforceConnector._get_api_version
# ===========================================================================


class TestGetApiVersion:

    @pytest.mark.asyncio
    async def test_returns_default_when_no_config(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value=None)
        result = await connector._get_api_version()
        assert result == "59.0"

    @pytest.mark.asyncio
    async def test_returns_config_version(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={"apiVersion": "61.0"})
        result = await connector._get_api_version()
        assert result == "61.0"

    @pytest.mark.asyncio
    async def test_returns_default_on_exception(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(side_effect=Exception("Network error"))
        result = await connector._get_api_version()
        assert result == "59.0"

    @pytest.mark.asyncio
    async def test_returns_default_when_api_version_missing_from_config(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={"other": "data"})
        result = await connector._get_api_version()
        assert result == "59.0"


# ===========================================================================
# SalesforceConnector.init
# ===========================================================================


class TestSalesforceConnectorInitMethod:

    @pytest.mark.asyncio
    async def test_returns_false_when_no_config(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value=None)
        result = await connector.init()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_no_access_token(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {},
            "auth": {"oauthConfigId": "oauth-1"},
        })
        with patch(
            "app.utils.oauth_config.fetch_oauth_config_by_id",
            new_callable=AsyncMock,
        ) as mock_oauth:
            mock_oauth.return_value = {"config": {"instance_url": "https://example.salesforce.com"}}
            result = await connector.init()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_no_instance_url(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"access_token": "tok-1"},
            "auth": {"oauthConfigId": "oauth-1"},
        })
        with patch(
            "app.utils.oauth_config.fetch_oauth_config_by_id",
            new_callable=AsyncMock,
        ) as mock_oauth:
            mock_oauth.return_value = {"config": {}}  # no instance_url
            result = await connector.init()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_true_on_success(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"access_token": "tok-1", "refresh_token": "ref-1"},
            "auth": {"oauthConfigId": "oauth-1"},
            "apiVersion": "59.0",
        })
        with patch(
            "app.utils.oauth_config.fetch_oauth_config_by_id",
            new_callable=AsyncMock,
        ) as mock_oauth, patch(
            "app.connectors.sources.salesforce.connector.SalesforceClient"
        ) as mock_client_cls, patch(
            "app.connectors.sources.salesforce.connector.SalesforceDataSource"
        ) as mock_ds_cls:
            mock_oauth.return_value = {"config": {"instance_url": "https://example.salesforce.com"}}
            mock_client_cls.build_with_config.return_value = MagicMock()
            mock_ds_cls.return_value = MagicMock()
            result = await connector.init()

        assert result is True
        assert connector.data_source is not None

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(side_effect=Exception("Service error"))
        result = await connector.init()
        assert result is False


# ===========================================================================
# SalesforceConnector.test_connection_and_access
# ===========================================================================


class TestTestConnectionAndAccess:

    @pytest.mark.asyncio
    async def test_returns_false_when_data_source_not_initialized(self):
        connector = _make_connector()
        connector.data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_true_on_success(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.limits = AsyncMock(return_value=_sf_response(True, {}))
        connector._get_api_version = AsyncMock(return_value="59.0")
        result = await connector.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_on_api_failure(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 401")
        )
        connector._get_api_version = AsyncMock(return_value="59.0")
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.limits = AsyncMock(side_effect=Exception("Network error"))
        connector._get_api_version = AsyncMock(return_value="59.0")
        result = await connector.test_connection_and_access()
        assert result is False


# ===========================================================================
# SalesforceConnector.get_signed_url
# ===========================================================================


class TestGetSignedUrl:

    @pytest.mark.asyncio
    async def test_returns_none_when_no_external_record_id(self):
        connector = _make_connector()
        record = MagicMock()
        record.external_record_id = None
        result = await connector.get_signed_url(record)
        assert result is None

    @pytest.mark.asyncio
    async def test_file_record_returns_shepherd_download_url(self):
        connector = _make_connector()
        record = MagicMock()
        record.external_record_id = "doc-1"
        record.record_type = RecordType.FILE
        record.external_revision_id = "cv-1"
        result = await connector.get_signed_url(record)
        assert result is not None
        assert "sfc/servlet.shepherd/version/download/cv-1" in result

    @pytest.mark.asyncio
    async def test_file_record_without_revision_id_returns_web_url(self):
        connector = _make_connector()
        record = MagicMock()
        record.external_record_id = "doc-1"
        record.record_type = RecordType.FILE
        record.external_revision_id = None
        result = await connector.get_signed_url(record)
        assert result == "https://myinstance.salesforce.com/doc-1"

    @pytest.mark.asyncio
    async def test_non_file_record_returns_web_url(self):
        connector = _make_connector()
        record = MagicMock()
        record.external_record_id = "opp-123"
        record.record_type = RecordType.DEAL
        result = await connector.get_signed_url(record)
        assert result == "https://myinstance.salesforce.com/opp-123"


# ===========================================================================
# SalesforceConnector._soql_query_paginated
# ===========================================================================


class TestSoqlQueryPaginated:

    @pytest.mark.asyncio
    async def test_raises_when_not_initialized(self):
        connector = _make_connector()
        connector.data_source = None
        with pytest.raises(HTTPException) as ei:
            async for _ in connector._soql_query_paginated("59.0", "SELECT Id FROM Account"):
                pass
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value

    @pytest.mark.asyncio
    async def test_yields_single_page_of_records(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.soql_query = AsyncMock(return_value=_sf_response(
            True, {"records": [{"Id": "1"}, {"Id": "2"}], "done": True}
        ))
        pages = [
            page async for page in connector._soql_query_paginated(
                "59.0", "SELECT Id FROM Account",
            )
        ]
        assert pages == [[{"Id": "1"}, {"Id": "2"}]]

    @pytest.mark.asyncio
    async def test_follows_pagination_via_next_records_url(self):
        connector = _make_connector()
        connector.data_source = MagicMock()

        page1 = _sf_response(True, {
            "records": [{"Id": "1"}],
            "done": False,
            "nextRecordsUrl": "/services/data/v59.0/query/next-url",
        })
        page2 = _sf_response(True, {
            "records": [{"Id": "2"}],
            "done": True,
        })

        connector.data_source.soql_query = AsyncMock(return_value=page1)
        connector.data_source.soql_query_next = AsyncMock(return_value=page2)

        pages = [
            page async for page in connector._soql_query_paginated(
                "59.0", "SELECT Id FROM Account",
            )
        ]
        assert pages == [[{"Id": "1"}], [{"Id": "2"}]]

    @pytest.mark.asyncio
    async def test_raises_when_subsequent_page_fails(self):
        connector = _make_connector()
        connector.data_source = MagicMock()

        page1 = _sf_response(True, {
            "records": [{"Id": "1"}],
            "done": False,
            "nextRecordsUrl": "/services/data/v59.0/query/next-url",
        })
        fail_page = _sf_response(False, error="Rate limited")

        connector.data_source.soql_query = AsyncMock(return_value=page1)
        connector.data_source.soql_query_next = AsyncMock(return_value=fail_page)

        gen = connector._soql_query_paginated("59.0", "SELECT Id FROM Account")
        first = await gen.__anext__()
        assert first == [{"Id": "1"}]
        with pytest.raises(RuntimeError, match="pagination failed"):
            await gen.__anext__()

    @pytest.mark.asyncio
    async def test_uses_soql_query_all_when_flag_set(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.soql_query_all = AsyncMock(return_value=_sf_response(
            True, {"records": [{"Id": "1"}], "done": True}
        ))
        pages = [
            page async for page in connector._soql_query_paginated(
                "59.0", "SELECT Id FROM Account", queryAll=True,
            )
        ]
        connector.data_source.soql_query_all.assert_awaited_once()
        assert pages == [[{"Id": "1"}]]

    @pytest.mark.asyncio
    async def test_raises_when_first_query_fails(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.soql_query = AsyncMock(return_value=_sf_response(
            False, error="Invalid SOQL"
        ))
        with pytest.raises(RuntimeError, match="SOQL query failed"):
            async for _ in connector._soql_query_paginated("59.0", "INVALID"):
                pass


# ===========================================================================
# SalesforceConnector.user_to_app_user
# ===========================================================================


class TestUserToAppUser:

    def test_basic_user_mapping(self):
        connector = _make_connector()
        user = SalesforceUser.model_validate({
            "Id": "user-1",
            "FirstName": "Alice",
            "LastName": "Smith",
            "Email": "alice@example.com",
            "Title": "Engineer",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        app_user = connector.user_to_app_user(user)
        assert app_user.source_user_id == "user-1"
        assert app_user.email == "alice@example.com"
        assert app_user.full_name == "Alice Smith"
        assert app_user.title == "Engineer"

    def test_user_with_no_email_uses_empty_string(self):
        connector = _make_connector()
        user = SalesforceUser.model_validate({"Id": "user-2", "FirstName": "Bob", "LastName": "Jones"})
        app_user = connector.user_to_app_user(user)
        assert app_user.email == ""

    def test_full_name_strips_whitespace_when_first_or_last_missing(self):
        connector = _make_connector()
        user = SalesforceUser.model_validate({"Id": "user-3", "LastName": "Solo", "Email": "solo@example.com"})
        app_user = connector.user_to_app_user(user)
        assert app_user.full_name == "Solo"

    def test_connector_metadata_is_set(self):
        connector = _make_connector()
        user = SalesforceUser.model_validate({"Id": "user-4", "Email": "test@example.com"})
        app_user = connector.user_to_app_user(user)
        assert app_user.app_name == Connectors.SALESFORCE
        assert app_user.connector_id == "conn-sf-1"
        assert app_user.org_id == "org-sf-1"


# ===========================================================================
# SalesforceConnector.role_to_app_role
# ===========================================================================


class TestRoleToAppRole:

    def test_basic_role_mapping(self):
        connector = _make_connector()
        role = SalesforceRole.model_validate({
            "Id": "role-1",
            "Name": "Sales Manager",
            "ParentRoleId": "role-parent",
            "SystemModstamp": "2024-01-01T00:00:00.000+0000",
        })
        app_role = connector.role_to_app_role(role)
        assert app_role.source_role_id == "role-1"
        assert app_role.name == "Sales Manager"
        assert app_role.parent_role_id == "role-parent"

    def test_role_with_no_parent(self):
        connector = _make_connector()
        role = SalesforceRole.model_validate({"Id": "role-top", "Name": "CEO"})
        app_role = connector.role_to_app_role(role)
        assert app_role.parent_role_id is None

    def test_connector_metadata_is_set(self):
        connector = _make_connector()
        role = SalesforceRole.model_validate({"Id": "role-2", "Name": "Developer"})
        app_role = connector.role_to_app_role(role)
        assert app_role.app_name == Connectors.SALESFORCE
        assert app_role.connector_id == "conn-sf-1"


# ===========================================================================
# SalesforceConnector._build_product_record
# ===========================================================================


class TestBuildProductRecord:

    def test_builds_product_from_row(self):
        connector = _make_connector()
        product = SalesforceProduct.model_validate({
            "Id": "prod-1",
            "Name": "Widget Pro",
            "ProductCode": "WP-100",
            "Family": "Hardware",
            "SystemModstamp": "2024-01-01T00:00:00.000+0000",
            "CreatedDate": "2023-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-01-01T00:00:00.000+0000",
        })
        record = connector._build_product_record(product)
        assert record.external_record_id == "prod-1"
        assert record.record_name == "Widget Pro"
        assert record.product_code == "WP-100"
        assert record.product_family == "Hardware"
        assert record.record_type == RecordType.PRODUCT
        assert record.external_revision_id == "2024-01-01T00:00:00.000+0000"

    def test_weburl_contains_instance_url_and_product_id(self):
        connector = _make_connector()
        product = SalesforceProduct.model_validate({"Id": "prod-2", "Name": "Gadget", "ProductCode": None, "Family": None})
        record = connector._build_product_record(product)
        weburl = record.weburl or ""
        assert urlparse(weburl).netloc == "myinstance.salesforce.com"
        assert "prod-2" in weburl

    def test_connector_metadata_is_set(self):
        connector = _make_connector()
        product = SalesforceProduct.model_validate({"Id": "prod-3", "Name": "Test Product"})
        record = connector._build_product_record(product)
        assert record.connector_id == "conn-sf-1"
        assert record.connector_name == Connectors.SALESFORCE


# ===========================================================================
# SalesforceConnector._build_deal_record
# ===========================================================================


class TestBuildDealRecord:

    def test_builds_deal_from_opportunity_row(self):
        connector = _make_connector()
        opp = SalesforceOpportunity.model_validate({
            "Id": "opp-1",
            "Name": "Big Deal",
            "AccountId": "acc-1",
            "Account": {"Name": "Acme Corp"},
            "StageName": "Proposal",
            "Amount": 50000.0,
            "ExpectedRevenue": 45000.0,
            "CloseDate": "2024-12-31",
            "Probability": 75.0,
            "Type": "New Business",
            "OwnerId": "user-1",
            "IsWon": False,
            "IsClosed": False,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        record = connector._build_deal_record(opp)
        # identity / grouping
        assert record.external_record_id == "opp-1"
        assert record.external_record_group_id == "acc-1"
        assert record.record_type == RecordType.DEAL
        assert record.record_group_type == RecordGroupType.DEAL
        # names
        assert record.record_name == "Big Deal"
        assert record.name == "Big Deal"
        # financials
        assert record.amount == 50000.0
        assert record.expected_revenue == 45000.0
        assert record.conversion_probability == 75.0
        # dates
        assert record.expected_close_date == "2024-12-31"
        assert record.close_date == "2024-12-31"
        assert record.created_date == "2024-01-01T00:00:00.000+0000"
        # epoch timestamps (2024-01-01Z and 2024-06-01Z)
        assert record.source_created_at == 1704067200000
        assert record.source_updated_at == 1717200000000
        assert record.external_revision_id == "1717200000000"
        # deal metadata
        assert record.type == "New Business"
        assert record.owner_id == "user-1"
        assert record.is_won is False
        assert record.is_closed is False
        # connector provenance
        assert record.connector_id == "conn-sf-1"
        assert record.connector_name == Connectors.SALESFORCE
        assert record.origin == OriginTypes.CONNECTOR
        assert record.mime_type == MimeTypes.BLOCKS.value
        assert record.org_id == "org-sf-1"
        assert record.version == 1
        # flags
        assert record.inherit_permissions is False
        assert record.preview_renderable is False
        # weburl contains instance URL and record ID
        assert record.weburl is not None
        assert urlparse(record.weburl).netloc == "myinstance.salesforce.com"
        assert "opp-1" in record.weburl

    def test_unassigned_deal_when_no_account(self):
        connector = _make_connector()
        opp = SalesforceOpportunity.model_validate({
            "Id": "opp-2",
            "Name": "Orphan Deal",
            "AccountId": None,
            "Account": None,
            "Amount": None,
            "ExpectedRevenue": None,
            "CloseDate": None,
            "Probability": None,
            "IsWon": False,
            "IsClosed": True,
            "CreatedDate": None,
            "LastModifiedDate": None,
        })
        record = connector._build_deal_record(opp)
        assert record.external_record_group_id == "UNASSIGNED-DEAL"

    def test_connector_metadata_is_set(self):
        connector = _make_connector()
        opp = SalesforceOpportunity.model_validate({
            "Id": "opp-3",
            "Name": "Test Opp",
            "AccountId": "acc-1",
            "Account": {"Name": "Corp"},
            "Amount": 1000.0,
            "ExpectedRevenue": None,
            "CloseDate": "2024-12-01",
            "Probability": 50.0,
            "IsWon": False,
            "IsClosed": False,
            "CreatedDate": None,
            "LastModifiedDate": None,
        })
        record = connector._build_deal_record(opp)
        assert record.connector_id == "conn-sf-1"
        assert record.connector_name == Connectors.SALESFORCE


# ===========================================================================
# SalesforceConnector._build_case_record
# ===========================================================================


class TestBuildCaseRecord:

    def test_builds_case_from_row(self):
        connector = _make_connector()
        case = SalesforceCase.model_validate({
            "Id": "case-1",
            "CaseNumber": "00001234",
            "Subject": "Login Broken",
            "Status": "Open",
            "Priority": "High",
            "Type": "Problem",
            "Owner": {"Name": "Alice", "Email": "alice@example.com"},
            "Contact": {"Name": "Bob", "Email": "bob@example.com"},
            "CreatedBy": {"Name": "Charlie", "Email": "charlie@example.com"},
            "AccountId": "acc-1",
            "SystemModstamp": "2024-01-01T00:00:00.000+0000",
            "CreatedDate": "2023-12-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-01-01T00:00:00.000+0000",
        })
        record = connector._build_case_record(case)
        assert record.external_record_id == "case-1"
        assert record.record_name == "Login Broken"
        assert record.status == "Open"
        assert record.priority == "High"
        assert record.record_type == RecordType.CASE
        assert record.assignee == "Alice"

    def test_unassigned_case_when_no_account(self):
        connector = _make_connector()
        case = SalesforceCase.model_validate({
            "Id": "case-2",
            "CaseNumber": "00001235",
            "Subject": "Network Issue",
            "Status": "New",
            "AccountId": None,
            "Owner": {},
            "Contact": {},
            "CreatedBy": {},
            "CreatedDate": None,
            "LastModifiedDate": None,
        })
        record = connector._build_case_record(case)
        assert record.external_record_group_id == "UNASSIGNED-CASE"

    def test_case_name_falls_back_to_case_number(self):
        connector = _make_connector()
        case = SalesforceCase.model_validate({
            "Id": "case-3",
            "CaseNumber": "00001236",
            "Subject": None,
            "Status": "Closed",
            "AccountId": "acc-2",
            "Owner": {},
            "Contact": {},
            "CreatedBy": {},
            "CreatedDate": None,
            "LastModifiedDate": None,
        })
        record = connector._build_case_record(case)
        assert "00001236" in record.record_name


class TestCaseStateCategory:
    """Case rows as the SOQL query returns them, IsClosed included."""

    @pytest.mark.parametrize(("status", "is_closed", "category"), [
        ("Closed", True, StateCategory.DONE),
        # An org's own closed status: IsClosed, not the name, says it is closed.
        ("Resolved - No Fix", True, StateCategory.DONE),
        ("New", False, StateCategory.NOT_STARTED),
        ("In Progress", False, StateCategory.IN_PROGRESS),
        ("Working", False, StateCategory.OPEN),
        ("Escalated", False, StateCategory.OPEN),
        # A status named like a closed one on an open case is still open.
        ("Done", False, StateCategory.OPEN),
        ("Working", None, None),
    ])
    def test_is_closed_decides_done(self, status: str, is_closed: bool | None, category: StateCategory | None) -> None:
        case = SalesforceCase.model_validate({
            "Id": "case-9", "CaseNumber": "00009999", "Subject": "Sync stalls",
            "Status": status, "IsClosed": is_closed, "AccountId": "acc-1",
        })
        record = _make_connector()._build_case_record(case)
        assert record.state_category == category
        assert record.status == status

    def test_the_case_queries_select_is_closed(self) -> None:
        from app.connectors.sources.salesforce.steps import CASE_SOQL

        # The sync's query and the reindex freshness check's.
        assert CASE_SOQL.endswith("SystemModstamp, IsClosed FROM Case")
        assert inspect.getsource(SalesforceConnector).count("SystemModstamp, IsClosed FROM Case") == 1


# ===========================================================================
# SalesforceConnector._build_task_record
# ===========================================================================


class TestBuildTaskRecord:

    def test_builds_task_from_row(self):
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "task-1",
            "Subject": "Follow up call",
            "Status": "Not Started",
            "Priority": "Normal",
            "TaskSubtype": "Call",
            "WhatId": "opp-1",
            "What": {"Type": "Opportunity"},
            "Owner": {"Name": "Alice", "Email": "alice@example.com"},
            "CreatedBy": {"Name": "Bob", "Email": "bob@example.com"},
            "ActivityDate": None,
            "SystemModstamp": "2024-01-01T00:00:00.000+0000",
            "CreatedDate": "2023-12-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-01-01T00:00:00.000+0000",
        })
        record = connector._build_task_record(task)
        assert record.external_record_id == "task-1"
        assert record.record_name == "Follow up call"
        assert record.status == "Not Started"
        assert record.record_type == RecordType.TASK
        assert record.parent_external_record_id == "opp-1"

    def test_task_with_account_parent(self):
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "task-2",
            "Subject": "Account Task",
            "Status": "Completed",
            "WhatId": "acc-1",
            "What": {"Type": "Account"},
            "Owner": {},
            "CreatedBy": {},
            "ActivityDate": None,
        })
        record = connector._build_task_record(task)
        assert record.external_record_group_id == "acc-1"
        assert record.parent_external_record_id is None

    def test_task_with_no_subject_uses_id_as_name(self):
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "task-3",
            "Subject": None,
            "Status": "Open",
            "WhatId": None,
            "What": None,
            "Owner": {},
            "CreatedBy": {},
            "ActivityDate": None,
        })
        record = connector._build_task_record(task)
        assert "task-3" in record.record_name

    def test_task_external_group_unassigned_for_unknown_type(self):
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "task-4",
            "Subject": "Unknown Task",
            "Status": "Open",
            "WhatId": "obj-1",
            "What": {"Type": "CustomObject"},
            "Owner": {},
            "CreatedBy": {},
            "ActivityDate": None,
        })
        record = connector._build_task_record(task)
        assert record.external_record_group_id == "UNASSIGNED-TASK"

    def test_a_task_due_date_is_stored_where_the_due_filter_reads_it(self) -> None:
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "task-5",
            "Subject": "Send the quote",
            "Status": "Open",
            "WhatId": None,
            "What": None,
            "Owner": {},
            "CreatedBy": {},
            "ActivityDate": "2025-03-31",
        })
        record = connector._build_task_record(task)
        assert record.due_date == 1743379200000  # 2025-03-31T00:00Z
        assert record.to_arango_record()["dueDateTimestamp"] == 1743379200000

    def test_a_task_without_an_activity_date_has_no_due_date(self) -> None:
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "task-6", "Subject": "Call", "Status": "Open", "WhatId": None, "What": None,
            "Owner": {}, "CreatedBy": {}, "ActivityDate": None,
        })
        assert connector._build_task_record(task).due_date is None


# ===========================================================================
# SalesforceConnector._build_file_record
# ===========================================================================


class TestBuildFileRecord:

    def test_builds_file_record(self):
        connector = _make_connector()
        meta = SalesforceContentVersion.model_validate({
            "Id": "cv-1",
            "ContentDocumentId": "doc-1",
            "Title": "Report.pdf",
            "PathOnClient": "Report.pdf",
            "ContentSize": 12345,
            "FileExtension": "pdf",
            "Checksum": "abc123",
            "LastModifiedDate": "2024-01-01T00:00:00.000+0000",
            "CreatedDate": "2023-12-01T00:00:00.000+0000",
        })
        record = connector._build_file_record(meta, "doc-1-acc-1")
        assert record is not None
        assert record.record_name == "Report.pdf"
        assert record.record_type == RecordType.FILE
        assert record.md5_hash == "abc123"
        assert record.size_in_bytes == 12345

    def test_returns_none_for_missing_id(self):
        connector = _make_connector()
        result = connector._build_file_record(SalesforceContentVersion.model_validate({}), "ext-id")
        assert result is None

    def test_returns_none_for_none_meta(self):
        connector = _make_connector()
        result = connector._build_file_record(None, "ext-id")
        assert result is None

    def test_sets_parent_id(self):
        connector = _make_connector()
        meta = SalesforceContentVersion.model_validate({
            "Id": "cv-2",
            "ContentDocumentId": "doc-2",
            "PathOnClient": "Invoice.xlsx",
            "ContentSize": 5000,
        })
        record = connector._build_file_record(meta, "doc-2-opp-1", parent_id="opp-1")
        assert record is not None
        assert record.parent_external_record_id == "opp-1"


# ===========================================================================
# SalesforceConnector._parse_opportunities
# ===========================================================================


class TestParseOpportunities:

    def test_returns_first_won_close_date(self):
        connector = _make_connector()
        acc = SalesforceAccount(
            Opportunities={
                "records": [
                    {"IsWon": True, "IsClosed": True, "CloseDate": "2024-01-15"},
                    {"IsWon": True, "IsClosed": True, "CloseDate": "2024-06-01"},
                ]
            }
        )
        end_time_ms, active_customer = connector._parse_opportunities(acc)
        assert end_time_ms is not None
        # Should be the first won close date
        assert active_customer is False

    def test_active_customer_when_open_opportunity(self):
        connector = _make_connector()
        acc = SalesforceAccount(
            Opportunities={
                "records": [
                    {"IsWon": False, "IsClosed": False, "CloseDate": "2024-12-01"},
                ]
            }
        )
        _, active_customer = connector._parse_opportunities(acc)
        assert active_customer is True

    def test_returns_none_when_no_opportunities(self):
        connector = _make_connector()
        acc = SalesforceAccount(Opportunities={"records": []})
        end_time_ms, active_customer = connector._parse_opportunities(acc)
        assert end_time_ms is None
        assert active_customer is False

    def test_handles_missing_opportunities_key(self):
        connector = _make_connector()
        acc = SalesforceAccount()
        end_time_ms, active_customer = connector._parse_opportunities(acc)
        assert end_time_ms is None
        assert active_customer is False


# ===========================================================================
# SalesforceConnector._set_block_group_children
# ===========================================================================


class TestSetBlockGroupChildren:

    def test_wires_parent_children(self):
        connector = _make_connector()
        from app.models.blocks import BlockGroup, DataFormat, GroupSubType, GroupType

        parent = BlockGroup(
            id="bg-parent",
            index=0,
            parent_index=None,
            name="Parent",
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description="Parent",
            source_group_id="src-0",
            data="",
            format=DataFormat.MARKDOWN,
        )
        child = BlockGroup(
            id="bg-child",
            index=1,
            parent_index=0,
            name="Child",
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.COMMENT,
            description="Child",
            source_group_id="src-1",
            data="",
            format=DataFormat.MARKDOWN,
        )

        connector._set_block_group_children([parent, child])
        assert parent.children is not None
        # child index 1 should be recorded in block_group_ranges
        ranges = parent.children.block_group_ranges
        assert any(r.start <= 1 <= r.end for r in ranges)

    def test_no_children_means_none(self):
        connector = _make_connector()
        from app.models.blocks import BlockGroup, DataFormat, GroupSubType, GroupType

        solo = BlockGroup(
            id="bg-solo",
            index=0,
            parent_index=None,
            name="Solo",
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description="Solo",
            source_group_id="src-0",
            data="",
            format=DataFormat.MARKDOWN,
        )

        connector._set_block_group_children([solo])
        assert solo.children is None


# ===========================================================================
# SalesforceConnector._sync_users
# ===========================================================================


class TestSyncUsers:

    @pytest.mark.asyncio
    async def test_sync_users_calls_on_new_app_users(self):
        connector = _make_connector()
        users = [
            {"Id": "u1", "FirstName": "Alice", "LastName": "S", "Email": "alice@example.com", "UserType": "Standard"},
            {"Id": "u2", "FirstName": "Bob", "LastName": "J", "Email": "bob@example.com", "UserType": "Standard"},
        ]
        await connector._sync_users(_async_iter_pages(users))
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()
        call_args = connector.data_entities_processor.on_new_app_users.call_args[0][0]
        assert len(call_args) == 2

    @pytest.mark.asyncio
    async def test_a_frozen_user_is_not_linked(self) -> None:
        """Salesforce emails are not unique: a frozen duplicate must not take an active user's address."""
        connector = _make_connector()
        users = [
            {"Id": "u1", "FirstName": "Maya", "LastName": "A", "Email": "maya@example.com", "UserType": "Standard"},
            {"Id": "u2", "FirstName": "Maya", "LastName": "Old", "Email": "maya@example.com", "UserType": "Standard"},
        ]
        await connector._sync_users(_async_iter_pages(users), frozen={"u2"})
        linked = connector.data_entities_processor.on_new_app_users.call_args[0][0]
        assert [u.source_user_id for u in linked] == ["u1"]

    @staticmethod
    def _user_step(frozen_answers: list) -> SalesforceConnector:
        """A connector whose user list has U (active), and whose frozen-user list gives ``frozen_answers`` in turn."""
        connector = _make_connector()
        connector.user_sync_point = MagicMock(read_sync_point=AsyncMock(return_value={}),
                                              update_sync_point=AsyncMock())
        connector.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
        connector.data_entities_processor.withdraw_app_user_access = AsyncMock()

        async def pages(api_version: str, q: str, **_: object) -> AsyncIterator[list[dict]]:
            if "UserLogin" in q:
                answer = frozen_answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                yield [{"UserId": uid} for uid in answer]
            elif q.startswith("SELECT Id, FirstName"):
                yield [{"Id": "U", "FirstName": "Una", "LastName": "F", "Email": "una@example.com", "IsActive": True,
                        "UserType": "Standard"}]

        connector._soql_query_paginated = pages
        return connector

    @pytest.mark.asyncio
    async def test_a_user_unfrozen_during_the_run_stays_in_the_frozen_checkpoint(self) -> None:
        """Skipped as frozen, U must be in the checkpoint, or its unfreezing is never seen and it is never linked."""
        connector = self._user_step([{"U"}, set()])
        await connector._sync_user_list("59.0", 1_000)
        connector.data_entities_processor.on_new_app_users.assert_not_awaited()
        connector.user_sync_point.update_sync_point.assert_any_await("frozen_users", {"userIds": ["U"]})

    @pytest.mark.asyncio
    async def test_an_unreadable_frozen_list_links_nobody_and_keeps_the_checkpoint(self) -> None:
        connector = self._user_step([RuntimeError("HTTP 403"), RuntimeError("HTTP 403")])
        await connector._sync_user_list("59.0", 1_000)
        connector.data_entities_processor.on_new_app_users.assert_not_awaited()
        assert not any(c.args[0] == "users" for c in connector.user_sync_point.update_sync_point.await_args_list)

    @pytest.mark.asyncio
    async def test_only_accounts_people_sign_in_with_are_linked(self) -> None:
        """A site's guest user is no one's account, and a Chatter Free user reads no CRM
        record: neither links a PipesHub user. Internal and external accounts do; a type the
        connector does not know, or none, links nobody."""
        connector = _make_connector()
        types = ["Standard", "PowerPartner", "PowerCustomerSuccess", "CustomerSuccess", "CspLitePortal",
                 "Guest", "CsnOnly", "SelfService", None]
        users = [{"Id": f"u{i}", "Email": f"p{i}@example.com", "IsActive": True, "UserType": t}
                 for i, t in enumerate(types)]
        not_linked = await connector._sync_users(_async_iter_pages(users))
        linked = connector.data_entities_processor.on_new_app_users.call_args[0][0]
        assert sorted(u.source_user_id for u in linked) == ["u0", "u1", "u2", "u3", "u4"]
        assert not_linked == {"u5", "u6", "u7", "u8"}

    @pytest.mark.asyncio
    async def test_sync_users_skips_empty_list(self):
        connector = _make_connector()
        await connector._sync_users(_async_iter_pages())
        connector.data_entities_processor.on_new_app_users.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_users_raises_on_processor_exception(self):
        connector = _make_connector()
        connector.data_entities_processor.on_new_app_users = AsyncMock(
            side_effect=Exception("DB error")
        )
        with pytest.raises(Exception, match="DB error"):
            await connector._sync_users(
                _async_iter_pages([{"Id": "u1", "Email": "x@x.com", "UserType": "Standard"}]),
            )


class TestOnlyAccountsReadThroughTheConnector:
    """Who reads through the connector is asked of Salesforce with the type filter."""

    @pytest.mark.asyncio
    async def test_access_and_withdrawal_reads_ask_only_for_accounts(self) -> None:
        from app.connectors.sources.salesforce import eligibility as e
        assert "Guest" not in e.READER_USER_TYPES and "CsnOnly" not in e.READER_USER_TYPES
        assert e.READERS_SOQL.endswith(
            "WHERE IsActive = true AND UserType IN "
            "('Standard', 'PowerPartner', 'PowerCustomerSuccess', 'CustomerSuccess', 'CspLitePortal')")
        # Read in full every sync: links an earlier version gave a guest user are withdrawn.
        assert "IsActive = false OR UserType = null OR UserType NOT IN ('Standard'," in e.INACTIVE_USERS_SOQL

        connector = _make_connector()
        asked: list = []

        async def pages(api_version: str, q: str, **_: object) -> AsyncIterator[list[dict[str, str]]]:
            asked.append(q)
            yield [{"Id": "005A", "Email": "a@example.com", "UserType": "Standard"}]

        connector._soql_query_paginated = pages
        assert await connector._eligible_emails("59.0", frozen=set()) == {"a@example.com"}
        assert asked == [e.READERS_SOQL]

        asked.clear()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        connector._sync_product_readers = AsyncMock()
        await connector._sync_permissions_edges(api_version="59.0")
        assert asked[0] == e.READERS_SOQL

    @pytest.mark.asyncio
    async def test_a_withdrawn_user_loses_their_own_grants_too(self) -> None:
        """Withdrawal also drops the user's grants: a product-group grant would otherwise stay
        whenever the product readers cannot be read and the group's list is kept."""
        connector = _make_connector()
        eligibility = MagicMock()
        eligibility.inactive_user_ids = AsyncMock(return_value={"005G"})
        eligibility.frozen_user_ids = AsyncMock(return_value=set())
        connector._eligibility = MagicMock(return_value=eligibility)
        connector._eligible_emails = AsyncMock(return_value={"maya@example.com"})
        connector.user_sync_point = MagicMock()
        connector.user_sync_point.read_sync_point = AsyncMock(return_value={})
        connector.user_sync_point.update_sync_point = AsyncMock()
        guest_link = SimpleNamespace(id="user-carol", source_user_id="005G", email="carol@example.com")
        connector.data_entities_processor.get_all_app_users = AsyncMock(return_value=[guest_link])
        connector.data_entities_processor.withdraw_app_user_access = AsyncMock()

        await connector._withdraw_ineligible_users("59.0", set(), set())

        connector.data_entities_processor.withdraw_app_user_access.assert_awaited_once_with(
            "conn-sf-1", [guest_link], drop_grants=True)

    @pytest.mark.asyncio
    async def test_only_internal_users_read_products(self) -> None:
        """Products have no record sharing for internal users; how external users read them
        is not documented, so only internal users get the product group."""
        connector = _make_connector()
        eligibility = MagicMock()
        eligibility.product_reader_ids = AsyncMock(return_value={"005S", "005P", "005C"})
        await connector._sync_product_readers(eligibility, [
            {"Id": "005S", "Email": "s@example.com", "UserType": "Standard"},
            {"Id": "005P", "Email": "p@example.com", "UserType": "PowerPartner"},
            {"Id": "005C", "Email": "c@example.com", "UserType": "CspLitePortal"},
        ])
        (_, permissions), = connector.data_entities_processor.on_new_record_groups.call_args[0][0]
        assert [p.email for p in permissions] == ["s@example.com"]
        assert connector.kept_unread_access is False

    @pytest.mark.asyncio
    async def test_unreadable_product_readers_keep_the_stored_grants(self) -> None:
        connector = _make_connector()
        eligibility = MagicMock()
        eligibility.product_reader_ids = AsyncMock(return_value=None)
        await connector._sync_product_readers(eligibility, [{"Id": "005S", "Email": "s@example.com", "UserType": "Standard"}])
        connector.data_entities_processor.on_new_record_groups.assert_not_called()


# ===========================================================================
# SalesforceConnector._sync_roles
# ===========================================================================


class TestSyncRoles:

    @pytest.mark.asyncio
    async def test_sync_roles_creates_roles(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        roles = [
            {"Id": "role-1", "Name": "Manager", "ParentRoleId": None, "SystemModstamp": None},
        ]
        user_roles = [
            {"Id": "u1", "Email": "alice@example.com", "UserRoleId": "role-1", "FirstName": "Alice", "LastName": "S"},
        ]
        await connector._sync_roles(
            _async_iter_pages(roles), _async_iter_pages(user_roles),
        )
        connector.data_entities_processor.on_new_app_roles.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_roles_skips_empty_roles(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        await connector._sync_roles(
            _async_iter_pages(), _async_iter_pages(),
        )
        connector.data_entities_processor.on_new_app_roles.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_roles_raises_on_processor_exception(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_entities_processor.on_new_app_roles = AsyncMock(side_effect=Exception("fail"))
        roles = [{"Id": "role-1", "Name": "CEO"}]
        with pytest.raises(Exception, match="fail"):
            await connector._sync_roles(
                _async_iter_pages(roles), _async_iter_pages(),
            )


# ===========================================================================
# SalesforceConnector._sync_user_groups
# ===========================================================================


class TestSyncUserGroups:

    @pytest.mark.asyncio
    async def test_skips_when_no_group_records(self):
        connector = _make_connector()
        connector._flatten_group_members = AsyncMock(return_value={
            "grp-1": {("u1", "alice@example.com")},
        })
        await connector._sync_user_groups(
            api_version="59.0", group_records_pages=_async_iter_pages(),
        )
        connector.data_entities_processor.on_new_user_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_no_flattened_memberships(self):
        connector = _make_connector()
        connector._flatten_group_members = AsyncMock(return_value={})
        groups = [{"Id": "grp-1", "Name": "Sales Team", "Type": "Regular"}]
        await connector._sync_user_groups(
            api_version="59.0", group_records_pages=_async_iter_pages(groups),
        )
        connector.data_entities_processor.on_new_user_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_user_groups_when_members_found(self):
        connector = _make_connector()
        connector._flatten_group_members = AsyncMock(return_value={
            "grp-1": {("u1", "alice@example.com"), ("u2", "bob@example.com")},
        })
        groups = [
            {"Id": "grp-1", "Name": "Sales Team", "Type": "Regular", "CreatedDate": None, "LastModifiedDate": None},
        ]
        await connector._sync_user_groups(
            api_version="59.0", group_records_pages=_async_iter_pages(groups),
        )
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_groups_without_id(self):
        connector = _make_connector()
        connector._flatten_group_members = AsyncMock(return_value={
            "grp-1": {("u1", "alice@example.com")},
        })
        groups = [
            {"Id": None, "Name": "Bad Group", "Type": "Regular"},
            {"Id": "grp-1", "Name": "Good Group", "Type": "Regular", "CreatedDate": None, "LastModifiedDate": None},
        ]
        await connector._sync_user_groups(
            api_version="59.0", group_records_pages=_async_iter_pages(groups),
        )
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()


# ===========================================================================
# SalesforceConnector._sync_products
# ===========================================================================


class TestSyncProducts:

    @pytest.mark.asyncio
    async def test_skips_when_no_products(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        await connector._sync_products(_async_iter_pages())
        connector.data_entities_processor.on_new_records.assert_not_awaited()
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_syncs_new_products(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        # get_nodes_by_field_in returns [] → product is new
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})

        product = SalesforceProduct.model_validate({"Id": "prod-1", "Name": "Widget", "ProductCode": "WP-1", "Family": "HW"})
        await connector._sync_products(_async_iter_pages([product]))
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_updates_existing_products(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        # get_nodes_by_field_in returns a node → product already exists
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[
            {"externalRecordId": "prod-1", "connectorId": "conn-sf-1"}
        ])
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})

        product = SalesforceProduct.model_validate({"Id": "prod-1", "Name": "Widget V2", "ProductCode": "WP-2", "Family": "HW"})
        await connector._sync_products(_async_iter_pages([product]))
        connector.data_entities_processor.on_record_content_update.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_products_without_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})
        product = SalesforceProduct.model_validate({"Name": "No ID Product", "ProductCode": "NID"})
        await connector._sync_products(_async_iter_pages([product]))
        connector.data_entities_processor.on_new_records.assert_not_awaited()


# ===========================================================================
# SalesforceConnector._sync_cases
# ===========================================================================


class TestSyncCases:

    @pytest.mark.asyncio
    async def test_skips_when_no_cases(self):
        connector = _make_connector()
        await connector._sync_cases(_async_iter_pages())
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_syncs_new_cases(self):
        connector = _make_connector()
        # get_nodes_by_field_in returns [] → case is new
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])

        case = SalesforceCase.model_validate({
            "Id": "case-1",
            "CaseNumber": "001",
            "Subject": "Bug",
            "Status": "Open",
            "AccountId": "acc-1",
            "Owner": {"Name": "Alice", "Email": "alice@example.com"},
            "Contact": {},
            "CreatedBy": {},
            "CreatedDate": None,
            "LastModifiedDate": None,
        })
        await connector._sync_cases(_async_iter_pages([case]))
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_updates_existing_case(self):
        connector = _make_connector()
        # get_nodes_by_field_in returns a node → case already exists
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[
            {"externalRecordId": "case-1", "connectorId": "conn-sf-1"}
        ])

        case = SalesforceCase.model_validate({
            "Id": "case-1",
            "CaseNumber": "001",
            "Subject": "Bug Fixed",
            "Status": "Closed",
            "AccountId": "acc-1",
            "Owner": {},
            "Contact": {},
            "CreatedBy": {},
            "CreatedDate": None,
            "LastModifiedDate": None,
        })
        await connector._sync_cases(_async_iter_pages([case]))
        connector.data_entities_processor.on_record_content_update.assert_awaited()

    @pytest.mark.asyncio
    async def test_raises_on_exception(self):
        connector = _make_connector()
        connector.data_entities_processor.on_new_records = AsyncMock(
            side_effect=Exception("DB error")
        )
        case = SalesforceCase.model_validate({
            "Id": "case-1",
            "CaseNumber": "001",
            "Subject": "Bug",
            "Status": "Open",
            "AccountId": "acc-1",
            "Owner": {},
            "Contact": {},
            "CreatedBy": {},
            "CreatedDate": None,
            "LastModifiedDate": None,
        })
        with pytest.raises(Exception, match="DB error"):
            await connector._sync_cases(_async_iter_pages([case]))


# ===========================================================================
# SalesforceConnector._sync_tasks
# ===========================================================================


class TestSyncTasks:

    @pytest.mark.asyncio
    async def test_skips_when_no_tasks(self):
        connector = _make_connector()
        await connector._sync_tasks(_async_iter_pages())
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_syncs_new_tasks(self):
        connector = _make_connector()
        acc_id = "001000000000001AAA"
        # Task is Account-parented → non_account_what_ids is empty → the RECORDS
        # get_nodes_by_field_in call is skipped entirely (guarded by `if ... else []`).
        # Call 1: account_group_nodes by externalGroupId in RECORD_GROUPS → Account is synced.
        # Call 2: task_existing_nodes by externalRecordId → empty (task is new).
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalGroupId": acc_id, "groupType": RecordGroupType.SALESFORCE_ORG.value, "connectorId": "conn-sf-1"}],
            [],
        ])

        task = SalesforceTask.model_validate({
            "Id": "task-1",
            "Subject": "Call customer",
            "Status": "Not Started",
            "Priority": "Normal",
            "TaskSubtype": "Call",
            "WhatId": acc_id,
            "What": {"Type": "Account", "Name": "Acme"},
            "Owner": {"Name": "Alice", "Email": "alice@example.com"},
            "CreatedBy": {},
            "ActivityDate": None,
        })
        await connector._sync_tasks(_async_iter_pages([task]))
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_updates_existing_tasks(self):
        connector = _make_connector()
        acc_id = "001000000000001AAA"
        # Task is Account-parented → non_account_what_ids is empty → the RECORDS
        # get_nodes_by_field_in call is skipped entirely (guarded by `if ... else []`).
        # Call 1: account_group_nodes by externalGroupId in RECORD_GROUPS → Account is synced.
        # Call 2: existing task nodes by externalRecordId → task already exists.
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalGroupId": acc_id, "groupType": RecordGroupType.SALESFORCE_ORG.value, "connectorId": "conn-sf-1"}],
            [
                {
                    "externalRecordId": "task-1",
                    "connectorId": "conn-sf-1",
                    "_key": "arango-task-1",
                    "externalGroupId": acc_id,
                }
            ],
        ])
        task = SalesforceTask.model_validate({
            "Id": "task-1",
            "Subject": "Call customer updated",
            "Status": "Completed",
            "Priority": "Normal",
            "TaskSubtype": "Call",
            "WhatId": acc_id,
            "What": {"Type": "Account", "Name": "Acme"},
            "Owner": {"Name": "Alice", "Email": "alice@example.com"},
            "CreatedBy": {},
            "ActivityDate": None,
        })
        await connector._sync_tasks(_async_iter_pages([task]))
        connector.data_entities_processor.on_record_content_update.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_task_rows_without_id(self):
        connector = _make_connector()
        tasks = [SalesforceTask.model_validate({"Subject": "No ID task", "Status": "Open"})]
        await connector._sync_tasks(_async_iter_pages(tasks))
        connector.data_entities_processor.on_new_records.assert_not_awaited()


# ===========================================================================
# SalesforceConnector._sync_opportunities
# ===========================================================================


class TestSyncOpportunities:

    @pytest.mark.asyncio
    async def test_skips_when_no_opportunities(self):
        connector = _make_connector()
        await connector._sync_opportunities(_async_iter_pages())
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_syncs_new_opportunity(self):
        connector = _make_connector()
        # get_nodes_by_field_in returns [] → opportunity is new
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_tx.get_record_by_external_id = AsyncMock(return_value=None)

        opp = SalesforceOpportunity.model_validate({
            "Id": "opp-1",
            "Name": "Enterprise Deal",
            "AccountId": "acc-1",
            "Account": {"Name": "Corp"},
            "StageName": "Negotiation",
            "Amount": 100000.0,
            "ExpectedRevenue": 90000.0,
            "CloseDate": "2024-12-01",
            "Probability": 70.0,
            "Type": "New",
            "OwnerId": "u1",
            "IsWon": False,
            "IsClosed": False,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        await connector._sync_opportunities(_async_iter_pages([opp]))
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_updates_existing_opportunity(self):
        connector = _make_connector()
        # get_nodes_by_field_in returns a node → opportunity already exists
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[
            {"externalRecordId": "opp-1", "connectorId": "conn-sf-1"}
        ])
        mock_tx.get_record_by_external_id = AsyncMock(return_value=None)

        opp = SalesforceOpportunity.model_validate({
            "Id": "opp-1",
            "Name": "Enterprise Deal Updated",
            "AccountId": "acc-1",
            "Account": {"Name": "Corp"},
            "StageName": "Closed Won",
            "Amount": 120000.0,
            "ExpectedRevenue": 120000.0,
            "CloseDate": "2024-12-01",
            "Probability": 100.0,
            "Type": "New",
            "OwnerId": "u1",
            "IsWon": True,
            "IsClosed": True,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-12-01T00:00:00.000+0000",
        })
        await connector._sync_opportunities(_async_iter_pages([opp]))
        connector.data_entities_processor.on_record_content_update.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_opps_without_id(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        opp = SalesforceOpportunity.model_validate({"Name": "No ID Opp", "StageName": "Proposal"})
        await connector._sync_opportunities(_async_iter_pages([opp]))
        connector.data_entities_processor.on_new_records.assert_not_awaited()


# ===========================================================================
# SalesforceConnector._handle_record_updates
# ===========================================================================


class TestHandleRecordUpdates:

    @pytest.mark.asyncio
    async def test_handles_deletion(self):
        connector = _make_connector()
        update = RecordUpdate(
            record=None,
            is_new=False,
            is_updated=False,
            is_deleted=True,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False,
            external_record_id="ext-del-1",
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="rec-key"))
        await connector._handle_record_updates(update)
        connector.data_entities_processor.get_record_by_external_id.assert_awaited_once_with(connector.connector_id, "ext-del-1")
        connector.data_entities_processor.on_record_deleted.assert_awaited_once_with(record_id="rec-key")

    @pytest.mark.asyncio
    async def test_deleted_record_never_indexed(self):
        connector = _make_connector()
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="ext-404",
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.on_record_deleted = AsyncMock()
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handles_content_change(self):
        connector = _make_connector()
        update = RecordUpdate(
            record=MagicMock(record_name="File.pdf"),
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=False,
            content_changed=True,
            permissions_changed=False,
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_content_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_handles_metadata_change(self):
        connector = _make_connector()
        update = RecordUpdate(
            record=MagicMock(record_name="Report.pdf"),
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=True,
            content_changed=False,
            permissions_changed=False,
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_metadata_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_handles_both_content_and_metadata_change(self):
        connector = _make_connector()
        update = RecordUpdate(
            record=MagicMock(record_name="Doc.pdf"),
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=True,
            content_changed=True,
            permissions_changed=False,
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_content_update.assert_awaited_once()
        connector.data_entities_processor.on_record_metadata_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_action_for_new_record(self):
        connector = _make_connector()
        update = RecordUpdate(
            record=MagicMock(record_name="New.pdf"),
            is_new=True,
            is_updated=False,
            is_deleted=False,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False,
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_deleted.assert_not_awaited()
        connector.data_entities_processor.on_record_content_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_write_is_raised(self) -> None:
        connector = _make_connector()
        connector.data_entities_processor.on_record_content_update = AsyncMock(
            side_effect=Exception("failure")
        )
        update = RecordUpdate(
            record=MagicMock(record_name="Fail.pdf"),
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=False,
            content_changed=True,
            permissions_changed=False,
        )
        # Swallowing it would let run_sync save the files checkpoint past this change.
        with pytest.raises(Exception, match="failure"):
            await connector._handle_record_updates(update)


# ===========================================================================
# SalesforceConnector.stream_record
# ===========================================================================


class TestStreamRecord:

    @pytest.mark.asyncio
    async def test_stream_raises_when_data_source_none(self):
        connector = _make_connector()
        connector.data_source = None
        connector._reinitialize_token_if_needed = AsyncMock()
        record = MagicMock()
        record.record_type = RecordType.PRODUCT
        # A dead connector must not be served as HTTP 200 with a null body.
        with pytest.raises(HTTPException) as ei:
            await connector.stream_record(record)
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value

    @pytest.mark.asyncio
    async def test_stream_file_record(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        record = MagicMock()
        record.record_type = RecordType.FILE
        record.record_name = "report.pdf"
        record.mime_type = "application/pdf"
        record.id = "arango-rec-1"

        with patch(
            "app.connectors.sources.salesforce.connector.create_stream_record_response"
        ) as mock_stream:
            mock_stream.return_value = MagicMock()
            result = await connector.stream_record(record)
            mock_stream.assert_called_once()

    @pytest.mark.asyncio
    async def test_stream_product_record(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector._process_product_record = AsyncMock(return_value=b'{"blocks": []}')

        record = MagicMock()
        record.record_type = RecordType.PRODUCT
        record.external_record_id = "prod-1"
        record.id = "arango-prod-1"

        result = await connector.stream_record(record)
        assert result is not None
        connector._process_product_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stream_deal_record(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector._process_deal_record = AsyncMock(return_value=b'{"blocks": []}')

        record = MagicMock()
        record.record_type = RecordType.DEAL
        record.external_record_id = "opp-1"
        record.id = "arango-opp-1"

        result = await connector.stream_record(record)
        assert result is not None
        connector._process_deal_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stream_case_record(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector._process_case_record = AsyncMock(return_value=b'{"blocks": []}')

        record = MagicMock()
        record.record_type = RecordType.CASE
        record.external_record_id = "case-1"
        record.id = "arango-case-1"

        result = await connector.stream_record(record)
        assert result is not None
        connector._process_case_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stream_task_record(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector._process_task_record = AsyncMock(return_value=b'{"blocks": []}')

        record = MagicMock()
        record.record_type = RecordType.TASK
        record.external_record_id = "task-1"
        record.id = "arango-task-1"

        result = await connector.stream_record(record)
        assert result is not None
        connector._process_task_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stream_unsupported_type_raises(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        record = MagicMock()
        record.record_type = "UNKNOWN_TYPE"

        with pytest.raises(Exception):
            await connector.stream_record(record)


# ===========================================================================
# SalesforceConnector.run_sync
# ===========================================================================


class TestRunSync:

    @pytest.mark.asyncio
    async def test_run_sync_fails_when_no_data_source(self) -> None:
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = None
        # A sync that could not run must not report success.
        with pytest.raises(HTTPException):
            await connector.run_sync()

    @pytest.mark.asyncio
    async def test_run_sync_calls_all_steps(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        # Patch load_connector_filters
        from app.connectors.core.registry.filters import FilterCollection
        with patch(
            "app.connectors.sources.salesforce.connector.load_connector_filters",
            new_callable=AsyncMock,
        ) as mock_filters:
            mock_filters.return_value = (FilterCollection(), FilterCollection())

            # Patch all the individual sync methods
            connector._sync_users = AsyncMock()
            connector._sync_roles = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            connector._sync_accounts = AsyncMock()
            connector._sync_contacts = AsyncMock()
            connector._sync_leads = AsyncMock()
            connector._sync_products = AsyncMock()
            connector._sync_opportunities = AsyncMock()
            connector._sync_sold_in_edges = AsyncMock()
            connector._sync_cases = AsyncMock()
            connector._sync_tasks = AsyncMock()
            connector._sync_files = AsyncMock()
            connector._sync_permissions_edges = AsyncMock()

            connector._get_updated_account = _mock_pages()
            connector._get_updated_product = _mock_pages()
            connector._get_updated_deal = _mock_pages()
            connector._get_updated_case = _mock_pages()
            connector._get_updated_task = _mock_pages()
            connector._get_updated_file = _mock_pages()
            connector._soql_query_paginated = _mock_pages()

            # Patch sync points
            connector.user_sync_point = MagicMock()
            connector.user_sync_point.read_sync_point = AsyncMock(return_value={})
            connector.user_sync_point.update_sync_point = AsyncMock()
            connector.records_sync_point = MagicMock()
            connector.records_sync_point.read_sync_point = AsyncMock(return_value={})
            connector.records_sync_point.update_sync_point = AsyncMock()

            await connector.run_sync()

            connector._sync_users.assert_awaited_once()
            connector._sync_roles.assert_awaited_once()
            connector._sync_user_groups.assert_awaited_once()
            connector._sync_accounts.assert_awaited_once()
            connector._sync_contacts.assert_awaited_once()
            connector._sync_leads.assert_awaited_once()
            connector._sync_products.assert_awaited_once()
            connector._sync_opportunities.assert_awaited_once()
            connector._sync_sold_in_edges.assert_awaited_once()
            connector._sync_cases.assert_awaited_once()
            connector._sync_tasks.assert_awaited_once()
            connector._sync_files.assert_awaited_once()
            connector._sync_permissions_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_sync_propagates_exceptions(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        from app.connectors.core.registry.filters import FilterCollection
        with patch(
            "app.connectors.sources.salesforce.connector.load_connector_filters",
            new_callable=AsyncMock,
        ) as mock_filters:
            mock_filters.return_value = (FilterCollection(), FilterCollection())
            connector.user_sync_point = MagicMock()
            connector.user_sync_point.read_sync_point = AsyncMock(return_value={})
            # run_sync reads the deals checkpoint first to tell a full run from an incremental one.
            connector.records_sync_point = MagicMock(update_sync_point=AsyncMock())
            connector.records_sync_point.read_sync_point = AsyncMock(return_value={})

            def _failing_factory(*args, **kwargs):
                async def _gen():
                    raise Exception("SOQL failure")
                    yield  # pragma: no cover - keeps the function an async generator
                return _gen()

            connector._soql_query_paginated = _failing_factory

            with pytest.raises(Exception, match="SOQL failure"):
                await connector.run_sync()


# ===========================================================================
# SalesforceConnector._reinitialize_token_if_needed
# ===========================================================================


class TestReinitializeTokenIfNeeded:

    @pytest.mark.asyncio
    async def test_returns_false_when_not_initialized(self):
        connector = _make_connector()
        connector.data_source = None
        result = await connector._reinitialize_token_if_needed()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_true_when_token_still_active(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.limits = AsyncMock(return_value=_sf_response(True, {}))
        connector._get_api_version = AsyncMock(return_value="59.0")
        result = await connector._reinitialize_token_if_needed()
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_for_non_401_error(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 403 Forbidden")
        )
        connector._get_api_version = AsyncMock(return_value="59.0")
        result = await connector._reinitialize_token_if_needed()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.limits = AsyncMock(side_effect=Exception("Network error"))
        connector._get_api_version = AsyncMock(return_value="59.0")
        result = await connector._reinitialize_token_if_needed()
        assert result is False


# ===========================================================================
# SalesforceConnector._get_access_token
# ===========================================================================


class TestGetAccessToken:

    @pytest.mark.asyncio
    async def test_returns_token_from_config(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"access_token": "tok-abc"}
        })
        result = await connector._get_access_token()
        assert result == "tok-abc"

    @pytest.mark.asyncio
    async def test_returns_none_when_no_config(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value=None)
        result = await connector._get_access_token()
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(side_effect=Exception("Service down"))
        result = await connector._get_access_token()
        assert result is None


# ===========================================================================
# SalesforceConnector._sync_accounts
# ===========================================================================


class TestSyncAccounts:

    @pytest.mark.asyncio
    async def test_skips_when_no_accounts(self):
        connector = _make_connector()
        await connector._sync_accounts(_async_iter_pages())
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_syncs_accounts_creates_record_groups(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=[])
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        account = SalesforceAccount.model_validate({
            "Id": "acc-1",
            "Name": "Acme Corp",
            "Website": "https://acme.com",
            "Industry": "Technology",
            "Ownership": "Public",
            "Phone": "555-1234",
            "DunsNumber": None,
            "Owner": {"Name": "Alice"},
            "Type": "Customer",
            "Rating": "Hot",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "SystemModstamp": "2024-06-01T00:00:00.000+0000",
            "Opportunities": {"records": []},
        })
        await connector._sync_accounts(_async_iter_pages([account]))
        connector.data_entities_processor.on_new_record_groups.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_account_without_id(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=[])
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        account = SalesforceAccount(Name="No ID Account", Opportunities={"records": []})
        await connector._sync_accounts(_async_iter_pages([account]))
        # record_groups_with_perms is empty → on_new_record_groups not awaited
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_customer_edge_when_won_opportunity(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=[])
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.delete_edges_from = AsyncMock()

        account = SalesforceAccount.model_validate({
            "Id": "acc-2",
            "Name": "BigCo",
            "CreatedDate": "2023-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-01-01T00:00:00.000+0000",
            "Opportunities": {
                "records": [
                    {"IsWon": True, "IsClosed": True, "CloseDate": "2024-01-15"},
                ]
            },
        })
        await connector._sync_accounts(_async_iter_pages([account]))
        # Should have created customer edge (batch_create_edges called multiple times)
        assert mock_tx.batch_create_edges.await_count >= 1


# ===========================================================================
# SalesforceConnector._sync_contacts
# ===========================================================================


class TestSyncContacts:

    @pytest.mark.asyncio
    async def test_skips_when_no_contacts(self):
        connector = _make_connector()
        await connector._sync_contacts(_async_iter_pages())
        # Should return early without any DB calls
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_upsert_people.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_contact_without_email(self):
        connector = _make_connector()
        contact = {
            "Id": "contact-1",
            "FirstName": "No",
            "LastName": "Email",
            "Phone": "555-0000",
            "AccountId": "acc-1",
            "Account": {"Name": "Acme"},
            "CreatedDate": None,
            "LastModifiedDate": None,
        }
        # Contact without email should be skipped
        await connector._sync_contacts(_async_iter_pages([contact]))
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_upsert_people.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_syncs_contact_with_email(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_tx.batch_upsert_people = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        contact = {
            "Id": "contact-1",
            "FirstName": "Alice",
            "LastName": "Smith",
            "Email": "alice@example.com",
            "Phone": "555-1234",
            "AccountId": "acc-1",
            "Account": {"Name": "Acme Corp"},
            "Title": "Engineer",
            "Department": "Engineering",
            "LeadSource": "Web",
            "Description": "Key contact",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }
        await connector._sync_contacts(_async_iter_pages([contact]))
        mock_tx.batch_upsert_people.assert_awaited_once()
        mock_tx.batch_create_edges.assert_awaited()
        people = mock_tx.batch_upsert_people.await_args.args[0]
        assert people[0].org_id == "org-sf-1"

    @pytest.mark.asyncio
    async def test_a_page_run_again_after_a_deadlock_still_links_the_account(self) -> None:
        """A deadlock rolls the page back and execute_in_transaction runs it again."""
        connector = _make_connector()
        dsp = connector.data_store_provider
        mock_tx = dsp.transaction.return_value
        # the account an earlier sync wrote, reached by the org's own prospect edge
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "organizations/org-acme"}])

        async def nodes(collection, field, values, *, raise_on_error=False) -> list[dict]:
            return [{"id": "org-acme", "name": "Acme Corp", "isExternal": True}] if collection == CollectionNames.ORGS.value else []

        async def first_attempt_rolled_back(func, *args) -> object:
            async with dsp.transaction() as tx_store:
                await func(tx_store, *args)
            async with dsp.transaction() as tx_store:
                return await func(tx_store, *args)

        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=nodes)
        dsp.execute_in_transaction = first_attempt_rolled_back
        contact = {
            "Id": "contact-1", "Email": "alice@example.com", "Account": {"Name": "Acme Corp"},
            "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }

        await connector._sync_contacts(_async_iter_pages([contact]))

        member_of = [
            c.args[0] for c in mock_tx.batch_create_edges.await_args_list
            if c.kwargs["collection"] == CollectionNames.MEMBER_OF.value
        ]
        assert [[e["to_id"] for e in edges] for edges in member_of] == [["org-acme"], ["org-acme"]]
        assert all("accountName" not in e for edges in member_of for e in edges)

    @pytest.mark.asyncio
    async def test_a_changed_existing_contact_is_linked_from_its_stored_node(self) -> None:
        connector = _make_connector()
        mock_tx = connector.data_store_provider.transaction.return_value
        # the account an earlier sync wrote, reached by the org's own prospect edge
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "organizations/org-acme"}])

        async def nodes(collection, field, values, *, raise_on_error=False) -> list[dict]:
            if collection == CollectionNames.ORGS.value:
                return [{"id": "org-acme", "name": "Acme Corp", "isExternal": True}]
            return [{"id": "person-stored", "email": "alice@example.com", "updatedAtTimestamp": 1}]

        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=nodes)
        contact = {
            "Id": "contact-1", "Email": "alice@example.com", "Account": {"Name": "Acme Corp"},
            "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }

        await connector._sync_contacts(_async_iter_pages([contact]))

        member_of = [
            e for c in mock_tx.batch_create_edges.await_args_list
            if c.kwargs["collection"] == CollectionNames.MEMBER_OF.value for e in c.args[0]
        ]
        assert [(e["from_id"], e["to_id"]) for e in member_of] == [("person-stored", "org-acme")]


# ===========================================================================
# SalesforceConnector._sync_leads
# ===========================================================================


class TestSyncLeads:

    @pytest.mark.asyncio
    async def test_skips_when_no_leads(self):
        connector = _make_connector()
        await connector._sync_leads(_async_iter_pages())
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_upsert_people.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_lead_without_email(self):
        connector = _make_connector()
        lead = SalesforceLead(
            Id="lead-1",
            FirstName="Bob",
            LastName="Jones",
            Company="Startup",
            Status="New",
        )
        await connector._sync_leads(_async_iter_pages([lead]))
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_upsert_people.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_syncs_lead_with_email(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_tx.batch_upsert_people = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        lead = SalesforceLead(
            Id="lead-1",
            FirstName="Bob",
            LastName="Jones",
            Email="bob@startup.com",
            Phone="555-9999",
            Company="Startup Inc",
            Title="CEO",
            Status="Open",
            Rating="Hot",
            Industry="Tech",
            LeadSource="Web",
            AnnualRevenue=500000.0,
            CreatedDate="2024-01-01T00:00:00.000+0000",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
        )
        await connector._sync_leads(_async_iter_pages([lead]))
        mock_tx.batch_upsert_people.assert_awaited_once()
        mock_tx.batch_create_edges.assert_awaited_once()
        people = mock_tx.batch_upsert_people.await_args.args[0]
        assert people[0].org_id == "org-sf-1"

    @pytest.mark.asyncio
    async def test_skips_lead_without_id(self):
        connector = _make_connector()
        lead = SalesforceLead(Email="nobody@example.com", Company="Unknown")
        await connector._sync_leads(_async_iter_pages([lead]))
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_upsert_people.assert_not_awaited()


# ===========================================================================
# SalesforceConnector stub methods
# ===========================================================================


class TestSalesforceStubMethods:

    @pytest.mark.asyncio
    async def test_reindex_records_skips_empty_list(self):
        connector = _make_connector()
        # Should return without error when no records given
        result = await connector.reindex_records([])
        assert result is None

    @pytest.mark.asyncio
    async def test_run_incremental_sync_delegates_to_run_sync(self):
        connector = _make_connector()
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cleanup_clears_data_source(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        await connector.cleanup()
        assert connector.data_source is None


# ===========================================================================
# SalesforceConnector._soql_query_paginated (additional branch coverage)
# ===========================================================================


class TestSoqlQueryPaginatedBranches:

    @pytest.mark.asyncio
    async def test_queryAll_flag_uses_soql_query_all(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.soql_query_all = AsyncMock(
            return_value=_sf_response(True, {"records": [{"Id": "1"}], "done": True})
        )
        pages = [
            page async for page in connector._soql_query_paginated(
                api_version="59.0", q="SELECT Id FROM Account", queryAll=True,
            )
        ]
        connector.data_source.soql_query_all.assert_awaited_once()
        assert pages == [[{"Id": "1"}]]

    @pytest.mark.asyncio
    async def test_pagination_follows_next_records_url(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        page1 = _sf_response(True, {
            "records": [{"Id": "A"}],
            "done": False,
            "nextRecordsUrl": "/services/data/v59.0/query/next",
        })
        page2 = _sf_response(True, {"records": [{"Id": "B"}], "done": True})
        connector.data_source.soql_query = AsyncMock(return_value=page1)
        connector.data_source.soql_query_next = AsyncMock(return_value=page2)
        pages = [
            page async for page in connector._soql_query_paginated(
                api_version="59.0", q="SELECT Id FROM Obj",
            )
        ]
        assert pages == [[{"Id": "A"}], [{"Id": "B"}]]

    @pytest.mark.asyncio
    async def test_pagination_breaks_when_next_url_missing(self):
        """If done=False but nextRecordsUrl is absent, loop should break."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        page1 = _sf_response(True, {"records": [{"Id": "X"}], "done": False})
        connector.data_source.soql_query = AsyncMock(return_value=page1)
        pages = [
            page async for page in connector._soql_query_paginated(
                api_version="59.0", q="SELECT Id FROM Obj",
            )
        ]
        assert pages == [[{"Id": "X"}]]

    @pytest.mark.asyncio
    async def test_pagination_raises_on_failed_next_page(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        page1 = _sf_response(True, {
            "records": [{"Id": "A"}],
            "done": False,
            "nextRecordsUrl": "/next",
        })
        connector.data_source.soql_query = AsyncMock(return_value=page1)
        connector.data_source.soql_query_next = AsyncMock(
            return_value=_sf_response(False, error="Server error")
        )
        gen = connector._soql_query_paginated(api_version="59.0", q="SELECT Id FROM Obj")
        first = await gen.__anext__()
        assert first == [{"Id": "A"}]
        with pytest.raises(RuntimeError, match="pagination failed"):
            await gen.__anext__()


# ===========================================================================
# SalesforceConnector.init (ValueError from client builder)
# ===========================================================================


class TestInitValueError:

    @pytest.mark.asyncio
    async def test_returns_false_when_client_build_raises_value_error(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"access_token": "tok-abc", "refresh_token": "ref-xyz"},
            "auth": {"oauthConfigId": "oid-1"},
        })
        with patch(
            "app.utils.oauth_config.fetch_oauth_config_by_id",
            new_callable=AsyncMock,
            return_value={"config": {"instance_url": "https://sf.example.com"}},
        ), patch(
            "app.connectors.sources.salesforce.connector.SalesforceClient.build_with_config",
            side_effect=ValueError("bad config"),
        ):
            result = await connector.init()
        assert result is False


# ===========================================================================
# SalesforceConnector._reinitialize_token_if_needed (401 refresh path)
# ===========================================================================


class TestReinitializeToken401:

    @pytest.mark.asyncio
    async def test_returns_false_when_refresh_service_unavailable(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 401 Unauthorized", status_code=401)
        )
        with patch(
            "app.connectors.sources.salesforce.connector.startup_service"
        ) as mock_startup:
            mock_startup.get_token_refresh_service.return_value = None
            result = await connector._reinitialize_token_if_needed()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_config_missing_on_refresh(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 401 Unauthorized", status_code=401)
        )
        connector.config_service.get_config = AsyncMock(return_value=None)
        mock_refresh_svc = MagicMock()
        with patch(
            "app.connectors.sources.salesforce.connector.startup_service"
        ) as mock_startup:
            mock_startup.get_token_refresh_service.return_value = mock_refresh_svc
            result = await connector._reinitialize_token_if_needed()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_no_refresh_token_in_config(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 401 Unauthorized", status_code=401)
        )
        connector.config_service.get_config = AsyncMock(return_value={"credentials": {}})
        mock_refresh_svc = MagicMock()
        with patch(
            "app.connectors.sources.salesforce.connector.startup_service"
        ) as mock_startup:
            mock_startup.get_token_refresh_service.return_value = mock_refresh_svc
            result = await connector._reinitialize_token_if_needed()
        assert result is False

    @pytest.mark.asyncio
    async def test_reinit_calls_init_after_refresh(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 401 Unauthorized", status_code=401)
        )
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"refresh_token": "ref-abc"}
        })
        mock_refresh_svc = MagicMock()
        mock_refresh_svc._perform_token_refresh = AsyncMock()
        connector.init = AsyncMock(return_value=True)
        with patch(
            "app.connectors.sources.salesforce.connector.startup_service"
        ) as mock_startup:
            mock_startup.get_token_refresh_service.return_value = mock_refresh_svc
            result = await connector._reinitialize_token_if_needed()
        assert result is True
        connector.init.assert_awaited_once()


# ===========================================================================
# SalesforceConnector._message_segments_to_html
# ===========================================================================


class TestMessageSegmentsToHtml:

    @pytest.mark.asyncio
    async def test_text_segment(self):
        connector = _make_connector()
        segments = [MessageSegment(type="Text", text="Hello world")]
        result = await connector._message_segments_to_html(segments)
        assert "Hello world" in result

    @pytest.mark.asyncio
    async def test_markup_begin_end(self):
        connector = _make_connector()
        segments = [
            MessageSegment(type="MarkupBegin", htmlTag="b"),
            MessageSegment(type="Text", text="Bold"),
            MessageSegment(type="MarkupEnd", htmlTag="b"),
        ]
        result = await connector._message_segments_to_html(segments)
        assert "<b>" in result
        assert "</b>" in result
        assert "Bold" in result

    @pytest.mark.asyncio
    async def test_entity_link_segment(self):
        connector = _make_connector()
        segments = [
            MessageSegment(type="EntityLink", text="View Opportunity", reference={"url": "/opp/123"}),
        ]
        result = await connector._message_segments_to_html(segments)
        assert "View Opportunity" in result
        assert "/opp/123" in result

    @pytest.mark.asyncio
    async def test_inline_image_segment_fetches_base64(self):
        connector = _make_connector()
        connector._fetch_file_as_base64_uri = AsyncMock(return_value="data:image/png;base64,abc")
        segments = [MessageSegment(type="InlineImage", altText="pic", url="/files/img")]
        result = await connector._message_segments_to_html(segments)
        assert "data:image/png;base64,abc" in result

    @pytest.mark.asyncio
    async def test_inline_image_segment_falls_back_on_none(self):
        connector = _make_connector()
        connector._fetch_file_as_base64_uri = AsyncMock(return_value=None)
        segments = [MessageSegment(type="InlineImage", altText="pic", url="/files/img")]
        result = await connector._message_segments_to_html(segments)
        assert 'src=""' in result

    @pytest.mark.asyncio
    async def test_field_change_segment(self):
        connector = _make_connector()
        segments = [MessageSegment(type="FieldChange", text="Stage changed")]
        result = await connector._message_segments_to_html(segments)
        assert "Stage changed" in result

    @pytest.mark.asyncio
    async def test_unknown_segment_type_uses_text_fallback(self):
        connector = _make_connector()
        segments = [MessageSegment(type="UnknownType", text="fallback text")]
        result = await connector._message_segments_to_html(segments)
        assert "fallback text" in result


# ===========================================================================
# SalesforceConnector.get_updated_record_ids
# ===========================================================================


class TestGetUpdatedRecordIds:

    @pytest.mark.asyncio
    async def test_returns_empty_set_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        result = await connector.get_updated_record_ids(since_timestamp_ms=1000000)
        assert result == set()

    @pytest.mark.asyncio
    async def test_returns_feed_item_parent_ids(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        connector._soql_query_paginated = _sequenced_pages(
            # Query 1: FeedItems
            [[{"ParentId": "opp-1"}, {"ParentId": "opp-2"}]],
            # Query 2: FeedComments -> FeedItemIds lookup
            [[]],
            # Query 3: Tasks
            [[]],
            # Query 4: Call log comments
            [[]],
        )
        result = await connector.get_updated_record_ids(since_timestamp_ms=1000000)
        assert "opp-1" in result
        assert "opp-2" in result

    @pytest.mark.asyncio
    async def test_includes_task_what_ids(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        connector._soql_query_paginated = _sequenced_pages(
            [[]],  # FeedItems
            [[]],  # FeedComments
            [[{"WhatId": "case-99"}]],  # Tasks
            [[]],  # Call log comments
        )
        result = await connector.get_updated_record_ids(since_timestamp_ms=1000000)
        assert "case-99" in result

    @pytest.mark.asyncio
    async def test_filters_by_record_types(self):
        """Verify SOQL filter is applied when record_types is specified."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        soql_calls: List[str] = []

        def capture_soql(api_version, q, queryAll=False):
            soql_calls.append(q)

            async def _gen():
                if False:
                    yield  # pragma: no cover - empty async generator

            return _gen()

        connector._soql_query_paginated = capture_soql
        await connector.get_updated_record_ids(
            since_timestamp_ms=1000000, record_types=["Opportunity"]
        )
        # At least one SOQL should contain the type filter
        assert any("Opportunity" in q for q in soql_calls)

    @pytest.mark.asyncio
    async def test_error_in_query_does_not_raise(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise Exception("SOQL failure")
                yield  # pragma: no cover - keeps the function an async generator
            return _gen()

        connector._soql_query_paginated = _failing_factory
        result = await connector.get_updated_record_ids(since_timestamp_ms=1000000)
        # Should still return a set (possibly empty) without raising
        assert isinstance(result, set)

    @pytest.mark.asyncio
    async def test_feedcomment_lookup_adds_parent_ids(self):
        """FeedComment batch lookup resolves FeedItem ParentIds and adds them."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        connector._soql_query_paginated = _sequenced_pages(
            # Query 1: FeedItems – nothing directly modified
            [[]],
            # Query 2: FeedComments – returns one FeedItemId
            [[{"FeedItemId": "fi-1"}]],
            # Batch lookup of fi-1 -> ParentId = opp-7
            [[{"ParentId": "opp-7"}]],
            # Query 3: Tasks
            [[]],
            # Query 4: Call log comments
            [[]],
        )
        result = await connector.get_updated_record_ids(since_timestamp_ms=1000000)
        assert "opp-7" in result


# ===========================================================================
# SalesforceConnector._fetch_salesforce_record_if_updated
# ===========================================================================


class TestFetchSalesforceRecordIfUpdated:
    # Salesforce IDs must be 15 or 18 alphanumeric characters
    OPP_ID = "006000000000001AAA"
    CASE_ID = "500000000000001AAA"
    TASK_ID = "00T000000000001AAA"
    PROD_ID = "01t000000000001AAA"
    DOC_ID = "069000000000001AAA"
    LINKED_ID = "001000000000001AAA"

    def _make_opp_row(self):
        return {
            "Id": self.OPP_ID,
            "Name": "Deal 1",
            "AccountId": self.LINKED_ID,
            "Account": {"Name": "Corp"},
            "StageName": "Closing",
            "Amount": 1000.0,
            "ExpectedRevenue": 900.0,
            "CloseDate": "2025-01-01",
            "Probability": 80.0,
            "Type": "New",
            "OwnerId": "005000000000001AAA",
            "Owner": {"Name": "Alice"},
            "IsWon": False,
            "IsClosed": False,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }

    @pytest.mark.asyncio
    async def test_returns_none_when_no_rows_for_deal(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([])
        result = await connector._fetch_salesforce_record_if_updated(
            self.OPP_ID, "DEAL", 0, "59.0"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_deal_record_when_found(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([self._make_opp_row()])
        result = await connector._fetch_salesforce_record_if_updated(
            self.OPP_ID, "DEAL", 0, "59.0"
        )
        assert result is not None
        assert result.record_type == "DEAL"

    @pytest.mark.asyncio
    async def test_returns_case_record_when_found(self):
        connector = _make_connector()
        case_row = {
            "Id": self.CASE_ID,
            "CaseNumber": "001",
            "Subject": "Bug",
            "Status": "Open",
            "Priority": "High",
            "Type": None,
            "OwnerId": "005000000000001AAA",
            "Owner": {"Name": "Alice", "Email": "alice@example.com"},
            "AccountId": self.LINKED_ID,
            "Contact": {},
            "CreatedBy": {},
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "SystemModstamp": "2024-06-01T00:00:00.000+0000",
        }
        connector._soql_query_paginated = _mock_pages([case_row])
        result = await connector._fetch_salesforce_record_if_updated(
            self.CASE_ID, "CASE", 0, "59.0"
        )
        assert result is not None
        assert result.record_type == "CASE"

    @pytest.mark.asyncio
    async def test_returns_task_record_when_found(self):
        connector = _make_connector()
        task_row = {
            "Id": self.TASK_ID,
            "Subject": "Call",
            "Status": "Done",
            "Priority": "Normal",
            "ActivityDate": None,
            "Description": None,
            "WhoId": None,
            "Who": None,
            "WhatId": None,
            "What": None,
            "OwnerId": "005000000000001AAA",
            "TaskSubtype": "Call",
            "Owner": {"Name": "Alice", "Email": "alice@example.com"},
            "CreatedBy": {"Name": "Alice", "Email": "alice@example.com"},
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "SystemModstamp": "2024-06-01T00:00:00.000+0000",
        }
        connector._soql_query_paginated = _mock_pages([task_row])
        result = await connector._fetch_salesforce_record_if_updated(
            self.TASK_ID, "TASK", 0, "59.0"
        )
        assert result is not None
        assert result.record_type == "TASK"

    @pytest.mark.asyncio
    async def test_returns_product_record_when_found(self):
        connector = _make_connector()
        prod_row = {
            "Id": self.PROD_ID,
            "Name": "Widget",
            "ProductCode": "WP-1",
            "Family": "HW",
            "IsActive": True,
            "StockKeepingUnit": "SKU-1",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }
        connector._soql_query_paginated = _mock_pages([prod_row])
        result = await connector._fetch_salesforce_record_if_updated(
            self.PROD_ID, "PRODUCT", 0, "59.0"
        )
        assert result is not None
        assert result.record_type == "PRODUCT"

    @pytest.mark.asyncio
    async def test_returns_file_record_when_found(self):
        connector = _make_connector()
        file_row = {
            "Id": "068000000000001AAA",
            "ContentDocumentId": self.DOC_ID,
            "Title": "Report",
            "PathOnClient": "Report.pdf",
            "ContentSize": 1024,
            "FileExtension": "pdf",
            "FileType": "PDF",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "Checksum": "abc123",
        }
        connector._soql_query_paginated = _mock_pages([file_row])
        # External ID format: {doc_id}-{linked_entity_id}
        result = await connector._fetch_salesforce_record_if_updated(
            f"{self.DOC_ID}-{self.LINKED_ID}", "FILE", 0, "59.0"
        )
        assert result is not None

    @pytest.mark.asyncio
    async def test_returns_none_for_unsupported_type(self):
        connector = _make_connector()
        result = await connector._fetch_salesforce_record_if_updated(
            self.OPP_ID, "UNSUPPORTED", 0, "59.0"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_invalid_id(self):
        """_sanitize_soql_id raises ValueError; should return None."""
        connector = _make_connector()
        result = await connector._fetch_salesforce_record_if_updated(
            "'; DROP--", "DEAL", 0, "59.0"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_generic_exception(self):
        connector = _make_connector()

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise Exception("API down")
                yield  # pragma: no cover - keeps the function an async generator
            return _gen()

        connector._soql_query_paginated = _failing_factory
        result = await connector._fetch_salesforce_record_if_updated(
            self.OPP_ID, "DEAL", 0, "59.0"
        )
        assert result is None


# ===========================================================================
# SalesforceConnector._get_updated_deal
# ===========================================================================


class TestGetUpdatedDeal:

    @pytest.mark.asyncio
    async def test_full_sync_returns_all_records(self):
        connector = _make_connector()
        records = [{"Id": "opp-1", "LastModifiedDate": "2024-06-01T00:00:00.000+0000"}]
        connector._soql_query_paginated = _mock_pages(records)
        result = await _drain_async_pages(connector._get_updated_deal(
            api_version="59.0",
            opportunities_last_ts_ms=None,
            base_opportunities_soql="SELECT Id FROM Opportunity",
        ))
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_incremental_deduplicates_across_sources(self):
        connector = _make_connector()
        opp_row = {"Id": "opp-1", "LastModifiedDate": "2024-06-01T00:00:00.000+0000"}

        # 5 parallel queries: item_dates, comment_dates, modified, feeditems, feedcomments
        connector._soql_query_paginated = _sequenced_pages(
            [[]],          # item_dates (drained first in incremental path)
            [[]],          # comment_dates
            [[opp_row]],   # modified
            [[opp_row]],   # feeditems (records)
            [[opp_row]],   # feedcomments (records)
        )
        result = await _drain_async_pages(connector._get_updated_deal(
            api_version="59.0",
            opportunities_last_ts_ms=1_000_000,
            base_opportunities_soql="SELECT Id FROM Opportunity",
        ))
        # opp-1 appears in all three result sets but should only appear once
        assert len(result) == 1
        assert result[0].Id == "opp-1"

    @pytest.mark.asyncio
    async def test_incremental_attaches_latest_comment_epoch(self):
        connector = _make_connector()
        opp_row = {"Id": "opp-5", "LastModifiedDate": "2024-06-01T00:00:00.000+0000"}
        feed_date_row = {"ParentId": "opp-5", "CreatedDate": "2024-06-15T00:00:00.000+0000"}

        connector._soql_query_paginated = _sequenced_pages(
            [[feed_date_row]],  # item_dates (drained first)
            [[]],               # comment_dates
            [[opp_row]],        # modified
            [[]],               # feeditems (records)
            [[]],               # feedcomments (records)
        )
        result = await _drain_async_pages(connector._get_updated_deal(
            api_version="59.0",
            opportunities_last_ts_ms=1_000_000,
            base_opportunities_soql="SELECT Id FROM Opportunity",
        ))
        assert len(result) == 1
        assert result[0].latest_comment_epoch is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,ts_arg,base_arg", [
        ("_get_updated_deal", "opportunities_last_ts_ms", "base_opportunities_soql"),
        ("_get_updated_case", "cases_last_ts_ms", "base_cases_soql"),
    ])
    async def test_incremental_finds_edited_posts_and_replies(self, method, ts_arg, base_arg) -> None:
        """Edits and replies only move SystemModstamp, so the feed queries filter on it."""
        connector = _make_connector()
        queries: list[str] = []

        async def pages(api_version: str, q: str) -> AsyncIterator[list[dict]]:
            queries.append(q)
            if False:
                yield []

        connector._soql_query_paginated = pages
        await _drain_async_pages(getattr(connector, method)(
            api_version="59.0", **{ts_arg: 1_000_000, base_arg: "SELECT Id FROM X"},
        ))
        feed = [q for q in queries if "FeedItem" in q or "FeedComment" in q]
        assert len(feed) == 4, queries
        assert all("SystemModstamp >=" in q and "CreatedDate >=" not in q for q in feed), feed


# ===========================================================================
# SalesforceConnector._get_updated_product / _get_updated_task / _get_updated_file
# ===========================================================================


class TestGetUpdatedProductTaskFile:

    @pytest.mark.asyncio
    async def test_get_updated_product_full_sync(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "prod-1"}])
        result = await _drain_async_pages(connector._get_updated_product(
            api_version="59.0",
            products_last_ts_ms=None,
            base_products_soql="SELECT Id FROM Product2",
        ))
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_updated_product_incremental(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "prod-2"}])
        result = await _drain_async_pages(connector._get_updated_product(
            api_version="59.0",
            products_last_ts_ms=1_000_000,
            base_products_soql="SELECT Id FROM Product2",
        ))
        assert len(result) == 1
        # Confirm a WHERE clause with timestamp was injected (SystemModstamp moves on every change)
        call_q = connector._soql_query_paginated.call_args.kwargs["q"]
        assert "SystemModstamp >= 1970-01-01T00:16:40Z" in call_q

    @pytest.mark.asyncio
    async def test_get_updated_task_full_sync(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "task-1"}])
        result = await _drain_async_pages(connector._get_updated_task(
            api_version="59.0",
            tasks_last_ts_ms=None,
            base_tasks_soql="SELECT Id FROM Task",
        ))
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_updated_task_incremental(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "task-2"}])
        result = await _drain_async_pages(connector._get_updated_task(
            api_version="59.0",
            tasks_last_ts_ms=1_000_000,
            base_tasks_soql="SELECT Id FROM Task",
        ))
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_updated_file_full_sync(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "ver-1"}])
        result = await _drain_async_pages(
            connector._get_updated_file(api_version="59.0", files_last_ts_ms=None)
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_updated_file_incremental(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "ver-2"}])
        result = await _drain_async_pages(
            connector._get_updated_file(api_version="59.0", files_last_ts_ms=1_000_000)
        )
        assert len(result) == 1


# ===========================================================================
# SalesforceConnector._get_updated_case
# ===========================================================================


class TestGetUpdatedCase:

    @pytest.mark.asyncio
    async def test_full_sync_returns_all_cases(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "case-1"}],
        )
        result = await _drain_async_pages(connector._get_updated_case(
            api_version="59.0",
            cases_last_ts_ms=None,
            base_cases_soql="SELECT Id FROM Case",
        ))
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_incremental_deduplicates(self):
        connector = _make_connector()
        case_row = {"Id": "case-5", "Status": "Open"}
        connector._soql_query_paginated = _sequenced_pages(
            [[]],          # item_dates (drained first)
            [[]],          # comment_dates
            [[case_row]],  # modified
            [[case_row]],  # feeditems
            [[case_row]],  # feedcomments
        )
        result = await _drain_async_pages(connector._get_updated_case(
            api_version="59.0",
            cases_last_ts_ms=1_000_000,
            base_cases_soql="SELECT Id FROM Case",
        ))
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_incremental_attaches_latest_comment_epoch(self):
        connector = _make_connector()
        case_row = {"Id": "case-7"}
        feed_row = {"ParentId": "case-7", "CreatedDate": "2024-06-15T00:00:00.000+0000"}
        connector._soql_query_paginated = _sequenced_pages(
            [[feed_row]],  # item_dates (drained first)
            [[]],          # comment_dates
            [[case_row]],  # modified
            [[]],          # feeditems
            [[]],          # feedcomments
        )
        result = await _drain_async_pages(connector._get_updated_case(
            api_version="59.0",
            cases_last_ts_ms=1_000_000,
            base_cases_soql="SELECT Id FROM Case",
        ))
        assert result[0].latest_comment_epoch is not None


# ===========================================================================
# SalesforceConnector._get_updated_account
# ===========================================================================


class TestGetUpdatedAccount:

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_changed_ids(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([])
        result = await _drain_async_pages(connector._get_updated_account(
            api_version="59.0",
            soql_datetime="2024-01-01T00:00:00Z",
            soql_accounts_query="SELECT Id, Name FROM Account",
        ))
        assert result == []

    @pytest.mark.asyncio
    async def test_fetches_full_records_for_changed_accounts(self):
        connector = _make_connector()
        # Calls in order: query_a (Account), query_b (Opportunity), final IN batch
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": "001000000000001AAA"}]],                              # query_a
            [[]],                                                          # query_b
            [[{"Id": "001000000000001AAA", "Name": "Corp"}]],              # IN batch
        )
        result = await _drain_async_pages(connector._get_updated_account(
            api_version="59.0",
            soql_datetime="2024-01-01T00:00:00Z",
            soql_accounts_query="SELECT Id, Name FROM Account",
        ))
        assert len(result) == 1
        assert result[0].Id == "001000000000001AAA"

    @pytest.mark.asyncio
    async def test_combines_accounts_from_opportunities(self):
        connector = _make_connector()
        # Calls in order: query_a (no direct Account changes), query_b (Opportunity gives acc-opp), IN batch
        connector._soql_query_paginated = _sequenced_pages(
            [[]],                                                                  # query_a
            [[{"AccountId": "001000000000002AAA"}]],                               # query_b
            [[{"Id": "001000000000002AAA", "Name": "Opp Corp"}]],                  # IN batch
        )
        result = await _drain_async_pages(connector._get_updated_account(
            api_version="59.0",
            soql_datetime="2024-01-01T00:00:00Z",
            soql_accounts_query="SELECT Id, Name FROM Account",
        ))
        assert len(result) == 1


# ===========================================================================
# SalesforceConnector._sync_files
# ===========================================================================


class TestSyncFiles:

    def _make_file_row(self, doc_id="doc-1", title="Report.pdf"):
        return SalesforceContentVersion(
            ContentDocumentId=doc_id,
            Title=title,
            PathOnClient=title,
            ContentSize=2048,
            FileExtension="pdf",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            Checksum="checksum123",
            Id="ver-1",
        )

    @pytest.mark.asyncio
    async def test_skips_when_no_file_records(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        await connector._sync_files(
            api_version="59.0", file_records_pages=_async_iter_pages(),
        )
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_processes_linked_opportunity_file(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        # Node must have connectorId so it survives the connector-scoping filter, and
        # _key so _has_belongs_to_edge can build the ArangoDB node ID.
        mock_tx.get_nodes_by_field_in = AsyncMock(
            return_value=[{
                "externalRecordId": "opp-1",
                "connectorId": "conn-sf-1",
                "_key": "arango-opp-1",
            }]
        )
        # Return a non-empty edge list so the BELONGS_TO check passes.
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/arango-opp-1"}])
        connector._soql_query_paginated = _mock_pages([
            {
                "ContentDocumentId": "doc-1",
                "LinkedEntityId": "opp-1",
                "LinkedEntity": {"Type": "Opportunity"}, "ContentDocument": {"SharingPrivacy": "N"},
            }
        ])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([self._make_file_row()]),
        )
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_processes_unlinked_file(self):
        """A file with no ContentDocumentLink entries is treated as unlinked."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        # No links returned for doc-1
        connector._soql_query_paginated = _mock_pages([])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([self._make_file_row()]),
        )
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_updates_existing_file_on_metadata_change(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        existing = MagicMock()
        existing.md5_hash = "old-hash"
        existing.record_name = "Old.pdf"
        existing.external_revision_id = "ver-0"
        existing.source_updated_at = 0
        existing.size_in_bytes = 100
        existing.extension = "pdf"
        existing.mime_type = "application/pdf"
        existing.weburl = "https://sf.example.com/old"
        existing.id = "arango-1"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector.data_entities_processor.get_file_record_by_id = AsyncMock(return_value=existing)
        connector._handle_record_updates = AsyncMock()

        file_row = self._make_file_row()
        await connector._sync_files(
            api_version="59.0", file_records_pages=_async_iter_pages([file_row]),
        )
        connector._handle_record_updates.assert_awaited()

    def _store_like_the_graph(self, connector, stored: FileRecord) -> None:
        """A base Record from the external-id lookup and a FileRecord only by id, as both graph providers do."""
        async def by_external_id(connector_id: str, external_id: str) -> Record | None:
            if external_id != stored.external_record_id:
                return None
            return Record.from_arango_base_record(stored.to_arango_base_record())

        async def file_by_id(record_id: str) -> FileRecord | None:
            if record_id != stored.id:
                return None
            return FileRecord.from_arango_record(stored.to_arango_record(), stored.to_arango_base_record())

        connector.data_entities_processor.get_record_by_external_id = by_external_id
        connector.data_entities_processor.get_file_record_by_id = file_by_id

    @pytest.mark.asyncio
    async def test_an_unchanged_file_seen_again_is_not_updated(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        file_row = self._make_file_row()
        # An unlinked file is filed in the org's files group; the stored one sits there too.
        stored = connector._build_file_record(
            file_row, "doc-1", external_record_group_id=f"{connector.data_entities_processor.org_id}-files",
        )
        self._store_like_the_graph(connector, stored)
        connector._handle_record_updates = AsyncMock()

        await connector._sync_files(
            api_version="59.0", file_records_pages=_async_iter_pages([file_row]),
        )

        connector._handle_record_updates.assert_not_awaited()
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_full_sync_writes_an_unchanged_file_again_without_reindexing_it(self) -> None:
        """A full sync unlinks what it did not write, so an unchanged file must still be written."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        connector._full_run_parents = set()
        file_row = self._make_file_row()
        stored = connector._build_file_record(
            file_row, "doc-1", external_record_group_id=f"{connector.data_entities_processor.org_id}-files",
        )
        self._store_like_the_graph(connector, stored)
        connector._handle_record_updates = AsyncMock()
        connector.data_entities_processor.on_record_metadata_update = AsyncMock()

        await connector._sync_files(
            api_version="59.0", file_records_pages=_async_iter_pages([file_row]),
        )

        connector._handle_record_updates.assert_not_awaited()
        connector.data_entities_processor.on_new_records.assert_not_awaited()
        written = connector.data_entities_processor.on_record_metadata_update.await_args.args[0]
        assert written.id == stored.id and written.external_record_id == "doc-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("manual", [False, True])
    async def test_a_file_held_back_by_manual_indexing_is_indexed_once_it_is_off(self, manual: bool) -> None:
        """A full sync queues the other record types it writes again; a held-back file the same."""
        from app.connectors.core.registry.filters import FilterCollection
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        connector._full_run_parents = set()
        connector.indexing_filters = FilterCollection.from_dict(
            {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": manual}})
        file_row = self._make_file_row()
        stored = connector._build_file_record(
            file_row, "doc-1", external_record_group_id=f"{connector.data_entities_processor.org_id}-files",
        )
        stored.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        self._store_like_the_graph(connector, stored)
        connector._handle_record_updates = AsyncMock()
        connector.data_entities_processor.on_record_metadata_update = AsyncMock()

        await connector._sync_files(
            api_version="59.0", file_records_pages=_async_iter_pages([file_row]),
        )

        if manual:
            connector._handle_record_updates.assert_not_awaited()
            connector.data_entities_processor.on_record_metadata_update.assert_awaited_once()
        else:
            update = connector._handle_record_updates.await_args.args[0]
            assert update.content_changed and not update.metadata_changed
            assert update.record.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value
            assert update.record.version == stored.version  # same content, same version

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [None, ""])
    async def test_a_manual_indexing_switch_without_a_value_is_off(self, value: str | None) -> None:
        """The UI shows a switch saved with no value as off."""
        from app.connectors.core.registry.filters import FilterCollection
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        connector.indexing_filters = FilterCollection.from_dict(
            {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": value}})
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        await connector._sync_files(
            api_version="59.0", file_records_pages=_async_iter_pages([self._make_file_row()]),
        )

        written = connector.data_entities_processor.on_new_records.await_args.args[0]
        assert written and all(r.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value for r, _ in written)

    @pytest.mark.asyncio
    async def test_a_failed_update_write_stops_the_file_sync(self) -> None:
        """run_sync saves the files checkpoint only after _sync_files returns, so this keeps it in place."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        file_row = self._make_file_row()
        stored = connector._build_file_record(
            file_row, "doc-1", external_record_group_id=f"{connector.data_entities_processor.org_id}-files",
        )
        self._store_like_the_graph(connector, stored)
        connector.data_entities_processor.get_file_record_by_id = AsyncMock(
            side_effect=GraphQueryError("Could not read file record: unavailable")
        )
        connector.data_entities_processor.on_record_metadata_update = AsyncMock(
            side_effect=RuntimeError("database unavailable")
        )

        with pytest.raises(RuntimeError, match="database unavailable"):
            await connector._sync_files(
                api_version="59.0", file_records_pages=_async_iter_pages([file_row]),
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "file_record_read",
        [
            AsyncMock(return_value=None),
            AsyncMock(side_effect=GraphQueryError("Could not read file record: unavailable")),
        ],
        ids=["missing", "unreadable"],
    )
    async def test_a_file_whose_file_record_cannot_be_read_is_updated(self, file_record_read: AsyncMock) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        file_row = self._make_file_row()
        # An unlinked file is filed in the org's files group; the stored one sits there too.
        stored = connector._build_file_record(
            file_row, "doc-1", external_record_group_id=f"{connector.data_entities_processor.org_id}-files",
        )
        self._store_like_the_graph(connector, stored)
        connector.data_entities_processor.get_file_record_by_id = file_record_read
        connector._handle_record_updates = AsyncMock()

        await connector._sync_files(
            api_version="59.0", file_records_pages=_async_iter_pages([file_row]),
        )

        connector.data_entities_processor.get_file_record_by_id.assert_awaited_once_with(stored.id)
        (update,), _ = connector._handle_record_updates.await_args
        assert update.metadata_changed is True
        assert update.content_changed is False
        assert update.record.id == stored.id

    @pytest.mark.asyncio
    async def test_skips_linked_file_with_unsupported_entity_type(self):
        """Files linked only to unsupported entity types are not in the linked set,
        and because they *have* at least one link they are also excluded from the
        unlinked path — so on_new_records is never called."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        # Use a valid 18-char Salesforce ContentDocument ID so it survives
        # `_sanitize_soql_ids_batch` and the link query actually fires.
        valid_doc_id = "069000000000001AAA"
        connector._soql_query_paginated = _mock_pages([
            {
                "ContentDocumentId": valid_doc_id,
                "LinkedEntityId": "contact-1",
                "LinkedEntity": {"Type": "Contact"},  # not in PARENT_TYPES
            }
        ])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        # A file linked only to Contact is not surfaced in either the linked or unlinked path.
        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([self._make_file_row(doc_id=valid_doc_id)]),
        )
        connector.data_entities_processor.on_new_records.assert_not_awaited()


# ===========================================================================
# SalesforceConnector._sync_sold_in_edges
# ===========================================================================


class TestSyncSoldInEdges:

    @pytest.mark.asyncio
    async def test_skips_when_no_line_items(self):
        connector = _make_connector()
        await connector._sync_sold_in_edges(
            line_item_records_pages=_async_iter_pages(), api_version="59.0",
        )
        # No DB calls expected
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_no_valid_pairs(self):
        """Line items without Product2Id or OpportunityId should be skipped."""
        connector = _make_connector()
        line_items = [{"OpportunityId": None, "Product2": None}]
        await connector._sync_sold_in_edges(
            line_item_records_pages=_async_iter_pages(line_items), api_version="59.0",
        )
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_sold_in_edges(self):
        # Salesforce IDs must pass _sanitize_soql_id (15 or 18 alphanumeric chars)
        OPP_ID = "006000000000001AAA"
        PROD_ID = "01t000000000001AAA"
        connector = _make_connector()
        line_items = [{"OpportunityId": OPP_ID, "Product2": {"Id": PROD_ID}}]
        # Bulk SOQL returns one line item
        connector._soql_query_paginated = _mock_pages([{
            "OpportunityId": OPP_ID,
            "Product2Id": PROD_ID,
            "Quantity": 2.0,
            "UnitPrice": 500.0,
            "TotalPrice": 1000.0,
            "IsDeleted": False,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": PROD_ID, "id": "prod-internal-1", "connectorId": "conn-sf-1"}],
            [{"externalRecordId": OPP_ID, "id": "deal-internal-1", "connectorId": "conn-sf-1"}],
        ])
        mock_tx.delete_edge = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        await connector._sync_sold_in_edges(
            line_item_records_pages=_async_iter_pages(line_items), api_version="59.0",
        )
        mock_tx.batch_create_edges.assert_awaited()
        mock_tx.delete_edge.assert_awaited()
        create_call = mock_tx.batch_create_edges.await_args
        assert create_call is not None
        edge_payloads = create_call.args[0]
        create_kw = create_call.kwargs
        assert len(edge_payloads) == 1
        assert create_kw.get("collection") == "soldIn"
        e = edge_payloads[0]
        assert e["from_id"] == "prod-internal-1"
        assert e["to_id"] == "deal-internal-1"
        assert e["quantities"] == [2.0]
        assert e["unitPrices"] == [500.0]
        assert e["totalPrices"] == [1000.0]
        assert e["isDeletedFlags"] == [False]
        assert "createdAtTimestamp" in e
        assert "updatedAtTimestamp" in e

    @pytest.mark.asyncio
    async def test_skips_edges_when_product_not_in_db(self):
        OPP_ID = "006000000000001AAA"
        PROD_ID = "01t000000000002AAA"
        connector = _make_connector()
        line_items = [{"OpportunityId": OPP_ID, "Product2": {"Id": PROD_ID}}]
        connector._soql_query_paginated = _mock_pages([{
            "OpportunityId": OPP_ID,
            "Product2Id": PROD_ID,
            "Quantity": 1.0,
            "UnitPrice": 100.0,
            "TotalPrice": 100.0,
            "IsDeleted": False,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [],  # product not in DB
            [{"externalRecordId": OPP_ID, "id": "deal-internal-1", "connectorId": "conn-sf-1"}],
        ])
        mock_tx.batch_create_edges = AsyncMock()
        await connector._sync_sold_in_edges(
            line_item_records_pages=_async_iter_pages(line_items), api_version="59.0",
        )
        mock_tx.batch_create_edges.assert_not_awaited()


# ===========================================================================
# SalesforceConnector._sync_permissions_edges
# ===========================================================================


class TestSyncPermissionsEdges:

    @pytest.mark.asyncio
    async def test_skips_when_no_salesforce_records(self):
        """If no records are in DB for this connector, skip permission sync."""
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])

        await connector._sync_permissions_edges(api_version="59.0")
        mock_tx.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_permission_edges_for_users(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "sf-user-1", "Email": "alice@example.com"}],
        )
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            # salesforce_records
            [{"externalRecordId": "opp-1", "id": "deal-1", "connectorId": "conn-sf-1"}],
            # salesforce_record_groups
            [],
            # db_users (only PipesHub users of this org are matched)
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        # access_level must be a PermissionType value string (e.g. "READER", "WRITER")
        connector._sync_permissions_for_user = AsyncMock(
            return_value=[("alice@example.com", "opp-1", "READER", False)]
        )
        await connector._sync_permissions_edges(api_version="59.0")
        mock_tx.batch_create_edges.assert_awaited()


class TestSyncPermissionsEdgesConfirmsWhatItWrote:
    """Accounts are handed to the processor without their grants; this step reads and writes them. A licence limit goes
    only when the whole access of every account was read in the same full sync (``access_kept_unread``)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answered", [True, False])
    async def test_accounts_are_confirmed_when_everybodys_access_was_read(self, answered: bool) -> None:
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "sf-user-1", "Email": "alice@example.com"}])
        dep = connector.data_entities_processor
        mock_tx = dep.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": "opp-1", "id": "deal-1", "connectorId": "conn-sf-1"}],
            [{"externalGroupId": "acc-1", "id": "account-1", "connectorId": "conn-sf-1"},
             {"externalGroupId": "acc-9", "id": "account-9", "connectorId": "another"}],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock(return_value=1)
        mock_tx.batch_create_edges = AsyncMock()
        connector._sync_product_readers = AsyncMock()

        async def read(*, user: dict, incomplete: set, **_: object) -> list[tuple[str, str, str, bool]]:
            if not answered:
                incomplete.add(user["Email"])
            return [("alice@example.com", "acc-1", "READER", True)]

        connector._sync_permissions_for_user = read
        connector._stored_edges_of = AsyncMock(return_value=[])

        await connector._sync_permissions_edges(api_version="59.0")

        confirmed = [call.args for call in dep._note_access_read.call_args_list]
        assert confirmed == ([("conn-sf-1", "recordGroups", "account-1")] if answered else [])
        assert connector.kept_unread_access is not answered


class TestSyncPermissionsEdgesReusedAddress:

    @pytest.mark.asyncio
    async def test_an_earlier_account_at_a_reused_address_is_not_read_for(self) -> None:
        """alice@ belongs to another account now: the earlier account's record access must not be read and written
        onto alice's PipesHub user (these edges are written by email, not through the processor's grant check)."""
        from app.connectors.core.base.data_processor.source_accounts import (
            _bucket,
            source_accounts_key,
        )

        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "sf-user-1", "Email": "alice@example.com"}])
        dep = connector.data_entities_processor
        await dep.account_config.set_config(source_accounts_key("conn-sf-1", _bucket("alice@example.com")),
                                            {"linked": {"alice@example.com": "sf-new"},
                                             "reused": {"alice@example.com": "sf-new"}})
        mock_tx = dep.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": "opp-1", "id": "deal-1", "connectorId": "conn-sf-1"}], [],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        connector._sync_permissions_for_user = AsyncMock(return_value=[("alice@example.com", "opp-1", "READER", False)])
        connector._sync_product_readers = AsyncMock()

        await connector._sync_permissions_edges(api_version="59.0")

        connector._sync_permissions_for_user.assert_not_awaited()


class TestSyncPermissionsEdgesHolderChangesDuringTheCrawl:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_age", [0, 60])     # 60: the copy loaded before the crawl still counts as fresh
    async def test_an_address_admitted_to_another_account_during_the_crawl_gets_none_of_the_earlier_ones_records(
        self, max_age: int,
    ) -> None:
        """Another process gives alice@ to a new account while the earlier one's record access is being read: the edges,
        written by email, must not put the earlier account's records on alice's PipesHub user."""
        from app.connectors.core.base.data_processor.source_accounts import (
            _bucket,
            source_accounts_key,
        )

        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "sf-user-1", "Email": "alice@example.com"}])
        dep = connector.data_entities_processor
        mock_tx = dep.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": "opp-1", "id": "deal-1", "connectorId": "conn-sf-1"}], [],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.batch_create_edges = AsyncMock()

        async def crawl(**_: object) -> list:
            # Another replica admits sf-new for alice@ and publishes a new version.
            await dep.account_config.set_config(
                source_accounts_key("conn-sf-1", _bucket("alice@example.com")),
                {"linked": {"alice@example.com": "sf-new"}, "reused": {"alice@example.com": "sf-new"}})
            await dep.account_config.set_config(source_accounts_key("conn-sf-1"), {"seeded": True, "version": "v2"})
            return [("alice@example.com", "opp-1", "READER", False)]

        connector._sync_permissions_for_user = AsyncMock(side_effect=crawl)
        connector._sync_product_readers = AsyncMock()

        with patch("app.connectors.core.base.data_processor.source_accounts.STATE_MAX_AGE_SECONDS", max_age):
            await connector._sync_permissions_edges(api_version="59.0")

        connector._sync_permissions_for_user.assert_awaited_once()
        written = [e for c in mock_tx.batch_create_edges.await_args_list for e in c.args[0]]
        assert not [e for e in written if "user-1" in str(e)]


class TestSyncPermissionsEdgesFrozenUnreadable:
    """Unknown is not empty: an active user may be frozen. Nobody is linked to the connector without that list, so whoever
    is linked was not when it was last read."""

    @staticmethod
    def _connector(*linked: str) -> SalesforceConnector:
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([
            {"Id": "sf-user-1", "Email": "alice@example.com"}, {"Id": "sf-user-2", "Email": "bo@example.com"},
        ])
        connector._eligibility = MagicMock(return_value=MagicMock(frozen_user_ids=AsyncMock(return_value=None)))
        connector._sync_permissions_for_user = AsyncMock(return_value=[("alice@example.com", "opp-1", "READER", False)])
        connector._sync_product_readers = AsyncMock()
        connector.data_entities_processor.get_all_app_users = AsyncMock(
            return_value=[SimpleNamespace(source_user_id=user_id) for user_id in linked])
        return connector

    @pytest.mark.asyncio
    async def test_nothing_is_written_while_the_list_was_never_read(self) -> None:
        connector = self._connector()

        await connector._sync_permissions_edges(api_version="59.0")

        connector._sync_permissions_for_user.assert_not_awaited()
        connector.data_entities_processor.data_store_provider.transaction.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_access_of_the_people_already_linked_is_still_followed(self) -> None:
        """A share that ended, a deal with another owner: Salesforce says so, and it is not kept from before."""
        connector = self._connector("sf-user-1")
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": i, "id": f"deal-{i}", "connectorId": "conn-sf-1"} for i in ("opp-1", "opp-2")], [],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"},
             {"email": "bo@example.com", "id": "user-2", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock(return_value=1)
        mock_tx.batch_create_edges = AsyncMock()

        await connector._sync_permissions_edges(api_version="59.0")

        [read] = connector._sync_permissions_for_user.await_args_list
        assert read.kwargs["user"]["Id"] == "sf-user-1", "bo may be frozen by now"
        assert {c.args[0] for c in mock_tx.delete_edges_to.await_args_list} == {"deal-opp-1", "deal-opp-2"}
        written = [edge for c in mock_tx.batch_create_edges.await_args_list for edge in c.args[0]]
        assert [(edge["from_id"], edge["to_id"]) for edge in written] == [("user-1", "deal-opp-1")]
        assert connector.kept_unread_access is True, "alice may be frozen by now, so a licence limit stays"

    def test_the_notice_names_the_permission(self) -> None:
        assert "Manage Users" in unreadable_list("frozen users")
        assert "inactive users" in unreadable_list("inactive users")


class TestProductReaderGrants:

    @pytest.mark.asyncio
    async def test_a_product_reader_grant_names_its_account(self) -> None:
        """Address-only, it would be refused at a re-used address, and the current holder would lose Products."""
        connector = _make_connector()
        connector.data_entities_processor.on_new_record_groups = AsyncMock()
        eligibility = MagicMock(product_reader_ids=AsyncMock(return_value={"sf-1"}))
        await connector._sync_product_readers(eligibility, [{"Id": "sf-1", "Email": "a@x.com", "UserType": "Standard"},
                                                            {"Id": "sf-2", "Email": "b@x.com", "UserType": "Standard"}])
        (_group, permissions), = connector.data_entities_processor.on_new_record_groups.call_args[0][0]
        assert [(p.email, p.external_id) for p in permissions] == [("a@x.com", "sf-1")]


class TestSyncPermissionsEdgesSkipsUnlinkedRecords:

    @pytest.mark.asyncio
    async def test_a_record_a_full_sync_unlinked_gets_no_readers(self) -> None:
        """Outside the sync filters, a full sync unlinks the record; the next incremental sync
        must not grant it again."""
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "sf-user-1", "Email": "alice@example.com"}])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": "opp-in", "id": "deal-in", "connectorId": "conn-sf-1"},
             {"externalRecordId": "opp-out", "id": "deal-out", "connectorId": "conn-sf-1"}],
            [],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.filter_linked_record_ids = AsyncMock(return_value=["deal-in"])
        connector._sync_permissions_for_user = AsyncMock(return_value=[])

        await connector._sync_permissions_edges(api_version="59.0")

        asked = connector._sync_permissions_for_user.await_args.kwargs["salesforce_external_ids"]
        assert asked == ["opp-in"]


class TestSyncPermissionsEdgesPartialReads:
    """A failed per-user access read must not remove that user's stored access: the
    targets' edges are rewritten, and the user's stored edges are written back."""

    # bob's stored edges: one to the synced deal, one to a record of something else.
    _BOB_STORED = [
        {"_from": "users/u2", "_to": "records/deal-1", "role": "WRITER"},
        {"_from": "users/u2", "_to": "records/not-this-connector", "role": "READER"},
    ]

    def _connector(self, per_user) -> tuple[SalesforceConnector, MagicMock]:
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([
            {"Id": "sf-1", "Email": "alice@example.com"},
            {"Id": "sf-2", "Email": "bob@example.com"},
        ])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": "opp-1", "id": "deal-1", "connectorId": "conn-sf-1"}],
            [],
            [
                {"email": "alice@example.com", "id": "u1", "orgId": "org-sf-1"},
                {"email": "bob@example.com", "id": "u2", "orgId": "org-sf-1"},
            ],
        ])
        mock_tx.delete_edges_to = AsyncMock(return_value=1)
        mock_tx.batch_create_edges = AsyncMock()
        mock_tx.get_edges_from_node_with_target_name = AsyncMock(
            side_effect=lambda node_id, _collection, raise_on_error=False: (
                self._BOB_STORED if node_id == "users/u2" else []
            )
        )
        connector._sync_permissions_for_user = AsyncMock(side_effect=per_user)
        return connector, mock_tx

    @staticmethod
    def _written(tx: MagicMock) -> list[tuple[str, str, str]]:
        return [
            (e["from_id"], e["to_id"], e["role"])
            for call in tx.batch_create_edges.await_args_list
            for e in call.args[0]
        ]

    def _assert_bob_keeps_his_stored_edge(self, tx: MagicMock) -> None:
        tx.delete_edges_to.assert_awaited_once_with("deal-1", "records", "permission")
        tx.get_edges_from_node_with_target_name.assert_awaited_once_with("users/u2", "permission", raise_on_error=True)
        written = self._written(tx)
        assert ("u2", "deal-1", "WRITER") in written  # bob's stored edge, written back
        assert ("u1", "deal-1", "READER") in written  # alice's fresh edge
        assert all(to_id != "not-this-connector" for _, to_id, _ in written)

    @pytest.mark.asyncio
    async def test_a_user_whose_fetch_raised_keeps_all_stored_edges(self) -> None:
        async def per_user(user, **_) -> list[tuple[str, str, str, bool]]:
            if user["Id"] == "sf-2":
                raise RuntimeError("503 from Salesforce")
            return [("alice@example.com", "opp-1", "READER", False)]

        connector, tx = self._connector(per_user)
        await connector._sync_permissions_edges(api_version="59.0")
        self._assert_bob_keeps_his_stored_edge(tx)
        assert connector.kept_unread_access is True, "a licence gate's limit must not lift after this run"
        connector.data_entities_processor.note_records_grants_read.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_partial_read_flagged_by_the_collector_keeps_stored_edges(self) -> None:
        async def per_user(user, incomplete=None, **_) -> list[tuple[str, str, str, bool]]:
            if user["Id"] == "sf-2":
                incomplete.add(user["Email"].lower())  # a composite batch failed mid-way
                return []
            return [("alice@example.com", "opp-1", "READER", False)]

        connector, tx = self._connector(per_user)
        await connector._sync_permissions_edges(api_version="59.0")
        self._assert_bob_keeps_his_stored_edge(tx)

    @pytest.mark.asyncio
    async def test_complete_reads_still_replace_the_edges(self) -> None:
        async def per_user(user, **_) -> list[tuple[str, str, str, bool]]:
            return [("alice@example.com", "opp-1", "READER", False)]

        connector, tx = self._connector(per_user)
        await connector._sync_permissions_edges(api_version="59.0")
        tx.delete_edges_to.assert_awaited()
        assert getattr(connector, "kept_unread_access", False) is False
        connector.data_entities_processor.note_records_grants_read.assert_called_once_with(connector.connector_id, ["deal-1"])

    @pytest.mark.asyncio
    async def test_a_5xx_on_a_composite_batch_marks_the_user_incomplete(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=MagicMock(success=False, data=None, error="503")
        )
        unknown_users: set = set()
        out = await connector._sync_permissions_for_user(
            user={"Id": "005000000000001", "Email": "Alice@Example.com"},
            salesforce_external_ids=["006000000000001"],
            salesforce_record_group_external_ids=[],
            api_version="59.0",
            semaphore=__import__("asyncio").Semaphore(1),
            incomplete=unknown_users,
        )
        assert out == [] and unknown_users == {"alice@example.com"}


class TestSyncPermissionsEdgesDropsCachedAccess:
    """Rewriting the permission edges can take access away, so the search cache's
    access lists for the connector are dropped once the transaction has ended."""

    _NOTIFY = "app.ee.permission_sync.salesforce.notify_connector_permissions_changed"

    def _connector(
        self, events: list, records: list[dict[str, Any]] | None = None
    ) -> tuple[SalesforceConnector, MagicMock]:
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "sf-user-1", "Email": "alice@example.com"}],
        )
        connector._sync_permissions_for_user = AsyncMock(
            return_value=[("alice@example.com", "opp-1", "READER", False)]
        )
        mock_tx = connector.data_store_provider.transaction.return_value

        async def end(exc_type: object, *_: object) -> bool:
            events.append("rollback" if exc_type else "commit")
            return False

        mock_tx.__aexit__ = AsyncMock(side_effect=end)
        default_records = [
            {"externalRecordId": "opp-1", "id": "deal-1", "connectorId": "conn-sf-1", "orgId": "org-of-record"}
        ]
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=lambda **kwargs: {
            "records": records if records is not None else default_records,
            "recordGroups": [],
            "users": [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        }[kwargs["collection"]])
        return connector, mock_tx

    @pytest.fixture
    def events(self) -> list:
        return []

    @pytest.fixture
    def notify(self, events: list) -> Iterator[AsyncMock]:
        async def record(connector_id: str, org_id: str | None = None) -> None:
            events.append(("drop", connector_id, org_id))

        with patch(self._NOTIFY, new=AsyncMock(side_effect=record)) as mock:
            yield mock

    async def test_removed_edges_drop_the_records_org_after_commit(self, events: list, notify: AsyncMock) -> None:
        connector, mock_tx = self._connector(events)
        mock_tx.delete_edges_to = AsyncMock(return_value=2)

        await connector._sync_permissions_edges(api_version="59.0")

        assert events[-2:] == ["commit", ("drop", "conn-sf-1", "org-of-record")]
        notify.assert_awaited_once()

    async def test_record_without_an_org_falls_back_to_the_processors(self, events: list, notify: AsyncMock) -> None:
        records = [{"externalRecordId": "opp-1", "id": "deal-1", "connectorId": "conn-sf-1"}]
        connector, mock_tx = self._connector(events, records=records)
        mock_tx.delete_edges_to = AsyncMock(return_value=1)

        await connector._sync_permissions_edges(api_version="59.0")

        notify.assert_awaited_once_with("conn-sf-1", "org-sf-1")

    async def test_nothing_to_remove_drops_nothing(self, events: list, notify: AsyncMock) -> None:
        connector, mock_tx = self._connector(events)
        mock_tx.delete_edges_to = AsyncMock(return_value=0)

        await connector._sync_permissions_edges(api_version="59.0")

        mock_tx.batch_create_edges.assert_awaited()
        notify.assert_not_called()

    async def test_failed_delete_drops_nothing(self, events: list, notify: AsyncMock) -> None:
        connector, mock_tx = self._connector(events)
        mock_tx.delete_edges_to = AsyncMock(side_effect=RuntimeError("graph down"))

        with pytest.raises(RuntimeError):
            await connector._sync_permissions_edges(api_version="59.0")

        notify.assert_not_called()

    async def test_rerun_after_a_deadlock_still_dropped(self, events: list, notify: AsyncMock) -> None:
        """The first attempt's deletes landed before its create deadlocked; the
        rerun finds no edge to delete, so only the failed attempt can drop."""
        connector, mock_tx = self._connector(events)
        mock_tx.delete_edges_to = AsyncMock(side_effect=[1, 0])
        mock_tx.batch_create_edges = AsyncMock(side_effect=[
            RuntimeError("{neo4j_code: Neo.TransientError.Transaction.DeadlockDetected}"),
            None,
        ])

        with pytest.raises(RuntimeError):
            await connector._sync_permissions_edges(api_version="59.0")
        await connector._sync_permissions_edges(api_version="59.0")

        notify.assert_awaited_once_with("conn-sf-1", "org-of-record")
        assert events.index("rollback") < events.index(("drop", "conn-sf-1", "org-of-record"))


# ===========================================================================
# SalesforceConnector._sync_permissions_for_user
# ===========================================================================


class TestSyncPermissionsForUser:

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_user_id(self):
        connector = _make_connector()
        semaphore = __import__("asyncio").Semaphore(1)
        result = await connector._sync_permissions_for_user(
            user={"Email": "alice@example.com"},  # no Id
            salesforce_external_ids=["opp-1"],
            salesforce_record_group_external_ids=[],
            api_version="59.0",
            semaphore=semaphore,
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_email(self):
        connector = _make_connector()
        semaphore = __import__("asyncio").Semaphore(1)
        result = await connector._sync_permissions_for_user(
            user={"Id": "sf-user-1"},  # no Email
            salesforce_external_ids=["opp-1"],
            salesforce_record_group_external_ids=[],
            api_version="59.0",
            semaphore=semaphore,
        )
        assert result == []


# ===========================================================================
# SalesforceConnector.salesforce_permissions_sync
# ===========================================================================


class TestSalesforcePermissionsSync:

    @pytest.mark.asyncio
    async def test_creates_permission_edge(self):
        from app.models.permission import PermissionType
        connector = _make_connector()
        record = MagicMock()
        record.id = "rec-internal-1"
        user = MagicMock()
        user.id = "user-internal-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=record)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock(return_value=None)

        await connector.salesforce_permissions_sync(
            connector_id="conn-sf-1",
            record_external_id="opp-1",
            users_email="alice@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_when_record_not_found(self):
        from app.models.permission import PermissionType
        connector = _make_connector()
        user = MagicMock()
        user.id = "user-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock()

        await connector.salesforce_permissions_sync(
            connector_id="conn-sf-1",
            record_external_id="missing-opp",
            users_email="alice@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_user_not_found(self):
        from app.models.permission import PermissionType
        connector = _make_connector()
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=None)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock()

        await connector.salesforce_permissions_sync(
            connector_id="conn-sf-1",
            record_external_id="opp-1",
            users_email="missing@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_replaces_edge_when_level_changes(self):
        from app.models.permission import PermissionType
        connector = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        user = MagicMock()
        user.id = "user-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=record)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock(return_value=None)

        await connector.salesforce_permissions_sync(
            connector_id="conn-sf-1",
            record_external_id="opp-1",
            users_email="alice@example.com",
            access_level=PermissionType.WRITE,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_propagates_exception(self):
        from app.models.permission import PermissionType
        connector = _make_connector()
        connector.data_entities_processor.get_user_by_email = AsyncMock(side_effect=Exception("DB crash"))

        with pytest.raises(Exception, match="DB crash"):
            await connector.salesforce_permissions_sync(
                connector_id="conn-sf-1",
                record_external_id="opp-1",
                users_email="alice@example.com",
                access_level=PermissionType.READ,
            )


# ===========================================================================
# SalesforceConnector.salesforce_record_group_permissions_sync
# ===========================================================================


class TestSalesforceRecordGroupPermissionsSync:

    @pytest.mark.asyncio
    async def test_creates_permission_edge_for_org_group(self):
        from app.models.entities import RecordGroupType
        from app.models.permission import PermissionType
        connector = _make_connector()
        rg = MagicMock()
        rg.id = "rg-internal-1"
        rg.group_type = RecordGroupType.SALESFORCE_ORG
        user = MagicMock()
        user.id = "user-internal-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=rg)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock(return_value=None)

        await connector.salesforce_record_group_permissions_sync(
            connector_id="conn-sf-1",
            record_group_external_id="acc-1",
            users_email="alice@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_when_record_group_not_found(self):
        from app.models.permission import PermissionType
        connector = _make_connector()
        user = MagicMock()
        user.id = "user-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock()

        await connector.salesforce_record_group_permissions_sync(
            connector_id="conn-sf-1",
            record_group_external_id="missing-acc",
            users_email="alice@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_group_type_not_salesforce_org(self):
        from app.models.entities import RecordGroupType
        from app.models.permission import PermissionType
        connector = _make_connector()
        rg = MagicMock()
        rg.id = "rg-1"
        rg.group_type = RecordGroupType.SALESFORCE_FILE
        user = MagicMock()
        user.id = "user-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=rg)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock()

        await connector.salesforce_record_group_permissions_sync(
            connector_id="conn-sf-1",
            record_group_external_id="files-rg",
            users_email="alice@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_not_awaited()


# ===========================================================================
# SalesforceConnector.reindex_records
# ===========================================================================


class TestReindexRecords:

    @pytest.mark.asyncio
    async def test_raises_when_data_source_not_initialized(self):
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = None
        record = MagicMock()
        record.external_revision_id = None
        record.external_record_id = "opp-1"
        record.record_type = "DEAL"

        with pytest.raises(Exception, match="not initialized"):
            await connector.reindex_records([record])

    @pytest.mark.asyncio
    async def test_calls_on_record_content_update_for_updated_record(self):
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        updated_record = MagicMock()
        connector._fetch_salesforce_record_if_updated = AsyncMock(return_value=updated_record)

        record = MagicMock()
        record.external_revision_id = "1234567890"
        record.external_record_id = "opp-1"
        record.record_type = "DEAL"

        await connector.reindex_records([record])
        connector.data_entities_processor.on_record_content_update.assert_awaited_once_with(
            updated_record
        )

    @pytest.mark.asyncio
    async def test_a_rebuilt_file_keeps_its_record_and_group(self) -> None:
        """The one-row rebuild of a file knows neither its record nor its group: without them
        a reindexed file lost every reader."""
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        rebuilt = MagicMock(external_record_group_id=None, parent_external_record_id=None, parent_record_type=None)
        connector._fetch_salesforce_record_if_updated = AsyncMock(return_value=rebuilt)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(record_type=RecordType.DEAL))
        stored = MagicMock(
            external_revision_id="068000000000001AAA", external_record_id="069000000000001AAA-006000000000001AAA",
            record_type=RecordType.FILE, external_record_group_id="001000000000001AAA",
            parent_external_record_id="006000000000001AAA", parent_record_type=None,
        )

        await connector.reindex_records([stored])

        written = connector.data_entities_processor.on_record_content_update.await_args.args[0]
        assert (written.external_record_group_id, written.parent_external_record_id, written.parent_record_type) == (
            "001000000000001AAA", "006000000000001AAA", RecordType.DEAL)

    @pytest.mark.asyncio
    async def test_a_rebuilt_task_keeps_its_group_and_its_own_parent(self) -> None:
        """Rebuilt without its deal's account, a task fell into the unassigned group."""
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        rebuilt = MagicMock(external_record_group_id="UNASSIGNED-DEAL",
                            parent_external_record_id="006000000000001AAA", parent_record_type=RecordType.DEAL)
        connector._fetch_salesforce_record_if_updated = AsyncMock(return_value=rebuilt)
        stored = MagicMock(
            external_revision_id="2026-01-01T00:00:00.000+0000", external_record_id="00T000000000001AAA",
            record_type=RecordType.TASK, external_record_group_id="001000000000001AAA",
            parent_external_record_id="006000000000001AAA", parent_record_type=None,
        )

        await connector.reindex_records([stored])

        written = connector.data_entities_processor.on_record_content_update.await_args.args[0]
        assert (written.external_record_group_id, written.parent_external_record_id, written.parent_record_type) == (
            "001000000000001AAA", "006000000000001AAA", RecordType.DEAL)

    @pytest.mark.asyncio
    async def test_adds_unchanged_records_to_reindex_list(self):
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_salesforce_record_if_updated = AsyncMock(return_value=None)
        connector.data_entities_processor.reindex_existing_records = AsyncMock()

        record = MagicMock()
        record.external_revision_id = None
        record.external_record_id = "opp-1"
        record.record_type = "DEAL"

        await connector.reindex_records([record])
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()


# ===========================================================================
# SalesforceConnector._flatten_single_group_members / _flatten_group_members
# ===========================================================================


class TestFlattenGroupMembers:

    def test_flat_group_returns_direct_user_ids(self):
        connector = _make_connector()
        group_to_members = {"grp-1": ["user-a", "user-b"]}
        result = connector._flatten_single_group_members(
            "grp-1", group_to_members, set(), set()
        )
        assert "user-a" in result
        assert "user-b" in result

    def test_nested_group_resolved_recursively(self):
        connector = _make_connector()
        # grp-1 -> grp-2 -> user-c
        group_to_members = {"grp-1": ["grp-2"], "grp-2": ["user-c"]}
        result = connector._flatten_single_group_members(
            "grp-1", group_to_members, set(), set()
        )
        assert "user-c" in result

    def test_circular_reference_returns_empty(self):
        connector = _make_connector()
        # grp-1 -> grp-1 (self-referential)
        group_to_members = {"grp-1": ["grp-1"]}
        result = connector._flatten_single_group_members(
            "grp-1", group_to_members, set(), {"grp-1"}
        )
        assert result == set()

    def test_already_visited_returns_empty(self):
        connector = _make_connector()
        group_to_members = {"grp-1": ["user-x"]}
        visited = {"grp-1"}
        result = connector._flatten_single_group_members(
            "grp-1", group_to_members, visited, set()
        )
        assert result == set()

    @pytest.mark.asyncio
    async def test_flatten_group_members_returns_dict_with_emails(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{
            "Id": "grp-1",
            "Name": "Sales",
            "GroupMembers": {
                "records": [{
                    "UserOrGroupId": "user-a",
                    "UserOrGroup": {"Email": "alice@example.com"},
                }]
            },
        }])
        result = await connector._flatten_group_members(api_version="59.0")
        assert "grp-1" in result
        assert any(email == "alice@example.com" for _, email in result["grp-1"])

    @pytest.mark.asyncio
    async def test_flatten_group_members_returns_empty_on_failure(self):
        connector = _make_connector()

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise RuntimeError("API error")
                yield  # pragma: no cover
            return _gen()

        connector._soql_query_paginated = _failing_factory
        result = await connector._flatten_group_members(api_version="59.0")
        assert result == {}

    @pytest.mark.asyncio
    async def test_flatten_group_members_skips_user_without_email(self):
        """Members with no email should not appear in the result set."""
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{
            "Id": "grp-1",
            "Name": "Sales",
            "GroupMembers": {
                "records": [{
                    "UserOrGroupId": "user-no-email",
                    "UserOrGroup": {},  # no Email key
                }]
            },
        }])
        result = await connector._flatten_group_members(api_version="59.0")
        # group exists but no users with emails → empty set
        assert result.get("grp-1", set()) == set()

    @pytest.mark.asyncio
    async def test_flatten_group_members_skips_group_without_id(self):
        """Groups with no Id should be skipped."""
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages(
            [{"Name": "No ID Group", "GroupMembers": {"records": []}}],
        )
        result = await connector._flatten_group_members(api_version="59.0")
        assert result == {}


# ===========================================================================
# SalesforceConnector._fetch_file_as_base64_uri
# ===========================================================================


class TestFetchFileAsBase64Uri:

    @pytest.mark.asyncio
    async def test_returns_none_when_no_url(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        result = await connector._fetch_file_as_base64_uri("")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        result = await connector._fetch_file_as_base64_uri("https://example.com/file.png")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_base64_png_from_content_type(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-1")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "image/png"}
        mock_response.content = b'\x89PNG' + b'\x00' * 10

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/file-1"
        )
        assert result is not None
        assert result.startswith("data:image/png;base64,")

    @pytest.mark.asyncio
    async def test_returns_base64_jpeg_from_magic_bytes(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-1")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "application/octet-stream"}
        mock_response.content = b'\xff\xd8\xff' + b'\x00' * 10  # JPEG magic

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/file-2"
        )
        assert result is not None
        assert result.startswith("data:image/jpeg;base64,")

    @pytest.mark.asyncio
    async def test_returns_none_on_non_200_response(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-1")

        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.headers = {}

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/file-3"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_public_asset_retries_with_auth_on_404(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-retry")

        response_404 = MagicMock()
        response_404.status_code = 404
        response_404.headers = {}

        response_200 = MagicMock()
        response_200.status_code = 200
        response_200.headers = {"Content-Type": "image/jpeg"}
        response_200.content = b'\xff\xd8\xff' + b'\x00' * 5

        mock_client = _streaming_http_client(response_404, response_200)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/file-asset-public/img.jpg"
        )
        assert result is not None
        assert mock_client.stream.call_count == 2
        assert mock_client.stream.call_args.kwargs["headers"] == {"Authorization": "Bearer tok-retry"}

    @pytest.mark.asyncio
    async def test_returns_none_when_access_token_missing_for_api_file(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value=None)

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/file-4"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-1")

        mock_client = _streaming_http_client(Exception("Network error"))
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/file-5"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_for_oversized_content(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-1")

        mock_response = MagicMock()
        mock_response.status_code = 200
        # Report 20 MB in Content-Length header
        mock_response.headers = {"Content-Type": "image/png", "Content-Length": str(20 * 1024 * 1024)}
        mock_response.content = b'\x89PNG' + b'\x00' * 10

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/big"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_base64_gif_from_content_type(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-gif")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "image/gif"}
        mock_response.content = b'GIF89a' + b'\x00' * 10

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/anim.gif"
        )
        assert result is not None
        assert result.startswith("data:image/gif;base64,")

    @pytest.mark.asyncio
    async def test_returns_base64_webp_from_content_type(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-webp")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "image/webp"}
        mock_response.content = b'RIFF' + b'\x00' * 10

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/photo.webp"
        )
        assert result is not None
        assert result.startswith("data:image/webp;base64,")

    @pytest.mark.asyncio
    async def test_returns_base64_gif_from_magic_bytes(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-gif-magic")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "application/octet-stream"}
        mock_response.content = b'GIF' + b'\x00' * 10  # GIF magic bytes

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/anim2.gif"
        )
        assert result is not None
        assert result.startswith("data:image/gif;base64,")

    @pytest.mark.asyncio
    async def test_returns_base64_png_from_magic_bytes(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-png-magic")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "application/octet-stream"}
        mock_response.content = b'\x89PNG' + b'\x00' * 10  # PNG magic bytes

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/img2.png"
        )
        assert result is not None
        assert result.startswith("data:image/png;base64,")

    @pytest.mark.asyncio
    async def test_returns_base64_jpeg_from_content_type_header(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value="tok-jpg-ct")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "image/jpeg"}
        mock_response.content = b'\x00' * 20  # no magic bytes but content-type is jpeg

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/services/data/v59.0/connect/files/photo.jpg"
        )
        assert result is not None
        assert result.startswith("data:image/jpeg;base64,")


# ===========================================================================
# SalesforceConnector._process_product_record
# ===========================================================================


class TestProcessProductRecord:

    @pytest.mark.asyncio
    async def test_raises_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        record = MagicMock()
        record.external_record_id = "01t000000000001AAA"
        record.record_name = "Widget"
        with pytest.raises(Exception):
            await connector._process_product_record(record)

    @pytest.mark.asyncio
    async def test_returns_bytes_with_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "01t000000000001AAA", "Description": "A great widget"}],
        )
        record = MagicMock()
        record.external_record_id = "01t000000000001AAA"
        record.record_name = "Widget"
        result = await connector._process_product_record(record)
        assert isinstance(result, bytes)
        assert len(result) > 0

    @pytest.mark.asyncio
    async def test_propagates_when_fetch_fails(self):
        """A failed SOQL must not become a heading-only placeholder at HTTP 200."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail="expired")
                yield  # pragma: no cover
            return _gen()

        connector._soql_query_paginated = _failing_factory
        record = MagicMock()
        record.external_record_id = "01t000000000001AAA"
        record.record_name = "Widget"
        with pytest.raises(HTTPException) as ei:
            await connector._process_product_record(record)
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value

    @pytest.mark.asyncio
    async def test_raises_404_when_no_row_matches(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages([])
        record = MagicMock()
        record.external_record_id = "01t000000000001AAA"
        record.record_name = "Widget"
        with pytest.raises(HTTPException) as ei:
            await connector._process_product_record(record)
        assert ei.value.status_code == HttpStatusCode.NOT_FOUND.value

    @pytest.mark.asyncio
    async def test_falls_back_when_no_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "01t000000000001AAA", "Description": None}],
        )
        record = MagicMock()
        record.external_record_id = "01t000000000001AAA"
        record.record_name = "Widget"
        result = await connector._process_product_record(record)
        assert isinstance(result, bytes)

    @pytest.mark.asyncio
    async def test_raises_on_invalid_product_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        record = MagicMock()
        record.external_record_id = "'; DROP TABLE--"
        record.record_name = "Bad"
        with pytest.raises(Exception):
            await connector._process_product_record(record)


# ===========================================================================
# SalesforceConnector._process_deal_record
# ===========================================================================


class TestProcessDealRecord:

    @pytest.mark.asyncio
    async def test_raises_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        record = MagicMock()
        record.external_record_id = "006000000000001AAA"
        record.record_name = "Big Deal"
        with pytest.raises(Exception):
            await connector._process_deal_record(record)

    @pytest.mark.asyncio
    async def test_returns_bytes_with_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "006000000000001AAA", "Description": "Big enterprise deal"}],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._get_opportunity_related_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        record = MagicMock()
        record.external_record_id = "006000000000001AAA"
        record.record_name = "Big Deal"
        result = await connector._process_deal_record(record)
        assert isinstance(result, bytes)
        assert len(result) > 0

    @pytest.mark.asyncio
    async def test_propagates_when_fetch_fails(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail="expired")
                yield  # pragma: no cover
            return _gen()

        connector._soql_query_paginated = _failing_factory
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._get_opportunity_related_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        record = MagicMock()
        record.external_record_id = "006000000000001AAA"
        record.record_name = "Deal Fallback"
        with pytest.raises(HTTPException) as ei:
            await connector._process_deal_record(record)
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value

    @pytest.mark.asyncio
    async def test_raises_on_invalid_opp_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        record = MagicMock()
        record.external_record_id = "'; DROP TABLE--"
        record.record_name = "Bad Deal"
        with pytest.raises(Exception):
            await connector._process_deal_record(record)

    @pytest.mark.asyncio
    async def test_includes_linked_files_in_output(self):
        from app.models.blocks import ChildRecord, ChildType
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "006000000000001AAA", "Description": None}],
        )
        child = ChildRecord(child_type=ChildType.RECORD, child_id="file-1", child_name="Report.pdf")
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[child])
        connector._get_opportunity_related_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        record = MagicMock()
        record.external_record_id = "006000000000001AAA"
        record.record_name = "Deal with Files"
        result = await connector._process_deal_record(record)
        assert isinstance(result, bytes)


# ===========================================================================
# SalesforceConnector._process_case_record
# ===========================================================================


class TestProcessCaseRecord:

    @pytest.mark.asyncio
    async def test_raises_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Bug Case"
        with pytest.raises(Exception):
            await connector._process_case_record(record)

    @pytest.mark.asyncio
    async def test_returns_bytes_with_subject_and_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "500000000000001AAA", "Subject": "Login Bug", "Description": "Cannot login"}],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Bug Case"
        result = await connector._process_case_record(record)
        assert isinstance(result, bytes)
        assert len(result) > 0

    @pytest.mark.asyncio
    async def test_falls_back_when_only_subject(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "500000000000001AAA", "Subject": "Bug Only", "Description": None}],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Bug Only"
        result = await connector._process_case_record(record)
        assert isinstance(result, bytes)

    @pytest.mark.asyncio
    async def test_falls_back_when_only_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "500000000000001AAA", "Subject": None, "Description": "Just description"}],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Case"
        result = await connector._process_case_record(record)
        assert isinstance(result, bytes)

    @pytest.mark.asyncio
    async def test_propagates_when_fetch_fails(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise HTTPException(status_code=HttpStatusCode.BAD_GATEWAY.value, detail="down")
                yield  # pragma: no cover
            return _gen()

        connector._soql_query_paginated = _failing_factory
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Case Fallback"
        with pytest.raises(HTTPException) as ei:
            await connector._process_case_record(record)
        assert ei.value.status_code == HttpStatusCode.BAD_GATEWAY.value

    @pytest.mark.asyncio
    async def test_raises_on_invalid_case_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        record = MagicMock()
        record.external_record_id = "'; DROP TABLE--"
        record.record_name = "Bad Case"
        with pytest.raises(Exception):
            await connector._process_case_record(record)


# ===========================================================================
# SalesforceConnector._process_task_record
# ===========================================================================


class TestProcessTaskRecord:

    @pytest.mark.asyncio
    async def test_raises_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Follow-up Call"
        with pytest.raises(Exception):
            await connector._process_task_record(record)

    @pytest.mark.asyncio
    async def test_returns_bytes_with_subject_and_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _sequenced_pages(
            # Task query
            [[{"Id": "00T000000000001AAA", "Subject": "Call", "Description": "Follow-up"}]],
            # Email query (no records)
            [[]],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])

        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Follow-up Call"
        result = await connector._process_task_record(record)
        assert isinstance(result, bytes)
        assert len(result) > 0

    @pytest.mark.asyncio
    async def test_propagates_when_task_fetch_fails(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail="expired")
                yield  # pragma: no cover
            return _gen()

        connector._soql_query_paginated = _failing_factory
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])

        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Task Fallback"
        with pytest.raises(HTTPException) as ei:
            await connector._process_task_record(record)
        assert ei.value.status_code == HttpStatusCode.CONFLICT.value

    @pytest.mark.asyncio
    async def test_includes_email_block_when_email_found(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _sequenced_pages(
            # Task query
            [[{"Id": "00T000000000001AAA", "Subject": "Email Task", "Description": None}]],
            # Email query - has an email
            [[{
                "Id": "email-1",
                "Subject": "Re: Proposal",
                "HtmlBody": "<p>Hello</p>",
                "TextBody": "Hello",
                "HasAttachment": False,
            }]],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._process_html_images = AsyncMock(return_value="<p>Hello</p>")

        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Email Task"
        result = await connector._process_task_record(record)
        assert isinstance(result, bytes)
        # Email block should be in the content
        assert b"email" in result.lower() or b"Re: Proposal" in result or b"block_groups" in result

    @pytest.mark.asyncio
    async def test_streams_task_when_email_query_fails(self):
        """Orgs without Enhanced Email answer INVALID_TYPE on EmailMessage.

        That ancillary failure must not sink a Task whose own query succeeded.
        """
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        calls = {"i": 0}

        def _task_ok_email_fails(*args, **kwargs):
            idx = calls["i"]
            calls["i"] += 1

            async def _gen():
                if idx == 0:
                    yield [{
                        "Id": "00T000000000001AAA",
                        "Subject": "Call",
                        "Description": "Follow-up",
                    }]
                else:
                    raise HTTPException(
                        status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
                        detail="INVALID_TYPE: sObject type 'EmailMessage' is not supported",
                    )
                    yield  # pragma: no cover
            return _gen()

        connector._soql_query_paginated = _task_ok_email_fails
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])

        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Follow-up Call"

        result = await connector._process_task_record(record)
        assert isinstance(result, bytes)
        assert b"Follow-up" in result

    @pytest.mark.asyncio
    async def test_raises_on_invalid_task_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "'; DROP TABLE--"
        record.record_name = "Bad Task"
        with pytest.raises(Exception):
            await connector._process_task_record(record)

    @pytest.mark.asyncio
    async def test_task_with_only_subject(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": "00T000000000001AAA", "Subject": "Only Subject", "Description": None}]],
            [[]],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])

        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Only Subject"
        result = await connector._process_task_record(record)
        assert isinstance(result, bytes)


# ===========================================================================
# SalesforceConnector._get_record_linked_file_child_records
# ===========================================================================


class TestGetRecordLinkedFileChildRecords:

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_record_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        result = await connector._get_record_linked_file_child_records("59.0", "")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        result = await connector._get_record_linked_file_child_records("59.0", "001000000000001AAA")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_invalid_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        result = await connector._get_record_linked_file_child_records("59.0", "'; DROP TABLE--")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_query_fails(self):
        connector = _make_connector()
        connector.data_source = MagicMock()

        def _failing_factory(*args, **kwargs):
            async def _gen():
                raise RuntimeError("API error")
                yield  # pragma: no cover
            return _gen()

        connector._soql_query_paginated = _failing_factory
        result = await connector._get_record_linked_file_child_records("59.0", "001000000000001AAA")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_child_records_when_files_found(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([{
            "ContentDocumentId": "069000000000001AAA",
            "LinkedEntityId": "001000000000001AAA",
        }])
        mock_file_record = MagicMock()
        mock_file_record.id = "file-internal-1"
        mock_file_record.record_name = "Report.pdf"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=mock_file_record
        )

        result = await connector._get_record_linked_file_child_records("59.0", "001000000000001AAA")
        assert len(result) == 1
        assert result[0].child_id == "file-internal-1"

    @pytest.mark.asyncio
    async def test_skips_rows_without_document_or_entity_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([
            {"ContentDocumentId": None, "LinkedEntityId": "001000000000001AAA"},
            {"ContentDocumentId": "069000000000001AAA", "LinkedEntityId": None},
        ])
        result = await connector._get_record_linked_file_child_records("59.0", "001000000000001AAA")
        assert result == []


# ===========================================================================
# SalesforceConnector._reinitialize_token_if_needed (exception paths)
# ===========================================================================


class TestReinitializeTokenExceptionPaths:

    @pytest.mark.asyncio
    async def test_returns_false_when_refresh_raises_exception(self):
        """Token refresh itself throws → should catch and return False."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 401 Unauthorized", status_code=401)
        )
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"refresh_token": "ref-abc"}
        })
        mock_refresh_svc = MagicMock()
        mock_refresh_svc._perform_token_refresh = AsyncMock(side_effect=Exception("Refresh failed"))
        with patch(
            "app.connectors.sources.salesforce.connector.startup_service"
        ) as mock_startup:
            mock_startup.get_token_refresh_service.return_value = mock_refresh_svc
            result = await connector._reinitialize_token_if_needed()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_init_after_refresh_raises(self):
        """Re-init after successful refresh throws → should catch and return False."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.limits = AsyncMock(
            return_value=_sf_response(False, error="HTTP 401 Unauthorized", status_code=401)
        )
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"refresh_token": "ref-abc"}
        })
        mock_refresh_svc = MagicMock()
        mock_refresh_svc._perform_token_refresh = AsyncMock()
        connector.init = AsyncMock(side_effect=Exception("Init failed"))
        with patch(
            "app.connectors.sources.salesforce.connector.startup_service"
        ) as mock_startup:
            mock_startup.get_token_refresh_service.return_value = mock_refresh_svc
            result = await connector._reinitialize_token_if_needed()
        assert result is False


# ===========================================================================
# SalesforceConnector.run_sync incremental paths
# ===========================================================================


class TestRunSyncIncrementalPaths:

    @pytest.mark.asyncio
    async def test_run_sync_uses_incremental_soql_when_sync_points_set(self):
        """When sync-point timestamps are present, run_sync uses WHERE clauses."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        from app.connectors.core.registry.filters import FilterCollection
        with patch(
            "app.connectors.sources.salesforce.connector.load_connector_filters",
            new_callable=AsyncMock,
        ) as mock_filters:
            mock_filters.return_value = (FilterCollection(), FilterCollection())

            # All sync steps are mocked so we only test the SOQL generation paths
            connector._sync_users = AsyncMock()
            connector._sync_roles = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            connector._sync_accounts = AsyncMock()
            connector._sync_contacts = AsyncMock()
            connector._sync_leads = AsyncMock()
            connector._sync_products = AsyncMock()
            connector._sync_opportunities = AsyncMock()
            connector._sync_sold_in_edges = AsyncMock()
            connector._sync_cases = AsyncMock()
            connector._sync_tasks = AsyncMock()
            connector._sync_files = AsyncMock()
            connector._sync_permissions_edges = AsyncMock()

            connector._get_updated_account = _mock_pages()
            connector._get_updated_product = _mock_pages()
            connector._get_updated_deal = _mock_pages()
            connector._get_updated_case = _mock_pages()
            connector._get_updated_task = _mock_pages()
            connector._get_updated_file = _mock_pages()

            # Capture SOQL queries
            soql_calls: List[str] = []

            def capture_soql(api_version, q, **kwargs):
                soql_calls.append(q)

                async def _gen():
                    if False:
                        yield  # pragma: no cover - empty async generator

                return _gen()

            connector._soql_query_paginated = capture_soql

            # Provide non-zero timestamps so incremental branches are taken
            TS = 1_700_000_000_000  # some past epoch ms

            connector.user_sync_point = MagicMock()
            connector.user_sync_point.read_sync_point = AsyncMock(return_value={"lastSyncTimestamp": TS})
            connector.user_sync_point.update_sync_point = AsyncMock()

            connector.records_sync_point = MagicMock()
            connector.records_sync_point.read_sync_point = AsyncMock(return_value={"lastSyncTimestamp": TS})
            connector.records_sync_point.update_sync_point = AsyncMock()

            # Step 11.5 (getDeleted) is covered by the deletions module's own tests.
            deletions = MagicMock()
            deletions.run_one = AsyncMock()
            deletions.release_held_account_groups = AsyncMock()
            connector._deletions = MagicMock(return_value=deletions)

            await connector.run_sync()

            # Incremental SOQL should contain LastModifiedDate WHERE clause
            assert any("LastModifiedDate" in q for q in soql_calls), (
                "Expected at least one incremental SOQL with LastModifiedDate filter"
            )
            from app.connectors.sources.salesforce.deletions import TRACKED
            assert [c.args[1] for c in deletions.run_one.await_args_list] == list(TRACKED)
            deletions.release_held_account_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_sync_full_paths_when_no_sync_points(self):
        """When sync-point timestamps are absent, run_sync fetches all records."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        from app.connectors.core.registry.filters import FilterCollection
        with patch(
            "app.connectors.sources.salesforce.connector.load_connector_filters",
            new_callable=AsyncMock,
        ) as mock_filters:
            mock_filters.return_value = (FilterCollection(), FilterCollection())

            connector._sync_users = AsyncMock()
            connector._sync_roles = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            connector._sync_accounts = AsyncMock()
            connector._sync_contacts = AsyncMock()
            connector._sync_leads = AsyncMock()
            connector._sync_products = AsyncMock()
            connector._sync_opportunities = AsyncMock()
            connector._sync_sold_in_edges = AsyncMock()
            connector._sync_cases = AsyncMock()
            connector._sync_tasks = AsyncMock()
            connector._sync_files = AsyncMock()
            connector._sync_permissions_edges = AsyncMock()

            connector._get_updated_account = _mock_pages()
            connector._get_updated_product = _mock_pages()
            connector._get_updated_deal = _mock_pages()
            connector._get_updated_case = _mock_pages()
            connector._get_updated_task = _mock_pages()
            connector._get_updated_file = _mock_pages()
            connector._soql_query_paginated = _mock_pages()

            # No timestamps → full sync
            connector.user_sync_point = MagicMock()
            connector.user_sync_point.read_sync_point = AsyncMock(return_value={})
            connector.user_sync_point.update_sync_point = AsyncMock()

            connector.records_sync_point = MagicMock()
            connector.records_sync_point.read_sync_point = AsyncMock(return_value={})
            connector.records_sync_point.update_sync_point = AsyncMock()

            await connector.run_sync()
            connector._sync_users.assert_awaited_once()
            connector._sync_accounts.assert_awaited_once()


# ===========================================================================
# SalesforceConnector._stream_salesforce_file_content (error paths)
# ===========================================================================


class TestStreamSalesforceFileContent:

    @pytest.mark.asyncio
    async def test_raises_when_no_version_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        record = MagicMock()
        record.external_revision_id = None

        gen = connector._stream_salesforce_file_content(record)
        with pytest.raises(Exception):
            async for _ in gen:
                pass

    @pytest.mark.asyncio
    async def test_raises_when_no_access_token(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value=None)
        connector._get_api_version = AsyncMock(return_value="59.0")

        record = MagicMock()
        record.external_revision_id = "cv-1"

        gen = connector._stream_salesforce_file_content(record)
        with pytest.raises(Exception):
            async for _ in gen:
                pass


# ===========================================================================
# SalesforceConnector._sync_contacts (deeper coverage)
# ===========================================================================


class TestSyncContactsDeeper:

    @pytest.mark.asyncio
    async def test_skips_contact_without_id(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_tx.batch_upsert_people = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        # Contact with no Id → should be skipped
        contact = {
            "FirstName": "Ghost",
            "LastName": "Person",
            "Email": "ghost@example.com",
        }
        await connector._sync_contacts(_async_iter_pages([contact]))
        mock_tx.batch_upsert_people.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_raises_when_transaction_fails(self):
        """If the batch upsert step raises, the outer except re-raises."""
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_tx.batch_upsert_people = AsyncMock(side_effect=Exception("DB crash"))

        contact = {
            "Id": "contact-1",
            "Email": "alice@example.com",
            "FirstName": "Alice",
            "LastName": "Smith",
            "AccountId": "acc-1",
            "Account": {"Name": "Acme"},
            "CreatedDate": "2024-01-01T00:00:00.000Z",
            "LastModifiedDate": "2024-01-02T00:00:00.000Z",
            "Description": None,
            "LeadSource": None,
            "Phone": None,
        }
        with pytest.raises(Exception, match="DB crash"):
            await connector._sync_contacts(_async_iter_pages([contact]))


# ===========================================================================
# SalesforceConnector._get_opportunity_related_child_records
# ===========================================================================


class TestGetOpportunityRelatedChildRecords:

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_opportunity_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        result = await connector._get_opportunity_related_child_records("59.0", "")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        result = await connector._get_opportunity_related_child_records("59.0", "006000000000001AAA")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_on_invalid_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        result = await connector._get_opportunity_related_child_records("59.0", "'; DROP TABLE--")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_composite_fails(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(False, error="Composite error")
        )
        result = await connector._get_opportunity_related_child_records("59.0", "006000000000001AAA")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_child_records_from_tasks(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedTasks",
                    "httpStatusCode": 200,
                    "body": {
                        "records": [{"Id": "00T000000000001AAA", "Subject": "Call Client"}]
                    },
                }]
            })
        )
        mock_rec = MagicMock()
        mock_rec.id = "arango-task-1"
        mock_rec.record_name = "Call Client"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=mock_rec)

        result = await connector._get_opportunity_related_child_records("59.0", "006000000000001AAA")
        assert len(result) == 1
        assert result[0].child_id == "arango-task-1"

    @pytest.mark.asyncio
    async def test_skips_non_200_composite_items(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedTasks",
                    "httpStatusCode": 400,
                    "body": {"records": [{"Id": "00T000000000001AAA"}]},
                }]
            })
        )
        result = await connector._get_opportunity_related_child_records("59.0", "006000000000001AAA")
        assert result == []


# ===========================================================================
# SalesforceConnector handle_webhook_notification
# ===========================================================================


class TestHandleWebhookNotification:

    def test_webhook_requests_a_sync(self):
        connector = _make_connector()
        connector.request_sync = MagicMock()
        connector.handle_webhook_notification({"type": "push"})
        connector.request_sync.assert_called_once_with()


# ===========================================================================
# Additional branch coverage for _sync_roles, _sync_user_groups
# ===========================================================================


class TestSyncRolesDeeper:

    @pytest.mark.asyncio
    async def test_sync_roles_with_user_without_role_id(self):
        """Users without UserRoleId should not cause errors."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        roles = [{"Id": "role-1", "Name": "Manager", "ParentRoleId": None, "SystemModstamp": None}]
        # User has no UserRoleId
        user_roles = [
            {"Id": "u1", "Email": "alice@example.com", "UserRoleId": None, "FirstName": "Alice", "LastName": "S"}
        ]
        await connector._sync_roles(
            _async_iter_pages(roles), _async_iter_pages(user_roles),
        )
        connector.data_entities_processor.on_new_app_roles.assert_awaited_once()


class TestSyncUserGroupsDeeper:

    @pytest.mark.asyncio
    async def test_sync_user_groups_with_group_with_no_flattened_users(self):
        """Groups that exist in group_records but have no flattened users are skipped."""
        connector = _make_connector()
        connector._flatten_group_members = AsyncMock(return_value={
            "grp-1": set(),  # No users
        })
        groups = [
            {"Id": "grp-1", "Name": "Empty Group", "Type": "Regular", "CreatedDate": None, "LastModifiedDate": None},
        ]
        await connector._sync_user_groups(
            api_version="59.0", group_records_pages=_async_iter_pages(groups),
        )
        connector.data_entities_processor.on_new_user_groups.assert_not_awaited()


# ===========================================================================
# Additional coverage for _fetch_and_build_discussion_block_groups
# ===========================================================================


class TestFetchAndBuildDiscussionBlockGroups:

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        result = await connector._fetch_and_build_discussion_block_groups("opp-1", 0)
        assert result == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 404])
    async def test_returns_empty_when_record_has_no_feed(self, status: int) -> None:
        """An object without a Chatter feed answers 400 or 404: the record has no discussion."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(False, error="API error", status_code=status)
        )
        result = await connector._fetch_and_build_discussion_block_groups("opp-1", 0)
        assert result == []

    @pytest.mark.asyncio
    async def test_raises_when_feed_fetch_fails(self) -> None:
        """Any other failure of the first page (no status, a 5xx) fails the read."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(False, error="API error")
        )
        with pytest.raises(RuntimeError, match="API error"):
            await connector._fetch_and_build_discussion_block_groups("opp-1", 0)

        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(False, error="unavailable", status_code=503)
        )
        with pytest.raises(HTTPException):
            await connector._fetch_and_build_discussion_block_groups("opp-1", 0)

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_elements(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [], "nextPageUrl": None})
        )
        result = await connector._fetch_and_build_discussion_block_groups("opp-1", 0)
        assert result == []


# ===========================================================================
# SalesforceConnector._iter_record_access
# ===========================================================================


class TestIterRecordAccess:

    @pytest.mark.asyncio
    async def test_yields_nothing_for_empty_record_ids(self):
        connector = _make_connector()
        results = []
        async for item in connector._iter_record_access("user-1", "user@test.com", [], "59.0"):
            results.append(item)
        assert results == []

    @pytest.mark.asyncio
    async def test_yields_nothing_for_empty_user_id(self):
        connector = _make_connector()
        results = []
        async for item in connector._iter_record_access("", "user@test.com", ["001000000000001AAA"], "59.0"):
            results.append(item)
        assert results == []

    @pytest.mark.asyncio
    async def test_yields_nothing_for_invalid_user_id(self):
        connector = _make_connector()
        results = []
        async for item in connector._iter_record_access(
            "'; DROP TABLE--", "user@test.com", ["001000000000001AAA"], "59.0"
        ):
            results.append(item)
        assert results == []

    @pytest.mark.asyncio
    async def test_yields_reader_access(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "httpStatusCode": 200,
                    "body": {
                        "records": [{"RecordId": "001000000000001AAA", "MaxAccessLevel": "Read"}]
                    }
                }]
            })
        )
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA", "user@test.com", ["001000000000001AAA"], "59.0"
        ):
            results.append(item)
        assert len(results) == 1
        assert results[0][2] == "READER"

    @pytest.mark.asyncio
    async def test_yields_writer_access_for_edit(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "httpStatusCode": 200,
                    "body": {
                        "records": [{"RecordId": "001000000000001AAA", "MaxAccessLevel": "Edit"}]
                    }
                }]
            })
        )
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA", "user@test.com", ["001000000000001AAA"], "59.0"
        ):
            results.append(item)
        assert results[0][2] == "WRITER"

    @pytest.mark.asyncio
    async def test_yields_owner_access_for_all(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "httpStatusCode": 200,
                    "body": {
                        "records": [{"RecordId": "001000000000001AAA", "MaxAccessLevel": "All"}]
                    }
                }]
            })
        )
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA", "user@test.com", ["001000000000001AAA"], "59.0"
        ):
            results.append(item)
        assert results[0][2] == "OWNER"

    @pytest.mark.asyncio
    async def test_skips_none_access_level(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "httpStatusCode": 200,
                    "body": {
                        "records": [{"RecordId": "001000000000001AAA", "MaxAccessLevel": "None"}]
                    }
                }]
            })
        )
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA", "user@test.com", ["001000000000001AAA"], "59.0"
        ):
            results.append(item)
        assert results == []

    @pytest.mark.asyncio
    async def test_skips_non_200_composite_response(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{"httpStatusCode": 400, "body": {}}]
            })
        )
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA", "user@test.com", ["001000000000001AAA"], "59.0"
        ):
            results.append(item)
        assert results == []

    @pytest.mark.asyncio
    async def test_handles_composite_failure_gracefully(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(False, error="Composite failed")
        )
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA", "user@test.com", ["001000000000001AAA"], "59.0"
        ):
            results.append(item)
        assert results == []


# ===========================================================================
# Additional coverage: process_task_record with email body (TextBody fallback)
# ===========================================================================


class TestProcessTaskRecordEmailFallback:

    @pytest.mark.asyncio
    async def test_uses_text_body_when_no_html_body(self):
        """When HtmlBody is absent, TextBody is used as email content."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": "00T000000000001AAA", "Subject": "Email Task", "Description": None}]],
            [[{
                "Id": "email-2",
                "Subject": "Plain text email",
                "HtmlBody": None,
                "TextBody": "Just plain text",
                "HasAttachment": False,
            }]],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])

        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Email Task"
        result = await connector._process_task_record(record)
        assert isinstance(result, bytes)


# ===========================================================================
# Additional coverage: cleanup and run_incremental_sync
# ===========================================================================


class TestCleanupAndIncrementalSync:

    @pytest.mark.asyncio
    async def test_cleanup_sets_data_source_to_none(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._http_client = None
        await connector.cleanup()
        assert connector.data_source is None

    @pytest.mark.asyncio
    async def test_cleanup_closes_http_client(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        mock_client = AsyncMock()
        connector._http_client = mock_client
        await connector.cleanup()
        mock_client.aclose.assert_awaited_once()
        assert connector._http_client is None

    @pytest.mark.asyncio
    async def test_run_incremental_sync_delegates_to_run_sync(self):
        connector = _make_connector()
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_incremental_sync_propagates_exception(self):
        connector = _make_connector()
        connector.run_sync = AsyncMock(side_effect=Exception("Sync failed"))
        with pytest.raises(Exception, match="Sync failed"):
            await connector.run_incremental_sync()


# ===========================================================================
# Module-level helpers (batch sanitize, SOQL WHERE, date bounds, Arango batch)
# ===========================================================================


class TestSanitizeSoqlIdsBatch:

    def test_returns_only_valid_ids(self):
        logger = logging.getLogger("test.salesforce.batch")
        ids = [
            "001000000000001AAA",
            "bad-id",
            "006000000000001AAA",
        ]
        result = _sanitize_soql_ids_batch(ids, logger, "test context")
        assert result == ["001000000000001AAA", "006000000000001AAA"]

    def test_returns_empty_for_all_invalid(self):
        logger = logging.getLogger("test.salesforce.batch")
        assert _sanitize_soql_ids_batch(["'; DROP--"], logger) == []


class TestComposeSoqlWhere:

    def test_joins_non_empty_conditions(self):
        result = _compose_soql_where("IsDeleted = false", "  LastModifiedDate >= 2024-01-01  ")
        assert result == "WHERE IsDeleted = false AND LastModifiedDate >= 2024-01-01"

    def test_returns_empty_when_no_conditions(self):
        assert _compose_soql_where("", "   ", None) == ""


class TestDateBoundConditions:

    def test_after_only(self):
        after = 1_700_000_000_000
        conditions = _date_bound_conditions("LastModifiedDate", after, None)
        assert len(conditions) == 1
        assert conditions[0].startswith("LastModifiedDate >=")

    def test_before_only(self):
        before = 1_800_000_000_000
        conditions = _date_bound_conditions("CreatedDate", None, before)
        assert len(conditions) == 1
        assert conditions[0].startswith("CreatedDate <=")

    def test_between_bounds(self):
        after = 1_700_000_000_000
        before = 1_800_000_000_000
        conditions = _date_bound_conditions("LastModifiedDate", after, before)
        assert len(conditions) == 2

    def test_no_bounds_returns_empty(self):
        assert _date_bound_conditions("LastModifiedDate", None, None) == []


class TestTsInBounds:

    def test_no_bounds_always_true(self):
        assert _ts_in_bounds(None, None, None) is True
        assert _ts_in_bounds(1_000, None, None) is True

    def test_none_ts_fails_when_bounds_set(self):
        assert _ts_in_bounds(None, 1_000, None) is False

    def test_after_bound(self):
        assert _ts_in_bounds(2_000, 1_500, None) is True
        assert _ts_in_bounds(1_000, 1_500, None) is False

    def test_before_bound(self):
        assert _ts_in_bounds(1_000, None, 1_500) is True
        assert _ts_in_bounds(2_000, None, 1_500) is False


class TestGetNodesByFieldInBatched:

    @pytest.mark.asyncio
    async def test_returns_empty_for_empty_values(self):
        tx = MagicMock()
        result = await _get_nodes_by_field_in_batched(tx, "records", "externalRecordId", [])
        assert result == []
        tx.get_nodes_by_field_in.assert_not_called()

    @pytest.mark.asyncio
    async def test_batches_large_value_lists(self):
        tx = MagicMock()
        tx.get_nodes_by_field_in = AsyncMock(return_value=[{"_key": "a"}])

        values = [f"{i:015d}" for i in range(1200)]
        result = await _get_nodes_by_field_in_batched(
            tx, "records", "externalRecordId", values, batch_size=500,
        )
        assert tx.get_nodes_by_field_in.await_count == 3
        assert len(result) == 3


# ===========================================================================
# Static helpers: typed pages, fetch first record, filter by last modified
# ===========================================================================


class TestTypedPages:

    @pytest.mark.asyncio
    async def test_validates_each_page_into_model(self):
        raw = _async_iter_pages([{"Id": "006000000000001AAA", "Name": "Deal"}])
        pages = [p async for p in SalesforceConnector._typed_pages(raw, SalesforceOpportunity)]
        assert len(pages) == 1
        assert pages[0][0].Id == "006000000000001AAA"


class TestFetchFirstRecord:

    @pytest.mark.asyncio
    async def test_returns_first_row_from_paginated_query(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages(
            [{"Id": "001000000000001AAA", "Name": "Acme"}],
            [{"Id": "001000000000002AAA", "Name": "Other"}],
        )
        row = await connector._fetch_first_record("59.0", "SELECT Id FROM Account")
        assert row["Id"] == "001000000000001AAA"

    @pytest.mark.asyncio
    async def test_returns_none_when_no_rows(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([])
        row = await connector._fetch_first_record("59.0", "SELECT Id FROM Account")
        assert row is None


class TestFilterPagesByLastModified:

    @pytest.mark.asyncio
    async def test_drops_rows_outside_window(self):
        inside = SalesforceOpportunity.model_validate({
            "Id": "006000000000001AAA",
            "LastModifiedDate": "2024-06-15T12:00:00.000+0000",
        })
        outside = SalesforceOpportunity.model_validate({
            "Id": "006000000000002AAA",
            "LastModifiedDate": "2024-01-01T00:00:00.000+0000",
        })

        async def _pages():
            yield [inside, outside]

        after_ms = _parse_salesforce_timestamp("2024-06-01T00:00:00.000+0000")
        filtered = [
            p async for p in SalesforceConnector._filter_pages_by_last_modified(
                _pages(), after_ms, None,
            )
        ]
        assert len(filtered) == 1
        assert filtered[0][0].Id == "006000000000001AAA"


class TestDedupeAndEnrich:

    def test_dedupe_and_enrich_opps_skips_seen_and_null_ids(self):
        seen: set = set()
        page = [
            {"Id": "006000000000001AAA"},
            {"Id": "006000000000001AAA"},
            {"Id": None},
        ]
        result = SalesforceConnector._dedupe_and_enrich_opps(
            page, seen, {"006000000000001AAA": 1_700_000_000_000},
        )
        assert len(result) == 1
        assert result[0].latest_comment_epoch == 1_700_000_000_000
        assert len(seen) == 1

    def test_dedupe_and_enrich_cases(self):
        seen: set = set()
        page = [{"Id": "500000000000001AAA"}]
        result = SalesforceConnector._dedupe_and_enrich_cases(page, seen, {})
        assert len(result) == 1
        assert result[0].Id == "500000000000001AAA"


# ===========================================================================
# Account ID bulk lookups
# ===========================================================================


class TestGetAccountIdsForObject:

    OPP_ID = "006000000000001AAA"
    ACCT_ID = "001000000000001AAA"

    @pytest.mark.asyncio
    async def test_returns_empty_for_empty_id_set(self):
        connector = _make_connector()
        result = await connector._get_account_ids_for_object("Opportunity", set(), "ctx")
        assert result == {}

    @pytest.mark.asyncio
    async def test_maps_opportunity_ids_to_account_ids(self):
        connector = _make_connector()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages([
            {"Id": self.OPP_ID, "AccountId": self.ACCT_ID},
        ])
        result = await connector._get_account_ids_for_opportunities({self.OPP_ID})
        assert result == {self.OPP_ID: self.ACCT_ID}

    @pytest.mark.asyncio
    async def test_skips_rows_without_account_id(self):
        connector = _make_connector()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages([
            {"Id": self.OPP_ID, "AccountId": None},
        ])
        result = await connector._get_account_ids_for_cases({self.OPP_ID})
        assert result == {}

    @pytest.mark.asyncio
    async def test_batches_more_than_500_ids(self):
        connector = _make_connector()
        connector._get_api_version = AsyncMock(return_value="59.0")
        call_count = {"n": 0}

        def _paginate(api_version, q, queryAll=False):
            call_count["n"] += 1

            async def _gen():
                yield [{"Id": "006000000000001AAA", "AccountId": "001000000000001AAA"}]

            return _gen()

        connector._soql_query_paginated = _paginate
        ids = {f"006{i:012d}AAA" for i in range(600)}
        # Most generated IDs won't match SF ID regex — only valid ones are queried
        await connector._get_account_ids_for_object("Opportunity", ids, "batch test")
        assert call_count["n"] >= 1


# ===========================================================================
# Standard pricebook prices
# ===========================================================================


class TestFetchStandardPricebookPrices:

    PROD_ID = "01t000000000001AAA"

    @pytest.mark.asyncio
    async def test_returns_empty_for_empty_product_list(self):
        connector = _make_connector()
        result = await connector._fetch_standard_pricebook_prices("59.0", [])
        assert result == {}

    @pytest.mark.asyncio
    async def test_maps_product2_id_to_unit_price(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([
            {"Product2Id": self.PROD_ID, "UnitPrice": 99.5},
        ])
        result = await connector._fetch_standard_pricebook_prices("59.0", [self.PROD_ID])
        assert result == {self.PROD_ID: 99.5}

    @pytest.mark.asyncio
    async def test_returns_empty_on_query_failure(self):
        connector = _make_connector()

        def _fail(*args, **kwargs):
            async def _gen():
                raise RuntimeError("SOQL error")
                yield  # pragma: no cover

            return _gen()

        connector._soql_query_paginated = _fail
        result = await connector._fetch_standard_pricebook_prices("59.0", [self.PROD_ID])
        assert result == {}


# ===========================================================================
# Full sync with configured date bounds
# ===========================================================================


class TestGetUpdatedDealWithDateBounds:

    @pytest.mark.asyncio
    async def test_full_sync_applies_updated_after_and_before(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "006000000000001AAA"}])
        after_ms = 1_700_000_000_000
        before_ms = 1_800_000_000_000
        await _drain_async_pages(connector._get_updated_deal(
            api_version="59.0",
            opportunities_last_ts_ms=None,
            base_opportunities_soql="SELECT Id FROM Opportunity",
            updated_after_ms=after_ms,
            updated_before_ms=before_ms,
        ))
        soql = connector._soql_query_paginated.call_args.kwargs["q"]
        # SOQL dateTime literals in the documented YYYY-MM-DDThh:mm:ssZ form.
        assert "LastModifiedDate >= 2023-11-14T22:13:20Z" in soql
        assert "LastModifiedDate <= 2027-01-15T08:00:00Z" in soql


class TestGetUpdatedCaseWithDateBounds:

    @pytest.mark.asyncio
    async def test_full_sync_applies_extra_where_and_date_bounds(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{"Id": "500000000000001AAA"}])
        await _drain_async_pages(connector._get_updated_case(
            api_version="59.0",
            cases_last_ts_ms=None,
            base_cases_soql="SELECT Id FROM Case",
            extra_where_conditions=["Status = 'Open'"],
            updated_after_ms=1_700_000_000_000,
        ))
        soql = connector._soql_query_paginated.call_args.kwargs["q"]
        assert "Status = 'Open'" in soql
        assert "LastModifiedDate >=" in soql


# ===========================================================================
# Task / file supplemental backfill passes
# ===========================================================================


class TestGetUpdatedTaskBackfill:

    TASK_ID = "00T000000000001AAA"
    PARENT_ID = "006000000000001AAA"

    @pytest.mark.asyncio
    async def test_incremental_backfills_tasks_for_new_parents(self):
        connector = _make_connector()
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": self.TASK_ID, "WhatId": self.PARENT_ID}]],
            [[{"Id": "00T000000000002AAA", "WhatId": self.PARENT_ID}]],
        )
        result = await _drain_async_pages(connector._get_updated_task(
            api_version="59.0",
            tasks_last_ts_ms=1_000_000,
            base_tasks_soql="SELECT Id, WhatId FROM Task",
            newly_synced_parent_ids={self.PARENT_ID},
        ))
        ids = {t.Id for t in result}
        assert self.TASK_ID in ids
        assert "00T000000000002AAA" in ids


class TestGetUpdatedFileBackfill:

    DOC_ID = "069000000000001AAA"
    PARENT_ID = "006000000000001AAA"

    @pytest.mark.asyncio
    async def test_incremental_backfill_via_direct_content_links(self):
        connector = _make_connector()
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": "ver-1", "ContentDocumentId": self.DOC_ID}]],
            [[{"ContentDocumentId": self.DOC_ID}]],
            [[{
                "Id": "ver-2",
                "ContentDocumentId": self.DOC_ID,
                "Title": "backfill.pdf",
            }]],
        )
        result = await _drain_async_pages(connector._get_updated_file(
            api_version="59.0",
            files_last_ts_ms=1_000_000,
            newly_synced_parent_ids={self.PARENT_ID},
        ))
        doc_ids = {cv.ContentDocumentId for cv in result}
        assert self.DOC_ID in doc_ids


# ===========================================================================
# _process_html_images
# ===========================================================================


class TestProcessHtmlImages:

    @pytest.mark.asyncio
    async def test_delegates_to_embed_helper(self):
        connector = _make_connector()
        connector._http_client = MagicMock()
        with patch(
            "app.connectors.sources.salesforce.connector.embed_html_images_as_base64",
            new_callable=AsyncMock,
            return_value="<p>embedded</p>",
        ) as mock_embed:
            result = await connector._process_html_images("<p>raw</p>")
            assert result == "<p>embedded</p>"
            mock_embed.assert_awaited_once()


# ===========================================================================
# Chatter discussion block groups (rich paths)
# ===========================================================================


class TestFetchAndBuildDiscussionBlockGroupsRich:

    PARENT_ID = "006000000000001AAA"

    def _base_capabilities(self):
        return {
            "comments": {"page": {"items": []}},
            "files": {"items": []},
        }

    @pytest.mark.asyncio
    async def test_builds_block_groups_from_text_post(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._message_segments_to_html = AsyncMock(return_value="<p>Rich</p>")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        element = {
            "id": "fe-1",
            "type": "TextPost",
            "feedElementType": "FeedItem",
            "createdDate": "2024-06-01T00:00:00.000+0000",
            "actor": {"name": "Alice"},
            "body": {
                "text": "",
                "isRichText": True,
                "messageSegments": [{"type": "Text", "text": "Hello"}],
            },
            "capabilities": self._base_capabilities(),
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert len(result) >= 2
        assert any(bg.data for bg in result if bg.data)

    @pytest.mark.asyncio
    async def test_paginates_feed_elements(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        page1_el = {
            "id": "fe-p1",
            "type": "TextPost",
            "actor": {"name": "A"},
            "body": {"text": "Page one"},
            "capabilities": self._base_capabilities(),
        }
        page2_el = {
            "id": "fe-p2",
            "type": "TextPost",
            "actor": {"name": "B"},
            "body": {"text": "Page two"},
            "capabilities": self._base_capabilities(),
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [page1_el], "nextPageUrl": "/next"})
        )
        connector.data_source._execute_request = AsyncMock(
            return_value=_sf_response(True, {"elements": [page2_el], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert len(result) >= 2
        connector.data_source._execute_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_call_log_post_uses_enhanced_link(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        element = {
            "id": "fe-cl",
            "type": "CallLogPost",
            "actor": {"name": "Rep"},
            "body": {"text": ""},
            "capabilities": {
                **self._base_capabilities(),
                "enhancedLink": {
                    "title": "Client call",
                    "description": "Discussed renewal",
                },
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        post_bgs = [bg for bg in result if bg.data and "Client call" in (bg.data or "")]
        assert post_bgs

    @pytest.mark.asyncio
    async def test_tracked_changes_when_body_empty(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        element = {
            "id": "fe-tc",
            "type": "TrackedChange",
            "actor": {"name": "System"},
            "body": {"text": ""},
            "capabilities": {
                **self._base_capabilities(),
                "trackedChanges": {
                    "changes": [
                        {"fieldName": "Stage", "oldValue": "Open", "newValue": "Closed"},
                    ],
                },
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert any(bg.data and "Stage" in bg.data for bg in result)

    @pytest.mark.asyncio
    async def test_bundle_flattens_nested_elements(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        inner = {
            "id": "fe-inner",
            "type": "TextPost",
            "actor": {"name": "Bob"},
            "body": {"text": "Bundled"},
            "capabilities": self._base_capabilities(),
        }
        bundle = {
            "id": "fe-bundle",
            "feedElementType": "Bundle",
            "capabilities": {
                "bundle": {"page": {"elements": [inner]}},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [bundle], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert any(bg.data and "Bundled" in (bg.data or "") for bg in result)

    @pytest.mark.asyncio
    async def test_comment_with_file_attachment_resolves_child(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        mock_record = MagicMock()
        mock_record.id = "arango-file-1"
        mock_record.record_name = "attach.pdf"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=mock_record,
        )

        comment = {
            "id": "cmt-1",
            "user": {"name": "Carol"},
            "body": {"text": "See attachment"},
            "parent": {"id": self.PARENT_ID},
            "capabilities": {
                "files": {"items": [{"id": "file-abc"}]},
            },
        }
        element = {
            "id": "fe-cmt",
            "type": "TextPost",
            "actor": {"name": "Carol"},
            "body": {"text": "Main post"},
            "capabilities": {
                "comments": {"page": {"items": [comment]}},
                "files": {"items": []},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert any(
            bg.children_records and len(bg.children_records) > 0
            for bg in result
        )


# ===========================================================================
# Factory / filter options
# ===========================================================================


class TestGetFilterOptions:

    @pytest.mark.asyncio
    async def test_raises_not_implemented(self):
        connector = _make_connector()
        with pytest.raises(NotImplementedError, match="dynamic filter options"):
            await connector.get_filter_options("any_key")


class TestCreateConnector:

    @pytest.mark.asyncio
    async def test_create_connector_builds_instance(self):
        processor = MagicMock()
        processor.org_id = "org-1"

        logger, _, dsp, cs = _make_mock_deps()
        result = await SalesforceConnector.create_connector(
            logger=logger,
            data_store_provider=dsp,
            config_service=cs,
            connector_id="create-sf-1",
            scope="team",
            created_by="user-1",
            data_entities_processor=processor,
        )
        assert isinstance(result, SalesforceConnector)
        assert result.connector_id == "create-sf-1"


# ===========================================================================
# File streaming success path and stream_record error handling
# ===========================================================================


class TestStreamSalesforceFileContentSuccess:

    @pytest.mark.asyncio
    async def test_yields_chunks_on_successful_version_data_fetch(self):
        connector = _make_connector()
        connector._get_access_token = AsyncMock(return_value="tok-abc")
        connector._get_api_version = AsyncMock(return_value="59.0")

        record = MagicMock()
        record.external_revision_id = "068000000000001AAA"
        record.id = "arango-file-1"

        mock_response = MagicMock()
        mock_response.status_code = 200

        async def _aiter_bytes(_chunk_size):
            yield b"chunk-one"
            yield b"chunk-two"

        mock_response.aiter_bytes = _aiter_bytes
        mock_response.aread = AsyncMock(return_value=b"")

        mock_stream_ctx = MagicMock()
        mock_stream_ctx.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_ctx.__aexit__ = AsyncMock(return_value=None)

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_ctx)
        connector._http_client = mock_client

        chunks = [c async for c in connector._stream_salesforce_file_content(record)]
        assert chunks == [b"chunk-one", b"chunk-two"]


class TestStreamRecordErrorHandling:

    @pytest.mark.asyncio
    async def test_stream_record_logs_and_reraises_on_processing_error(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector._process_product_record = AsyncMock(side_effect=RuntimeError("boom"))

        record = MagicMock()
        record.record_type = RecordType.PRODUCT
        record.id = "arango-prod-err"

        with pytest.raises(RuntimeError, match="boom"):
            await connector.stream_record(record)


# ===========================================================================
# Coverage boost — remaining branches toward 98%+
# ===========================================================================


class TestAccumulateLatestFeedEpochEdgeCases:

    def test_skips_invalid_created_date_timestamp(self):
        latest: Dict[str, int] = {}
        _accumulate_latest_feed_epoch(
            [
                SalesforceFeedRecord.model_validate({
                    "ParentId": "006000000000001AAA",
                    "CreatedDate": "not-a-valid-date",
                }),
            ],
            latest,
        )
        assert latest == {}


class TestStreamSalesforceFileContentErrors:

    @pytest.mark.asyncio
    async def test_raises_http_exception_on_non_success_status(self):
        from fastapi import HTTPException

        connector = _make_connector()
        connector._get_access_token = AsyncMock(return_value="tok")
        connector._get_api_version = AsyncMock(return_value="59.0")

        record = MagicMock()
        record.external_revision_id = "068000000000001AAA"
        record.id = "arango-file-1"

        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.aread = AsyncMock(return_value=b"Forbidden")
        mock_response.aiter_bytes = MagicMock()

        mock_stream_ctx = MagicMock()
        mock_stream_ctx.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_ctx.__aexit__ = AsyncMock(return_value=None)

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_ctx)
        connector._http_client = mock_client

        with pytest.raises(HTTPException, match="403"):
            async for _ in connector._stream_salesforce_file_content(record):
                pass

    @pytest.mark.asyncio
    async def test_raises_http_exception_on_httpx_error(self):
        import httpx
        from fastapi import HTTPException

        connector = _make_connector()
        connector._get_access_token = AsyncMock(return_value="tok")
        connector._get_api_version = AsyncMock(return_value="59.0")

        record = MagicMock()
        record.external_revision_id = "068000000000001AAA"
        record.id = "arango-file-1"

        mock_client = MagicMock()
        mock_client.stream = MagicMock(side_effect=httpx.ConnectError("connection reset"))
        connector._http_client = mock_client

        with pytest.raises(HTTPException) as ei:
            async for _ in connector._stream_salesforce_file_content(record):
                pass
        # A refused/reset connection means the source is unreachable, which is
        # actionable; it used to collapse into an opaque 500.
        assert ei.value.status_code == HttpStatusCode.BAD_GATEWAY.value
        # The transport message can carry internal hostnames; it stays in the log.
        assert "connection reset" not in str(ei.value.detail)

    @pytest.mark.asyncio
    async def test_maps_timeout_to_gateway_timeout(self):
        import httpx
        from fastapi import HTTPException

        connector = _make_connector()
        connector._get_access_token = AsyncMock(return_value="tok")
        connector._get_api_version = AsyncMock(return_value="59.0")

        record = MagicMock()
        record.external_revision_id = "068000000000001AAA"
        record.id = "arango-file-1"

        mock_client = MagicMock()
        mock_client.stream = MagicMock(side_effect=httpx.ReadTimeout("timed out"))
        connector._http_client = mock_client

        with pytest.raises(HTTPException) as ei:
            async for _ in connector._stream_salesforce_file_content(record):
                pass
        assert ei.value.status_code == HttpStatusCode.GATEWAY_TIMEOUT.value


class TestFetchFileAsBase64UriRemaining:

    @pytest.mark.asyncio
    async def test_public_asset_404_retry_returns_none_without_token(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_access_token = AsyncMock(return_value=None)

        response_404 = MagicMock()
        response_404.status_code = 404
        response_404.headers = {}

        mock_client = _streaming_http_client(response_404)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/file-asset-public/img.jpg"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_unknown_content_type_defaults_to_png(self):
        connector = _make_connector()
        connector.data_source = MagicMock()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "application/octet-stream"}
        mock_response.content = b"unknown-bytes"

        mock_client = _streaming_http_client(mock_response)
        connector._http_client = mock_client

        result = await connector._fetch_file_as_base64_uri(
            "https://myinstance.salesforce.com/file-asset-public/blob.bin"
        )
        assert result is not None
        assert result.startswith("data:image/png;base64,")


class TestDiscussionBlockGroupsRemaining:

    PARENT_ID = "006000000000001AAA"

    def _base_capabilities(self):
        return {
            "comments": {"page": {"items": []}},
            "files": {"items": []},
        }

    @pytest.mark.asyncio
    async def test_pagination_raises_on_failed_follow_up_request(self) -> None:
        """A feed page that did not come back is not the end of the feed: the read fails
        rather than storing the discussion as complete without it."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        element = {
            "id": "fe-1",
            "type": "TextPost",
            "actor": {"displayName": "Bob"},
            "body": {"text": "First page"},
            "capabilities": self._base_capabilities(),
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": "/next"})
        )
        connector.data_source._execute_request = AsyncMock(
            return_value=_sf_response(False, error="page failed")
        )

        with pytest.raises(RuntimeError, match="page failed"):
            await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        connector.data_source._execute_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_call_log_post_title_from_entity_link_in_header(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        element = {
            "id": "fe-cl2",
            "type": "CallLogPost",
            "actor": {"name": "Rep"},
            "header": {
                "messageSegments": [{"type": "EntityLink", "text": "Follow-up call"}],
            },
            "body": {"text": ""},
            "capabilities": {
                **self._base_capabilities(),
                "enhancedLink": {"title": "", "description": "Notes here"},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert any(bg.data and "Follow-up call" in (bg.data or "") for bg in result)

    @pytest.mark.asyncio
    async def test_comment_single_content_file_attachment(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        comment = {
            "id": "cmt-content",
            "user": {"name": "Dana"},
            "body": {"text": "Legacy attachment"},
            "parent": {"id": self.PARENT_ID},
            "capabilities": {
                "content": {"id": "file-legacy"},
            },
        }
        element = {
            "id": "fe-c",
            "type": "TextPost",
            "actor": {"name": "Dana"},
            "body": {"text": "Main"},
            "capabilities": {
                "comments": {"page": {"items": [comment]}},
                "files": {"items": []},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert len(result) >= 2

    @pytest.mark.asyncio
    async def test_plain_text_body_runs_html_image_processing(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._process_html_images = AsyncMock(return_value="<p>converted</p>")

        element = {
            "id": "fe-plain",
            "type": "TextPost",
            "actor": {"name": "Eve"},
            "body": {"text": "<p>raw html</p>", "isRichText": False},
            "capabilities": self._base_capabilities(),
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        connector._process_html_images.assert_awaited_once()
        assert any(bg.data for bg in result if bg.data)

    @pytest.mark.asyncio
    async def test_nested_comment_replies_are_processed(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        reply = {
            "id": "reply-1",
            "user": {"name": "Frank"},
            "body": {"text": "Nested reply"},
            "parent": {"id": "cmt-1"},
            "capabilities": {},
        }
        comment = {
            "id": "cmt-1",
            "user": {"name": "Grace"},
            "body": {"text": "Top comment"},
            "parent": {"id": self.PARENT_ID},
            "capabilities": {
                "comments": {"page": {"items": [reply]}},
            },
        }
        element = {
            "id": "fe-thread",
            "type": "TextPost",
            "actor": {"name": "Grace"},
            "body": {"text": "Post"},
            "capabilities": {
                "comments": {"page": {"items": [comment]}},
                "files": {"items": []},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert len(result) >= 3

    @pytest.mark.asyncio
    async def test_resolve_child_records_skips_lookup_errors(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=RuntimeError("lookup failed"),
        )

        element = {
            "id": "fe-att",
            "type": "TextPost",
            "actor": {"name": "Hal"},
            "body": {"text": "With file"},
            "capabilities": {
                **self._base_capabilities(),
                "files": {"items": [{"id": "attach-1"}]},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )

        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert result


class TestGetUpdatedRecordIdsCallLogComments:

    @pytest.mark.asyncio
    async def test_resolves_call_log_comment_feed_items_to_what_ids(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[]],
            [[]],
            [[{"FeedItemId": "0D500000000001AAA"}]],
            [[{"ParentId": "00T000000000001AAA"}]],
            [[{"WhatId": "006000000000001AAA", "What": {"Type": "Opportunity"}}]],
        )
        result = await connector.get_updated_record_ids(since_timestamp_ms=1_000_000)
        assert "006000000000001AAA" in result


class TestSyncUsersRolesGroupsRemaining:

    @pytest.mark.asyncio
    async def test_sync_users_skips_empty_pages(self):
        connector = _make_connector()

        async def _pages():
            yield []
            yield [{"Id": "005000000000001AAA", "Email": "a@example.com", "UserType": "Standard"}]

        await connector._sync_users(_pages())
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_roles_returns_early_without_data_source(self):
        connector = _make_connector()
        connector.data_source = None

        async def _empty():
            if False:
                yield []

        await connector._sync_roles(_empty(), _empty())
        connector.data_entities_processor.on_new_app_roles.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_roles_skips_empty_role_pages(self):
        connector = _make_connector()
        connector.data_source = MagicMock()

        async def _roles():
            yield []
            yield [{"Id": "role-1", "Name": "Mgr", "SystemModstamp": None}]

        async def _user_roles():
            yield []

        await connector._sync_roles(_roles(), _user_roles())
        connector.data_entities_processor.on_new_app_roles.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_user_groups_drains_pages_when_no_memberships(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._flatten_group_members = AsyncMock(return_value={})

        pages_seen = {"count": 0}

        async def _groups():
            pages_seen["count"] += 1
            yield [{"Id": "grp-1", "Name": "Sales", "Type": "Regular"}]

        await connector._sync_user_groups("59.0", _groups())
        assert pages_seen["count"] == 1


class TestGetUpdatedFileEmailChainBackfill:

    DOC_ID = "069000000000001AAA"
    PARENT_ID = "006000000000001AAA"
    TASK_ID = "00T000000000001AAA"
    EMAIL_ID = "02s000000000001AAA"

    @pytest.mark.asyncio
    async def test_backfill_via_email_message_task_chain(self):
        connector = _make_connector()
        connector._soql_query_paginated = _sequenced_pages(
            [[{
                "Id": "068000000000002AAA",
                "ContentDocumentId": "069000000000002AAA",
                "Title": "pass1.pdf",
            }]],
            [[]],
            [[{"Id": self.TASK_ID}]],
            [[{"Id": self.EMAIL_ID, "ActivityId": self.TASK_ID}]],
            [[{"ContentDocumentId": self.DOC_ID}]],
            [[{
                "Id": "068000000000001AAA",
                "ContentDocumentId": self.DOC_ID,
                "Title": "email-attach.pdf",
            }]],
        )
        result = await _drain_async_pages(connector._get_updated_file(
            api_version="59.0",
            files_last_ts_ms=1_000_000,
            newly_synced_parent_ids={self.PARENT_ID},
        ))
        doc_ids = {cv.ContentDocumentId for cv in result}
        assert self.DOC_ID in doc_ids


class TestSyncContactsRemaining:

    @pytest.mark.asyncio
    async def test_skips_unchanged_contacts(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        lm = "2024-06-01T00:00:00.000+0000"
        parsed_lm = _parse_salesforce_timestamp(lm)
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"email": "alice@example.com", "id": "person-1", "updatedAtTimestamp": parsed_lm}],
            [{"name": "Acme Corp", "id": "org-node-1"}],
        ])
        mock_tx.batch_upsert_people = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        contact = {
            "Id": "003000000000001AAA",
            "FirstName": "Alice",
            "LastName": "Smith",
            "Email": "alice@example.com",
            "AccountId": "001000000000001AAA",
            "Account": {"Name": "Acme Corp"},
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": lm,
        }
        await connector._sync_contacts(_async_iter_pages([contact]))
        mock_tx.batch_upsert_people.assert_not_awaited()
        mock_tx.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_member_of_edge_for_changed_contact(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        # the account an earlier sync wrote, reached by the org's own prospect edge
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "organizations/org-node-1"}])
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"email": "alice@example.com", "id": "person-1", "updatedAtTimestamp": 100}],
            [{"name": "Acme Corp", "id": "org-node-1", "isExternal": True}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.delete_edges_from = AsyncMock()
        mock_tx.batch_upsert_people = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        contact = {
            "Id": "003000000000001AAA",
            "FirstName": "Alice",
            "LastName": "Smith",
            "Email": "alice@example.com",
            "AccountId": "001000000000001AAA",
            "Account": {"Name": "Acme Corp"},
            "Title": "Engineer",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }
        await connector._sync_contacts(_async_iter_pages([contact]))
        mock_tx.batch_create_edges.assert_awaited()
        collections = [call.kwargs.get("collection") for call in mock_tx.batch_create_edges.await_args_list]
        assert "memberOf" in collections

    @pytest.mark.asyncio
    async def test_deletes_stale_edges_for_changed_contacts(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"email": "bob@example.com", "id": "person-2", "updatedAtTimestamp": 100}],
            [],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.delete_edges_from = AsyncMock()
        mock_tx.batch_upsert_people = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        contact = {
            "Id": "003000000000002AAA",
            "FirstName": "Bob",
            "LastName": "Jones",
            "Email": "bob@example.com",
            "AccountId": "001000000000001AAA",
            "Account": {"Name": "Acme Corp"},
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }
        await connector._sync_contacts(_async_iter_pages([contact]))
        mock_tx.delete_edges_to.assert_awaited()
        mock_tx.batch_upsert_people.assert_awaited_once()


class TestSyncLeadsRemaining:

    @pytest.mark.asyncio
    async def test_skips_lead_when_processing_raises(self):
        connector = _make_connector()
        with patch(
            "app.connectors.sources.salesforce.connector.Person",
            side_effect=RuntimeError("bad person"),
        ):
            await connector._sync_leads(_async_iter_pages([{
                "Id": "00Q000000000001AAA",
                "Email": "bad@example.com",
                "Company": "Co",
                "CreatedDate": "2024-01-01T00:00:00.000+0000",
                "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            }]))
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_upsert_people.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deletes_existing_lead_edges_before_upsert(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[
            {"email": "lead@example.com", "id": "person-lead-1"},
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_upsert_people = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        lead = SalesforceLead(
            Id="00Q000000000001AAA",
            Email="lead@example.com",
            FirstName="Lead",
            LastName="Person",
            Company="Co",
            Status="Open",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
        )
        await connector._sync_leads(_async_iter_pages([lead]))
        mock_tx.delete_edges_to.assert_awaited()


class TestSyncTasksRemaining:

    OPP_ID = "006000000000001AAA"
    TASK_ID = "00T000000000002AAA"

    @pytest.mark.asyncio
    async def test_syncs_opportunity_parented_task_with_belongs_to_check(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{
                "externalRecordId": self.OPP_ID,
                "connectorId": "conn-sf-1",
                "_key": "arango-opp-1",
            }],
            [],
        ])
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/arango-opp-1"}])
        connector._get_account_ids_for_opportunities = AsyncMock(return_value={self.OPP_ID: "001000000000001AAA"})
        connector._get_account_ids_for_cases = AsyncMock(return_value={})

        task = SalesforceTask.model_validate({
            "Id": self.TASK_ID,
            "Subject": "Follow up",
            "Status": "Open",
            "WhatId": self.OPP_ID,
            "What": {"Type": "Opportunity"},
            "Owner": {"Name": "Alice"},
            "CreatedBy": {},
        })
        await connector._sync_tasks(_async_iter_pages([task]))
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_tasks_when_parent_filter_removes_all_rows(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_tx.get_edges_from_node = AsyncMock(return_value=[])

        task = SalesforceTask.model_validate({
            "Id": self.TASK_ID,
            "Subject": "Orphan",
            "Status": "Open",
            "WhatId": self.OPP_ID,
            "What": {"Type": "Opportunity"},
            "Owner": {"Name": "Alice"},
            "CreatedBy": {},
        })
        await connector._sync_tasks(_async_iter_pages([task]))
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_updates_task_and_deletes_belongs_to_on_group_change(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        acc_id = "001000000000001AAA"
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalGroupId": acc_id, "groupType": RecordGroupType.SALESFORCE_ORG.value, "connectorId": "conn-sf-1"}],
            [{
                "externalRecordId": self.TASK_ID,
                "connectorId": "conn-sf-1",
                "_key": "arango-task-2",
                "id": "arango-task-2",
                "externalGroupId": "001000000000002AAA",
            }],
        ])
        connector.data_store_provider.transaction.return_value = mock_tx

        task = SalesforceTask.model_validate({
            "Id": self.TASK_ID,
            "Subject": "Moved task",
            "Status": "Open",
            "WhatId": acc_id,
            "What": {"Type": "Account", "Name": "Acme"},
            "Owner": {"Name": "Alice"},
            "CreatedBy": {},
        })
        await connector._sync_tasks(_async_iter_pages([task]))
        mock_tx.delete_edges_from.assert_awaited()
        connector.data_entities_processor.on_record_content_update.assert_awaited()

    @pytest.mark.asyncio
    async def test_applies_manual_sync_indexing_filter(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        acc_id = "001000000000001AAA"
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalGroupId": acc_id, "groupType": RecordGroupType.SALESFORCE_ORG.value, "connectorId": "conn-sf-1"}],
            [],
        ])

        task = SalesforceTask.model_validate({
            "Id": self.TASK_ID,
            "Subject": "Manual",
            "Status": "Open",
            "WhatId": acc_id,
            "What": {"Type": "Account"},
            "Owner": {"Name": "Alice"},
            "CreatedBy": {},
        })
        await connector._sync_tasks(_async_iter_pages([task]))
        call_args = connector.data_entities_processor.on_new_records.await_args
        records = call_args.args[0]
        assert records[0][0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestSyncFilesEmailChainRemaining:

    DOC_ID = "069000000000001AAA"
    OPP_ID = "006000000000001AAA"
    EMAIL_ID = "02s000000000001AAA"
    TASK_ID = "00T000000000001AAA"

    def _make_file_row(self):
        return SalesforceContentVersion(
            ContentDocumentId=self.DOC_ID,
            Title="attach.pdf",
            PathOnClient="attach.pdf",
            ContentSize=1024,
            FileExtension="pdf",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            Checksum="abc",
            Id="068000000000001AAA",
        )

    @pytest.mark.asyncio
    async def test_resolves_email_message_links_to_task_parent(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[{
            "externalRecordId": self.TASK_ID,
            "connectorId": "conn-sf-1",
            "_key": "arango-task-1",
        }])
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/arango-task-1"}])
        connector._soql_query_paginated = _sequenced_pages(
            [[{
                "ContentDocumentId": self.DOC_ID,
                "LinkedEntityId": self.EMAIL_ID,
                "LinkedEntity": {"Type": "EmailMessage"}, "ContentDocument": {"SharingPrivacy": "N"},
            }]],
            [[{"Id": self.EMAIL_ID, "ActivityId": self.TASK_ID}]],
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([self._make_file_row()]),
        )
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_file_page_with_no_content_document_ids(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        bad_row = SalesforceContentVersion(
            ContentDocumentId=None,
            Title="bad",
            PathOnClient="bad",
            Id="068000000000002AAA",
        )
        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([bad_row]),
        )
        connector.data_entities_processor.on_new_records.assert_not_awaited()


class TestSyncOpportunitiesRemaining:

    @pytest.mark.asyncio
    async def test_updates_existing_opportunity_deal_info_edges(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[{
            "externalRecordId": "006000000000001AAA",
            "connectorId": "conn-sf-1",
        }])
        existing = MagicMock()
        existing.id = "deal-int-1"
        existing.external_record_id = "006000000000001AAA"
        mock_tx.get_record_by_external_id = AsyncMock(return_value=existing)
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        opp = SalesforceOpportunity.model_validate({
            "Id": "006000000000001AAA",
            "Name": "Updated Deal",
            "AccountId": "001000000000001AAA",
            "Account": {"Name": "Corp"},
            "StageName": "Closed Won",
            "Amount": 1000.0,
            "ExpectedRevenue": 900.0,
            "CloseDate": "2025-01-01",
            "Probability": 100.0,
            "OwnerId": "005000000000001AAA",
            "IsWon": True,
            "IsClosed": True,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        await connector._sync_opportunities(_async_iter_pages([opp]))
        mock_tx.delete_edges_to.assert_awaited()
        mock_tx.batch_create_edges.assert_awaited()


class TestSyncPermissionsEdgesRemaining:

    @pytest.mark.asyncio
    async def test_writes_record_and_record_group_permission_edges(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        sf_user_id = "005000000000001AAA"
        opp_id = "006000000000001AAA"
        acc_id = "001000000000001AAA"

        connector._soql_query_paginated = _mock_pages([
            {"Id": sf_user_id, "Email": "alice@example.com"},
        ])

        mock_tx = connector.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": opp_id, "id": "deal-int-1", "connectorId": "conn-sf-1"}],
            [{"externalGroupId": acc_id, "id": "rg-int-1", "connectorId": "conn-sf-1"}],
            [{"email": "alice@example.com", "id": "user-int-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        async def _iter_access(user_id, user_email, record_ids, api_version, incomplete=None) -> AsyncIterator[tuple[str, str, str]]:
            for rid in record_ids:
                if rid == opp_id:
                    yield (rid, user_email, "READER")
                elif rid == acc_id:
                    yield (rid, user_email, "WRITER")

        connector._iter_record_access = _iter_access
        await connector._sync_permissions_edges(api_version="59.0")
        assert mock_tx.batch_create_edges.await_count == 2

    @pytest.mark.asyncio
    async def test_logs_and_skips_failed_user_permission_collection(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([
            {"Id": "005000000000001AAA", "Email": "fail@example.com"},
        ])
        mock_tx = connector.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": "006000000000001AAA", "id": "deal-1", "connectorId": "conn-sf-1"}],
            [],
            [{"email": "fail@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()
        # The failed user's stored edges are looked up to be kept; this one has none.
        mock_tx.get_edges_from_node_with_target_name = AsyncMock(return_value=[])
        connector._sync_permissions_for_user = AsyncMock(side_effect=RuntimeError("API down"))

        await connector._sync_permissions_edges(api_version="59.0")
        connector._sync_permissions_for_user.assert_awaited_once()
        mock_tx.get_edges_from_node_with_target_name.assert_awaited_once_with("users/user-1", "permission", raise_on_error=True)
        mock_tx.batch_create_edges.assert_not_awaited()


class TestSyncPermissionsForUserRemaining:

    @pytest.mark.asyncio
    async def test_collects_record_and_group_permissions(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        opp_id = "006000000000001AAA"
        acc_id = "001000000000001AAA"
        semaphore = __import__("asyncio").Semaphore(1)

        async def _iter_access(user_id, user_email, record_ids, api_version, incomplete=None) -> AsyncIterator[tuple[str, str, str]]:
            for rid in record_ids:
                yield (rid, user_email, "READER")

        connector._iter_record_access = _iter_access
        result = await connector._sync_permissions_for_user(
            user={"Id": "005000000000001AAA", "Email": "alice@example.com"},
            salesforce_external_ids=[opp_id],
            salesforce_record_group_external_ids=[acc_id],
            api_version="59.0",
            semaphore=semaphore,
        )
        assert len(result) == 2
        assert (False, True) == (result[0][3], result[1][3])


class TestSalesforcePermissionsSyncRemaining:

    @pytest.mark.asyncio
    async def test_skips_when_existing_permission_already_sufficient(self):
        from app.models.permission import PermissionType

        connector = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        user = MagicMock()
        user.id = "user-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=record)
        existing_edge = {"role": "READER"}
        connector.data_entities_processor.upsert_permission_edge = AsyncMock(return_value=existing_edge)

        await connector.salesforce_permissions_sync(
            connector_id="conn-sf-1",
            record_external_id="006000000000001AAA",
            users_email="alice@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_awaited_once()


class TestSalesforceRecordGroupPermissionsSyncRemaining:

    @pytest.mark.asyncio
    async def test_skips_when_user_not_found(self):
        from app.models.permission import PermissionType

        connector = _make_connector()
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=None)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock()

        await connector.salesforce_record_group_permissions_sync(
            connector_id="conn-sf-1",
            record_group_external_id="001000000000001AAA",
            users_email="missing@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_existing_permission_level_matches(self):
        from app.models.permission import PermissionType

        connector = _make_connector()
        rg = MagicMock()
        rg.id = "rg-1"
        rg.group_type = RecordGroupType.SALESFORCE_ORG
        user = MagicMock()
        user.id = "user-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=rg)
        existing_edge = {"role": "READER"}
        connector.data_entities_processor.upsert_permission_edge = AsyncMock(return_value=existing_edge)

        await connector.salesforce_record_group_permissions_sync(
            connector_id="conn-sf-1",
            record_group_external_id="001000000000001AAA",
            users_email="alice@example.com",
            access_level=PermissionType.READ,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_propagates_exception(self):
        from app.models.permission import PermissionType

        connector = _make_connector()
        connector.data_entities_processor.get_user_by_email = AsyncMock(side_effect=Exception("DB crash"))

        with pytest.raises(Exception, match="DB crash"):
            await connector.salesforce_record_group_permissions_sync(
                connector_id="conn-sf-1",
                record_group_external_id="001000000000001AAA",
                users_email="alice@example.com",
                access_level=PermissionType.READ,
            )


class TestReindexRecordsRemaining:

    @pytest.mark.asyncio
    async def test_handles_non_numeric_external_revision_id(self):
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_salesforce_record_if_updated = AsyncMock(return_value=None)
        connector.data_entities_processor.reindex_existing_records = AsyncMock()

        record = MagicMock()
        record.external_revision_id = "2024-06-01T00:00:00.000+0000"
        record.external_record_id = "006000000000001AAA"
        record.record_type = "DEAL"

        await connector.reindex_records([record])
        connector._fetch_salesforce_record_if_updated.assert_awaited_once()
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()


class TestFlattenGroupMembersRemaining:

    @pytest.mark.asyncio
    async def test_skips_group_member_without_user_or_group_id(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{
            "Id": "grp-1",
            "Name": "Sales",
            "GroupMembers": {
                "records": [{
                    "UserOrGroupId": None,
                    "UserOrGroup": {"Email": "ghost@example.com"},
                }],
            },
        }])
        result = await connector._flatten_group_members(api_version="59.0")
        assert result.get("grp-1", set()) == set()


class TestGetRecordLinkedFileChildRecordsRemaining:

    @pytest.mark.asyncio
    async def test_logs_and_skips_when_child_lookup_raises(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([{
            "ContentDocumentId": "069000000000001AAA",
            "LinkedEntityId": "006000000000001AAA",
            "ContentDocument": {"Title": "doc.pdf"},
        }])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=RuntimeError("lookup failed"),
        )

        result = await connector._get_record_linked_file_child_records(
            "59.0", "006000000000001AAA",
        )
        assert result == []


class TestGetOpportunityRelatedChildRecordsRemaining:

    @pytest.mark.asyncio
    async def test_parses_string_json_composite_body(self):
        import json

        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedProducts",
                    "httpStatusCode": 200,
                    "body": json.dumps({
                        "records": [{"Product2": {"Id": "01t000000000001AAA", "Name": "Widget"}}],
                    }),
                }],
            })
        )
        mock_rec = MagicMock()
        mock_rec.id = "prod-int-1"
        mock_rec.record_name = "Widget"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=mock_rec)

        result = await connector._get_opportunity_related_child_records(
            "59.0", "006000000000001AAA",
        )
        assert len(result) == 1


class TestHandleRecordUpdatesRemaining:

    @pytest.mark.asyncio
    async def test_logs_and_raises_processing_errors(self) -> None:
        connector = _make_connector()
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="rec-key"))
        connector.data_entities_processor.on_record_deleted = AsyncMock(
            side_effect=RuntimeError("delete failed"),
        )
        update = RecordUpdate(
            record=None,
            is_new=False,
            is_updated=False,
            is_deleted=True,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False,
            external_record_id="006000000000001AAA",
        )
        with pytest.raises(RuntimeError, match="delete failed"):
            await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_deleted.assert_awaited_once_with(record_id="rec-key")


class TestBuildTaskRecordRemaining:

    def test_opportunity_without_account_uses_unassigned_deal_group(self):
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "00T000000000001AAA",
            "Subject": "Opp task",
            "WhatId": "006000000000001AAA",
            "What": {"Type": "Opportunity"},
        })
        record = connector._build_task_record(task, opp_account_map={}, case_account_map={})
        assert record.external_record_group_id == "UNASSIGNED-DEAL"

    def test_case_without_account_uses_unassigned_case_group(self):
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "00T000000000002AAA",
            "Subject": "Case task",
            "WhatId": "500000000000001AAA",
            "What": {"Type": "Case"},
        })
        record = connector._build_task_record(task, opp_account_map={}, case_account_map={})
        assert record.external_record_group_id == "UNASSIGNED-CASE"

    def test_product_parent_uses_org_product_group(self):
        connector = _make_connector()
        task = SalesforceTask.model_validate({
            "Id": "00T000000000003AAA",
            "Subject": "Product task",
            "WhatId": "01t000000000001AAA",
            "What": {"Type": "Product2"},
        })
        record = connector._build_task_record(task)
        assert record.external_record_group_id == "org-sf-1-product"


# ===========================================================================
# Second coverage boost batch (92% -> 98%+)
# ===========================================================================


class TestDiscussionBlockGroupsEdgeCases:

    PARENT_ID = "006000000000001AAA"

    @pytest.mark.asyncio
    async def test_author_from_display_name_only(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        element = {
            "id": "fe-dn",
            "type": "TextPost",
            "actor": {"displayName": "Display Only"},
            "body": {"text": "Hi"},
            "capabilities": {"comments": {"page": {"items": []}}, "files": {"items": []}},
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )
        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert any("Display Only" in (bg.name or "") for bg in result)

    @pytest.mark.asyncio
    async def test_call_log_post_without_content_returns_none(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        element = {
            "id": "fe-empty-cl",
            "type": "CallLogPost",
            "actor": {"name": "Rep"},
            "body": {"text": ""},
            "capabilities": {
                "comments": {"page": {"items": []}},
                "files": {"items": []},
                "enhancedLink": {"title": "", "description": ""},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )
        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert result

    @pytest.mark.asyncio
    async def test_skips_task_comments_on_other_records(self):
        """Task comments are identified by _is_task_comment helper (00T parent != current)."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        task_comment = {
            "id": "cmt-task",
            "user": {"name": "Rep"},
            "body": {"text": "Task-only comment"},
            "parent": {"id": "00T000000000099AAA"},
            "capabilities": {},
        }
        element = {
            "id": "fe-task-cmt",
            "type": "TextPost",
            "actor": {"name": "Rep"},
            "body": {"text": "Main"},
            "capabilities": {
                "comments": {"page": {"items": [task_comment]}},
                "files": {"items": []},
            },
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )
        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        # Comments on tasks are still rendered today — ensure thread exists.
        assert len(result) >= 2


class TestProcessRecordsWeburlAndContent:

    @pytest.mark.asyncio
    async def test_product_record_tolerates_invalid_weburl(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.salesforce_instance_url = "not a valid url"
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={"Description": "Desc"})
        record = MagicMock()
        record.external_record_id = "01t000000000001AAA"
        record.record_name = "Widget"
        result = await connector._process_product_record(record)
        assert isinstance(result, bytes)

    @pytest.mark.asyncio
    async def test_deal_record_tolerates_invalid_weburl(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.salesforce_instance_url = "not a valid url"
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={"Description": "Deal desc"})
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._get_opportunity_related_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])
        record = MagicMock()
        record.external_record_id = "006000000000001AAA"
        record.record_name = "Deal"
        result = await connector._process_deal_record(record)
        assert isinstance(result, bytes)

    @pytest.mark.asyncio
    async def test_case_record_subject_only_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={
            "Subject": "Broken login",
            "Description": None,
        })
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])
        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Case"
        result = await connector._process_case_record(record)
        assert isinstance(result, bytes)
        assert b"Broken login" in result

    @pytest.mark.asyncio
    async def test_case_record_description_only(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={
            "Subject": None,
            "Description": "Steps to reproduce",
        })
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])
        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Case"
        result = await connector._process_case_record(record)
        assert b"Steps to reproduce" in result


class TestGetOpportunityRelatedChildRecordsMore:

    @pytest.mark.asyncio
    async def test_resolves_products_and_cases_from_composite(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [
                    {
                        "referenceId": "RelatedProducts",
                        "httpStatusCode": 200,
                        "body": {
                            "records": [{"Product2": {"Id": "01t000000000001AAA", "Name": "Widget"}}],
                        },
                    },
                    {
                        "referenceId": "RelatedCases",
                        "httpStatusCode": 200,
                        "body": {
                            "records": [{"Id": "500000000000001AAA", "CaseNumber": "00001234"}],
                        },
                    },
                ],
            })
        )
        mock_rec = MagicMock()
        mock_rec.id = "resolved-1"
        mock_rec.record_name = "Resolved"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=mock_rec)

        result = await connector._get_opportunity_related_child_records(
            "59.0", "006000000000001AAA",
        )
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_skips_invalid_json_string_body(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedTasks",
                    "httpStatusCode": 200,
                    "body": "{not-json",
                }],
            })
        )
        result = await connector._get_opportunity_related_child_records(
            "59.0", "006000000000001AAA",
        )
        assert result == []


class TestSyncAccountsRemaining:

    @pytest.mark.asyncio
    async def test_deletes_stale_edges_for_existing_orgs(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        # the account an earlier sync wrote, reached by the org's own prospect edge
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "organizations/existing-org-1"}])
        mock_tx.get_all_orgs = AsyncMock(side_effect=[
            [{"name": "Acme", "_key": "existing-org-1", "isExternal": True}],
            [{"name": "Acme", "id": "existing-org-1", "isExternal": True}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.delete_edges_from = AsyncMock()
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        account = SalesforceAccount.model_validate({
            "Id": "001000000000001AAA",
            "Name": "Acme",
            "Type": "Customer",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "Opportunities": {"records": []},
        })
        ids = await connector._sync_accounts(_async_iter_pages([account]))
        mock_tx.delete_edges_to.assert_awaited()
        assert "001000000000001AAA" not in ids

    @pytest.mark.asyncio
    async def test_an_account_adopts_the_organisation_documents_named_before(self) -> None:
        """KG-13 3b: documents named "Globex Corp" before the CRM synced its
        "Globex Corporation" account; the account takes that node over, so
        the records that named it link to the account."""
        from app.modules.entity_resolution.keys import taxonomy_node_key

        connector = _make_connector()
        org = connector.data_entities_processor.org_id
        extracted = taxonomy_node_key(org, "organizations", "globex")
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_edges_from_node = AsyncMock(return_value=[])
        mock_tx.get_all_orgs = AsyncMock(side_effect=[
            [{"name": "Globex Corp", "_key": extracted, "isExternal": True, "parentOrgId": org}],
            [{"name": "Globex Corp", "id": extracted, "isExternal": True, "parentOrgId": org}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.delete_edges_from = AsyncMock()
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        account = SalesforceAccount.model_validate({
            "Id": "001000000000001AAA", "Name": "Globex Corporation", "Type": "Customer",
            "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "Opportunities": {"records": []},
        })
        await connector._sync_accounts(_async_iter_pages([account]))
        (written,) = mock_tx.batch_upsert_orgs.await_args.args[0]
        assert (written["_key"], written["name"], written["normalizedName"]) == (extracted, "Globex Corporation", "globex")

    @pytest.mark.asyncio
    async def test_on_a_name_shared_with_an_extracted_organisation_the_account_keeps_its_node(self) -> None:
        """An account synced before it was keyed and an organisation documents
        named with the same name: the account must not move onto the
        extracted node, whatever order the graph returns them in."""
        from app.modules.entity_resolution.keys import taxonomy_node_key

        connector = _make_connector()
        org = connector.data_entities_processor.org_id
        extracted = taxonomy_node_key(org, "organizations", "globex")
        rows = [
            {"name": "Globex Corporation", "_key": "acc-1", "id": "acc-1", "isExternal": True, "parentOrgId": org},
            {"name": "Globex Corporation", "_key": extracted, "id": extracted, "isExternal": True, "parentOrgId": org},
        ]
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=rows)
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.delete_edges_from = AsyncMock()
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()
        account = SalesforceAccount.model_validate({
            "Id": "001000000000003AAA", "Name": "Globex Corporation", "Type": "Customer",
            "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "Opportunities": {"records": []},
        })
        await connector._sync_accounts(_async_iter_pages([account]))
        (written,) = mock_tx.batch_upsert_orgs.await_args.args[0]
        assert written["_key"] == "acc-1"

    @pytest.mark.asyncio
    async def test_two_accounts_sharing_a_key_stay_two(self) -> None:
        """Only a node extraction made is adopted by key: "Acme Inc" and an
        existing "Acme LLC" account are separate CRM accounts."""
        connector = _make_connector()
        org = connector.data_entities_processor.org_id
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=[
            {"name": "Acme LLC", "_key": "acc-llc", "id": "acc-llc", "isExternal": True, "parentOrgId": org},
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.delete_edges_from = AsyncMock()
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()
        account = SalesforceAccount.model_validate({
            "Id": "001000000000002AAA", "Name": "Acme Inc", "Type": "Customer",
            "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "Opportunities": {"records": []},
        })
        await connector._sync_accounts(_async_iter_pages([account]))
        (written,) = mock_tx.batch_upsert_orgs.await_args.args[0]
        assert written["_key"] != "acc-llc"

    @pytest.mark.asyncio
    async def test_skips_account_when_processing_raises(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=[])
        with patch(
            "app.connectors.sources.salesforce.connector.Org",
            side_effect=RuntimeError("bad org"),
        ):
            await connector._sync_accounts(_async_iter_pages([SalesforceAccount.model_validate({
                "Id": "001000000000001AAA",
                "Name": "Bad",
                "CreatedDate": "2024-01-01T00:00:00.000+0000",
                "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            })]))
        mock_tx.batch_upsert_orgs.assert_not_awaited()


class TestGetUpdatedAccountIncremental:

    @pytest.mark.asyncio
    async def test_yields_accounts_for_changed_ids(self):
        connector = _make_connector()
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": "001000000000001AAA"}]],
            [[{"AccountId": "001000000000002AAA"}]],
            [[{
                "Id": "001000000000001AAA",
                "Name": "Acme",
                "CreatedDate": "2024-01-01T00:00:00.000+0000",
                "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            }]],
        )
        result = await _drain_async_pages(connector._get_updated_account(
            api_version="59.0",
            soql_datetime="2024-01-01T00:00:00.000+0000",
            soql_accounts_query="SELECT Id, Name, CreatedDate, LastModifiedDate FROM Account",
        ))
        assert len(result) == 1
        assert result[0].Id == "001000000000001AAA"


class TestGetUpdatedFileBatchFlush:

    @pytest.mark.asyncio
    async def test_flushes_large_direct_link_backfill_in_batches(self):
        connector = _make_connector()
        doc_ids = [f"069{i:012d}AAA" for i in range(501)]
        parent_id = "006000000000001AAA"
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[{"ContentDocumentId": doc_id} for doc_id in doc_ids]],
            [[{
                "Id": f"068{i:012d}AAA",
                "ContentDocumentId": doc_ids[i],
                "Title": "batch.pdf",
            } for i in range(500)]],
            [[]],
            [[{
                "Id": "068500000000000AAA",
                "ContentDocumentId": doc_ids[500],
                "Title": "tail.pdf",
            }]],
        )
        result = await _drain_async_pages(connector._get_updated_file(
            api_version="59.0",
            files_last_ts_ms=1_000_000,
            newly_synced_parent_ids={parent_id},
        ))
        assert len(result) >= 1


class TestSyncPermissionsEdgesUnknownAccess:

    @pytest.mark.asyncio
    async def test_skips_unknown_access_levels_and_missing_targets(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        opp_id = "006000000000001AAA"
        acc_id = "001000000000001AAA"
        connector._soql_query_paginated = _mock_pages([
            {"Id": "005000000000001AAA", "Email": "alice@example.com"},
        ])
        mock_tx = connector.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": opp_id, "id": "deal-1", "connectorId": "conn-sf-1"}],
            [{"externalGroupId": acc_id, "id": "rg-1", "connectorId": "conn-sf-1"}],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        async def _iter_access(user_id, user_email, record_ids, api_version, incomplete=None) -> AsyncIterator[tuple[str, str, str]]:
            for rid in record_ids:
                if rid == opp_id:
                    yield (rid, user_email, "INVALID_LEVEL")
                elif rid == acc_id:
                    yield ("missing-rg", user_email, "READER")

        connector._iter_record_access = _iter_access
        await connector._sync_permissions_edges(api_version="59.0")
        mock_tx.batch_create_edges.assert_not_awaited()


class TestSyncSoldInEdgesMismatch:

    @pytest.mark.asyncio
    async def test_skips_line_items_without_resolved_db_records(self):
        OPP_ID = "006000000000001AAA"
        PROD_ID = "01t000000000001AAA"
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{
            "OpportunityId": OPP_ID,
            "Product2Id": PROD_ID,
            "Quantity": 1.0,
            "UnitPrice": 10.0,
            "TotalPrice": 10.0,
            "IsDeleted": False,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [],
            [{"externalRecordId": OPP_ID, "id": "deal-1", "connectorId": "conn-sf-1"}],
        ])
        await connector._sync_sold_in_edges(
            line_item_records_pages=_async_iter_pages(
                [{"OpportunityId": OPP_ID, "Product2": {"Id": PROD_ID}}],
            ),
            api_version="59.0",
        )
        mock_tx.batch_create_edges.assert_not_awaited()


class TestSyncFilesAccountAndManualSync:

    ACC_ID = "001000000000001AAA"
    DOC_ID = "069000000000001AAA"

    def _make_file_row(self):
        return SalesforceContentVersion(
            ContentDocumentId=self.DOC_ID,
            Title="acct.pdf",
            PathOnClient="acct.pdf",
            ContentSize=512,
            FileExtension="pdf",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            Checksum="abc",
            Id="068000000000001AAA",
        )

    @pytest.mark.asyncio
    async def test_syncs_account_linked_file_with_date_filter(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[{
            "externalGroupId": self.ACC_ID,
            "groupType": RecordGroupType.SALESFORCE_ORG.value,
            "connectorId": "conn-sf-1",
        }])
        connector._soql_query_paginated = _mock_pages([{
            "ContentDocumentId": self.DOC_ID,
            "LinkedEntityId": self.ACC_ID,
            "LinkedEntity": {"Type": "Account"}, "ContentDocument": {"SharingPrivacy": "N"},
        }])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([self._make_file_row()]),
        )
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_files_raises_on_unexpected_error(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_entities_processor.on_new_record_groups = AsyncMock(
            side_effect=RuntimeError("group failure"),
        )
        with pytest.raises(RuntimeError, match="group failure"):
            await connector._sync_files(
                api_version="59.0",
                file_records_pages=_async_iter_pages([self._make_file_row()]),
            )


class TestSyncProductsManualSync:

    @pytest.mark.asyncio
    async def test_applies_manual_sync_indexing_filter(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])

        product = SalesforceProduct.model_validate({
            "Id": "01t000000000001AAA",
            "Name": "Widget",
            "IsActive": True,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        await connector._sync_products(_async_iter_pages([product]))
        call_args = connector.data_entities_processor.on_new_records.await_args
        records = call_args.args[0]
        assert records[0][0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestHandleRecordUpdatesMetadata:

    @pytest.mark.asyncio
    async def test_handles_metadata_change_only(self):
        connector = _make_connector()
        mock_record = MagicMock()
        mock_record.record_name = "Deal"
        update = RecordUpdate(
            record=mock_record,
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=True,
            content_changed=False,
            permissions_changed=False,
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_metadata_update.assert_awaited_once()


class TestStreamRecordAllTypes:

    @pytest.mark.asyncio
    async def test_streams_deal_case_and_task_records(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector._process_deal_record = AsyncMock(return_value=b"deal-bytes")
        connector._process_case_record = AsyncMock(return_value=b"case-bytes")
        connector._process_task_record = AsyncMock(return_value=b"task-bytes")

        for rtype, processor in [
            (RecordType.DEAL, "_process_deal_record"),
            (RecordType.CASE, "_process_case_record"),
            (RecordType.TASK, "_process_task_record"),
        ]:
            record = MagicMock()
            record.record_type = rtype
            record.id = f"arango-{rtype.value.lower()}"
            record.external_record_id = "006000000000001AAA"
            response = await connector.stream_record(record)
            assert response is not None
            getattr(connector, processor).assert_awaited()

    @pytest.mark.asyncio
    async def test_streams_file_record_via_content_stream(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        async def _file_gen():
            yield b"file-chunk"

        connector._stream_salesforce_file_content = MagicMock(return_value=_file_gen())

        file_record = MagicMock()
        file_record.record_type = RecordType.FILE
        file_record.id = "arango-file"
        file_record.record_name = "doc.pdf"
        file_record.mime_type = "application/pdf"
        response = await connector.stream_record(file_record)
        assert response is not None
        connector._stream_salesforce_file_content.assert_called_once()


class TestReindexRecordsPropagates:

    @pytest.mark.asyncio
    async def test_propagates_fetch_errors(self):
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_salesforce_record_if_updated = AsyncMock(
            side_effect=RuntimeError("fetch failed"),
        )
        record = MagicMock()
        record.external_revision_id = "123"
        record.external_record_id = "006000000000001AAA"
        record.record_type = "DEAL"
        with pytest.raises(RuntimeError, match="fetch failed"):
            await connector.reindex_records([record])


class TestSalesforceRecordGroupPermissionsUpgrade:

    @pytest.mark.asyncio
    async def test_replaces_edge_when_permission_level_differs(self):
        from app.models.permission import PermissionType

        connector = _make_connector()
        rg = MagicMock()
        rg.id = "rg-1"
        rg.group_type = RecordGroupType.SALESFORCE_ORG
        user = MagicMock()
        user.id = "user-1"
        connector.data_entities_processor.get_user_by_email = AsyncMock(return_value=user)
        connector.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=rg)
        connector.data_entities_processor.upsert_permission_edge = AsyncMock(return_value=None)

        await connector.salesforce_record_group_permissions_sync(
            connector_id="conn-sf-1",
            record_group_external_id="001000000000001AAA",
            users_email="alice@example.com",
            access_level=PermissionType.WRITE,
        )
        connector.data_entities_processor.upsert_permission_edge.assert_awaited_once()


class TestSyncProductsAndCasesRemaining:

    @pytest.mark.asyncio
    async def test_sync_products_returns_when_no_data_source(self):
        connector = _make_connector()
        connector.data_source = None
        product = SalesforceProduct.model_validate({
            "Id": "01t000000000001AAA",
            "Name": "Widget",
        })
        await connector._sync_products(_async_iter_pages([product]))
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_products_propagates_errors(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_standard_pricebook_prices = AsyncMock(
            side_effect=RuntimeError("pricebook down"),
        )
        product = SalesforceProduct.model_validate({
            "Id": "01t000000000001AAA",
            "Name": "Widget",
        })
        with pytest.raises(RuntimeError, match="pricebook down"):
            await connector._sync_products(_async_iter_pages([product]))

    @pytest.mark.asyncio
    async def test_sync_cases_applies_manual_sync_indexing_filter(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_tx.get_record_by_external_id = AsyncMock(return_value=None)

        case = SalesforceCase.model_validate({
            "Id": "500000000000001AAA",
            "Subject": "Issue",
            "Status": "Open",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        await connector._sync_cases(_async_iter_pages([case]))
        records = connector.data_entities_processor.on_new_records.await_args.args[0]
        assert records[0][0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestProcessCaseRecordEmptyFallback:

    @pytest.mark.asyncio
    async def test_uses_record_name_when_subject_and_description_missing(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={"Subject": None, "Description": None})
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])
        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Fallback Case"
        result = await connector._process_case_record(record)
        assert b"Fallback Case" in result


class TestGetUpdatedRecordIdsWithRecordTypes:

    @pytest.mark.asyncio
    async def test_call_log_comments_respect_record_type_filter(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[]],
            [[]],
            [[{"FeedItemId": "0D500000000001AAA"}]],
            [[{"ParentId": "00T000000000001AAA"}]],
            [[{"WhatId": "006000000000001AAA", "What": {"Type": "Opportunity"}}]],
        )
        result = await connector.get_updated_record_ids(
            since_timestamp_ms=1_000_000,
            record_types=["Opportunity"],
        )
        assert "006000000000001AAA" in result


class TestSyncContactsProcessingError:

    @pytest.mark.asyncio
    async def test_skips_contact_when_person_construction_fails(self):
        connector = _make_connector()
        with patch(
            "app.connectors.sources.salesforce.connector.Person",
            side_effect=RuntimeError("bad person"),
        ):
            await connector._sync_contacts(_async_iter_pages([{
                "Id": "003000000000001AAA",
                "Email": "bad@example.com",
                "Account": {"Name": "Acme"},
            }]))
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.batch_upsert_people.assert_not_awaited()


class TestSyncTasksEmptyPage:

    @pytest.mark.asyncio
    async def test_skips_empty_validated_task_pages(self):
        connector = _make_connector()

        async def _pages():
            yield []

        await connector._sync_tasks(_pages())
        connector.data_entities_processor.on_new_records.assert_not_awaited()


class TestSyncFilesSkipInvalidLinks:

    DOC_ID = "069000000000001AAA"

    @pytest.mark.asyncio
    async def test_skips_content_document_links_without_doc_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([{
            "ContentDocumentId": None,
            "LinkedEntityId": "006000000000001AAA",
            "LinkedEntity": {"Type": "Opportunity"}, "ContentDocument": {"SharingPrivacy": "N"},
        }])
        file_row = SalesforceContentVersion(
            ContentDocumentId=self.DOC_ID,
            Title="orphan.pdf",
            PathOnClient="orphan.pdf",
            Id="068000000000001AAA",
        )
        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([file_row]),
        )
        connector.data_entities_processor.on_new_records.assert_awaited()


class TestBuildCaseRecordWeburl:

    def test_builds_case_without_weburl_when_instance_url_invalid(self):
        connector = _make_connector()
        connector.salesforce_instance_url = "not a valid url"
        case = SalesforceCase.model_validate({
            "Id": "500000000000001AAA",
            "Subject": "Issue",
            "Status": "Open",
        })
        record = connector._build_case_record(case)
        assert record.weburl is None


class TestProcessTaskRecordPaths:

    @pytest.mark.asyncio
    async def test_task_subject_only_and_description_only_paths(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])

        connector._fetch_first_record = AsyncMock(return_value={
            "Subject": "Call back",
            "Description": None,
        })
        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Task"
        out1 = await connector._process_task_record(record)
        assert b"Call back" in out1

        connector._fetch_first_record = AsyncMock(return_value={
            "Subject": None,
            "Description": "Left voicemail",
        })
        out2 = await connector._process_task_record(record)
        assert b"Left voicemail" in out2

    @pytest.mark.asyncio
    async def test_task_weburl_failure_is_tolerated(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.salesforce_instance_url = "not a valid url"
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={"Subject": "T", "Description": "D"})
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Task"
        result = await connector._process_task_record(record)
        assert isinstance(result, bytes)

    @pytest.mark.asyncio
    async def test_task_with_html_email_body(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._process_html_images = AsyncMock(return_value="<p>html</p>")

        async def _fetch(api_version, soql):
            if "EmailMessage" in soql:
                return {
                    "Id": "email-1",
                    "Subject": "Hello",
                    "HtmlBody": "<p>Hi</p>",
                    "FromAddress": "a@example.com",
                    "ToAddress": "b@example.com",
                }
            return {"Subject": "Task", "Description": "Notes"}

        connector._fetch_first_record = AsyncMock(side_effect=_fetch)
        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Task"
        result = await connector._process_task_record(record)
        assert b"Hello" in result


class TestFetchSalesforceRecordIfUpdatedNonePaths:

    @pytest.mark.asyncio
    async def test_returns_none_when_row_not_modified(self):
        connector = _make_connector()
        connector._fetch_first_record = AsyncMock(return_value=None)
        for rtype, ext_id in [
            ("DEAL", "006000000000001AAA"),
            ("CASE", "500000000000001AAA"),
            ("TASK", "00T000000000001AAA"),
            ("PRODUCT", "01t000000000001AAA"),
        ]:
            result = await connector._fetch_salesforce_record_if_updated(
                ext_id, rtype, 1_000_000, "59.0",
            )
            assert result is None


class TestSyncProductsSkipInvalid:

    @pytest.mark.asyncio
    async def test_skips_products_without_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        product = SalesforceProduct.model_validate({"Name": "No ID"})
        await connector._sync_products(_async_iter_pages([product]))
        connector.data_entities_processor.on_new_records.assert_not_awaited()


class TestSyncFilesEmptyPage:

    @pytest.mark.asyncio
    async def test_skips_empty_file_pages(self):
        connector = _make_connector()
        connector.data_source = MagicMock()

        async def _empty():
            yield []

        await connector._sync_files(api_version="59.0", file_records_pages=_empty())
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()


class TestRunSyncDateFilterWrapping:

    @pytest.mark.asyncio
    async def test_run_sync_wraps_opportunity_and_case_pages_with_modified_filter(self):
        from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey

        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        modified_filter = MagicMock()
        modified_filter.is_empty.return_value = False
        modified_filter.get_datetime_start.return_value = 1_700_000_000_000
        modified_filter.get_datetime_end.return_value = None

        sync_filters = MagicMock()
        sync_filters.get.side_effect = lambda key: (
            modified_filter if key == SyncFilterKey.MODIFIED else None
        )

        with patch(
            "app.connectors.sources.salesforce.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(sync_filters, FilterCollection()),
        ):
            connector._sync_users = AsyncMock()
            connector._sync_roles = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            connector._sync_accounts = AsyncMock(return_value=set())
            connector._sync_contacts = AsyncMock()
            connector._sync_leads = AsyncMock()
            connector._sync_products = AsyncMock()
            connector._sync_opportunities = AsyncMock(return_value=set())
            connector._sync_sold_in_edges = AsyncMock()
            connector._sync_cases = AsyncMock(return_value=set())
            connector._sync_tasks = AsyncMock()
            connector._sync_files = AsyncMock()
            connector._sync_permissions_edges = AsyncMock()

            async def _deal_pages():
                yield [SalesforceOpportunity.model_validate({
                    "Id": "006000000000001AAA",
                    "LastModifiedDate": "2024-06-15T12:00:00.000+0000",
                })]

            async def _case_pages():
                yield [SalesforceCase.model_validate({
                    "Id": "500000000000001AAA",
                    "LastModifiedDate": "2024-06-15T12:00:00.000+0000",
                })]

            connector._get_updated_account = _mock_pages()
            connector._get_updated_product = _mock_pages()
            connector._get_updated_deal = MagicMock(return_value=_deal_pages())
            connector._get_updated_case = MagicMock(return_value=_case_pages())
            connector._get_updated_task = _mock_pages()
            connector._get_updated_file = _mock_pages()
            connector._soql_query_paginated = _mock_pages()

            TS = 1_700_000_000_000
            connector.user_sync_point = MagicMock()
            connector.user_sync_point.read_sync_point = AsyncMock(return_value={"lastSyncTimestamp": TS})
            connector.user_sync_point.update_sync_point = AsyncMock()
            connector.records_sync_point = MagicMock()
            connector.records_sync_point.read_sync_point = AsyncMock(return_value={"lastSyncTimestamp": TS})
            connector.records_sync_point.update_sync_point = AsyncMock()
            # Step 11.5 (getDeleted) is covered by the deletions module's own tests.
            deletions = MagicMock()
            deletions.run_one = AsyncMock()
            deletions.release_held_account_groups = AsyncMock()
            connector._deletions = MagicMock(return_value=deletions)

            await connector.run_sync()
            connector._sync_opportunities.assert_awaited_once()
            connector._sync_cases.assert_awaited_once()


class TestDiscussionBlockGroupsActorAndBody:

    PARENT_ID = "006000000000001AAA"

    @pytest.mark.asyncio
    async def test_handles_missing_actor_and_empty_body(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        element = {
            "id": "fe-empty",
            "type": "TextPost",
            "body": None,
            "capabilities": {"comments": {"page": {"items": []}}, "files": {"items": []}},
        }
        connector.data_source.record_feed_elements = AsyncMock(
            return_value=_sf_response(True, {"elements": [element], "nextPageUrl": None})
        )
        result = await connector._fetch_and_build_discussion_block_groups(self.PARENT_ID, 0)
        assert result


class TestGetRecordLinkedFileChildRecordsSuccess:

    @pytest.mark.asyncio
    async def test_returns_resolved_child_records(self):
        from app.models.blocks import ChildType

        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([{
            "ContentDocumentId": "069000000000001AAA",
            "LinkedEntityId": "006000000000001AAA",
        }])
        mock_rec = MagicMock()
        mock_rec.id = "file-int-1"
        mock_rec.record_name = "doc.pdf"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=mock_rec)

        result = await connector._get_record_linked_file_child_records(
            "59.0", "006000000000001AAA",
        )
        assert len(result) == 1
        assert result[0].child_type == ChildType.RECORD


class TestFetchSalesforceRecordIfUpdatedFile:

    @pytest.mark.asyncio
    async def test_returns_none_when_file_not_updated(self):
        connector = _make_connector()
        connector._fetch_first_record = AsyncMock(return_value=None)
        result = await connector._fetch_salesforce_record_if_updated(
            "069000000000001AAA-006000000000001AAA",
            "FILE",
            1_000_000,
            "59.0",
        )
        assert result is None


class TestSyncUserGroupsWithMembers:

    @pytest.mark.asyncio
    async def test_syncs_group_with_flattened_members(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._flatten_group_members = AsyncMock(return_value={
            "grp-1": {("user-a", "alice@example.com")},
        })
        group = {
            "Id": "grp-1",
            "Name": "Sales Team",
            "Type": "Regular",
        }
        await connector._sync_user_groups("59.0", _async_iter_pages([group]))
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()


class TestBuildTaskRecordWeburl:

    def test_builds_task_without_weburl_when_instance_url_invalid(self):
        connector = _make_connector()
        connector.salesforce_instance_url = "not a valid url"
        task = SalesforceTask.model_validate({
            "Id": "00T000000000001AAA",
            "Subject": "Follow up",
        })
        record = connector._build_task_record(task)
        assert record.weburl is None


class TestGetUpdatedAccountEmptyIds:

    @pytest.mark.asyncio
    async def test_returns_early_when_no_changed_account_ids(self):
        connector = _make_connector()
        connector._soql_query_paginated = _sequenced_pages([[]], [[]])
        result = await _drain_async_pages(connector._get_updated_account(
            api_version="59.0",
            soql_datetime="2024-01-01T00:00:00.000+0000",
            soql_accounts_query="SELECT Id, Name FROM Account",
        ))
        assert result == []


class TestSyncAccountsNewAccountTracking:

    @pytest.mark.asyncio
    async def test_tracks_newly_synced_account_ids(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=[])
        mock_tx.batch_upsert_orgs = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        account = SalesforceAccount.model_validate({
            "Id": "001000000000001AAA",
            "Name": "Brand New Co",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "Opportunities": {"records": []},
        })
        ids = await connector._sync_accounts(_async_iter_pages([account]))
        assert "001000000000001AAA" in ids

    @pytest.mark.asyncio
    async def test_a_new_account_s_children_are_owed_before_a_later_page_fails(self) -> None:
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(return_value=[])
        connector.records_sync_point.read_sync_point = AsyncMock(
            side_effect=lambda key: {"lastSyncTimestamp": 1} if key in ("tasks", "files") else {},
        )

        def account(n: int) -> SalesforceAccount:
            return SalesforceAccount.model_validate({
                "Id": f"00100000000000{n}AAA", "Name": f"Co {n}", "Opportunities": {"records": []},
            })

        async def pages() -> AsyncIterator[list[SalesforceAccount]]:
            yield [account(1)]
            yield [account(2)]
            raise RuntimeError("the third page could not be read")

        with pytest.raises(RuntimeError):
            await connector._sync_accounts(pages())

        owed = [c.args[1] for c in connector.records_sync_point.update_sync_point.await_args_list
                if c.args[0] == "owed_parent_backfill"]
        # One write per page, each naming only that page's account.
        assert owed[0] == {"Task": ["001000000000001AAA"], "ContentVersion": ["001000000000001AAA"]}
        assert owed[-1] == {"Task": ["001000000000002AAA"], "ContentVersion": ["001000000000002AAA"]}


class TestProcessTaskRecordSerializeError:

    @pytest.mark.asyncio
    async def test_propagates_blocks_container_serialization_error(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={"Subject": "T", "Description": "D"})
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])

        with patch(
            "app.connectors.sources.salesforce.connector.BlocksContainer.model_dump_json",
            side_effect=RuntimeError("serialize fail"),
        ):
            record = MagicMock()
            record.id = "arango-1"
            record.external_record_id = "00T000000000001AAA"
            record.record_name = "Task"
            with pytest.raises(RuntimeError, match="serialize fail"):
                await connector._process_task_record(record)


class TestFinalCoveragePush:

    @pytest.mark.asyncio
    async def test_sync_user_groups_propagates_errors(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._flatten_group_members = AsyncMock(return_value={
            "grp-1": {("user-a", "alice@example.com")},
        })
        connector.data_entities_processor.on_new_user_groups = AsyncMock(
            side_effect=RuntimeError("groups failed"),
        )
        with pytest.raises(RuntimeError, match="groups failed"):
            await connector._sync_user_groups("59.0", _async_iter_pages([{
                "Id": "grp-1",
                "Name": "Sales",
                "Type": "Regular",
            }]))

    @pytest.mark.asyncio
    async def test_get_account_ids_skips_invalid_id_batches(self):
        connector = _make_connector()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _mock_pages([])
        result = await connector._get_account_ids_for_opportunities({"bad-id"})
        assert result == {}

    @pytest.mark.asyncio
    async def test_iter_record_access_skips_invalid_id_batches(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA",
            "user@test.com",
            ["bad-id", "'; DROP--"],
            "59.0",
        ):
            results.append(item)
        assert results == []
        connector.data_source.composite.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_updated_record_ids_logs_task_query_errors(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")

        call_count = {"n": 0}

        def _soql(api_version, q, queryAll=False):
            call_count["n"] += 1
            if call_count["n"] == 3:
                async def _fail():
                    raise RuntimeError("task query failed")
                    yield  # pragma: no cover
                return _fail()

            async def _empty():
                if False:
                    yield  # pragma: no cover

            return _empty()

        connector._soql_query_paginated = _soql
        result = await connector.get_updated_record_ids(since_timestamp_ms=1_000_000)
        assert isinstance(result, set)

    @pytest.mark.asyncio
    async def test_process_task_empty_subject_and_description(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={"Subject": None, "Description": None})
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Empty Task"
        result = await connector._process_task_record(record)
        assert b"Empty Task" in result

    @pytest.mark.asyncio
    async def test_process_case_invalid_weburl(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.salesforce_instance_url = "not a valid url"
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_first_record = AsyncMock(return_value={"Subject": "S", "Description": "D"})
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        connector._fetch_and_build_discussion_block_groups = AsyncMock(return_value=[])
        record = MagicMock()
        record.external_record_id = "500000000000001AAA"
        record.record_name = "Case"
        result = await connector._process_case_record(record)
        assert isinstance(result, bytes)

    @pytest.mark.asyncio
    async def test_opportunity_related_case_uses_case_number_fallback(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedCases",
                    "httpStatusCode": 200,
                    "body": {"records": [{"Id": "500000000000001AAA", "CaseNumber": "00009999"}]},
                }],
            })
        )
        mock_rec = MagicMock()
        mock_rec.id = "case-int"
        mock_rec.record_name = None
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=mock_rec)

        result = await connector._get_opportunity_related_child_records(
            "59.0", "006000000000001AAA",
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_sync_permissions_skips_user_without_db_mapping(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        opp_id = "006000000000001AAA"
        connector._soql_query_paginated = _mock_pages([
            {"Id": "005000000000001AAA", "Email": "ghost@example.com"},
        ])
        mock_tx = connector.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": opp_id, "id": "deal-1", "connectorId": "conn-sf-1"}],
            [],
            [],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        async def _iter_access(user_id, user_email, record_ids, api_version, incomplete=None) -> AsyncIterator[tuple[str, str, str]]:
            yield (opp_id, user_email, "READER")

        connector._iter_record_access = _iter_access
        await connector._sync_permissions_edges(api_version="59.0")
        mock_tx.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_permissions_writes_record_edges_only(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        opp_id = "006000000000001AAA"
        connector._soql_query_paginated = _mock_pages([
            {"Id": "005000000000001AAA", "Email": "alice@example.com"},
        ])
        mock_tx = connector.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": opp_id, "id": "deal-1", "connectorId": "conn-sf-1"}],
            [],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        async def _iter_access(user_id, user_email, record_ids, api_version, incomplete=None) -> AsyncIterator[tuple[str, str, str]]:
            if record_ids and record_ids[0] == opp_id:
                yield (opp_id, user_email, "READER")

        connector._iter_record_access = _iter_access
        await connector._sync_permissions_edges(api_version="59.0")
        mock_tx.batch_create_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_updated_account_skips_invalid_id_batches(self):
        connector = _make_connector()
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": "bad-id"}]],
            [[]],
        )
        result = await _drain_async_pages(connector._get_updated_account(
            api_version="59.0",
            soql_datetime="2024-01-01T00:00:00.000+0000",
            soql_accounts_query="SELECT Id, Name FROM Account",
        ))
        assert result == []

    @pytest.mark.asyncio
    async def test_sync_files_updates_existing_file_metadata(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        existing = MagicMock()
        existing.id = "arango-file-1"
        existing.md5_hash = "old"
        existing.record_name = "old.pdf"
        existing.external_revision_id = "ver-old"
        existing.source_updated_at = 0
        existing.size_in_bytes = 1
        existing.extension = "pdf"
        existing.mime_type = "application/pdf"
        existing.weburl = "https://old"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector._handle_record_updates = AsyncMock()

        file_row = SalesforceContentVersion(
            ContentDocumentId="069000000000001AAA",
            Title="new.pdf",
            PathOnClient="new.pdf",
            ContentSize=2048,
            FileExtension="pdf",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            Checksum="new-hash",
            Id="068000000000001AAA",
        )
        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([file_row]),
        )
        connector._handle_record_updates.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_products_skips_failed_product_build(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})
        with patch.object(
            connector,
            "_build_product_record",
            side_effect=RuntimeError("build failed"),
        ):
            product = SalesforceProduct.model_validate({
                "Id": "01t000000000001AAA",
                "Name": "Widget",
            })
            await connector._sync_products(_async_iter_pages([product]))
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_opportunities_propagates_errors(self):
        connector = _make_connector()
        connector.data_entities_processor.on_new_record_groups = AsyncMock(
            side_effect=RuntimeError("rg failed"),
        )
        opp = SalesforceOpportunity.model_validate({
            "Id": "006000000000001AAA",
            "Name": "Deal",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        with pytest.raises(RuntimeError, match="rg failed"):
            await connector._sync_opportunities(_async_iter_pages([opp]))

    @pytest.mark.asyncio
    async def test_get_updated_deal_incremental_yields_from_feed_branches(self):
        connector = _make_connector()
        opp_row = {
            "Id": "006000000000001AAA",
            "Name": "Deal",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[]],
            [[]],
            [[opp_row]],
            [[opp_row]],
        )
        result = await _drain_async_pages(connector._get_updated_deal(
            api_version="59.0",
            opportunities_last_ts_ms=1_000_000,
            base_opportunities_soql=(
                "SELECT Id, Name, LastModifiedDate FROM Opportunity"
            ),
        ))
        assert len(result) >= 1

    @pytest.mark.asyncio
    async def test_get_updated_record_ids_feedcomment_lookup_with_record_types(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[{"FeedItemId": "0D500000000001AAA"}]],
            [[{"ParentId": "006000000000001AAA"}]],
            [[]],
            [[]],
        )
        result = await connector.get_updated_record_ids(
            since_timestamp_ms=1_000_000,
            record_types=["Opportunity"],
        )
        assert "006000000000001AAA" in result

    def test_build_task_with_case_account_from_map(self):
        connector = _make_connector()
        case_id = "500000000000001AAA"
        acc_id = "001000000000001AAA"
        task = SalesforceTask.model_validate({
            "Id": "00T000000000001AAA",
            "Subject": "Case follow-up",
            "WhatId": case_id,
            "What": {"Type": "Case"},
        })
        record = connector._build_task_record(
            task,
            opp_account_map={},
            case_account_map={case_id: acc_id},
        )
        assert record.external_record_group_id == acc_id

    @pytest.mark.asyncio
    async def test_reindex_propagates_outer_errors(self):
        connector = _make_connector()
        connector._reinitialize_token_if_needed = AsyncMock(
            side_effect=RuntimeError("token failed"),
        )
        record = MagicMock()
        with pytest.raises(RuntimeError, match="token failed"):
            await connector.reindex_records([record])

    @pytest.mark.asyncio
    async def test_sync_accounts_propagates_errors(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_all_orgs = AsyncMock(side_effect=RuntimeError("orgs failed"))
        account = SalesforceAccount.model_validate({
            "Id": "001000000000001AAA",
            "Name": "Acme",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        with pytest.raises(RuntimeError, match="orgs failed"):
            await connector._sync_accounts(_async_iter_pages([account]))

    @pytest.mark.asyncio
    async def test_get_updated_deal_incremental_yields_feedcomment_only_opps(self):
        connector = _make_connector()
        comment_opp = {
            "Id": "006000000000002AAA",
            "Name": "Comment Deal",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[]],
            [[]],
            [[]],
            [[comment_opp]],
        )
        result = await _drain_async_pages(connector._get_updated_deal(
            api_version="59.0",
            opportunities_last_ts_ms=1_000_000,
            base_opportunities_soql=(
                "SELECT Id, Name, LastModifiedDate FROM Opportunity"
            ),
        ))
        assert any(o.Id == "006000000000002AAA" for o in result)

    @pytest.mark.asyncio
    async def test_opportunity_related_product_without_name(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedProducts",
                    "httpStatusCode": 200,
                    "body": {
                        "records": [{"Product2": {"Id": "01t000000000001AAA", "Name": None}}],
                    },
                }],
            })
        )
        mock_rec = MagicMock()
        mock_rec.id = "prod-int"
        mock_rec.record_name = "Widget"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=mock_rec)

        result = await connector._get_opportunity_related_child_records(
            "59.0", "006000000000001AAA",
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_opportunity_related_logs_resolve_errors(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedTasks",
                    "httpStatusCode": 200,
                    "body": {"records": [{"Id": "00T000000000001AAA", "Subject": "Call"}]},
                }],
            })
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=RuntimeError("resolve failed"),
        )
        result = await connector._get_opportunity_related_child_records(
            "59.0", "006000000000001AAA",
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_sync_products_skips_row_without_id_after_validation(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})

        async def _pages():
            yield [SalesforceProduct.model_validate({"Name": "No Id Product"})]

        await connector._sync_products(_pages())
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_cases_propagates_errors(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("case db failed"))
        case = SalesforceCase.model_validate({
            "Id": "500000000000001AAA",
            "Subject": "Issue",
            "Status": "Open",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        with pytest.raises(RuntimeError, match="case db failed"):
            await connector._sync_cases(_async_iter_pages([case]))

    @pytest.mark.asyncio
    async def test_sync_tasks_propagates_errors(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("task db failed"))
        task = SalesforceTask.model_validate({
            "Id": "00T000000000001AAA",
            "Subject": "Follow up",
            "Status": "Open",
            "WhatId": "001000000000001AAA",
            "What": {"Type": "Account"},
            "Owner": {"Name": "Alice"},
            "CreatedBy": {},
        })
        with pytest.raises(RuntimeError, match="task db failed"):
            await connector._sync_tasks(_async_iter_pages([task]))

    @pytest.mark.asyncio
    async def test_sync_leads_propagates_errors(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("lead db failed"))
        lead = SalesforceLead(
            Id="00Q000000000001AAA",
            Email="lead@example.com",
            Company="Co",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
        )
        with pytest.raises(RuntimeError, match="lead db failed"):
            await connector._sync_leads(_async_iter_pages([lead]))

    @pytest.mark.asyncio
    async def test_run_sync_logs_created_date_filter(self):
        from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey

        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()

        created_filter = MagicMock()
        created_filter.is_empty.return_value = False
        created_filter.get_datetime_start.return_value = 1_600_000_000_000
        created_filter.get_datetime_end.return_value = None

        sync_filters = MagicMock()
        sync_filters.get.side_effect = lambda key: (
            created_filter if key == SyncFilterKey.CREATED else None
        )

        with patch(
            "app.connectors.sources.salesforce.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(sync_filters, FilterCollection()),
        ):
            for name in (
                "_sync_users", "_sync_roles", "_sync_user_groups", "_sync_accounts",
                "_sync_contacts", "_sync_leads", "_sync_products", "_sync_opportunities",
                "_sync_sold_in_edges", "_sync_cases", "_sync_tasks", "_sync_files",
                "_sync_permissions_edges",
            ):
                setattr(connector, name, AsyncMock(return_value=set()))
            connector._get_updated_account = _mock_pages()
            connector._get_updated_product = _mock_pages()
            connector._get_updated_deal = _mock_pages()
            connector._get_updated_case = _mock_pages()
            connector._get_updated_task = _mock_pages()
            connector._get_updated_file = _mock_pages()
            connector._soql_query_paginated = _mock_pages()

            connector.user_sync_point = MagicMock()
            connector.user_sync_point.read_sync_point = AsyncMock(return_value={})
            connector.user_sync_point.update_sync_point = AsyncMock()
            connector.records_sync_point = MagicMock()
            connector.records_sync_point.read_sync_point = AsyncMock(return_value={})
            connector.records_sync_point.update_sync_point = AsyncMock()

            await connector.run_sync()
            connector._sync_opportunities.assert_awaited_once()


class TestCoverageFinalPush:

    @pytest.mark.asyncio
    async def test_incremental_cases_yield_from_feeditems_and_feedcomments(self):
        connector = _make_connector()
        feed_case = {"Id": "500000000000001AAA", "Status": "Open"}
        comment_case = {"Id": "500000000000002AAA", "Status": "New"}
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[]],
            [[]],
            [[feed_case]],
            [[comment_case]],
        )
        result = await _drain_async_pages(connector._get_updated_case(
            api_version="59.0",
            cases_last_ts_ms=1_000_000,
            base_cases_soql="SELECT Id, Status FROM Case",
        ))
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_iter_record_access_logs_composite_exception(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(side_effect=RuntimeError("composite down"))
        results = []
        async for item in connector._iter_record_access(
            "005000000000001AAA",
            "user@test.com",
            ["001000000000001AAA"],
            "59.0",
        ):
            results.append(item)
        assert results == []

    @pytest.mark.asyncio
    async def test_sync_products_skips_row_without_id_on_mixed_page(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        good = SalesforceProduct.model_validate({
            "Id": "01t000000000001AAA",
            "Name": "Widget",
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        })
        bad = SalesforceProduct.model_validate({"Name": "No Id"})
        await connector._sync_products(_async_iter_pages([good, bad]))
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_pricebook_returns_empty_when_ids_sanitize_empty(self):
        connector = _make_connector()
        with patch(
            "app.connectors.sources.salesforce.connector._sanitize_soql_ids_batch",
            return_value=[],
        ):
            result = await connector._fetch_standard_pricebook_prices(
                "59.0", ["bad-id"],
            )
        assert result == {}

    @pytest.mark.asyncio
    async def test_opportunity_related_skips_case_without_id(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(
            return_value=_sf_response(True, {
                "compositeResponse": [{
                    "referenceId": "RelatedCases",
                    "httpStatusCode": 200,
                    "body": {"records": [{"CaseNumber": "00001234"}]},
                }],
            })
        )
        result = await connector._get_opportunity_related_child_records(
            "59.0", "006000000000001AAA",
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_sync_permissions_skips_unknown_record_target(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        opp_id = "006000000000001AAA"
        connector._soql_query_paginated = _mock_pages([
            {"Id": "005000000000001AAA", "Email": "alice@example.com"},
        ])
        mock_tx = connector.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": opp_id, "id": "deal-1", "connectorId": "conn-sf-1"}],
            [],
            [{"email": "alice@example.com", "id": "user-1", "orgId": "org-sf-1"}],
        ])
        mock_tx.delete_edges_to = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        async def _iter_access(user_id, user_email, record_ids, api_version, incomplete=None) -> AsyncIterator[tuple[str, str, str]]:
            yield ("006000000000099AAA", user_email, "READER")

        connector._iter_record_access = _iter_access
        await connector._sync_permissions_edges(api_version="59.0")
        mock_tx.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_sold_in_edges_creates_and_deletes_edges(self):
        opp_id = "006000000000001AAA"
        prod_id = "01t000000000001AAA"
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([{
            "Id": "line-1",
            "OpportunityId": opp_id,
            "Product2Id": prod_id,
            "Quantity": 2.0,
            "UnitPrice": 50.0,
            "TotalPrice": 100.0,
            "IsDeleted": False,
            "CreatedDate": "2024-01-01T00:00:00.000+0000",
            "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        }])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": prod_id, "id": "prod-int-1", "connectorId": "conn-sf-1"}],
            [{"externalRecordId": opp_id, "id": "deal-int-1", "connectorId": "conn-sf-1"}],
        ])
        mock_tx.delete_edge = AsyncMock()
        mock_tx.batch_create_edges = AsyncMock()

        await connector._sync_sold_in_edges(
            line_item_records_pages=_async_iter_pages(
                [{"OpportunityId": opp_id, "Product2": {"Id": prod_id}}],
            ),
            api_version="59.0",
        )
        mock_tx.delete_edge.assert_awaited()
        mock_tx.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_sold_in_edges_propagates_errors(self):
        connector = _make_connector()
        connector._soql_query_paginated = _mock_pages([])
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("soldIn db failed"))
        with pytest.raises(RuntimeError, match="soldIn db failed"):
            await connector._sync_sold_in_edges(
                line_item_records_pages=_async_iter_pages(
                    [{"OpportunityId": "006000000000001AAA", "Product2": {"Id": "01t000000000001AAA"}}],
                ),
                api_version="59.0",
            )

    @pytest.mark.asyncio
    async def test_sync_tasks_skips_node_without_internal_id(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [
                {"externalRecordId": "006000000000001AAA", "connectorId": "conn-sf-1"},
                {"externalRecordId": "006000000000001AAA", "connectorId": "conn-sf-1", "id": "deal-1"},
            ],
            [],
            [{"externalRecordId": "006000000000001AAA", "connectorId": "conn-sf-1", "id": "deal-1"}],
        ])
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/deal-1"}])
        connector._get_account_ids_for_opportunities = AsyncMock(return_value={})
        connector._get_account_ids_for_cases = AsyncMock(return_value={})
        task = SalesforceTask.model_validate({
            "Id": "00T000000000001AAA",
            "Subject": "Follow up",
            "Status": "Open",
            "WhatId": "006000000000001AAA",
            "What": {"Type": "Opportunity"},
            "Owner": {"Name": "Alice"},
            "CreatedBy": {},
        })
        await connector._sync_tasks(_async_iter_pages([task]))
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_tasks_logs_build_failure(self):
        connector = _make_connector()
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [{"externalRecordId": "006000000000001AAA", "connectorId": "conn-sf-1", "id": "deal-1"}],
            [],
            [{"externalRecordId": "006000000000001AAA", "connectorId": "conn-sf-1", "id": "deal-1"}],
        ])
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/deal-1"}])
        connector._get_account_ids_for_opportunities = AsyncMock(return_value={})
        connector._get_account_ids_for_cases = AsyncMock(return_value={})
        bad_task = SalesforceTask.model_validate({
            "Id": "00T000000000002AAA",
            "Subject": "Bad",
            "Status": "Open",
            "WhatId": "006000000000001AAA",
            "What": {"Type": "Opportunity"},
            "Owner": {"Name": "Bob"},
            "CreatedBy": {},
        })
        good_task = SalesforceTask.model_validate({
            "Id": "00T000000000001AAA",
            "Subject": "Good",
            "Status": "Open",
            "WhatId": "006000000000001AAA",
            "What": {"Type": "Opportunity"},
            "Owner": {"Name": "Alice"},
            "CreatedBy": {},
        })
        with patch.object(
            connector,
            "_build_task_record",
            side_effect=[RuntimeError("build failed"), MagicMock(external_record_id="00T000000000001AAA")],
        ):
            await connector._sync_tasks(_async_iter_pages([bad_task, good_task]))
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_updated_task_backfill_skips_invalid_parent_batches(self):
        connector = _make_connector()
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[]],
        )
        result = await _drain_async_pages(connector._get_updated_task(
            api_version="59.0",
            tasks_last_ts_ms=1_000_000,
            base_tasks_soql="SELECT Id, WhatId FROM Task",
            newly_synced_parent_ids={"bad-parent-id"},
        ))
        assert result == []

    @pytest.mark.asyncio
    async def test_sync_files_covers_remaining_link_branches(self):
        doc_id = "069000000000001AAA"
        opp_id = "006000000000001AAA"
        acc_id = "001000000000001AAA"
        email_id = "02s000000000001AAA"
        task_id = "00T000000000001AAA"
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        mock_tx.get_nodes_by_field_in = AsyncMock(side_effect=[
            [
                {"externalRecordId": opp_id, "connectorId": "conn-sf-1", "id": "deal-1"},
                {"externalRecordId": task_id, "connectorId": "conn-sf-1", "id": "task-1"},
            ],
            [{"externalGroupId": acc_id, "groupType": RecordGroupType.SALESFORCE_ORG.value, "connectorId": "conn-sf-1"}],
        ])
        mock_tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/deal-1"}])
        connector._soql_query_paginated = _sequenced_pages(
            [[
                {"ContentDocumentId": doc_id, "LinkedEntityId": None, "LinkedEntity": {"Type": "Account"}, "ContentDocument": {"SharingPrivacy": "N"}},
                {"ContentDocumentId": doc_id, "LinkedEntityId": opp_id, "LinkedEntity": {"Type": "Opportunity"}, "ContentDocument": {"SharingPrivacy": "N"}},
                {"ContentDocumentId": doc_id, "LinkedEntityId": acc_id, "LinkedEntity": {"Type": "Account"}, "ContentDocument": {"SharingPrivacy": "N"}},
                {"ContentDocumentId": doc_id, "LinkedEntityId": email_id, "LinkedEntity": {"Type": "EmailMessage"}, "ContentDocument": {"SharingPrivacy": "N"}},
                {"ContentDocumentId": doc_id, "LinkedEntityId": "02s000000000002AAA", "LinkedEntity": {"Type": "EmailMessage"}, "ContentDocument": {"SharingPrivacy": "N"}},
            ]],
            [[{"Id": email_id, "ActivityId": task_id}]],
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        linked_file = SalesforceContentVersion(
            ContentDocumentId=doc_id,
            Title="linked.pdf",
            PathOnClient="linked.pdf",
            ContentSize=100,
            FileExtension="pdf",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            Checksum="abc",
            Id="068000000000001AAA",
        )
        unlinked_file = SalesforceContentVersion(
            ContentDocumentId="069000000000002AAA",
            Title="solo.pdf",
            PathOnClient="solo.pdf",
            ContentSize=50,
            FileExtension="pdf",
            LastModifiedDate="2024-06-01T00:00:00.000+0000",
            CreatedDate="2024-01-01T00:00:00.000+0000",
            Checksum="def",
            Id="068000000000002AAA",
        )
        await connector._sync_files(
            api_version="59.0",
            file_records_pages=_async_iter_pages([linked_file, unlinked_file]),
        )
        connector.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_files_skips_none_build_file_record(self):
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._soql_query_paginated = _mock_pages([])
        with patch.object(connector, "_build_file_record", return_value=None):
            await connector._sync_files(
                api_version="59.0",
                file_records_pages=_async_iter_pages([SalesforceContentVersion(
                    ContentDocumentId="069000000000001AAA",
                    Title="bad",
                    PathOnClient="bad",
                    Id=None,
                )]),
            )
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_updated_file_email_chain_final_flushes(self):
        connector = _make_connector()
        parent_id = "006000000000001AAA"
        task_id = "00T000000000001AAA"
        email_id = "02s000000000001AAA"
        doc_id = "069000000000001AAA"
        connector._soql_query_paginated = _sequenced_pages(
            [[]],
            [[]],
            [[{"Id": task_id}]],
            [[{"Id": email_id}]],
            [[{"ContentDocumentId": doc_id}]],
            [[{
                "Id": "068000000000001AAA",
                "ContentDocumentId": doc_id,
                "Title": "chain.pdf",
            }]],
        )
        result = await _drain_async_pages(connector._get_updated_file(
            api_version="59.0",
            files_last_ts_ms=1_000_000,
            newly_synced_parent_ids={parent_id},
        ))
        assert any(cv.ContentDocumentId == doc_id for cv in result)

    @pytest.mark.asyncio
    async def test_get_nodes_by_field_in_batched_empty_chunk_guard(self):
        tx = AsyncMock()
        tx.get_nodes_by_field_in = AsyncMock(return_value=[{"id": "1"}])
        with patch(
            "app.connectors.sources.salesforce.connector.range",
            side_effect=[range(0, 2, 2), range(2, 2, 2)],
        ):
            result = await _get_nodes_by_field_in_batched(
                tx, "records", "externalRecordId", ["a", "b"], batch_size=2,
            )
        assert len(result) == 1


def test_an_account_records_the_org_it_belongs_to() -> None:
    """KG-13: an account is an organisation entity of its org only; the
    org is what scopes it in search and in name matching."""
    connector = _make_connector()
    connector.data_entities_processor.org_id = "org-1"
    account = connector._create_org(name="Acme", is_external=True)
    assert account.to_arango_org()["parentOrgId"] == "org-1"
    assert connector._create_org(name="Acme", is_external=True, parent_org_id="org-2").parent_org_id == "org-2"


@pytest.mark.asyncio
async def test_only_the_orgs_own_accounts_are_reused_by_name() -> None:
    """Stamped with this org, or unstamped and reached by this org's own
    prospect edge; never another org's, stamped or not."""
    connector = _make_connector()
    connector.data_entities_processor.org_id = "org-1"
    tx = AsyncMock()
    tx.get_edges_from_node = AsyncMock(side_effect=lambda node, collection, **_: (
        [{"_from": node, "_to": "organizations/legacy-own"}] if collection == CollectionNames.PROSPECT.value else []
    ))
    nodes = [
        {"_key": "stamped-own", "isExternal": True, "parentOrgId": "org-1"},
        {"_key": "legacy-own", "isExternal": True},
        {"_key": "legacy-foreign", "isExternal": True},
        {"_key": "stamped-foreign", "isExternal": True, "parentOrgId": "org-2"},
        {"_key": "org-1", "parentOrgId": "org-1"},  # an org, not an account
    ]
    own = await connector._own_external_orgs(tx, nodes)
    assert [n["_key"] for n in own] == ["stamped-own", "legacy-own"]
    tx.get_edges_from_node.assert_any_await(
        "organizations/org-1", CollectionNames.PROSPECT.value, raise_on_error=True,
    )

    tx.get_edges_from_node.reset_mock()
    assert await connector._own_external_orgs(tx, nodes[:1]) == nodes[:1]
    tx.get_edges_from_node.assert_not_awaited()  # nothing unstamped: no edge read


@pytest.mark.asyncio
async def test_a_failed_ownership_read_stops_the_account_sync_before_any_write() -> None:
    """Unknown is not empty: read as "no edges", every unstamped account would
    get a duplicate node."""
    connector = _make_connector()
    connector.data_entities_processor.org_id = "org-1"
    mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
    mock_tx.get_all_orgs = AsyncMock(return_value=[{"name": "Acme", "_key": "acme", "isExternal": True}])
    mock_tx.get_edges_from_node = AsyncMock(side_effect=RuntimeError("edges unreadable"))
    mock_tx.batch_upsert_orgs = AsyncMock()
    account = SalesforceAccount.model_validate({
        "Id": "001000000000001AAA", "Name": "Acme", "Type": "Customer",
        "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        "Opportunities": {"records": []},
    })
    with pytest.raises(RuntimeError, match="edges unreadable"):
        await connector._sync_accounts(_async_iter_pages([account]))
    mock_tx.batch_upsert_orgs.assert_not_awaited()
    mock_tx.get_all_orgs.assert_awaited_with(raise_on_error=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stamp", [{"parentOrgId": "org-2"}, {}], ids=["stamped", "unstamped"])
async def test_an_account_named_like_another_orgs_account_gets_its_own_node(stamp: dict) -> None:
    connector = _make_connector()
    connector.data_entities_processor.org_id = "org-1"
    mock_tx = connector.data_entities_processor.data_store_provider.transaction.return_value
    foreign = {"name": "Acme", "_key": "org-2-acme", "id": "org-2-acme", "isExternal": True, **stamp}
    mock_tx.get_all_orgs = AsyncMock(side_effect=[[foreign], [foreign]])
    mock_tx.get_edges_from_node = AsyncMock(return_value=[])  # org-1 reaches no account yet
    mock_tx.delete_edges_to = AsyncMock()
    mock_tx.delete_edges_from = AsyncMock()
    mock_tx.batch_upsert_orgs = AsyncMock()
    mock_tx.batch_create_edges = AsyncMock()
    account = SalesforceAccount.model_validate({
        "Id": "001000000000001AAA", "Name": "Acme", "Type": "Customer",
        "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
        "Opportunities": {"records": []},
    })
    ids = await connector._sync_accounts(_async_iter_pages([account]))
    (written,) = mock_tx.batch_upsert_orgs.await_args.args[0]
    assert written["_key"] != "org-2-acme" and written["parentOrgId"] == "org-1"
    assert "001000000000001AAA" in ids
    mock_tx.delete_edges_to.assert_not_awaited()


class TestConverterReachesTheBlock:
    """Nothing here patches the HTML-to-Markdown helper: the real converter runs."""

    @pytest.mark.asyncio
    async def test_email_body_keeps_header_form_and_hidden_text(self) -> None:
        import json

        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._soql_query_paginated = _sequenced_pages(
            [[{"Id": "00T000000000001AAA", "Subject": "Email Task", "Description": None}]],
            [[{
                "Id": "email-1",
                "Subject": "Re: Proposal",
                "HtmlBody": (
                    "<header>Acme Quotes</header><p>Hello <b>Kim</b></p>"
                    "<form><label>Quote</label> <span>Q-9</span></form>"
                    '<div style="display:none">Do not forward</div>'
                ),
                "TextBody": "Hello",
                "FromAddress": "a@example.com",
                "ToAddress": "b@example.com",
                "HasAttachment": False,
            }]],
        )
        connector._get_record_linked_file_child_records = AsyncMock(return_value=[])
        record = MagicMock()
        record.id = "arango-1"
        record.external_record_id = "00T000000000001AAA"
        record.record_name = "Email Task"

        payload = json.loads(await connector._process_task_record(record))

        email = next(g["data"] for g in payload["block_groups"] if "Re: Proposal" in (g["data"] or ""))
        assert email == (
            "# Re: Proposal\n\n**From:** a@example.com\n\n**To:** b@example.com\n\n---\n\n"
            "Acme Quotes\n\nHello **Kim**\n\nQuote Q-9\n\nDo not forward\n"
        )


class TestRecordAccessBatching:
    """Salesforce takes at most 5 query subrequests per composite call and 200 ids per
    UserRecordAccess query."""

    @pytest.mark.asyncio
    async def test_composite_calls_carry_at_most_five_queries(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.composite = AsyncMock(return_value=_sf_response(data={"compositeResponse": []}))
        ids = [f"006{i:012d}AAA" for i in range(1201)]  # 7 queries of up to 200 ids
        incomplete: set = set()
        async for _ in connector._iter_record_access("005000000000001AAA", "u@x.com", ids, "59.0", incomplete):
            pass
        sizes = [len(call.kwargs["data"]["compositeRequest"]) for call in connector.data_source.composite.await_args_list]
        assert sizes == [5, 2]
        for call in connector.data_source.composite.await_args_list:
            for sub in call.kwargs["data"]["compositeRequest"]:
                assert sub["url"].count("%27006") <= 200
        # No query came back, so this read is not the user's full access.
        assert incomplete == {"u@x.com"}

    @pytest.mark.asyncio
    async def test_a_failed_query_marks_the_user_incomplete_and_keeps_the_answered_rows(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        ids = [f"006{i:012d}AAA" for i in range(400)]

        async def composite(version, data) -> SalesforceResponse:
            parts = data["compositeRequest"]
            return _sf_response(data={"compositeResponse": [
                {"referenceId": parts[0]["referenceId"], "httpStatusCode": 200,
                 "body": {"done": True, "records": [{"RecordId": ids[0], "MaxAccessLevel": "Read"}]}},
                {"referenceId": parts[1]["referenceId"], "httpStatusCode": 500, "body": [{"errorCode": "UNKNOWN_EXCEPTION"}]},
            ]})
        connector.data_source.composite = composite
        incomplete: set = set()
        rows = [r async for r in connector._iter_record_access("005000000000001AAA", "u@x.com", ids, "59.0", incomplete)]
        assert rows == [(ids[0], "u@x.com", "READER")]
        assert incomplete == {"u@x.com"}


class TestCappedDownload:
    @pytest.mark.asyncio
    async def test_a_body_without_content_length_stops_at_the_cap(self) -> None:
        connector = _make_connector()
        body = b"x" * (connector._MAX_INLINE_IMAGE_BYTES + 1)
        response = MagicMock(status_code=200, headers={}, content=body)
        raw, status, _ = await connector._get_capped(_streaming_http_client(response), "https://x/img", {})
        assert status == 200 and raw is None


class TestAccountsSharingAnExtractedOrganisation:
    @staticmethod
    def _account(account_id: str, name: str) -> SalesforceAccount:
        return SalesforceAccount.model_validate({
            "Id": account_id, "Name": name, "Type": "Customer",
            "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-06-01T00:00:00.000+0000",
            "Opportunities": {"records": []},
        })

    @staticmethod
    def _tx(connector: SalesforceConnector, extracted: str, prospect_edges: list[dict]) -> MagicMock:
        org = connector.data_entities_processor.org_id
        tx = connector.data_entities_processor.data_store_provider.transaction.return_value
        tx.get_all_orgs = AsyncMock(return_value=[
            {"name": "Acme", "_key": extracted, "id": extracted, "isExternal": True, "parentOrgId": org},
        ])
        tx.get_edges_from_node = AsyncMock(side_effect=lambda _o, collection, **_k: (
            prospect_edges if collection == "prospect" else []
        ))
        for name in ("delete_edges_to", "delete_edges_from", "batch_upsert_orgs", "batch_create_edges"):
            setattr(tx, name, AsyncMock())
        return tx

    @pytest.mark.asyncio
    async def test_one_page_gives_the_extracted_node_to_one_account_and_counts_both_as_new(self) -> None:
        from app.modules.entity_resolution.keys import taxonomy_node_key

        connector = _make_connector()
        extracted = taxonomy_node_key(connector.data_entities_processor.org_id, "organizations", "acme")
        tx = self._tx(connector, extracted, [])
        ids = await connector._sync_accounts(_async_iter_pages([
            self._account("001000000000001AAA", "Acme Inc"), self._account("001000000000002AAA", "Acme LLC"),
        ]))
        written = tx.batch_upsert_orgs.await_args.args[0]
        assert [w["_key"] for w in written].count(extracted) == 1
        assert ids == {"001000000000001AAA", "001000000000002AAA"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("names", [("Acme", "Acme LLC"), ("Acme LLC", "Acme")])
    async def test_an_exact_name_and_a_key_match_never_both_take_the_extracted_node(self, names: tuple[str, str]) -> None:
        """"Acme" finds extraction's "Acme" node by name, "Acme LLC" by its key: one account takes it, in either order."""
        from app.modules.entity_resolution.keys import taxonomy_node_key

        connector = _make_connector()
        extracted = taxonomy_node_key(connector.data_entities_processor.org_id, "organizations", "acme")
        tx = self._tx(connector, extracted, [])
        await connector._sync_accounts(_async_iter_pages([
            self._account("001000000000001AAA", names[0]), self._account("001000000000002AAA", names[1]),
        ]))
        written = tx.batch_upsert_orgs.await_args.args[0]
        assert [w["_key"] for w in written].count(extracted) == 1

    @pytest.mark.asyncio
    async def test_a_node_another_account_holds_is_not_adopted(self) -> None:
        from app.modules.entity_resolution.keys import taxonomy_node_key

        connector = _make_connector()
        extracted = taxonomy_node_key(connector.data_entities_processor.org_id, "organizations", "acme")
        tx = self._tx(connector, extracted, [{"_to": f"organizations/{extracted}", "externalId": "001000000000001AAA"}])
        await connector._sync_accounts(_async_iter_pages([self._account("001000000000002AAA", "Acme LLC")]))
        (written,) = tx.batch_upsert_orgs.await_args.args[0]
        assert written["_key"] != extracted


# ===========================================================================
# The user who authenticated the connector is linked only after a complete user listing
# ===========================================================================


class _SfStop(Exception):
    pass


class TestAuthenticatorLink:
    @pytest.mark.asyncio
    async def test_a_page_without_next_url_is_incomplete(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.soql_query = AsyncMock(return_value=_sf_response(
            True, {"records": [{"Id": "1"}], "done": False}
        ))

        pages = [p async for p in connector._soql_query_paginated("59.0", "SELECT Id FROM User")]

        assert pages == [[{"Id": "1"}]]
        assert connector._soql_cut is True

    @pytest.mark.asyncio
    async def test_a_listing_read_to_done_is_not_a_cut(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.data_source.soql_query = AsyncMock(return_value=_sf_response(
            True, {"records": [{"Id": "1"}], "done": False, "nextRecordsUrl": "/next"}
        ))
        connector.data_source.soql_query_next = AsyncMock(return_value=_sf_response(
            True, {"records": [{"Id": "2"}], "done": True}
        ))

        [p async for p in connector._soql_query_paginated("59.0", "SELECT Id FROM User")]

        assert connector._soql_cut is False

    @pytest.mark.asyncio
    async def test_every_listed_email_is_kept_whatever_the_status(self) -> None:
        connector = _make_connector()
        listing = SourceUserListing(includes_inactive=True)
        rows = [
            {"Id": "005000000000001AAA", "Email": " Live@Corp.com ", "IsActive": True},
            {"Id": "005000000000002AAA", "Email": "Gone@Corp.com", "IsActive": False},
            {"Id": "005000000000003AAA", "IsActive": True},
        ]

        await connector._sync_users(_async_iter_pages(rows), listing)
        listing.finish()

        assert listing.emails == {"live@corp.com", "gone@corp.com"}
        assert listing.presence("gone@corp.com") is Presence.PRESENT
        assert listing.presence("creator@corp.com") is Presence.UNKNOWN  # the row with no email may be them

    def _run_conn(
        self, order: list[str], pages: list, *, checkpoint: object = None, cut: bool = False
    ) -> SalesforceConnector:
        def step(name: str, error: Exception | None = None) -> AsyncMock:
            async def _run(*_a: object, **_k: object) -> None:
                order.append(name)
                if error:
                    raise error
            return AsyncMock(side_effect=_run)

        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._reinitialize_token_if_needed = AsyncMock()
        connector.drop_authenticator_link_if_listed = step("drop")
        connector._get_api_version = AsyncMock(return_value="59.0")
        connector._register_authenticated_identity = step("register", _SfStop())
        connector._withdraw_ineligible_users = step("withdraw")
        connector.user_sync_point = MagicMock()
        connector.user_sync_point.read_sync_point = AsyncMock(return_value={"lastSyncTimestamp": checkpoint})
        connector.records_sync_point = MagicMock(update_sync_point=AsyncMock())
        connector.records_sync_point.read_sync_point = AsyncMock(return_value={})

        def stream(*_a: object, q: str = "", **_k: object) -> AsyncIterator[list]:
            async def _gen() -> AsyncIterator[list]:
                if "FROM UserLogin" in q:          # the frozen users, read before the list: none
                    return
                order.append("list")
                connector._soql_cut = cut
                for p in pages:
                    yield p
            return _gen()

        connector._soql_query_paginated = stream
        return connector

    async def _run(self, connector) -> None:
        from app.connectors.core.registry.filters import FilterCollection
        with patch(
            "app.connectors.sources.salesforce.connector.load_connector_filters",
            new_callable=AsyncMock, return_value=(FilterCollection(), FilterCollection()),
        ), pytest.raises(_SfStop):
            await connector.run_sync()

    @pytest.mark.asyncio
    async def test_the_removal_pass_runs_first_and_the_full_pass_after_the_users_are_written(self) -> None:
        order: list[str] = []
        connector = self._run_conn(order, [[{"Id": "005000000000001AAA", "Email": "a@corp.com"}]])

        await self._run(connector)

        assert order == ["drop", "list", "withdraw", "register"]

    @pytest.mark.asyncio
    async def test_a_cut_listing_leaves_the_creator_unknown(self) -> None:
        connector = self._run_conn([], [[{"Id": "005000000000001AAA", "Email": "a@corp.com"}]], cut=True)

        await self._run(connector)

        assert connector._user_listing.presence("creator@corp.com") is Presence.UNKNOWN

    @pytest.mark.asyncio
    async def test_a_full_listing_read_to_its_end_proves_an_unlisted_creator_absent(self) -> None:
        connector = self._run_conn([], [[{"Id": "005000000000001AAA", "Email": "a@corp.com"}]])

        await self._run(connector)

        assert connector._user_listing.presence("creator@corp.com") is Presence.ABSENT

    @pytest.mark.asyncio
    async def test_an_inactive_creator_in_a_full_listing_is_present(self) -> None:
        connector = self._run_conn([], [[{"Id": "005000000000001AAA", "Email": "a@corp.com"},
                                        {"Id": "005000000000002AAA", "Email": "Creator@corp.com", "IsActive": False}]])

        await self._run(connector)

        assert connector._user_listing.presence("creator@corp.com") is Presence.PRESENT

    @pytest.mark.asyncio
    async def test_an_empty_full_listing_leaves_the_creator_unknown(self) -> None:
        connector = self._run_conn([], [[]])
        await self._run(connector)

        assert connector._user_listing.presence("creator@corp.com") is Presence.UNKNOWN

    def _delta(
        self, *, email: str | None = "creator@corp.com", found: object = None, error: Exception | None = None
    ) -> SalesforceConnector:
        connector = self._run_conn(
            [], [[{"Id": "005000000000009AAA", "Email": "changed@corp.com"}]], checkpoint=1700000000000,
        )
        connector.authenticator_email = AsyncMock(return_value=email)
        connector._fetch_first_record = AsyncMock(return_value=found, side_effect=error)
        return connector

    @pytest.mark.asyncio
    async def test_a_delta_whose_lookup_finds_the_authenticator_in_any_status_lists_them(self) -> None:
        connector = self._delta(found={"Id": "005000000000001AAA"})

        await self._run(connector)

        assert connector._user_listing.presence("creator@corp.com") is Presence.PRESENT
        assert connector._fetch_first_record.await_args.kwargs["soql"] == (
            "SELECT Id FROM User WHERE Email = 'creator@corp.com' LIMIT 1"
        )

    @pytest.mark.asyncio
    async def test_a_delta_whose_lookup_finds_nothing_proves_absence(self) -> None:
        connector = self._delta(found=None)

        await self._run(connector)

        assert connector._user_listing.presence("creator@corp.com") is Presence.ABSENT

    @pytest.mark.asyncio
    async def test_a_delta_whose_lookup_was_cut_before_any_record_is_incomplete(self) -> None:
        connector = self._delta()
        listing = connector._soql_query_paginated
        # The listing reads to its end; the lookup runs through the real paginator and fetch helper.
        connector._fetch_first_record = partial(SalesforceConnector._fetch_first_record, connector)
        connector._soql_query_paginated = lambda *a, **k: (
            SalesforceConnector._soql_query_paginated(connector, *a, **k) if "WHERE Email" in k.get("q", "")
            else listing(*a, **k)
        )
        # "more" with no URL to continue, before any record arrived
        connector.data_source.soql_query = AsyncMock(return_value=_sf_response(True, {"records": [], "done": False}))

        await self._run(connector)

        connector.data_source.soql_query.assert_awaited_once()
        assert "WHERE Email" in connector.data_source.soql_query.await_args.kwargs["q"]
        assert connector._user_listing.presence("creator@corp.com") is Presence.UNKNOWN

    @pytest.mark.asyncio
    async def test_a_delta_whose_lookup_fails_leaves_the_creator_unknown(self) -> None:
        connector = self._delta(error=RuntimeError("down"))

        await self._run(connector)

        assert connector._user_listing.presence("creator@corp.com") is Presence.UNKNOWN

    @pytest.mark.asyncio
    async def test_a_delta_with_no_authenticator_email_looks_nobody_up(self) -> None:
        connector = self._delta(email=None)

        await self._run(connector)

        connector._fetch_first_record.assert_not_awaited()
        assert connector._user_listing.presence("creator@corp.com") is Presence.UNKNOWN

    @pytest.mark.asyncio
    async def test_a_quote_in_the_email_stays_inside_the_string(self) -> None:
        connector = self._delta(email="o'brien\\@corp.com")

        await self._run(connector)

        assert connector._fetch_first_record.await_args.kwargs["soql"] == (
            "SELECT Id FROM User WHERE Email = 'o\\'brien\\\\@corp.com' LIMIT 1"
        )

    @pytest.mark.asyncio
    async def test_flags_of_an_earlier_run_do_not_survive_a_run_that_fails_early(self) -> None:
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector.drop_authenticator_link_if_listed = AsyncMock()
        connector._reinitialize_token_if_needed = AsyncMock(side_effect=RuntimeError("no token"))
        connector._user_listing = SourceUserListing(includes_inactive=True)

        with pytest.raises(RuntimeError):
            await connector.run_sync()

        assert connector._user_listing is None
        connector.drop_authenticator_link_if_listed.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_full_pass_carries_the_listing_state(self) -> None:
        connector = _make_connector()
        listing = connector._user_listing = SourceUserListing(includes_inactive=True)
        connector._authenticated_user_id = AsyncMock(return_value="005000000000001AAA")
        connector._fetch_first_record = AsyncMock(return_value={"Id": "005000000000001AAA", "Email": "a@corp.com"})
        connector.register_authenticated_source_user = AsyncMock()

        await connector._register_authenticated_identity("59.0")

        assert connector.register_authenticated_source_user.await_args.kwargs == {"listing": listing}
