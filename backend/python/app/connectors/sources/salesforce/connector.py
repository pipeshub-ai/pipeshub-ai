import asyncio
import json
import logging
from contextlib import asynccontextmanager
import mimetypes
import httpx
import re
import base64

from logging import Logger
from typing import Any, AsyncGenerator, AsyncIterator, Awaitable, Callable, DefaultDict, Iterable, Dict, Mapping, List, Optional, Set, Tuple, Type, TypeAlias, TypeVar
from urllib.parse import parse_qsl, quote, urlsplit
from uuid import uuid4
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure
from app.utils import error_class
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.html_markdown import html_to_markdown, html_to_markdown_async
from app.utils.logging_fields import log_event

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.constants import IconPaths
from app.connectors.core.base.connector.connector_service import BaseConnector, IncompleteSyncError
from app.connectors.core.base.connector.source_user_listing import Presence, SourceUserListing
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.base.connector.failure_notices import (
    note_token_accepted,
    switched_off_after_rejection,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider, TransactionStore
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_found_at_source,
    raise_for_stream_fetch,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.connector_builder import (
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO
from app.connectors.sources.salesforce.common.auth_fields import salesforce_login_url_field
from app.connectors.core.registry.filters import (
    FilterCollection,
    IndexingFilterKey,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.sources.salesforce.api_errors import SalesforceRequestFailed, salesforce_error
from app.connectors.sources.salesforce.common.apps import SalesforceApp
from app.connectors.sources.salesforce.deletions import TRACKED as DELETION_TRACKED
from app.connectors.sources.salesforce.deletions import DeletionStart
from app.connectors.sources.salesforce.deletions import SalesforceDeletions
from app.connectors.sources.salesforce.eligibility import (
    READER_USER_TYPES,
    READERS_SOQL,
    SalesforceEligibility,
)
from app.connectors.sources.salesforce.field_security import (
    READ_AS,
    FieldSecurity,
    IncompleteListError,
    refused_for_good,
)
from app.connectors.sources.salesforce.file_links import SalesforceFileLinks
from app.connectors.sources.salesforce.rows import (
    SalesforceRole,
    SalesforceUser,
    _parse_salesforce_timestamp,
    _sanitize_soql_id,
    _sanitize_soql_ids_batch,
)
from app.connectors.sources.salesforce.sync_notices import (
    CHATTER_NEEDS_VIEW_ALL,
    FIELD_RIGHTS_UNREAD,
    Notice,
    SyncProblems,
    fields_left_out,
    fields_needed,
    fields_withheld,
    object_cut,
    object_unread,
    object_waits,
    stopped_sync_notice,
    stops_the_run,
    unreadable_list,
)
from app.connectors.core.attributes.kit import AttributeKit, DefinitionsUnreadable, read_definitions
from app.connectors.core.interfaces.connector.declaration import ConnectorDeclaration
from app.connectors.sources.salesforce import custom_fields as salesforce_attributes
from app.connectors.sources.salesforce.declaration import SALESFORCE_DECLARATION
from app.connectors.sources.salesforce.soql_fields import (
    DROPPABLE,
    fields_with_rights,
    fields_within,
    id_batches,
    lent_fields,
    names_everyone_sees,
    query_bytes,
    readable_select,
    with_fields,
    withheld_names,
    without_hidden,
)
from app.connectors.sources.salesforce.steps import (
    ACCOUNT_SOQL,
    CASE_SOQL,
    CONTACT_SOQL,
    FILE_LINKS_SELECT,
    LEAD_SOQL,
    LINE_ITEM_SOQL,
    OPPORTUNITY_SOQL,
    PRODUCT_SOQL,
    TASK_SOQL,
    parents_of,
)
from app.connectors.sources.salesforce.sync_window import checkpoint_for
from app.connectors.sources.salesforce.sync_window import soql_datetime as to_soql_datetime
from app.ee.permission_sync.salesforce import SalesforcePermissionsMixin
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.models.entities import (
    AppRole,
    AppUser,
    DealRecord,
    FileRecord,
    Org,
    Person,
    ProductRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    TicketRecord,
)
from app.modules.entity_resolution.organizations import accounts_last, extracted_organization_id
from collections import defaultdict

from app.models.blocks import (
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    ChildRecord,
    ChildType,
    DataFormat,
    GroupSubType,
    GroupType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import Cardinality
from app.models.work_state import StateCategory, state_category_of
from app.services.graph_db.common.record_visibility import in_connector_trash
from app.connectors.utils.value_mapper import map_status
from app.services.notification.types import (
    NotificationOutcome,
    NotificationRecipientRole,
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.http.address_guard import AddressNotAllowedError, guarded_async_client
from app.sources.client.salesforce.salesforce import (
    SalesforceClient,
    SalesforceConfig,
    SalesforceResponse,
)
from app.connectors.core.base.token_service.startup_service import startup_service
from app.connectors.utils.html_utils import embed_html_images_as_base64
from app.sources.external.salesforce.salesforce_data_source import SalesforceDataSource
from app.utils.error_class import log_skipped_part
from app.utils.oauth_config import normalize_salesforce_instance_url
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import get_epoch_timestamp_in_ms


# ---------------------------------------------------------------------------
# Unstructured document type aliases (SOQL rows + Arango lookups)
#
# `_soql_query_paginated` does not know which Salesforce object each query
# returns, so each row stays a loose mapping until a caller validates it with a
# concrete `BaseModel`.  `_get_nodes_by_field_in_batched` has the same issue on
# the graph side: collection + optional `return_fields` decide which keys appear,
# so rows stay unstructured here too.  `SalesforceRawRecord` / `SalesforceRawPage`
# name that pattern without pretending there is a single fixed schema.
# ---------------------------------------------------------------------------
SalesforceRawRecord: TypeAlias = Dict[str, Any]
SalesforceRawPage: TypeAlias = List[SalesforceRawRecord]
SalesforceRawPageStream: TypeAlias = AsyncGenerator[SalesforceRawPage, None]


class RecordUpdate(BaseModel):
    """Track updates to a record (e.g. Salesforce file)."""

    model_config = ConfigDict(extra="ignore")

    record: Optional[Any] = None
    is_new: bool = False
    is_updated: bool = False
    is_deleted: bool = False
    metadata_changed: bool = False
    content_changed: bool = False
    permissions_changed: bool = False
    old_permissions: Optional[List[Permission]] = None
    new_permissions: Optional[List[Permission]] = None
    external_record_id: Optional[str] = None


DEFAULT_API_VERSION = "59.0"
STREAM_CHUNK_SIZE = 8192              # bytes per chunk when streaming file content
FILE_STREAM_TIMEOUT_TOTAL_S = 300     # seconds — generous for large file downloads
FILE_STREAM_CONNECT_TIMEOUT_S = 10    # seconds


class MessageSegment(BaseModel):
    """A single segment from a Salesforce Chatter messageSegments array."""

    model_config = ConfigDict(extra="ignore")

    type: Optional[str] = None
    text: Optional[str] = None
    htmlTag: Optional[str] = None
    altText: Optional[str] = None
    url: Optional[str] = None
    reference: Optional[Dict[str, Any]] = None


class ChatterUser(BaseModel):
    """Salesforce user reference as it appears in Chatter actor/user fields."""

    model_config = ConfigDict(extra="ignore")

    name: Optional[str] = None
    displayName: Optional[str] = None
    id: Optional[str] = None


class TrackedChange(BaseModel):
    """A single field-change entry from capabilities.trackedChanges.changes."""

    model_config = ConfigDict(extra="ignore")

    fieldName: Optional[str] = None
    oldValue: Optional[Any] = None
    newValue: Optional[Any] = None


class ChatterFile(BaseModel):
    """A file attachment item from capabilities.files.items or capabilities.content."""

    model_config = ConfigDict(extra="ignore")

    id: Optional[str] = None
    title: Optional[str] = None
    contentType: Optional[str] = None
    contentSize: Optional[int] = None


class ChatterBody(BaseModel):
    """The body object on a Chatter feed element or comment."""

    model_config = ConfigDict(extra="ignore")

    text: Optional[str] = None
    isRichText: Optional[bool] = None
    messageSegments: Optional[List[MessageSegment]] = None


class ChatterComment(BaseModel):
    """A comment or reply item from capabilities.comments.page.items."""

    model_config = ConfigDict(extra="ignore")

    id: Optional[str] = None
    user: Optional[ChatterUser] = None
    body: Optional[ChatterBody] = None
    parent: Optional[Dict[str, Any]] = None
    capabilities: Optional[Dict[str, Any]] = None


class ChatterElement(BaseModel):
    """A top-level Chatter feed element from the feedElements API."""

    model_config = ConfigDict(extra="ignore")

    id: Optional[str] = None
    type: Optional[str] = None
    feedElementType: Optional[str] = None
    createdDate: Optional[str] = None
    actor: Optional[ChatterUser] = None
    body: Optional[ChatterBody] = None
    header: Optional[Dict[str, Any]] = None
    capabilities: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Salesforce API row shapes
# ---------------------------------------------------------------------------

class _CustomFieldsRow(BaseModel):
    """A row whose custom field (``__c``) values are kept apart: None when the query selected none of them."""

    sf_custom_fields: dict[str, Any] | None = Field(default=None, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _keep_custom_fields(cls, data: Any) -> Any:  # noqa: ANN401
        if isinstance(data, dict):
            custom = {k: v for k, v in data.items() if isinstance(k, str) and k.endswith(salesforce_attributes.CUSTOM_SUFFIX)}
            if custom:
                return {**data, "sf_custom_fields": custom}
        return data


class SalesforceOpportunity(_CustomFieldsRow):
    """A row from the Salesforce Opportunity object."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    Id: Optional[str] = None
    Name: Optional[str] = None
    AccountId: Optional[str] = None
    Account: Optional[Dict[str, Any]] = None
    StageName: Optional[str] = None
    Amount: Optional[float] = None
    ExpectedRevenue: Optional[float] = None
    CloseDate: Optional[str] = None
    Probability: Optional[float] = None
    Type: Optional[str] = None
    OwnerId: Optional[str] = None
    IsWon: Optional[bool] = None
    IsClosed: bool | None = None
    IsDeleted: Optional[bool] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None
    Opportunities: Optional[Dict[str, Any]] = None
    latest_comment_epoch: Optional[int] = Field(None, alias="_latest_comment_epoch")


class SalesforceProduct(BaseModel):
    """A row from the Salesforce Product2 object."""

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    Name: Optional[str] = None
    ProductCode: Optional[str] = None
    Family: Optional[str] = None
    IsActive: Optional[bool] = None
    StockKeepingUnit: Optional[str] = None
    SystemModstamp: Optional[str] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None


class SalesforceCase(_CustomFieldsRow):
    """A row from the Salesforce Case object."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    Id: Optional[str] = None
    CaseNumber: Optional[str] = None
    Subject: Optional[str] = None
    Status: Optional[str] = None
    Priority: Optional[str] = None
    Type: Optional[str] = None
    AccountId: Optional[str] = None
    Owner: Optional[Dict[str, Any]] = None
    Contact: Optional[Dict[str, Any]] = None
    CreatedBy: Optional[Dict[str, Any]] = None
    IsDeleted: Optional[bool] = None
    IsClosed: bool | None = None
    SystemModstamp: Optional[str] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None
    latest_comment_epoch: Optional[int] = Field(None, alias="_latest_comment_epoch")


class SalesforceTask(_CustomFieldsRow):
    """A row from the Salesforce Task object."""

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    Subject: Optional[str] = None
    Status: Optional[str] = None
    Priority: Optional[str] = None
    TaskSubtype: Optional[str] = None
    WhatId: Optional[str] = None
    What: Optional[Dict[str, Any]] = None
    Owner: Optional[Dict[str, Any]] = None
    CreatedBy: Optional[Dict[str, Any]] = None
    ActivityDate: Optional[str] = None
    SystemModstamp: Optional[str] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None


class SalesforceContentVersion(BaseModel):
    """A row from the Salesforce ContentVersion object."""

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    ContentDocumentId: Optional[str] = None
    PathOnClient: Optional[str] = None
    Title: Optional[str] = None
    ContentSize: Optional[int] = None
    FileExtension: Optional[str] = None
    Checksum: Optional[str] = None
    LastModifiedDate: Optional[str] = None
    CreatedDate: Optional[str] = None


class SalesforceContact(BaseModel):
    """A row from the Salesforce Contact object."""

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    Email: Optional[str] = None
    FirstName: Optional[str] = None
    LastName: Optional[str] = None
    Phone: Optional[str] = None
    Title: Optional[str] = None
    Department: Optional[str] = None
    LeadSource: Optional[str] = None
    Description: Optional[str] = None
    Account: Optional[Dict[str, Any]] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None

class SalesforceAccount(BaseModel):
    """A row from the Salesforce Account object."""

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    Name: Optional[str] = None
    Type: Optional[str] = None
    Rating: Optional[str] = None
    Website: Optional[str] = None
    Industry: Optional[str] = None
    Ownership: Optional[str] = None
    Phone: Optional[str] = None
    DunsNumber: Optional[str] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None
    Opportunities: Optional[Dict[str, Any]] = None


class SalesforceLead(BaseModel):
    """A row from the Salesforce Lead object."""

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    FirstName: Optional[str] = None
    LastName: Optional[str] = None
    Email: Optional[str] = None
    Phone: Optional[str] = None
    Company: Optional[str] = None
    Title: Optional[str] = None
    Status: Optional[str] = None
    Rating: Optional[str] = None
    Industry: Optional[str] = None
    LeadSource: Optional[str] = None
    AnnualRevenue: Optional[float] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None
    ConvertedDate: Optional[str] = None
    ConvertedContactId: Optional[str] = None


class SalesforceLineItem(BaseModel):
    """A row from the Salesforce OpportunityLineItem object."""

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    OpportunityId: Optional[str] = None
    Product2: Optional[Dict[str, Any]] = None
    UnitPrice: Optional[float] = None
    Quantity: Optional[float] = None
    TotalPrice: Optional[float] = None
    IsDeleted: Optional[bool] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None


class SalesforceFeedRecord(BaseModel):
    """A FeedItem / FeedComment row used solely to accumulate the per-parent
    latest-comment epoch.  A reply or an edit moves the post's SystemModstamp, not its
    CreatedDate (seen live), so SystemModstamp wins when present."""

    model_config = ConfigDict(extra="ignore")

    ParentId: Optional[str] = None
    CreatedDate: Optional[str] = None
    SystemModstamp: Optional[str] = None


class SalesforceLinkedEntity(BaseModel):
    """The LinkedEntity sub-object inside a ContentDocumentLink row."""

    model_config = ConfigDict(extra="ignore")

    Type: Optional[str] = None


class SalesforceContentDocumentLink(BaseModel):
    """A row from the Salesforce ContentDocumentLink object.

    SOQL projection: SELECT ContentDocumentId, LinkedEntityId, LinkedEntity.Type
    """

    model_config = ConfigDict(extra="ignore")

    ContentDocumentId: Optional[str] = None
    LinkedEntityId: Optional[str] = None
    LinkedEntity: Optional[SalesforceLinkedEntity] = None


class SalesforceLineItemEdge(BaseModel):
    """An OpportunityLineItem row from the soldIn fan-out SOQL query.

    This projection returns Product2Id as a flat field, unlike SalesforceLineItem
    which uses a nested Product2 sub-select.  The two models are intentionally
    separate because their SOQL projections differ.

    SOQL projection: SELECT Id, OpportunityId, Product2Id, Quantity, UnitPrice,
                            TotalPrice, IsDeleted, CreatedDate, LastModifiedDate
    """

    model_config = ConfigDict(extra="ignore")

    Id: Optional[str] = None
    OpportunityId: Optional[str] = None
    Product2Id: Optional[str] = None
    Quantity: Optional[float] = None
    UnitPrice: Optional[float] = None
    TotalPrice: Optional[float] = None
    IsDeleted: Optional[bool] = None
    CreatedDate: Optional[str] = None
    LastModifiedDate: Optional[str] = None


class SoldInLineData(BaseModel):
    """Intermediate per-line-item data accumulated while building soldIn edges.

    One instance per OpportunityLineItem row; multiple rows for the same
    (Opportunity, Product2) pair are aggregated into a single SoldInEdgeData.
    """

    quantity: Optional[float] = None
    unitPrice: Optional[float] = None
    totalPrice: Optional[float] = None
    isDeleted: bool = False
    sourceCreatedAtTimestamp: Optional[int] = None
    sourceUpdatedAtTimestamp: Optional[int] = None


class SoldInEdgeData(BaseModel):
    """Graph edge payload for a soldIn (Product -> Deal) relationship.

    Serialised to a plain dict via `.model_dump(exclude_none=True)` before
    being handed to `batch_create_edges`, which expects `list[dict]`.
    """

    from_id: str
    from_collection: str
    to_id: str
    to_collection: str
    # None when no line has the value (a field left out of the query): Neo4j stores no list of nulls.
    quantities: Optional[List[Optional[float]]] = None
    unitPrices: Optional[List[Optional[float]]] = None
    totalPrices: Optional[List[Optional[float]]] = None
    isDeletedFlags: List[bool]
    createdAtTimestamp: Optional[int] = None
    updatedAtTimestamp: Optional[int] = None
    sourceUpdatedAtTimestamp: Optional[int] = None


# TypeVar for the generic stream helpers (_typed_pages, _filter_pages_by_last_modified).
# Bound to BaseModel so only validated Salesforce model instances flow through.
_SFModel = TypeVar("_SFModel", bound=BaseModel)
_T = TypeVar("_T")


# Sync point keys for incremental sync (time-based)
# Between syncs, how long the content stream and the reindex check trust an object's describe and its field rights.
_DESCRIBE_TTL_MS = 60 * 60 * 1000
# Ids in one IN list added to a record query: with every field that can select, it stays under Salesforce's 16 KB URI limit.
_IDS_PER_QUERY = 150
# What the discussion of a deal or case shows of a call logged there, and a deal of its tasks.
_LOGGED_CALL_FIELDS = frozenset({"task.subject", "task.description"})
# What the text of a deal or case says of other records: of calls and tasks, and a deal the names of its account's cases.
_SAID_OF_OTHERS = {
    "Opportunity": {"Task": _LOGGED_CALL_FIELDS, "Case": frozenset({"case.subject"})},
    "Case": {"Task": _LOGGED_CALL_FIELDS},
}
# Per kind of record, the hidden fields its last sync found, noted before it writes a record (_hidden_fields).
HIDDEN_FIELDS_SYNC_POINT_KEY = "hidden_fields"
USERS_SYNC_POINT_KEY = "users"
ROLES_SYNC_POINT_KEY = "roles"
USER_GROUPS_SYNC_POINT_KEY = "user_groups"
CONTACTS_SYNC_POINT_KEY = "contacts"
LEADS_SYNC_POINT_KEY = "leads"
PRODUCTS_SYNC_POINT_KEY = "products"
SOLD_IN_SYNC_POINT_KEY = "sold_in"
DEALS_SYNC_POINT_KEY = "deals"
CASES_SYNC_POINT_KEY = "cases"
TASKS_SYNC_POINT_KEY = "tasks"
FILES_SYNC_POINT_KEY = "files"
ACCOUNTS_SYNC_POINT_KEY = "accounts"
DISCUSSIONS_SYNC_POINT_KEY = "discussions"
FROZEN_USERS_SYNC_POINT_KEY = "frozen_users"
FILES_LAYOUT_SYNC_POINT_KEY = "files_layout"
# Parents whose older children a child step still owes a read: {"Task": [ids], "ContentVersion": [ids]}.
OWED_BACKFILL_SYNC_POINT_KEY = "owed_parent_backfill"
_CHILD_CHECKPOINTS = {"Task": TASKS_SYNC_POINT_KEY, "ContentVersion": FILES_SYNC_POINT_KEY}
# Files moved out of the org-wide files group into their parent's group (FILES_LAYOUT 2).
FILES_LAYOUT_VERSION = 2

def _accumulate_latest_feed_epoch(
    feed_records: List[SalesforceFeedRecord],
    latest_feed_epoch: Dict[str, int],
) -> None:
    """Fold a page of `(ParentId, SystemModstamp or CreatedDate)` rows into the running
    parent-id -> latest-epoch-ms map (per-parent max wins)."""
    for f in feed_records:
        parent_id = f.ParentId
        created_date = f.SystemModstamp or f.CreatedDate
        if not parent_id or not created_date:
            continue
        epoch = _parse_salesforce_timestamp(created_date)
        if epoch is None:
            continue
        if parent_id not in latest_feed_epoch or epoch > latest_feed_epoch[parent_id]:
            latest_feed_epoch[parent_id] = epoch


def _compose_soql_where(*conditions: str) -> str:
    """Compose 0–N condition strings into a single WHERE ... AND ... clause.

    Empty or whitespace-only conditions are ignored. Returns an empty string
    when no conditions are provided (caller appends ORDER BY / nothing directly).
    """
    non_empty = [c.strip() for c in conditions if c and c.strip()]
    return ("WHERE " + " AND ".join(non_empty)) if non_empty else ""


# Mirrors IN_CLAUSE_BATCH_SIZE / _EDGE_CHECK_BATCH used elsewhere in this module.
_DEFAULT_IN_LOOKUP_BATCH_SIZE = 500


async def _get_nodes_by_field_in_batched(
    tx_store: TransactionStore,
    collection: str,
    field: str,
    values: List[str],
    return_fields: Optional[List[str]] = None,
    batch_size: int = _DEFAULT_IN_LOOKUP_BATCH_SIZE,
) -> SalesforceRawPage:
    """Shard a `get_nodes_by_field_in` lookup into fixed-size chunks.

    A single AQL ``FILTER doc.<field> IN @values`` over a multi-thousand-element
    array degrades into a hash-join over a huge constant — slow, and not what
    ``IN`` is optimised for in ArangoDB. The SOQL paths already chunk
    ``IN (...)`` lookups via `_sanitize_soql_ids_batch`; this is the equivalent
    for the Arango-side lookup.

    Returns an empty list when *values* is empty so callers can drop their own
    ``if X else []`` guard. A failed read raises.

    The return type is ``SalesforceRawPage``: each element is a
    ``SalesforceRawRecord`` (``Dict[str, Any]`` under an alias).  Graph nodes are
    still heterogeneous — ``collection`` plus optional ``return_fields`` control
    which keys exist — so we do not normalize rows into Pydantic models in this
    helper; callers read fields with ``.get()`` / bracket access as needed.
    """
    if not values:
        return []
    # Same unstructured shape as SOQL raw rows; see alias block at top of file.
    merged: SalesforceRawPage = []
    for i in range(0, len(values), batch_size):
        chunk = values[i : i + batch_size]
        if not chunk:
            continue
        page = await tx_store.get_nodes_by_field_in(
            collection=collection,
            field=field,
            values=chunk,
            return_fields=return_fields,
            raise_on_error=True,
        )
        if page:
            merged.extend(page)
    return merged


def _date_bound_conditions(
    column: str,
    after_ms: Optional[int],
    before_ms: Optional[int],
) -> List[str]:
    """Build SOQL date-range conditions for a column from optional epoch bounds.

    Maps the framework's datetime filter shape onto SOQL:
    - is_after  → (start, None)   → ["{column} >= start"]
    - is_before → (None, end)     → ["{column} <= end"]
    - is_between→ (start, end)    → ["{column} >= start", "{column} <= end"]

    Returns an empty list when both bounds are None (no filter active).
    """
    conditions: List[str] = []
    if after_ms:
        conditions.append(f"{column} >= {to_soql_datetime(after_ms)}")
    if before_ms:
        conditions.append(f"{column} <= {to_soql_datetime(before_ms)}")
    return conditions


def _ts_in_bounds(
    ts: Optional[int],
    after_ms: Optional[int],
    before_ms: Optional[int],
) -> bool:
    """Python equivalent of `_date_bound_conditions` for in-memory filtering.

    Returns True when `ts` satisfies the bounds. A missing ts (None) fails the
    filter only if at least one bound is set; with no bounds the predicate is a
    no-op and returns True.
    """
    if after_ms is None and before_ms is None:
        return True
    if ts is None:
        return False
    if after_ms is not None and ts < after_ms:
        return False
    if before_ms is not None and ts > before_ms:
        return False
    return True


@ConnectorBuilder("Salesforce")\
    .in_group("Salesforce")\
    .with_description("Sync content from your Salesforce instance")\
    .with_categories(["CRM", "Sales"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Salesforce",
            authorize_url="https://login.salesforce.com/services/oauth2/authorize",
            token_url="https://login.salesforce.com/services/oauth2/token",
            redirect_uri="connectors/oauth/callback/Salesforce",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=[
                    "api",
                    "refresh_token",
                    "offline_access"
                ],
                agent=[]
            ),
            fields=[
                AuthField(
                    name="instance_url",
                    display_name="Salesforce Instance URL",
                    placeholder="https://yourcompany.my.salesforce.com",
                    description=(
                        "Your org's My Domain URL, shown in Salesforce Setup under My Domain. "
                        "Don't use login.salesforce.com: it only handles sign-in, and API calls to it fail."
                    ),
                    field_type="TEXT",
                    max_length=2048
                ),
                salesforce_login_url_field(),
                CommonFields.client_id("Salesforce Connected App"),
                CommonFields.client_secret("Salesforce Connected App")
            ],
            icon_path=IconPaths.connector_icon(Connectors.SALESFORCE.value),
            app_group="Salesforce",
            app_description="OAuth application for accessing Salesforce API",
            app_categories=["CRM", "Sales"],
            token_access_type="offline"
        )
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.SALESFORCE.value))
        .add_documentation_link(DocumentationLink(
            "Salesforce OAuth Setup",
            "https://help.salesforce.com/s/articleView?id=sf.remoteaccess_oauth_web_server_flow.htm",
            "setup"
        ))
        .add_filter_field(CommonFields.modified_date_filter("Filter content by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter content by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(False)
    )\
    .build_decorator()
class SalesforceConnector(SalesforcePermissionsMixin, BaseConnector):
    """
    Connector for synchronizing data from a Salesforce instance.
    Syncs roles, users, and permissions.
    """
    salesforce_instance_url: str

    def _get_parent_org_id(self) -> str | None:
        """EE override: returns this connector's org_id for parentOrgId graph filters."""
        return None

    def _create_person(self, **kwargs) -> Person:
        """EE override: injects org_id for tenant isolation on Person nodes."""
        return Person(**kwargs)

    async def _own_external_orgs(self, tx_store: TransactionStore, nodes: list[dict]) -> list[dict]:
        """The account organisations among ``nodes`` this connector's org may
        reuse by name, in order: those recording it as parentOrgId
        (`_create_org`), and ones written before that was recorded which the
        org reaches through its own prospect or customer edge (the next upsert
        stamps them). An unstamped node none of its edges reaches may be
        another org's, so it is never reused. A failed edge read raises: read
        as "no edges", it would duplicate every unstamped account."""
        org_id = self.data_entities_processor.org_id
        nodes = [n for n in nodes if n.get("isExternal") is True and n.get("parentOrgId") in (None, org_id)]
        if not any(n.get("parentOrgId") is None for n in nodes):
            return nodes
        owned = await self._account_org_owners(tx_store)
        return [n for n in nodes if n.get("parentOrgId") is not None or (n.get("_key") or n.get("id")) in owned]

    async def _account_org_owners(self, tx_store: TransactionStore) -> dict[str, set[str | None]]:
        """The organisations this org's own prospect or customer edges reach, each
        with the Salesforce account ids those edges record."""
        owner = f"{CollectionNames.ORGS.value}/{self.data_entities_processor.org_id}"
        owners: dict[str, set[str | None]] = {}
        for collection in (CollectionNames.PROSPECT.value, CollectionNames.CUSTOMER.value):
            for edge in await tx_store.get_edges_from_node(owner, collection, raise_on_error=True):
                key = str(edge.get("_to") or "").split("/", 1)[-1]
                owners.setdefault(key, set()).add(edge.get("externalId"))
        return owners

    def _create_org(self, **kwargs) -> Org:
        """An account's external organisation, recording the org it belongs to
        as parentOrgId, which scopes the organisation entity to that org."""
        return Org(**{"parent_org_id": self.data_entities_processor.org_id, **kwargs})

    def __init__(
        self,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str = "",
        created_by: str = "",
    ) -> None:
        super().__init__(
            SalesforceApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

        self.connector_name = Connectors.SALESFORCE
        self.connector_id = connector_id

        # Sync point for incremental user sync (time-based)
        self.user_sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=self.data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.USERS,
            data_store_provider=self.data_store_provider,
        )
        # Sync point for incremental sync of roles, groups, contacts, leads, products, opportunities, cases, tasks
        self.records_sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=self.data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=self.data_store_provider,
        )

        # Data source and configuration
        self.data_source: Optional[SalesforceDataSource] = None
        self.api_version = DEFAULT_API_VERSION

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

        # On a full sync, the ids of the deals, cases, products and tasks this run wrote:
        # their tasks and files are kept, and nothing hangs under a parent the run left
        # out (the stored graph still links it until the run ends). None on incremental runs.
        self._full_run_parents: Optional[set[str]] = None
        self._moved_parents: set[str] = set()
        # Per sync: whether each child step had a checkpoint when the sync started (_owe_children).
        self._children_tracked: dict[str, bool] = {}
        # The record step running, and the sync's skipped-row count when it started (_run_step).
        self._step: tuple[str, int] = ("", 0)
        # What this sync could not do (reported when it ends), and whether it read everything
        # it was asked to (a full sync that skipped a record must not unlink it).
        self._problems = SyncProblems()
        self._read_everything = True
        # A user whose access could not be read kept stored grants: the licence gate must not lift on this run.
        self.kept_unread_access = False
        # The object types this sync could not read; the run fails once every other step has run.
        self._failed_steps: list[str] = []
        self._failed_objects: set[str] = set()
        # Each object's describe answer for this sync (None: unreadable), to select only readable fields.
        self._describes: dict[str, tuple[int, dict[str, Any]]] = {}
        # Custom fields kept as record attributes this sync (``_load_attribute_fields``): the fetched ones by
        # qualified name, every definition, the multi-select picklists, and whether values are read at all.
        self._attribute_fields: dict[str, Any] = {}
        self._attribute_definitions: tuple[Any, ...] = ()
        self._attribute_multi: frozenset[str] = frozenset()
        self._attribute_fields_read = False
        # The objects whose describe lists no custom field the catalog keeps: their rows carry no values at all.
        self._attribute_bare: frozenset[str] = frozenset()
        # When the field rights were read, and what they say (field_security.py).
        self._field_security: tuple[int, FieldSecurity] | None = None
        # Of the record step running: the hidden fields its checkpoint names (None: it need not say), and what it wrote
        # so far when it writes every record again because they changed (_since; None: it does not).
        self._step_hidden: list[str] | None = None
        self._rewritten: set[str] | None = None
        # Set when a paged query ended with "more" but no URL to continue, so what it read is a cut.
        self._soql_cut = False
        # This run's user listing, for the authenticator's link; None until the user sync builds one.
        self._user_listing: SourceUserListing | None = None

        # Shared HTTP client; created in init(), closed in cleanup().
        # Re-using a single client avoids per-call TCP connection overhead.
        self._http_client: Optional[httpx.AsyncClient] = None

    async def _get_api_version(self) -> str:
        """Get API version from config or use default."""
        try:
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config"
            )
            if config and config.get("apiVersion"):
                return str(config.get("apiVersion"))
        except SecretUnavailable:
            raise
        except Exception:
            pass
        return self.api_version

    async def _soql_query_paginated(
        self,
        api_version: str,
        q: str,
        queryAll: bool = False,
    ) -> SalesforceRawPageStream:
        """Stream a paginated SOQL query, yielding one Salesforce response page per yield.

        Each yielded value is the `records` list for a single Salesforce page (typically
        ~200 rows by API default). Callers iterate with `async for page in ...` and process
        each page independently — no full result set is ever held in memory by this helper.

        Raises:
            HTTPException (or RuntimeError when Salesforce gave no status) on any API
                failure — initial query or any pagination page. The generator stops;
                callers must not advance sync-point cursors when this generator raises.
        """
        if not self.data_source:
            raise connector_not_ready(self.display_name)

        if queryAll:
            response = await self.data_source.soql_query_all(api_version=api_version, q=q)
        else:
            response = await self.data_source.soql_query(api_version=api_version, q=q)

        if not response.success:
            self._raise_failed_request(response, "SOQL query", q[:300])

        yield self._soql_records(response)

        while not response.data.get("done", True):
            next_url = response.data.get("nextRecordsUrl")
            if not next_url:
                self._soql_cut = True
                break
            response = await self.data_source.soql_query_next(next_url=next_url)
            if not response.success:
                self._raise_failed_request(response, "SOQL pagination", next_url)
            yield self._soql_records(response)

    def _soql_records(self, response: SalesforceResponse) -> list[SalesforceRawRecord]:
        """The records of one query page. A page without its ``records``, or that does not say whether
        it is the last (``done``), marks the query as cut."""
        records = response.data.get("records")
        if not isinstance(records, list) or not isinstance(response.data.get("done"), bool):
            self._soql_cut = True
            self.logger.warning("A Salesforce query page has no records list or does not say whether more follow")
        return list(records or [])

    def _raise_failed_request(self, response: SalesforceResponse, what: str, where: str) -> None:
        """Log what Salesforce answered, then raise the stream error for its status from the
        answer itself, so a sync can still tell the API limit from a missing permission.

        Salesforce reports a spent allowance as REQUEST_LIMIT_EXCEEDED: 403 for the org's daily
        API requests, 503 for Chatter's per-user hourly limit. Both are a rate limit (429), so
        the indexer waits and reads again instead of treating it as a missing permission or an
        outage."""
        status = getattr(response, "status_code", None)
        answer = SalesforceRequestFailed(status, getattr(response, "message", None) or getattr(response, "error", None))
        retry_after = None
        # Neither the query nor Salesforce's message: an INVALID_FIELD or MALFORMED_QUERY answer quotes the query.
        fields = {"request": what, "status": status, "error_code": answer.error_code}
        if answer.error_code == "REQUEST_LIMIT_EXCEEDED":
            if status == HttpStatusCode.SERVICE_UNAVAILABLE.value:
                retry_after = 3600  # Chatter's limit is per hour
            status = HttpStatusCode.TOO_MANY_REQUESTS.value
            log_event(self.logger, "salesforce.request.refused", level=logging.WARNING, **fields)
        else:
            log_event(self.logger, "salesforce.request.failed", level=logging.WARNING, **fields)
        try:
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector=self.display_name,
                status=status,
                message=f"{what} failed: {getattr(response, 'error', '')}",
                retry_after=retry_after,
            )
        except Exception as mapped:
            raise mapped from answer

    async def _complete_child_list(self, child: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """A nested (parent-to-child) query result with every row: Salesforce returns a long
        child list with ``done: false`` and its own ``nextRecordsUrl``. A page that fails raises."""
        if not isinstance(child, dict) or child.get("done", True) or not child.get("nextRecordsUrl"):
            return child
        if not self.data_source:
            raise connector_not_ready(self.display_name)
        records = list(child.get("records") or [])
        next_url = child.get("nextRecordsUrl")
        while next_url:
            response = await self.data_source.soql_query_next(next_url=next_url)
            if not response.success or not isinstance(response.data, dict):
                self._raise_failed_request(response, "Nested SOQL page", next_url)
            records.extend(response.data.get("records") or [])
            next_url = None if response.data.get("done", True) else response.data.get("nextRecordsUrl")
        return {**child, "records": records, "done": True, "nextRecordsUrl": None}

    @staticmethod
    async def _typed_pages(
        raw_pages: SalesforceRawPageStream,
        model_cls: Type[_SFModel],
    ) -> AsyncGenerator[List[_SFModel], None]:
        """Wrap a raw-dict page generator into a typed-record page generator.

        Used at orchestrator call sites that read directly from `_soql_query_paginated`
        (no `_get_updated_X` helper in between) but feed a `_sync_X` consumer that
        expects already-validated Pydantic instances.
        """
        async for page in raw_pages:
            yield [model_cls.model_validate(r) for r in page]

    async def _fetch_first_record(
        self,
        api_version: str,
        soql: str,
        queryAll: bool = False,
    ) -> Optional[SalesforceRawRecord]:
        """Drain a paginated SOQL stream and return the first record (or None).

        Convenience wrapper for "fetch one record by id" patterns that don't need
        to hold the full result page in scope.  Raises if the underlying SOQL fails.
        """
        async for page in self._soql_query_paginated(
            api_version=api_version, q=soql, queryAll=queryAll,
        ):
            if page:
                return page[0]
        return None

    @staticmethod
    async def _filter_pages_by_last_modified(
        typed_pages: AsyncGenerator[List[_SFModel], None],
        updated_after_ms: Optional[int],
        updated_before_ms: Optional[int],
    ) -> AsyncGenerator[List[_SFModel], None]:
        """Apply the `_ts_in_bounds` filter on `LastModifiedDate` to each page in the
        stream.  Used after `_get_updated_deal` / `_get_updated_case` to drop rows
        resurfaced by the FeedItem/FeedComment OR-branches that fall outside the
        configured updated_at window."""
        async for page in typed_pages:
            kept = [
                row for row in page
                if _ts_in_bounds(
                    _parse_salesforce_timestamp(row.LastModifiedDate),
                    updated_after_ms,
                    updated_before_ms,
                )
            ]
            if kept:
                yield kept

    def _in_run_scope(self, parent_ids: set[str]) -> set[str]:
        """The parents a child may hang under this run (see ``_full_run_parents``)."""
        if self._full_run_parents is None:
            return parent_ids
        return {p for p in parent_ids if p in self._full_run_parents}

    def _note_written(self, records: list[Record]) -> None:
        for written in (self._full_run_parents, self._rewritten):
            if written is not None:
                written.update(r.external_record_id for r in records if r.external_record_id)

    def _note_moves(self, stored_by_ext: dict[str, dict[str, Any]], records: list[Record]) -> set[str]:
        """Remember the records whose group changed: their files are filed under them."""
        moved = {
            record.external_record_id for record in records
            if (stored := stored_by_ext.get(record.external_record_id))
            and stored.get("externalGroupId") != record.external_record_group_id
        }
        self._moved_parents |= moved
        return moved

    def _unchanged(self, stored: Optional[dict[str, Any]], record: Record) -> bool:
        """A record re-read inside the checkpoint overlap that Salesforce did not change.

        Only on incremental runs: a full sync must write every record it reads, or the
        platform unlinks it as unseen once the sync ends."""
        if self._full_run_parents is not None or self._rewritten is not None:
            return False
        if not stored or not record.external_revision_id:
            return False
        return (
            stored.get("externalRevisionId") == record.external_revision_id
            and stored.get("externalGroupId") == record.external_record_group_id
            and stored.get("recordName") == record.record_name
            and stored.get("externalParentId") == record.parent_external_record_id
            and not stored.get("isDeleted")
            # Values the record does not hold yet (a run that could not read them stored it without).
            # A cleared map is stored as no field (``encode_map``), so absent reads as empty.
            and (record.source_attributes is None
                 or (entities.parse_source_attributes(stored.get("sourceAttributes")) or {}) == record.source_attributes)
        )

    async def init(self) -> bool:
        """
        Initializes the Salesforce client using credentials from the config service.

        Returns:
            True if initialization was successful, False otherwise
        """
        try:
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config"
            )
            if not config:
                self.logger.error("Salesforce configuration not found.")
                return False

            credentials_config = config.get("credentials", {})
            auth_config = config.get("auth", {})
            oauth_config_id = auth_config.get("oauthConfigId")

            oauth_config = await self._fetch_oauth_config_by_id(
                oauth_config_id=oauth_config_id,
                connector_type=Connectors.SALESFORCE.value,
                auth_config=auth_config,
            )

            # Extract access token and instance URL
            auth_config_data = oauth_config.get("config")
            access_token = credentials_config.get("access_token")
            refresh_token = credentials_config.get("refresh_token")
            instance_url = auth_config_data.get("instance_url")

            if not access_token:
                self.logger.error("Salesforce access token not found in configuration.")
                return False
            if not instance_url:
                self.logger.error("Salesforce instance URL not found in configuration.")
                return False
            # API calls go only to the saved Instance URL host, which must be a Salesforce
            # host. Apps saved before this check are checked again here.
            try:
                instance_url = normalize_salesforce_instance_url(instance_url)
            except ValueError:
                self.logger.error("Salesforce instance URL is not a Salesforce host; refusing to connect.")
                return False

            # Initialize Salesforce client
            self.api_version = config.get("apiVersion", DEFAULT_API_VERSION)
            salesforce_config = SalesforceConfig(
                instance_url=instance_url,
                access_token=access_token,
                api_version=self.api_version,
                refresh_token=refresh_token
            )

            try:
                client = SalesforceClient.build_with_config(salesforce_config)
            except ValueError as e:
                self.logger.error(f"Failed to initialize Salesforce client: {e}", exc_info=True)
                return False

            self.data_source = SalesforceDataSource(client)
            self.salesforce_instance_url = instance_url

            self._http_client = guarded_async_client()

            self.logger.info("Salesforce client initialized successfully.")
            return True

        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.error(f"Failed to initialize Salesforce client: {e}", exc_info=True)
            return False

    async def test_connection_and_access(self) -> bool:
        """
        Tests the connection to Salesforce by attempting to query the API.

        Returns:
            True if connection test was successful, False otherwise
        """
        if not self.data_source:
            self.logger.error("Salesforce data source not initialized")
            return False

        try:
            api_version = await self._get_api_version()
            response = await self.data_source.limits(version=api_version)
            if response.success:
                self.logger.info("Salesforce connection test successful.")
                return True
            else:
                self.logger.error(f"Salesforce connection test failed: {response.error}")
                return False

        except Exception as e:
            if is_source_outage(e):
                raise
            self.logger.error(f"Salesforce connection test failed: {e}", exc_info=True)
            return False

    async def _reinitialize_token_if_needed(self) -> bool:
        """
        Call a basic API using the data source; if the response is 401 Unauthorized,
        perform token refresh via TokenRefreshService and re-initialize the connector.

        Returns:
            True if no reinit was needed (API succeeded) or reinit succeeded;
            False if data source is not initialized, or 401 was received but refresh failed.
        """
        self.logger.debug("Checking the Salesforce access token")

        if not self.data_source:
            self.logger.warning("Salesforce data source not initialized; cannot reinitialize token.")
            return False

        try:
            api_version = await self._get_api_version()
            response = await self.data_source.limits(version=api_version)
        except Exception as e:
            self.logger.warning(f"Salesforce limits API call failed: {e}")
            return False

        if response.success:
            self.logger.debug(f"Salesforce access token still active for connector {self.connector_id}")
            return True

        if response.status_code != HttpStatusCode.UNAUTHORIZED.value:
            return False

        self.logger.debug(f"Salesforce API returned 401 for connector {self.connector_id}; attempting token refresh.")
        refresh_service = startup_service.get_token_refresh_service()
        if not refresh_service:
            self.logger.error("Token refresh service not available; cannot reinitialize token.")
            return False

        try:
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config"
            )
            if not config:
                self.logger.error("Connector config not found; cannot refresh token.")
                return False
            refresh_token = (config.get("credentials") or {}).get("refresh_token")
            if not refresh_token:
                self.logger.warning("No refresh token in connector config; cannot refresh.")
                return False
            connector_type = (
                self.connector_name.value
                if hasattr(self.connector_name, "value")
                else str(self.connector_name)
            )
            await refresh_service._perform_token_refresh(
                self.connector_id, connector_type, refresh_token
            )
        except SecretUnavailable:
            raise
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_CHECK_FAILED, e)
            return False

        # Re-initialize the connector so the data source uses the new token
        try:
            return await self.init()
        except Exception as e:
            self.logger.error(f"Re-initialization after token refresh failed: {e}", exc_info=True)
            return False

    async def get_signed_url(self, record: Record) -> Optional[str]:
        """
        Get a signed URL for accessing a Salesforce record.

        For FILE records: returns the shepherd version download URL in the format
        {instance_url}/sfc/servlet.shepherd/version/download/{content_version_id}
        where content_version_id is taken from record.external_revision_id.

        For other records: returns the web URL {instance_url}/{external_record_id}.

        Args:
            record: The record to get URL for

        Returns:
            The download/web URL of the record or None
        """
        if not record.external_record_id:
            return None
        if record.record_type == RecordType.FILE and record.external_revision_id:
            base = (self.salesforce_instance_url or "").rstrip("/")
            return f"{base}/sfc/servlet.shepherd/version/download/{record.external_revision_id}"
        return f"{self.salesforce_instance_url}/{record.external_record_id}"

    async def _get_access_token(self) -> Optional[str]:
        """Fetch current access token from connector config (for authenticated API calls)."""
        try:
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config"
            )
            if not config:
                return None
            return config.get("credentials", {}).get("access_token")
        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.error(f"Failed to get access token: {e}")
            return None

# ============================= STREAMINGS CONTENT FROM SALESFORCE =============================

    async def _stream_salesforce_file_content(self, record: Record) -> AsyncGenerator[bytes, None]:
        """
        Stream file content from Salesforce ContentVersion VersionData API.

        Uses record.external_revision_id (ContentVersion Id) and Bearer token auth.
        Same REST path as data_source.s_object_blob_retrieve(record_id, "ContentVersion", version, "VersionData"),
        but we stream with aiohttp here because the data source's _execute_request parses responses as JSON;
        VersionData is binary, and we need chunked streaming for create_stream_record_response.
        """
        if not record.external_revision_id:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="File record has no version id (external_revision_id)"
            )
        access_token = await self._get_access_token()
        if not access_token:
            raise connector_not_ready(self.display_name)
        api_version = await self._get_api_version()
        base = (self.salesforce_instance_url or "").rstrip("/")
        path = f"/services/data/v{api_version}/sobjects/ContentVersion/{record.external_revision_id}/VersionData"
        url = f"{base}{path}"
        timeout = httpx.Timeout(FILE_STREAM_TIMEOUT_TOTAL_S, connect=FILE_STREAM_CONNECT_TIMEOUT_S)
        http_client = self._http_client or guarded_async_client()
        owns_client = http_client is not self._http_client
        try:
            async with http_client.stream(
                "GET",
                url,
                headers={"Authorization": f"Bearer {access_token}"},
                follow_redirects=True,
                timeout=timeout,
            ) as response:
                if response.status_code != HttpStatusCode.SUCCESS.value:
                    body = (await response.aread()).decode(errors="replace")
                    self.logger.error(
                        f"Salesforce VersionData request failed: {response.status_code} {body[:500]}"
                    )
                    raise map_source_status(
                        response.status_code,
                        connector=self.display_name,
                        retry_after=response.headers.get("Retry-After"),
                    )
                async for chunk in response.aiter_bytes(STREAM_CHUNK_SIZE):
                    yield chunk
        except (httpx.HTTPError, AddressNotAllowedError) as e:
            self.logger.error(f"Error streaming Salesforce file {record.id}: {e}")
            raise to_stream_error(e, connector=self.display_name) from e
        finally:
            if owns_client:
                await http_client.aclose()

    async def _message_segments_to_html(self, segments: List[MessageSegment]) -> str:
        """
        Convert Chatter messageSegments to HTML, fetching InlineImage segments
        as base64 data URIs so the content is self-contained.
        """
        html_parts = []

        for seg in segments:
            seg_type = seg.type

            if seg_type == "MarkupBegin":
                html_tag = seg.htmlTag or "span"
                html_parts.append(f"<{html_tag}>")

            elif seg_type == "MarkupEnd":
                html_tag = seg.htmlTag or "span"
                # MarkupEnd text often contains the newline, include it
                html_parts.append(f"</{html_tag}>")

            elif seg_type == "Text":
                text = seg.text or ""
                html_parts.append(text)

            elif seg_type == "InlineImage":
                alt = seg.altText or ""
                file_url = seg.url or ""  # e.g. /services/data/v59.0/connect/files/{id}/content?versionNumber=1
                image_url = f"{self.salesforce_instance_url}{file_url}"
                b64_data_uri = await self._fetch_file_as_base64_uri(image_url)
                if b64_data_uri:
                    html_parts.append(f'<img alt="{alt}" src="{b64_data_uri}" />')
                else:
                    html_parts.append(f'<img alt="{alt}" src="" />')

            elif seg_type == "EntityLink":
                text = seg.text or ""
                ref = seg.reference or {}
                url = ref.get("url") or ""
                html_parts.append(f'<a href="{url}">{text}</a>')

            elif seg_type in ("FieldChange", "FieldChangeName", "FieldChangeValue"):
                text = seg.text or ""
                html_parts.append(text)

            else:
                # Fallback: just use text if present
                text = seg.text or ""
                html_parts.append(text)

        return "".join(html_parts)

    async def _get_next_page(self, next_url: str, pages_seen: set[str], parent_id: str) -> SalesforceResponse:
        """GET a Connect API ``nextPageUrl``. Its page token is in the query string, which the
        HTTP client drops unless it is passed as params; a URL that comes back a second time
        would page forever, so it fails the read instead."""
        if next_url in pages_seen:
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector=self.display_name,
                status=None,
                message=f"Chatter paging for {parent_id} returned a page it had already returned",
            )
        pages_seen.add(next_url)
        split = urlsplit(next_url)
        return await self.data_source._execute_request(
            method="GET",
            path=split.path,
            params=dict(parse_qsl(split.query, keep_blank_values=True)) or None,
            body=None,
            content_type="application/json",
        )

    def _raise_feed_error(self, resp: SalesforceResponse, parent_id: str) -> None:
        self._raise_failed_request(resp, "Chatter feed read", parent_id)

    def _raise_unless_no_feed(self, resp: SalesforceResponse, parent_id: str) -> None:
        """A record whose object has no feed answers 400 or 404, and an org without Chatter
        answers 403: it has no discussion. Anything else (a 5xx, the API limit, which is also
        a 403, a dropped connection) fails the read."""
        status = getattr(resp, "status_code", None)
        detail = f"{getattr(resp, 'message', '') or ''} {getattr(resp, 'error', '') or ''}"
        feature_off = status == HttpStatusCode.FORBIDDEN.value and "REQUEST_LIMIT_EXCEEDED" not in detail
        if status in (HttpStatusCode.BAD_REQUEST.value, HttpStatusCode.NOT_FOUND.value) or feature_off:
            self.logger.debug("No Chatter feed for %s (%s)", parent_id, status)
            return
        self._raise_feed_error(resp, parent_id)

    async def _complete_comment_pages(self, element: "ChatterElement", parent_id: str) -> None:
        """Read the comments Salesforce left out of a feed element, oldest pages last."""
        caps = element.capabilities or {}
        page = (caps.get("comments") or {}).get("page") or {}
        next_url = page.get("nextPageUrl")
        if not next_url:
            return
        items = list(page.get("items") or [])
        seen = {c.get("id") for c in items if isinstance(c, dict)}
        pages_seen: set[str] = set()
        while next_url:
            more = await self._get_next_page(next_url, pages_seen, parent_id)
            if not more.success or not isinstance(more.data, dict):
                self._raise_feed_error(more, parent_id)
            for c in more.data.get("items") or []:
                if isinstance(c, dict) and c.get("id") not in seen:
                    seen.add(c.get("id"))
                    items.append(c)
            next_url = more.data.get("nextPageUrl")
        items.sort(key=lambda c: (c.get("createdDate") or "", c.get("id") or ""))
        page["items"] = items
        page["nextPageUrl"] = None

    # Inline images larger than this are skipped to protect heap memory.
    _MAX_INLINE_IMAGE_BYTES: int = 10 * 1024 * 1024  # 10 MB

    async def _get_capped(
        self, http_client: httpx.AsyncClient, url: str, headers: dict[str, str],
    ) -> tuple[Optional[bytes], int, httpx.Headers]:
        """GET ``url``, reading at most _MAX_INLINE_IMAGE_BYTES (body None when larger)."""
        limit = self._MAX_INLINE_IMAGE_BYTES
        async with http_client.stream("GET", url, headers=headers, follow_redirects=True) as response:
            if response.status_code != 200:
                return b"", response.status_code, response.headers
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit:
                return None, response.status_code, response.headers
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes(STREAM_CHUNK_SIZE):
                total += len(chunk)
                if total > limit:
                    return None, response.status_code, response.headers
                chunks.append(chunk)
            return b"".join(chunks), response.status_code, response.headers

    async def _fetch_file_as_base64_uri(self, full_url: str) -> Optional[str]:
        """
        Fetch a Salesforce file by its URL and return a base64 data URI.
        - file-asset-public URLs: fetched without auth (CDN-hosted public assets)
        - connect/files URLs: fetched with Bearer token (API-protected files)

        Files larger than _MAX_INLINE_IMAGE_BYTES are skipped (returns None).
        """
        if not full_url or not self.data_source:
            return None

        try:
            is_public_asset = "file-asset-public" in full_url
            is_api_file = "/connect/files/" in full_url or "/services/data/" in full_url

            headers = {}
            if is_api_file and not is_public_asset:
                access_token = await self._get_access_token()
                if not access_token:
                    return None
                headers["Authorization"] = f"Bearer {access_token}"

            http_client = self._http_client or guarded_async_client()
            raw, status, response_headers = await self._get_capped(http_client, full_url, headers)

            # If public fetch 404s, retry once with an auth token
            if status == 404 and is_public_asset:
                access_token = await self._get_access_token()
                if not access_token:
                    return None
                raw, status, response_headers = await self._get_capped(
                    http_client, full_url, {"Authorization": f"Bearer {access_token}"},
                )

            if status != 200:
                return None
            if raw is None:
                self.logger.warning("Skipping oversized inline image: %s", full_url)
                return None

            content_type = response_headers.get("Content-Type", "")

            # Determine mime type: prefer Content-Type header, fallback to magic bytes
            if "image/jpeg" in content_type or "image/jpg" in content_type:
                mime = "image/jpeg"
            elif "image/gif" in content_type:
                mime = "image/gif"
            elif "image/webp" in content_type:
                mime = "image/webp"
            elif "image/png" in content_type:
                mime = "image/png"
            elif raw[:2] == b'\xff\xd8':
                mime = "image/jpeg"
            elif raw[:4] == b'\x89PNG':
                mime = "image/png"
            elif raw[:3] == b'GIF':
                mime = "image/gif"
            else:
                mime = "image/png"

            b64 = base64.b64encode(raw).decode("utf-8")
            return f"data:{mime};base64,{b64}"

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching file as base64 URI: {e}")
            return None
    
    async def _fetch_and_build_discussion_block_groups(
        self,
        parent_id: str,
        start_index: int,
        weburl: Optional[str] = None,
        sobject: str = "Opportunity",
    ) -> List[BlockGroup]:
        """
        Fetch Chatter feed via REST API and build discussion BlockGroups.
        Combines fetching and building into a single function.

        A change of a field that somebody who can read the record may not see is left out, and so is what a
        logged call says in a hidden field of its task (``_hidden_fields``).
        """
        if not self.data_source:
            return []

        api_version = await self._get_api_version()

        # --- Fetch all pages ---
        all_elements: List[ChatterElement] = []

        resp = await self.data_source.record_feed_elements(
            record_group_id=parent_id,
            version=api_version,
        )
        if resp.success and not resp.data:
            return []
        if not resp.success:
            self._raise_unless_no_feed(resp, parent_id)
            return []

        all_elements.extend(
            [ChatterElement.model_validate(e) for e in (resp.data.get("elements") or [])]
        )

        next_page_url = resp.data.get("nextPageUrl")
        pages_seen: set[str] = set()
        while next_page_url:
            paged_resp = await self._get_next_page(next_page_url, pages_seen, parent_id)
            if not paged_resp.success or not paged_resp.data:
                # A page that did not come back is not the end of the feed: indexing what
                # was read so far would store the record as complete without it.
                self._raise_feed_error(paged_resp, parent_id)
            all_elements.extend(
                [ChatterElement.model_validate(e) for e in (paged_resp.data.get("elements") or [])]
            )
            next_page_url = paged_resp.data.get("nextPageUrl")

        hidden = await self._hidden_fields(api_version, sobject)
        everyone_sees = None if hidden is None else names_everyone_sees(
            sobject, await self._describe(api_version, sobject, required=True), hidden)
        hidden_of_calls = (hidden or frozenset()) & _LOGGED_CALL_FIELDS

        # Salesforce embeds only the latest comments of each post (3 by default); the rest
        # are read page by page from capabilities.comments.page.nextPageUrl.
        for element in all_elements:
            await self._complete_comment_pages(element, parent_id)

        # --- Helpers ---

        def _author_from_user(user: Optional[ChatterUser]) -> str:
            if not user:
                return ""
            return (user.name or user.displayName or "").strip()

        def _get_tracked_changes(element: ChatterElement) -> List[TrackedChange]:
            caps = element.capabilities or {}
            tc = caps.get("trackedChanges") or {}
            return [TrackedChange.model_validate(c) for c in (tc.get("changes") or [])]

        def _get_comments(element: Any) -> List[ChatterComment]:
            caps = element.capabilities or {}
            comments_cap = caps.get("comments") or {}
            page = comments_cap.get("page") or {}
            return [ChatterComment.model_validate(c) for c in (page.get("items") or [])]

        def _get_feed_files(element: ChatterElement) -> List[ChatterFile]:
            caps = element.capabilities or {}
            files_cap = caps.get("files") or {}
            return [ChatterFile.model_validate(f) for f in (files_cap.get("items") or [])]

        def _tracked_changes_to_text(changes: List[TrackedChange]) -> str:
            lines = []
            for tc in changes:
                fn = tc.fieldName or ""
                ov = str(tc.oldValue) if tc.oldValue is not None else ""
                nv = str(tc.newValue) if tc.newValue is not None else ""
                lines.append(f"{fn}: {ov} → {nv}")
            return "\n".join(lines)

        def _get_call_log_post_data(element: ChatterElement) -> Optional[str]:
            """
            Build the markdown content for a CallLogPost feed element.

            Salesforce stores call log content in capabilities.enhancedLink:
              - title:       the subject of the logged call (may be null — fall back
                             to the first EntityLink text in header.messageSegments)
              - description: the full call notes body

            Returns a formatted markdown string, or None if this element is not a
            CallLogPost or has no usable content.
            """
            if element.type != "CallLogPost":
                return None

            caps = element.capabilities or {}
            enhanced_link = caps.get("enhancedLink") or {}

            # Title: prefer enhancedLink.title, fall back to first EntityLink in header
            title: str = (enhanced_link.get("title") or "").strip()
            if "task.subject" in hidden_of_calls:
                title = ""
            elif not title:
                header = element.header or {}
                for seg in header.get("messageSegments") or []:
                    if seg.get("type") == "EntityLink":
                        title = (seg.get("text") or "").strip()
                        break

            description: str = (enhanced_link.get("description") or "").strip()
            if "task.description" in hidden_of_calls:
                description = ""

            if not title and not description:
                return "" if hidden_of_calls else None  # the post's body can repeat what is hidden

            parts = []
            if title:
                parts.append(f"**{title}**")
            if description:
                # description is plain text with \r\n line endings — normalise to markdown
                parts.append(html_to_markdown(description.replace("\r\n", "\n")))

            return "\n\n".join(parts)

        def _get_comment_files(comment: ChatterComment) -> List[ChatterFile]:
            """
            Extract all file attachments from a comment or reply.
            Prefers capabilities.files.items (multiple files), falls back to
            capabilities.content (single file, older-style attachment).
            """
            caps = comment.capabilities or {}

            file_items = (caps.get("files") or {}).get("items") or []
            if file_items:
                return [ChatterFile.model_validate(f) for f in file_items]

            # Single-file fallback — normalise to a list for uniform handling
            content = caps.get("content")
            if content and isinstance(content, dict) and content.get("id"):
                return [ChatterFile.model_validate(content)]

            return []

        async def _process_body(body: Optional[ChatterBody]) -> str:
            """
            Convert a Chatter body dict to markdown.
            Prefers messageSegments (to capture InlineImages) over plain text.
            """
            if not body:
                return ""

            segments = body.messageSegments or []
            is_rich = body.isRichText or False

            if segments and is_rich:
                # Build HTML from segments (images become base64 data URIs)
                html = await self._message_segments_to_html(segments)
                return await html_to_markdown_async(html) if html else ""
            else:
                # Plain text fallback
                plain = (body.text or "").strip()
                if plain:
                    converted = await self._process_html_images(plain)
                    return await html_to_markdown_async(converted) if converted else ""
                return ""

        def _prepend_ts(data: str, ts: Optional[str]) -> str:
            if ts:
                return f"*{ts}*\n\n{data}" if data else f"*{ts}*"
            return data

        def _is_task_comment(comment: ChatterComment) -> bool:
            comment_parent = comment.parent or {}
            comment_parent_id = comment_parent.get("id") or ""
            # If the comment belongs to a different record than what we're processing, skip it
            return comment_parent_id.startswith("00T") and comment_parent_id != parent_id

        async def _resolve_child_records(external_ids: List[str]) -> List[ChildRecord]:
            """Look up each external_id and build a proper ChildRecord."""
            children = []
            for ext_id in external_ids:
                try:
                    record = await self.data_entities_processor.get_record_by_external_id(
                        self.connector_id,
                        ext_id,
                    )
                    if record:
                        children.append(
                            ChildRecord(
                                child_type=ChildType.RECORD,
                                child_id=record.id,
                                child_name=record.record_name,
                            )
                        )
                except Exception:
                    pass  # skip unresolvable attachments
            return children

        def _flatten_elements(elements: List[ChatterElement]) -> List[ChatterElement]:
            flat = []
            for el in elements:
                if el.feedElementType == "Bundle":
                    bundle_caps = el.capabilities or {}
                    bundle = bundle_caps.get("bundle") or {}
                    page = bundle.get("page") or {}
                    sub_elements = [
                        ChatterElement.model_validate(e) for e in (page.get("elements") or [])
                    ]
                    flat.extend(_flatten_elements(sub_elements))
                else:
                    flat.append(el)
            return flat

        flat_elements = _flatten_elements(all_elements)
        flat_elements.sort(key=lambda e: e.createdDate or "", reverse=True)

        # --- Build BlockGroups ---
        block_groups: List[BlockGroup] = []
        idx = start_index

        async def _process_comment(comment: ChatterComment, thread_index: int) -> None:
            """
            Build a BlockGroup for a comment/reply, resolve all its file attachments
            (supports both single and multiple files via _get_comment_files), then
            recurse into any nested replies so no level of the thread is missed.
            Comments on CallLogPosts are treated identically to any other comment —
            only the parent post itself gets the special call log formatting.
            """
            nonlocal idx

            comment_author = _author_from_user(comment.user)
            comment_id = comment.id or ""
            comment_data = await _process_body(comment.body)

            # Resolve all file attachments on this comment/reply
            comment_files = _get_comment_files(comment)
            comment_ext_ids = [f"{f.id}-{parent_id}" for f in comment_files if f.id]
            comment_children = await _resolve_child_records(comment_ext_ids)

            comment_bg = BlockGroup(
                id=str(uuid4()),
                index=idx,
                parent_index=thread_index,
                name=f"Comment by {comment_author}",
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.COMMENT,
                description=f"Comment by {comment_author}",
                source_group_id=comment_id,
                data=comment_data,
                format=DataFormat.MARKDOWN,
                weburl=weburl,
                requires_processing=True,
                children_records=comment_children if comment_children else None,
            )
            block_groups.append(comment_bg)

            # Recurse into nested replies on this comment
            for reply in _get_comments(comment):
                idx += 1
                await _process_comment(reply, thread_index)

        for element in flat_elements:
            tracked = _get_tracked_changes(element)
            if tracked and everyone_sees is not None:
                tracked = [change for change in tracked if (change.fieldName or "").lower() in everyone_sees]
                if not tracked and not (element.body and (element.body.text or "").strip()):
                    continue  # not in the feed of who may not see the field, nor are its comments
            el_id = element.id or ""
            author = _author_from_user(element.actor)
            el_timestamp = element.createdDate

            # Thread BlockGroup
            thread_index = idx
            thread_name = f"Chatter: {author}"
            thread_bg = BlockGroup(
                id=str(uuid4()),
                index=thread_index,
                parent_index=0,
                name=thread_name,
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.COMMENT_THREAD,
                description=f"Discussion thread - {thread_name}",
                source_group_id=f"{parent_id}_discussion_{el_id}",
                weburl=weburl,
                requires_processing=False,
            )
            block_groups.append(thread_bg)
            idx += 1

            # Post body
            # Priority order:
            #   1. CallLogPost  → title + description from capabilities.enhancedLink
            #   2. TrackedChange (field edits with no body text) → formatted field diffs
            #   3. Normal post  → body segments / plain text converted to markdown
            body_obj = element.body

            call_log_data = _get_call_log_post_data(element)
            if call_log_data is not None:
                # CallLogPost: use enhancedLink title + description only
                post_data = call_log_data
            elif not ((body_obj.text or "").strip() if body_obj else "") and tracked:
                post_data = _tracked_changes_to_text(tracked)
            else:
                post_data = await _process_body(body_obj)

            post_data = _prepend_ts(post_data, el_timestamp)

            # Post-level file attachments
            feed_files = _get_feed_files(element)
            post_ext_ids = [f"{f.id}-{parent_id}" for f in feed_files if f.id]
            attachment_children = await _resolve_child_records(post_ext_ids)

            post_bg = BlockGroup(
                id=str(uuid4()),
                index=idx,
                parent_index=thread_index,
                name=f"Post by {author}",
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.COMMENT,
                description=f"Post by {author}",
                source_group_id=el_id,
                data=post_data,
                format=DataFormat.MARKDOWN,
                weburl=weburl,
                requires_processing=True,
                children_records=attachment_children if attachment_children else None,
            )
            block_groups.append(post_bg)
            idx += 1

            # Comments / replies — _process_comment handles multi-file attachments
            # and recurses into nested replies. CallLogPost replies are treated the
            # same as any other comment (no special formatting needed there).
            for comment in _get_comments(element):
                await _process_comment(comment, thread_index)
                idx += 1

        return block_groups

    async def _get_record_linked_file_child_records(
        self,
        api_version: str,
        record_salesforce_id: str,
    ) -> List[ChildRecord]:
        """
        Retrieves files attached to a record using ContentDocumentLink associations in Salesforce.
        """
        if not record_salesforce_id or not self.data_source:
            return []

        try:
            safe_record_id = _sanitize_soql_id(record_salesforce_id)
        except ValueError:
            self.logger.warning(
                "Skipping linked-file lookup: invalid Salesforce ID %r", record_salesforce_id
            )
            return []

        soql = (
            "SELECT ContentDocumentId, LinkedEntityId, ContentDocument.Title, "
            "ContentDocument.FileExtension, ContentDocument.LatestPublishedVersionId, "
            "ContentDocument.CreatedDate FROM ContentDocumentLink "
            f"WHERE LinkedEntityId = '{safe_record_id}'"
        )

        # Per-record child lookup: a SOQL failure here must not abort the parent
        # record's processing — log and return what we have so far. This is the
        # narrow exception to the "raise on SOQL failure" contract.
        child_records: List[ChildRecord] = []
        try:
            async for page in self._soql_query_paginated(api_version=api_version, q=soql):
                for row in page:
                    content_document_id = row.get("ContentDocumentId")
                    linked_entity_id = row.get("LinkedEntityId")
                    if not content_document_id or not linked_entity_id:
                        continue
                    external_record_id = f"{content_document_id}-{linked_entity_id}"
                    try:
                        record = await self.data_entities_processor.get_record_by_external_id(
                            self.connector_id, external_record_id,
                        )
                        if record:
                            child_records.append(
                                ChildRecord(
                                    child_type=ChildType.RECORD,
                                    child_id=record.id,
                                    child_name=record.record_name,
                                )
                            )
                    except Exception as e:
                        log_skipped_part(self.logger, e, f"Error resolving child record: {e}")
        except (HTTPException, RuntimeError) as e:
            self.logger.warning(
                "Linked-file SOQL failed for record %s: %s", record_salesforce_id, e
            )
            return []

        return child_records

    async def _get_opportunity_related_child_records(
        self,
        api_version: str,
        opportunity_id: str,
    ) -> List[ChildRecord]:
        """
        Fetch Tasks, OpportunityLineItems (products), and Cases related to an Opportunity
        via a single composite request, resolve each to Arango record id, and return as ChildRecords.
        """
        if not opportunity_id or not self.data_source:
            return []
        try:
            safe_id = _sanitize_soql_id(opportunity_id)
        except ValueError:
            self.logger.warning(
                "Skipping opportunity child records: invalid Salesforce ID %r", opportunity_id
            )
            return []
        # Their names come with this answer, without what the deal's readers may not all see. The stored ones can be from
        # before a field was hidden, or shown again: the case and task steps come after the deals'.
        hidden = await self._hidden_fields(api_version, "Opportunity") or frozenset()
        q_tasks = await self._readable_soql(
            api_version, "Task", f"SELECT Id, Subject, Status FROM Task WHERE WhatId='{safe_id}'", hidden=hidden,
        )
        q_products = (
            f"SELECT Id, Product2.Id, Product2.Name, Quantity, UnitPrice "
            f"FROM OpportunityLineItem WHERE OpportunityId='{safe_id}'"
        )
        q_cases = await self._readable_soql(
            api_version, "Case",
            "SELECT Id, CaseNumber, Subject, Status FROM Case "
            f"WHERE AccountId IN (SELECT AccountId FROM Opportunity WHERE Id='{safe_id}')",
            hidden=hidden,
        )
        base = f"/services/data/v{api_version}/query/"
        composite_request = [
            {"method": "GET", "referenceId": "RelatedTasks", "url": f"{base}?q={quote(q_tasks)}"},
            {"method": "GET", "referenceId": "RelatedProducts", "url": f"{base}?q={quote(q_products)}"},
            {"method": "GET", "referenceId": "RelatedCases", "url": f"{base}?q={quote(q_cases)}"},
        ]
        response = await self.data_source.composite(
            version=api_version,
            data={"compositeRequest": composite_request},
        )
        if not response.success or not response.data:
            self.logger.warning(f"Composite request for opportunity {opportunity_id} failed: {response.error}")
            return []
        composite_response = response.data.get("compositeResponse") or []
        child_records: List[ChildRecord] = []
        for item in composite_response:
            if item.get("httpStatusCode") != 200:
                continue
            body = item.get("body")
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except json.JSONDecodeError:
                    continue
            records_list = (body or {}).get("records") or []
            ref_id = item.get("referenceId", "")
            for row in records_list:
                external_id = None
                name = None
                if ref_id == "RelatedTasks":
                    external_id = row.get("Id")
                    name = row.get("Subject") or (f"Task {external_id}" if external_id else None)
                elif ref_id == "RelatedProducts":
                    product2 = row.get("Product2") or {}
                    external_id = product2.get("Id")
                    name = product2.get("Name") or (f"Product {external_id}" if external_id else None)
                elif ref_id == "RelatedCases":
                    external_id = row.get("Id")
                    name = row.get("Subject") or (f"Case {row.get('CaseNumber') or external_id}" if external_id else None)
                if not external_id:
                    continue
                try:
                    record = await self.data_entities_processor.get_record_by_external_id(
                        self.connector_id,
                        external_id,
                    )
                    if record:
                        child_records.append(
                            ChildRecord(
                                child_type=ChildType.RECORD,
                                child_id=record.id,
                                child_name=name,
                            )
                        )
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Could not resolve related record for external_id={external_id}: {e}")
        return child_records

    def _set_block_group_children(self, block_groups: List[BlockGroup]) -> None:
        """Wire parent_index -> children for all block groups (description, emails, discussion threads)."""
        blockgroup_children_map: Dict[int, List[int]] = defaultdict(list)
        for bg in block_groups:
            if bg.parent_index is not None:
                blockgroup_children_map[bg.parent_index].append(bg.index)
        for bg in block_groups:
            if bg.index in blockgroup_children_map:
                bg.children = BlockGroupChildren.from_indices(
                    block_group_indices=sorted(blockgroup_children_map[bg.index])
                )
    
    # Hosts Salesforce serves an org's files from, besides the org's own instance URL.
    _SALESFORCE_FILE_HOST_SUFFIXES: tuple[str, ...] = (
        ".force.com", ".salesforce.com", ".documentforce.com", ".salesforce-sites.com",
    )

    def _is_salesforce_file_url(self, src: str) -> bool:
        """A public file asset served by Salesforce. Whoever writes an email or a record
        chooses these URLs (an Email-to-Case body comes from outside the company), so a
        URL on any other host is left as it is and never fetched."""
        try:
            parsed = urlsplit(src)
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        instance_host = (urlsplit(self.salesforce_instance_url or "").hostname or "").lower()
        on_salesforce = bool(host) and (
            host == instance_host or host.endswith(self._SALESFORCE_FILE_HOST_SUFFIXES)
        )
        return on_salesforce and bool(re.search(r"/file-asset-public/[^?]+", parsed.path))

    async def _process_html_images(self, html_content: str) -> str:
        """Embed Salesforce public-asset images as inline base64 data URIs."""
        # Whoever writes the record chooses these URLs, so they may only reach public addresses.
        async with guarded_async_client(allow_private=False) as http_client:
            return await embed_html_images_as_base64(
                html_content,
                http_client,
                self.logger,
                url_filter=self._is_salesforce_file_url,
                max_bytes=self._MAX_INLINE_IMAGE_BYTES,
            )

    async def stream_record(self, record: Record, user_id: Optional[str] = None, convertTo: Optional[str] = None) -> StreamingResponse:
        """
        Stream record content.

        For FILE records: streams file bytes from Salesforce ContentVersion (like Dropbox),
        using create_stream_record_response with filename and mime_type.

        For PRODUCT, DEAL, CASE, TASK: streams BlocksContainer JSON.
        """

        await self._reinitialize_token_if_needed()
        if not self.data_source:
            self.logger.error("Salesforce data source not initialized")
            raise connector_not_ready(self.display_name)

        try:
            if record.record_type == RecordType.FILE:
                return create_stream_record_response(
                    self._stream_salesforce_file_content(record),
                    filename=record.record_name,
                    mime_type=record.mime_type,
                    fallback_filename=f"record_{record.id}",
                )
            if record.record_type == RecordType.PRODUCT:
                content_bytes = await self._process_product_record(record)
            elif record.record_type == RecordType.DEAL:
                content_bytes = await self._process_deal_record(record)
            elif record.record_type == RecordType.CASE:
                content_bytes = await self._process_case_record(record)
            elif record.record_type == RecordType.TASK:
                content_bytes = await self._process_task_record(record)
            else:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail=f"Unsupported record type for streaming: {record.record_type}",
                )

            return StreamingResponse(
                iter([content_bytes]),
                media_type=MimeTypes.BLOCKS.value,
                headers={
                    "Content-Disposition": f'inline; filename="{record.external_record_id}_blocks.json"'
                }
            )

        except Exception as e:
            self.logger.error(f"❌ Error streaming record {record.id}: {e}", exc_info=True)
            raise

    async def _process_product_record(self, record: ProductRecord) -> bytes:
        """
        Fetch product description using external_record_id and return content as BlocksContainer bytes.
        """
        if not self.data_source:
            raise connector_not_ready(self.display_name)

        product_id = record.external_record_id
        api_version = await self._get_api_version()

        try:
            safe_product_id = _sanitize_soql_id(product_id)
        except ValueError:
            self.logger.warning("Invalid Salesforce product ID: %r", product_id)
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Invalid record ID"
            )
        soql_query = (
            f"SELECT Id, Name, Description, ProductCode, Family FROM Product2 WHERE Id = '{safe_product_id}'"
        )
        soql_query = await self._readable_soql(api_version, "Product2", soql_query)
        product_data = await self._fetch_first_record(
            api_version=api_version, soql=soql_query,
        )
        if product_data is None:
            raise not_found_at_source(self.display_name)
        description_raw = product_data.get("Description") or ""
        description_content = (
            description_raw
            if description_raw
            else f"# {record.record_name or 'Product'}\n\nNo description available."
        )

        weburl = None
        if self.salesforce_instance_url and product_id:
            try:
                weburl = HttpUrl(f"{self.salesforce_instance_url}/{product_id}")
            except Exception:
                pass

        description_block_group = BlockGroup(
            id=str(uuid4()),
            index=0,
            name=record.record_name or "Product Description",
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description=f"Salesforce Product description for {record.record_name or 'Product'}",
            source_group_id=f"{product_id}_description",
            data=description_content,
            format=DataFormat.MARKDOWN,
            weburl=str(weburl) if weburl is not None else None,
            requires_processing=True,
        )

        blocks_container = BlocksContainer(
            blocks=[],
            block_groups=[description_block_group]
        )
        return blocks_container.model_dump_json(indent=2).encode("utf-8")

    async def _process_deal_record(self, record: Record) -> bytes:
        """
        Fetch deal (Opportunity) description using external_record_id and return content as BlocksContainer bytes.
        """
        if not self.data_source:
            raise connector_not_ready(self.display_name)

        opportunity_id = record.external_record_id
        api_version = await self._get_api_version()

        try:
            safe_opportunity_id = _sanitize_soql_id(opportunity_id)
        except ValueError:
            self.logger.warning("Invalid Salesforce opportunity ID: %r", opportunity_id)
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Invalid record ID"
            )
        soql_query = (
            f"SELECT Id, Description FROM Opportunity WHERE Id = '{safe_opportunity_id}'"
        )
        soql_query = await self._readable_soql(api_version, "Opportunity", soql_query)
        opportunity_data = await self._fetch_first_record(
            api_version=api_version, soql=soql_query,
        )
        if opportunity_data is None:
            raise not_found_at_source(self.display_name)
        description_raw = opportunity_data.get("Description") or ""
        description_content = (
            description_raw
            if description_raw
            else f"# {record.record_name or 'Deal'}\n\nNo description available."
        )

        weburl = None
        if self.salesforce_instance_url and opportunity_id:
            try:
                weburl = HttpUrl(f"{self.salesforce_instance_url}/{opportunity_id}")
            except Exception:
                pass

        description_linked_files = await self._get_record_linked_file_child_records(
            api_version, opportunity_id
        )
        related_children = await self._get_opportunity_related_child_records(
            api_version, opportunity_id
        )
        all_children = list(description_linked_files) + list(related_children)
        description_block_group = BlockGroup(
            id=str(uuid4()),
            index=0,
            name=record.record_name or "Deal Description",
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description=f"Deal description for {record.record_name or 'Deal'}",
            source_group_id=f"{opportunity_id}_description",
            data=description_content,
            format=DataFormat.MARKDOWN,
            weburl=str(weburl) if weburl is not None else None,
            requires_processing=True,
            children_records=all_children if all_children else None,
        )
        block_groups: List[BlockGroup] = [description_block_group]

        # structure_discussion = await self._fetch_structure_discussion(opportunity_id)
        discussion_groups = await self._fetch_and_build_discussion_block_groups(
            parent_id=opportunity_id,
            start_index=len(block_groups),
            weburl=str(weburl) if weburl is not None else None,
        )
        block_groups.extend(discussion_groups)
        self._set_block_group_children(block_groups)

        blocks_container = BlocksContainer(
            blocks=[],
            block_groups=block_groups,
        )
        return blocks_container.model_dump_json(indent=2).encode("utf-8")

    async def _process_case_record(self, record: Record) -> bytes:
        """
        Fetch case description using external_record_id and return content as BlocksContainer bytes.
        """
        if not self.data_source:
            raise connector_not_ready(self.display_name)

        case_id = record.external_record_id
        api_version = await self._get_api_version()

        try:
            safe_case_id = _sanitize_soql_id(case_id)
        except ValueError:
            self.logger.warning("Invalid Salesforce case ID: %r", case_id)
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Invalid record ID"
            )
        soql_query = (
            f"SELECT Id, Subject, Description FROM Case WHERE Id = '{safe_case_id}'"
        )
        soql_query = await self._readable_soql(api_version, "Case", soql_query)
        case_data = await self._fetch_first_record(
            api_version=api_version, soql=soql_query,
        )
        if case_data is None:
            raise not_found_at_source(self.display_name)
        subject = case_data.get("Subject") or ""
        description_raw = case_data.get("Description") or ""
        if subject and description_raw:
            description_content = f"# {subject}\n\n{description_raw}"
        elif subject:
            description_content = f"# {subject}\n\nNo description available."
        elif description_raw:
            description_content = description_raw
        else:
            description_content = f"# {record.record_name or 'Case'}\n\nNo description available."

        weburl = None
        if self.salesforce_instance_url and case_id:
            try:
                weburl = HttpUrl(f"{self.salesforce_instance_url}/{case_id}")
            except Exception:
                pass

        description_linked_files = await self._get_record_linked_file_child_records(
            api_version, case_id
        )
        description_block_group = BlockGroup(
            id=str(uuid4()),
            index=0,
            name=record.record_name or "Case Description",
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description=f"Case description for {record.record_name or 'Case'}",
            source_group_id=f"{case_id}_description",
            data=description_content,
            format=DataFormat.MARKDOWN,
            weburl=str(weburl) if weburl is not None else None,
            requires_processing=True,
            children_records=(
                description_linked_files if description_linked_files else None
            ),
        )
        block_groups = [description_block_group]

        # structure_discussion = await self._fetch_structure_discussion(case_id)
        discussion_groups = await self._fetch_and_build_discussion_block_groups(
            parent_id=case_id,
            start_index=len(block_groups),
            weburl=str(weburl) if weburl is not None else None,
            sobject="Case",
        )
        block_groups.extend(discussion_groups)
        self._set_block_group_children(block_groups)

        blocks_container = BlocksContainer(
            blocks=[],
            block_groups=block_groups,
        )
        return blocks_container.model_dump_json(indent=2).encode("utf-8")

    async def _process_task_record(self, record: Record) -> bytes:
        """
        Fetch task subject and description using external_record_id and return content as BlocksContainer bytes.
        """
        self.logger.debug("_process_task_record start for record_id=%s, external_record_id=%s", record.id, record.external_record_id)
        if not self.data_source:
            self.logger.error("_process_task_record: data_source not initialized for record %s", record.id)
            raise connector_not_ready(self.display_name)

        task_id = record.external_record_id
        api_version = await self._get_api_version()

        try:
            safe_task_id = _sanitize_soql_id(task_id)
        except ValueError:
            self.logger.warning("Invalid Salesforce task ID: %r", task_id)
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Invalid record ID"
            )
        soql_query = (
            f"SELECT Id, Subject, Description FROM Task WHERE Id = '{safe_task_id}'"
        )
        soql_query = await self._readable_soql(api_version, "Task", soql_query)
        email_query = (
            f"SELECT Id, Subject, HtmlBody, TextBody, HasAttachment, FromAddress, ToAddress "
            f"FROM EmailMessage WHERE ActivityId = '{safe_task_id}' LIMIT 1"
        )
        task_data, email_data = await asyncio.gather(
            self._fetch_first_record(api_version=api_version, soql=soql_query),
            self._fetch_first_record(api_version=api_version, soql=email_query),
            return_exceptions=True,
        )

        if isinstance(task_data, BaseException):
            raise task_data
        if task_data is None:
            raise not_found_at_source(self.display_name)

        # EmailMessage is optional: orgs without Enhanced Email, or without read
        # access to it, answer INVALID_TYPE, which must not fail a Task whose own
        # query succeeded.
        if isinstance(email_data, BaseException):
            self.logger.warning(
                "_process_task_record: EmailMessage lookup failed for task %s: %s",
                task_id, email_data,
            )
            email_data = None
        subject = task_data.get("Subject") or ""
        description_raw = task_data.get("Description") or ""
        if subject and description_raw:
            description_content = f"# {subject}\n\n{description_raw}"
        elif subject:
            description_content = f"# {subject}\n\nNo description available."
        elif description_raw:
            description_content = description_raw
        else:
            description_content = f"# {record.record_name or 'Task'}\n\nNo description available."

        weburl = None
        if self.salesforce_instance_url and task_id:
            try:
                weburl = HttpUrl(f"{self.salesforce_instance_url}/{task_id}")
            except Exception as e:
                log_skipped_part(self.logger, e, f"Weburl build failed: {e}")
        description_linked_files = await self._get_record_linked_file_child_records(
            api_version, task_id
        )

        description_block_group = BlockGroup(
            id=str(uuid4()),
            index=0,
            name=record.record_name or "Task Description",
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description=f"Task description for {record.record_name or 'Task'}",
            source_group_id=f"{task_id}_description",
            data=description_content,
            format=DataFormat.MARKDOWN,
            weburl=str(weburl) if weburl is not None else None,
            requires_processing=True,
            children_records=(
                description_linked_files if description_linked_files else None
            ),
        )
        block_groups = [description_block_group]

        if email_data:
            # 2. Extract metadata
            email_message_id = email_data.get("Id") or ""
            from_addr = email_data.get("FromAddress") or "Unknown Sender"
            to_addr = email_data.get("ToAddress") or "Unknown Recipient"
            subject = email_data.get("Subject") or "(No Subject)"
            
            # 3. Process the Body
            html_body = email_data.get("HtmlBody") or ""
            if html_body:
                # Convert images to base64 and then to Markdown
                processed_html = await self._process_html_images(html_body)
                body_md = await html_to_markdown_async(processed_html)
            else:
                # Fallback to TextBody if HtmlBody is missing
                body_md = email_data.get("TextBody") or "No body content available."
            full_email_context = "\n\n".join([
                f"# {subject}",
                f"**From:** {from_addr}",
                f"**To:** {to_addr}",
                "---",
                body_md
            ])

            # 5. Create the BlockGroup using the full context
            email_bg = BlockGroup(
                id=str(uuid4()),
                index=1,
                parent_index=0,
                name=subject,
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.CONTENT,
                description=f"Task Email: {subject}",
                source_group_id=f"{task_id}_email_{email_message_id}",
                data=full_email_context,  # PASSING THE WHOLE CONTEXT HERE
                format=DataFormat.MARKDOWN,
                requires_processing=True
            )
            block_groups.append(email_bg)
        
        self._set_block_group_children(block_groups)
        
        try:
            blocks_container = BlocksContainer(
                blocks=[],
                block_groups=block_groups,
            )
            out = blocks_container.model_dump_json(indent=2).encode("utf-8")
            self.logger.debug("Process task record done for record_id=%s, output_bytes=%d", record.id, len(out))
            return out
        except Exception as e:
            self.logger.error(f"BlocksContainer build/serialize failed for record_id={record.id}: {e}", exc_info=True)
            raise

# --------------- Data Sync Methods ---------------

    async def _authenticated_user_id(self) -> Optional[str]:
        """The user id that ends the identity URL Salesforce returns with every token."""
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        identity_url = ((config or {}).get("credentials") or {}).get("id")
        if not isinstance(identity_url, str) or not identity_url:
            self.logger.debug(
                "Salesforce connector %s: the stored token has no identity URL yet; "
                "it arrives with the next token refresh or reconnect", self.connector_id,
            )
            return None
        return _sanitize_soql_id(identity_url.rstrip("/").rsplit("/", 1)[-1])

    async def _register_authenticated_identity(self, api_version: str) -> None:
        """Record which source account this connector is authenticated as, so a creator whose
        PipesHub email differs still resolves that account's permissions for this connector."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(self._user_listing)
        try:
            user_id = await self._authenticated_user_id()
            if not user_id:
                return
            user = await self._fetch_first_record(
                api_version=api_version,
                soql=f"SELECT Id, Email FROM User WHERE Id = '{user_id}'",
            )
        except Exception as e:
            self.logger.debug("Could not read the authenticated Salesforce user: %s", e)
            return
        user = user or {}
        await self.register_authenticated_source_user(
            user.get("Email"), user.get("Id"),
            listing=self._user_listing,
        )

    async def run_sync(self) -> None:
        """One sync (see _run_sync). A sync that stops tells the connector's creator and the
        org admins why, then raises; one that finished with problems sends one warning."""
        self._problems = SyncProblems()
        self._read_everything = True
        self.kept_unread_access = False
        self._user_listing = None
        await self.drop_authenticator_link_if_listed()
        self._failed_steps = []
        self._failed_objects = set()
        self._children_tracked = {}
        # Read every describe again, keeping the last one for a describe that cannot be read.
        self._describes = {sobject: (0, described) for sobject, (_, described) in self._describes.items()}
        self._field_security = None
        try:
            await self._run_sync()
        except IncompleteSyncError:
            # Every other step ran: the admins hear what could not be read, not that the sync stopped.
            notice = self._problems.notice()
            if notice is not None:
                await self._notify(notice)
            raise
        except Exception as e:
            stopped = stopped_sync_notice(e)
            if stopped.type is not NotificationType.CONNECTOR_AUTH_ERROR or not await switched_off_after_rejection(self, e):
                await self._notify(stopped)
            raise
        note_token_accepted(self)
        notice = self._problems.notice()
        if notice is not None:
            await self._notify(notice)

    async def _notify(self, notice: Notice) -> None:
        """A notice about this connector instance, to its creator and the org admins. The
        platform backs off repeats. Never raises: it reports a failure, it must not hide one."""
        try:
            outcome = await self.notify_and_wait(
                type=notice.type,
                severity=notice.severity,
                title=self._notification_title(notice.event),
                message=notice.message,
                recipient_user_ids=self._notification_recipients(None, None)[0] if self.created_by else None,
                recipient_roles=[NotificationRecipientRole.ADMIN],
            )
            if outcome == NotificationOutcome.FAILED:
                self.logger.warning('The notice "%s" was not sent', notice.event)
        except Exception as e:
            self.logger.error('Could not send the notice "%s": %s', notice.event, e)

    async def on_background_init_failed(self, error: Optional[Exception]) -> None:
        """A scheduled sync could not start, where nobody sees why."""
        await self._notify(Notice(
            NotificationType.CONNECTOR_AUTH_ERROR, NotificationSeverity.ERROR, "could not start",
            "PipesHub could not start the Salesforce connector: its sign-in or settings could not "
            "be read. Syncs fail until this is fixed; sign in to Salesforce again from the "
            "connector's settings.",
        ))

    full_sync_deletes_unseen = True

    async def _run_step(self, what: str, soql: str, body: Callable[[], Awaitable[None]]) -> bool:
        """One record step (steps.py); whether it ran to the end and wrote every row it read.
        It is not run when a step its records hang under failed or was not run in this sync:
        nothing of it is written under a parent the sync could not read, its checkpoint stays
        put, and the next sync reads it again."""
        waiting_on = sorted(parents_of(soql) & self._failed_objects)
        if waiting_on:
            log_event(
                self.logger, "sync_step.skipped", level=logging.WARNING,
                step="salesforce_object", sobject=what, after=",".join(waiting_on),
            )
            self._failed_objects.add(what)
            self._failed_steps.append(f"{what} (waits for {', '.join(waiting_on)})")
            self._problems.note(object_waits(what, waiting_on))
            self._read_everything = False
            return False
        self._step = (what, self._problems.skipped_records)
        self._soql_cut = False
        self._step_hidden = self._rewritten = None
        async with self._object_step(what):
            await body()
            if self._soql_cut:
                log_event(self.logger, "salesforce.query.cut", level=logging.WARNING,
                          step="salesforce_object", sobject=what)
                self._problems.note(object_cut(what))
                self._read_everything = False
            return self._step_left_unread() is None
        return False  # the step failed: _object_step reported it

    def _step_skipped_rows(self) -> bool:
        return self._problems.skipped_records != self._step[1]

    def _step_left_unread(self) -> str | None:
        """Why the running step did not read every row it was asked for in full, or None. Such a step keeps its
        checkpoint (``_save_step_checkpoint``), settles no owed parents, and its object's keys are not read for
        coverage: one query stopped short (``_soql_cut``: Salesforce said more rows follow but gave no URL to
        them), a row could not be written, or rows were stored without the custom field values records now keep."""
        if self._step_skipped_rows():
            return "row_skipped"
        if self._soql_cut:
            return "query_cut"
        if self._values_owed(self._step[0]):
            return "values_unread"
        return None

    async def _save_step_checkpoint(self, key: str, value: dict[str, Any]) -> None:
        """A record step's checkpoint, kept where it is while the step left something unread
        (``_step_left_unread``): moving past it would leave those rows unread until they change again
        (and, for a task, its files with them). The next sync reads them again."""
        cause = self._step_left_unread()
        if cause is not None:
            log_event(
                self.logger, "salesforce.checkpoint.kept", level=logging.WARNING,
                sobject=self._step[0], sync_point=key, cause=cause,
            )
            return
        if self._step_hidden is not None:
            value = {**value, "hiddenFields": self._step_hidden}
        await self.records_sync_point.update_sync_point(key, value)

    async def _since(self, api_version: str, sobject: str, point: dict[str, Any]) -> int | None:
        """From when on the running step reads changed records: its checkpoint, or None (all of them) when Salesforce
        hides other fields from somebody than when its records were written: they hold one too many, or lack one.
        What is hidden now is noted first (``_hidden_fields``)."""
        asked, hidden = await self._field_rights(api_version, sobject)
        if asked:
            noted = await self.records_sync_point.read_sync_point(HIDDEN_FIELDS_SYNC_POINT_KEY) or {}
            if noted.get(sobject) != sorted(hidden):
                await self.records_sync_point.update_sync_point(
                    HIDDEN_FIELDS_SYNC_POINT_KEY, {sobject: sorted(hidden), "keepOnFullSync": True})
        stored = set(point.get("hiddenFields") or ())
        if hidden or stored:
            self._step_hidden = sorted(hidden | (stored - asked))
        if hidden == (stored & asked):
            return point.get("lastSyncTimestamp")
        self._rewritten = set()
        withheld = withheld_names(sobject, self._describes[sobject][1], hidden)
        if withheld and not self._field_security[1].unread:
            self._problems.note(fields_withheld(sobject, withheld))
        return None

    async def _write_again_by_id(
        self, api_version: str, record_type: RecordType, soql: str, model: type[_SFModel],
        write: Callable[[AsyncGenerator[list[_SFModel], None]], Awaitable[object]],
    ) -> None:
        """After a step that writes every record again (``_since``), the stored ones it did not come to: the date filters
        leave them out by now, and people read them until a full sync takes them out."""
        if self._rewritten is None or self._full_run_parents is not None:
            return
        stored = await self.data_entities_processor.get_records_by_record_type(self.connector_id, record_type)
        left = {
            record.id: record.external_record_id for record in stored
            if not record.is_deleted and record.external_record_id not in self._rewritten
        }
        if not left:
            return
        async with self.data_store_provider.transaction() as tx_store:
            # One a full sync took out stays out: writing it would link it again.
            linked = await tx_store.filter_linked_record_ids(list(left))
        ids = sorted(left[record_id] for record_id in linked)
        for start in range(0, len(ids), _IDS_PER_QUERY):
            batch = _sanitize_soql_ids_batch(ids[start:start + _IDS_PER_QUERY], self.logger, "records to write again")
            if batch:
                in_list = "','".join(batch)
                pages = self._soql_query_paginated(api_version=api_version, q=f"{soql} WHERE Id IN ('{in_list}')")
                await write(self._typed_pages(pages, model))

    async def _field_rights(self, api_version: str, sobject: str) -> tuple[frozenset[str], frozenset[str]]:
        """The fields ``sobject`` records show that Salesforce can hide from people, and those it hides from somebody who
        can read such records (field_security.py), as ``object.field`` in lower case: its own, those of the people its
        lookups name, and what its text says of other records (``_SAID_OF_OTHERS``). Empty for a kind nobody opens, and
        without a licence key: then only the person who set the connector up reads it, and they see what their sign-in
        sees. Raises when they cannot be read now: nothing is written without knowing them."""
        if sobject not in READ_AS or await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return frozenset(), frozenset()
        now = get_epoch_timestamp_in_ms()
        if self._field_security is None or now - self._field_security[0] > _DESCRIBE_TTL_MS:
            self._field_security = (
                now, FieldSecurity(lambda soql: self._whole_list(api_version, soql), now),
            )
        security = self._field_security[1]
        own = fields_with_rights(sobject, await self._describe(api_version, sobject, required=True))
        asked = {field.lower() for field in own}
        hidden = set(await security.hidden(sobject, own))
        for lender, fields in lent_fields(sobject).items():
            described = await self._unless_refused(self._describe(api_version, lender, required=True)) or {"fields": []}
            hideable = fields & fields_with_rights(lender, described)
            listed = fields & {f"{lender}.{f['name']}" for f in described["fields"]}
            asked.update(map(str.lower, fields))
            hidden.update(map(str.lower, fields - listed))
            hidden |= await security.hidden(lender, hideable, on=sobject, plain=listed - hideable)
        for other, said in _SAID_OF_OTHERS.get(sobject, {}).items():
            asked |= said
            described = await self._unless_refused(self._describe(api_version, other, required=True)) or {"fields": []}
            # Not listed: the connected user may not see it. A post in the feed can say it all the same.
            hidden |= said - {f"{other}.{f['name']}".lower() for f in described["fields"]}
            # Whoever opens ``sobject`` reads this text, also who may not read ``other``. Asked for all fields of ``other``,
            # as its own step does: one list serves both.
            hidden |= said & await security.hidden(other, fields_with_rights(other, described), on=sobject, plain=said)
        if security.unread:
            self._problems.note(FIELD_RIGHTS_UNREAD)
        return frozenset(asked), frozenset(hidden)

    @staticmethod
    async def _unless_refused(asking: Awaitable[_T]) -> _T | None:
        """The answer, None when Salesforce has no such object for the connected user."""
        try:
            return await asking
        except Exception as e:
            if not refused_for_good(e):
                raise
            return None

    async def _hidden_fields(self, api_version: str, sobject: str) -> frozenset[str] | None:
        """What ``sobject`` records and their texts leave out (``_field_rights``), None where no right has to be followed.

        As the last sync of that kind found it, and noted before it wrote a record. The indexer reads the text of each
        record a sync wrote again, once, maybe from another process: with a reading of its own there, up to an hour old,
        a field hidden since would be in that text for good. Only while no sync has looked is Salesforce asked."""
        if sobject not in READ_AS or await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return None
        noted = await self.records_sync_point.read_sync_point(HIDDEN_FIELDS_SYNC_POINT_KEY) or {}
        if noted.get(sobject) is not None:
            return frozenset(noted[sobject])
        asked, hidden = await self._field_rights(api_version, sobject)
        return hidden if asked else None

    async def _whole_list(self, api_version: str, soql: str) -> SalesforceRawPageStream:
        """The pages of a list that is worth nothing in part. Raises when Salesforce says more follow and gives no way to
        them (``_soql_cut``)."""
        cut_before, self._soql_cut = self._soql_cut, False
        async for page in self._soql_query_paginated(api_version=api_version, q=soql):
            yield page
        cut, self._soql_cut = self._soql_cut, cut_before
        if cut:
            raise IncompleteListError(soql.partition(" FROM ")[2].partition(" ")[0])

    async def _owe_children(self, *, tasks: set[str] | None = None, files: set[str] | None = None) -> None:
        """Record the parents whose older children the task and file steps must read (a parent
        newly in scope, a record that moved group). The writers call this for each page before
        writing it (accounts right after, as an account is new only once written), so a step
        that fails on a later page, or a sync that stops, still leaves them owed. Those children
        predate the child checkpoints and are found only through these ids. They stay owed until
        the child step runs to the end with every row written (_run_step, _settle_owed). A
        child step with no checkpoint reads everything anyway, so it is owed nothing."""
        wanted = {"Task": set(tasks or ()), "ContentVersion": set(files or ())}
        if not any(wanted.values()):
            return
        point = dict(await self.records_sync_point.read_sync_point(OWED_BACKFILL_SYNC_POINT_KEY) or {})
        changed = False
        for child, ids in wanted.items():
            if not ids:
                continue
            if child not in self._children_tracked:
                child_point = await self.records_sync_point.read_sync_point(_CHILD_CHECKPOINTS[child]) or {}
                self._children_tracked[child] = bool(child_point.get("lastSyncTimestamp"))
            if not self._children_tracked[child]:
                continue
            owed = set(point.get(child) or [])
            if not ids <= owed:
                point[child] = sorted(owed | ids)
                changed = True
        if changed:
            await self.records_sync_point.update_sync_point(OWED_BACKFILL_SYNC_POINT_KEY, point)

    async def _owed_to(self, child: str) -> set[str]:
        point = await self.records_sync_point.read_sync_point(OWED_BACKFILL_SYNC_POINT_KEY) or {}
        return set(point.get(child) or [])

    async def _settle_owed(self, child: str) -> None:
        """A child step that ran to the end with every row written read every parent it was owed."""
        point = dict(await self.records_sync_point.read_sync_point(OWED_BACKFILL_SYNC_POINT_KEY) or {})
        if point.get(child):
            point[child] = []
            await self.records_sync_point.update_sync_point(OWED_BACKFILL_SYNC_POINT_KEY, point)

    @asynccontextmanager
    async def _object_step(self, what: str) -> AsyncIterator[None]:
        """One step: a Salesforce failure of its own is reported and the sync goes on, so the
        steps after it run and the records already written still get their access. The step
        saves its checkpoint inside the block, so it stays put when the step fails. A failure
        every later request would share (``stops_the_run``) still ends the sync."""
        try:
            yield
        except Exception as e:
            if stops_the_run(e):
                raise
            answer = salesforce_error(e)
            status = answer.status if answer else None
            cls = error_class.classify_error(e)
            error_class.log_failure(
                self.logger, "sync_step.failed", e, level=logging.WARNING, include_error_text=False,
                step="salesforce_object", sobject=what, status=status,
                error_code=answer.error_code if answer else None,
            )
            self._failed_objects.add(what)
            self._failed_steps.append(f"{what} ({cls}, HTTP {status})" if status else f"{what} ({cls})")
            self._problems.note(object_unread(what, cls, status))
            self._read_everything = False

    def _deletions_start(self) -> DeletionStart:
        """What deletion tracking does where Salesforce's delete log does not say what was deleted
        (an object with no checkpoint, or a log that no longer reaches back to it).

        A full sync that read everything owes only deletions from its start on: its cleanup
        unlinks what it did not see. An incremental one lists the object's live ids and removes
        the rest. A sync that did not read everything does neither: its cleanup unlinked
        nothing, and a listing cannot tell a deleted record from one the connected user no
        longer sees, so only ids the log lists may be removed until a complete sync."""
        if not self._read_everything:
            return DeletionStart.LATER
        return DeletionStart.FROM_NOW if self._full_run_parents is not None else DeletionStart.RECONCILE

    def connector_declaration(self) -> ConnectorDeclaration | None:
        return SALESFORCE_DECLARATION

    def _attribute_kit(self) -> AttributeKit:
        return salesforce_attributes.attribute_kit_for(
            self.connector_id,
            self.connector_name.value if hasattr(self.connector_name, "value") else str(self.connector_name),
        )

    async def _load_attribute_fields(self, api_version: str) -> None:
        """Register the custom fields of every object in ``custom_fields.SOBJECTS`` in the attribute catalog, from the
        describe answers the record steps read anyway: one store write per sync. Once records store attribute values
        (``entities.writes_values``), the record steps also select the fetched ones. Only a fresh describe of
        every object is a complete list: with any one missing nothing is saved, since a partial list would drop the
        other objects' fields from the catalog. A failure leaves the sync without attributes, never failed."""
        self._attribute_fields = {}
        self._attribute_definitions = ()
        self._attribute_multi = frozenset()
        self._attribute_fields_read = False
        self._attribute_bare = frozenset()
        items: list[Any] = []
        for sobject in salesforce_attributes.SOBJECTS:
            described = await self._describe(api_version, sobject, fresh_only=True)
            if described is None:
                log_event(self.logger, "salesforce.attributes.not_registered", level=logging.WARNING,
                          connector_id=self.connector_id, sobject=sobject, reason="describe_unread")
                return
            try:
                described_items = salesforce_attributes.describe_items(sobject, described)
            except ValueError:
                log_event(self.logger, "salesforce.attributes.not_registered", level=logging.WARNING,
                          connector_id=self.connector_id, sobject=sobject, reason="describe_malformed")
                return
            items.extend(described_items)
        try:
            # Inside the guard: a describe the map cannot read fails registration, never the sync, and never counts
            # its object as bare, which would clear the values its records hold.
            bare = {sobject for sobject in salesforce_attributes.SOBJECTS if not any(
                isinstance(f, dict) and f.get(salesforce_attributes.SOBJECT_KEY) == sobject
                and salesforce_attributes.SOURCE.field_spec(f) for f in items)}
            # Only once records store values: a key the query budget leaves out loses ``indexed`` before the first
            # record write replaces each map without it.
            found = await self._attribute_kit().register(
                self.config_service, self.data_entities_processor.org_id, read_definitions([items]),
                fetch_within=self._fetched_within_query_limit if entities.writes_values(self.connector_name) else None,
            )
        except DefinitionsUnreadable:
            log_event(self.logger, "salesforce.attributes.not_registered", level=logging.WARNING,
                      connector_id=self.connector_id, reason="describe_malformed")
            return
        except Exception as e:
            error_class.log_failure(self.logger, "salesforce.attributes.not_registered", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)
            return
        fetched = dict(found.fetched)
        log_event(self.logger, "salesforce.attributes.registered", connector_id=self.connector_id,
                  definitions=len(found.definitions), left_out=found.left_out, restricted=found.restricted,
                  fetched=len(fetched) if entities.writes_values(self.connector_name) else 0,
                  fetched_cut=found.cut)
        if not entities.writes_values(self.connector_name):
            return
        if found.values_deferred:
            # A key the query budget dropped still reads indexed: this run reads no values, so the record steps keep
            # their cursors and owed parents, and coverage demotes every stored key.
            log_event(self.logger, "salesforce.attributes.values_deferred", level=logging.WARNING,
                      connector_id=self.connector_id, fetched_cut=found.cut)
            return
        self._attribute_fields = fetched
        self._attribute_bare = frozenset(bare)
        self._attribute_definitions = found.definitions
        self._attribute_multi = frozenset(
            fid for fid, d in fetched.items() if d.cardinality is Cardinality.MANY
        )
        self._attribute_fields_read = True

    @staticmethod
    def _fetched_within_query_limit(fetched: Mapping[str, Any]) -> dict[str, Any]:
        """The fetched fields each object's record query can carry within the URI limit (``soql_fields``), in the
        kit's order. One left out is read like a field past the fetched window: no value, and ``building``."""
        kept: dict[str, Any] = {}
        for sobject in salesforce_attributes.SOBJECTS:
            for name in fields_within(salesforce_attributes.selected_fields(fetched, sobject)):
                fid = salesforce_attributes.qualified_name(sobject, name)
                kept[fid] = fetched[fid]
        return kept

    def _with_attribute_fields(self, sobject: str, soql: str) -> str:
        """A record step's query with the fetched custom fields of ``sobject`` added: each comes from the same
        describe that kept the query to readable fields, so none can make Salesforce refuse it."""
        if not self._attribute_fields_read:
            return soql
        return with_fields(soql, salesforce_attributes.selected_fields(self._attribute_fields, sobject))

    def _custom_attributes(self, sobject: str, custom: dict[str, Any] | None) -> dict[str, Any] | None:
        """A record's custom field values by catalog key; empty clears what it holds. None, which keeps what it
        holds, when this sync reads no values or the row's query selected no custom field (the reindex check, or
        fields left out by the fetched window or the query budget). An object whose describe lists no custom field
        clears: what its records hold is for fields since removed, and no later write would select one."""
        if not self._attribute_fields_read:
            return None
        values = salesforce_attributes.row_values(sobject, custom, self._attribute_multi) if custom is not None else None
        if values is None:
            return {} if sobject in self._attribute_bare else None
        return self._attribute_kit().values(values, self._attribute_fields)

    async def _record_attribute_coverage(self, *, complete: bool, read: Iterable[str]) -> None:
        """The fetched keys are indexed once a full run read every deal, case and task with them; until then, and
        for every key past the fetched ones, they are building. Only the keys of an object whose step ran to the end
        count as read, so a failed step never keeps an earlier ``indexed`` for its keys. A run that read no values
        while records store them (describe, registration or a key's demotion failed) demotes every stored key."""
        if not entities.writes_values(self.connector_name):
            return
        kit = self._attribute_kit()
        org_id = self.data_entities_processor.org_id
        if not self._attribute_fields_read:
            try:
                stored = await GenerationalCatalogStore(self.config_service).load_scope(org_id, self.connector_id)
            except Exception as e:
                error_class.log_failure(self.logger, "salesforce.attributes.coverage_unread", e, level=logging.WARNING,
                                        include_error_text=False, connector_id=self.connector_id)
                return
            await kit.record_coverage(self.config_service, org_id, stored, (), complete=False, log=self.logger)
            return
        objects = set(read)
        await kit.record_coverage(
            self.config_service, org_id, self._attribute_definitions,
            [d for fid, d in self._attribute_fields.items() if fid.split(".", 1)[0] in objects],
            complete=complete, log=self.logger,
        )

    async def _finish_attribute_coverage(self, *, complete: bool, read: Iterable[str]) -> None:
        """Coverage at the end of a run, also one that raised: a key keeps ``indexed`` only for an object whose step
        ran to the end, and the others drop to ``building``. Never raises, so the run's own error is the one seen."""
        try:
            await self._record_attribute_coverage(complete=complete, read=read)
        except Exception as e:
            error_class.log_failure(self.logger, "salesforce.attributes.coverage_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)

    def _values_owed(self, sobject: str) -> bool:
        """Whether ``sobject``'s rows are stored this run without the custom field values records now keep."""
        return (entities.writes_values(self.connector_name) and not self._attribute_fields_read
                and sobject in salesforce_attributes.SOBJECTS)

    async def _describe(
        self, api_version: str, sobject: str, *, fresh_only: bool = False, required: bool = False,
    ) -> dict[str, Any] | None:
        """``sobject``'s describe answer for this sync, read once and shared by every caller (see ``_readable_soql``).
        ``fresh_only``: None rather than the last answer standing in for one that could not be read now.
        ``required``: the failure rather than None when it was never read."""
        cached = self._describes.get(sobject)
        if cached is None or get_epoch_timestamp_in_ms() - cached[0] > _DESCRIBE_TTL_MS:
            described: dict[str, Any] | None = None
            try:
                response = await self.data_source.sobject_describe(api_version=api_version, sobject=sobject)
                if response.success and isinstance(response.data, dict) and isinstance(response.data.get("fields"), list):
                    described = response.data
                elif required and cached is None:
                    self._raise_failed_request(response, "describe", sobject)
                else:
                    log_event(
                        self.logger, "salesforce.describe.failed", level=logging.WARNING,
                        sobject=sobject, status=getattr(response, "status_code", None),
                    )
            except Exception as e:
                if required and cached is None:
                    raise
                error_class.log_failure(
                    self.logger, "salesforce.describe.failed", e, level=logging.WARNING,
                    include_error_text=False, sobject=sobject,
                )
            if described is not None:
                cached = (get_epoch_timestamp_in_ms(), described)
                self._describes[sobject] = cached
        if cached is None or (fresh_only and cached[0] == 0):
            return None
        return cached[1]

    async def _readable_soql(
        self, api_version: str, sobject: str, soql: str, *, hidden: frozenset[str] | None = None,
    ) -> str:
        """``soql`` without the fields the connected user cannot read on ``sobject`` (soql_fields.py), and without
        those somebody who can read its records may not see (``_hidden_fields``). ``hidden``: what to leave out instead,
        for a query whose rows another record shows.
        An object whose describe cannot be read keeps its query: the query then says what is wrong.

        Every query that reads a record's fields comes through here (the sync, the content
        stream, the reindex freshness check), so a record is never stored under one field list
        and read back under another. A sync starts with fresh describes; between syncs one is
        kept for _DESCRIBE_TTL_MS. A describe that cannot be read is asked again next time and,
        meanwhile, the last one read stands in: a record admitted under a reduced field list is
        read back under it even while describe is down."""
        if hidden is None:
            hidden = await self._hidden_fields(api_version, sobject) or frozenset()
        soql = without_hidden(soql, sobject, hidden)
        described = await self._describe(api_version, sobject)
        if described is None:
            return soql
        kept, dropped, needed = readable_select(soql, described, DROPPABLE.get(sobject, frozenset()))
        if needed:
            log_event(
                self.logger, "salesforce.fields.unreadable", level=logging.WARNING,
                sobject=sobject, fields=",".join(needed),
            )
            self._problems.note(fields_needed(sobject, needed))
        if dropped:
            log_event(
                self.logger, "salesforce.fields.left_out", level=logging.WARNING,
                sobject=sobject, fields=",".join(dropped),
            )
            self._problems.note(fields_left_out(sobject, dropped))
        return kept

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that skipped a record it could not read did not see all of Salesforce:
        nothing it did not write may be unlinked after it."""
        return FullSyncCoverage(complete=self._read_everything)

    def _skip_record(self, kind: str, record_id: Optional[str], error: Exception) -> None:
        """A row this sync could not turn into a PipesHub record: logged, counted in the
        sync's notice, and the full sync no longer counts as having read everything."""
        self.logger.warning("Skipped Salesforce %s %s: %s", kind, record_id, error, exc_info=True)
        self._problems.skipped_records += 1
        self._read_everything = False

    async def _run_sync(self) -> None:
            """
            Runs a full synchronization from the Salesforce instance.
            Syncs roles first (with hierarchy), then users with role permissions.
            """
            await self._file_with_their_records()
            await self._reinitialize_token_if_needed()
            if not self.data_source:
                raise connector_not_ready(self.display_name)

            # Every step's checkpoint is this moment less an overlap: a record saved while a
            # step reads carries an earlier stamp than the step's end (sync_window.py).
            run_started_ms = get_epoch_timestamp_in_ms()
            # Set before the work so the cleanup below sees this run's state, never an earlier run's: once the
            # attribute fields are loaded a record step may write, so coverage is published however the run ends.
            coverage_due = False
            coverage_complete = False
            attribute_steps_ok: dict[str, bool] = {}
            try:
                self.logger.info("Starting Salesforce full sync.")

                self.sync_filters, self.indexing_filters = await load_connector_filters(
                    self.config_service, "salesforce", self.connector_id, self.logger, required=True
                )

                # Each datetime filter from the framework is a (start, end) tuple where
                # exactly which side is populated depends on the operator:
                #   is_after  → (start, None)
                #   is_before → (None, end)
                #   is_between→ (start, end)
                # Reading both endpoints here keeps the rest of the sync agnostic to
                # which operator the user picked.
                _created_f = self.sync_filters.get(SyncFilterKey.CREATED) if self.sync_filters else None
                _modified_f = self.sync_filters.get(SyncFilterKey.MODIFIED) if self.sync_filters else None
                opp_case_created_after_ms: Optional[int] = (
                    _created_f.get_datetime_start() if _created_f and not _created_f.is_empty() else None
                )
                opp_case_created_before_ms: Optional[int] = (
                    _created_f.get_datetime_end() if _created_f and not _created_f.is_empty() else None
                )
                opp_case_updated_after_ms: Optional[int] = (
                    _modified_f.get_datetime_start() if _modified_f and not _modified_f.is_empty() else None
                )
                opp_case_updated_before_ms: Optional[int] = (
                    _modified_f.get_datetime_end() if _modified_f and not _modified_f.is_empty() else None
                )
                if opp_case_created_after_ms or opp_case_created_before_ms:
                    self.logger.info(
                        "Date filter active — created_at in [%s, %s] ms (Opportunities + Cases)",
                        opp_case_created_after_ms,
                        opp_case_created_before_ms,
                    )
                if opp_case_updated_after_ms or opp_case_updated_before_ms:
                    self.logger.info(
                        "Date filter active — updated_at in [%s, %s] ms (Opportunities + Cases)",
                        opp_case_updated_after_ms,
                        opp_case_updated_before_ms,
                    )

                api_version = await self._get_api_version()

                # A full sync clears every checkpoint: track what it writes (see _full_run_parents).
                deals_point = await self.records_sync_point.read_sync_point(DEALS_SYNC_POINT_KEY) or {}
                full_run = (
                    self.data_entities_processor.full_sync_running(self.connector_id)
                    or not deals_point.get("lastSyncTimestamp")
                )
                self._full_run_parents = set() if full_run else None
                # Deals, cases and tasks each page from their own checkpoint, so only a run with none of them (or a
                # full sync, which clears them) reads every record with its custom fields.
                cases_point = await self.records_sync_point.read_sync_point(CASES_SYNC_POINT_KEY) or {}
                tasks_point = await self.records_sync_point.read_sync_point(TASKS_SYNC_POINT_KEY) or {}
                # From the checkpoints alone: a full sync whose checkpoint reset failed still pages from them.
                reads_every_record = not any(
                    point.get("lastSyncTimestamp") for point in (deals_point, cases_point, tasks_point)
                )
                await self._load_attribute_fields(api_version)
                coverage_due = True
                # Deals, cases and tasks whose record group changed this run: their files move too.
                self._moved_parents = set()

                # Step 1: Incremental sync for users
                self.logger.info("Syncing users (incremental)...")
                await self._sync_user_list(api_version, run_started_ms)

                # Step 2: Incremental sync for roles
                self.logger.info("Syncing roles and role permissions (incremental)...")
                roles_sync_point = await self.records_sync_point.read_sync_point(ROLES_SYNC_POINT_KEY)
                roles_last_ts_ms = roles_sync_point.get("lastSyncTimestamp")
                base_roles_soql = "SELECT Id, Name, ParentRoleId, DeveloperName, SystemModstamp FROM UserRole"
                base_user_to_role_soql = "SELECT Id, FirstName, LastName, Email, Phone, MobilePhone, Title, CreatedDate, LastModifiedDate, UserRoleId FROM User WHERE UserRoleId != null"
                if roles_last_ts_ms:
                    soql_datetime = to_soql_datetime(roles_last_ts_ms)
                    soql_query = f"{base_roles_soql} WHERE SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp ASC"
                    soql_user_to_role_query = f"{base_user_to_role_soql} AND LastModifiedDate >= {soql_datetime} ORDER BY LastModifiedDate ASC"
                    self.logger.debug("Incremental roles sync: fetching since %s", soql_datetime)
                else:
                    soql_query = f"{base_roles_soql} ORDER BY SystemModstamp ASC"
                    soql_user_to_role_query = f"{base_user_to_role_soql} ORDER BY LastModifiedDate ASC"
                    self.logger.debug("Full roles sync: no previous sync point")
                await self._sync_roles(
                    self._soql_query_paginated(api_version=api_version, q=soql_query),
                    self._soql_query_paginated(api_version=api_version, q=soql_user_to_role_query),
                )
                await self.records_sync_point.update_sync_point(
                    ROLES_SYNC_POINT_KEY,
                    {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                )

                # Step 3: Full sync for Public Groups and Queues
                self.logger.info("Syncing Public Groups and Queues (full)...")
                base_groups_soql = "SELECT Id, Name, DeveloperName, Type, CreatedDate, LastModifiedDate FROM Group WHERE Type IN ('Regular', 'Queue')"
                await self._sync_user_groups(
                    api_version=api_version,
                    group_records_pages=self._soql_query_paginated(
                        api_version=api_version, q=base_groups_soql,
                    ),
                )

                # Step 4: Incremental sync for Accounts
                newly_synced_account_ids: set[str] = set()
                async def _accounts() -> None:
                    nonlocal newly_synced_account_ids
                    self.logger.info("Syncing Accounts and sales prospect edges (incremental)...")
                    accounts_sync_point = await self.records_sync_point.read_sync_point(ACCOUNTS_SYNC_POINT_KEY)
                    accounts_last_ts_ms = accounts_sync_point.get("lastSyncTimestamp")
                    soql_accounts_query = await self._readable_soql(api_version, "Account", ACCOUNT_SOQL)
                    if accounts_last_ts_ms:
                        soql_datetime = to_soql_datetime(accounts_last_ts_ms)
                        self.logger.debug("Incremental account sync: fetching accounts changed since %s", soql_datetime)
                        account_pages = self._get_updated_account(
                            api_version=api_version,
                            soql_datetime=soql_datetime,
                            soql_accounts_query=soql_accounts_query,
                        )
                    else:
                        self.logger.debug("Full account sync: no previous sync point")
                        account_pages = self._typed_pages(
                            self._soql_query_paginated(api_version=api_version, q=soql_accounts_query),
                            SalesforceAccount,
                        )
                    newly_synced_account_ids = await self._sync_accounts(account_pages)
                    await self._save_step_checkpoint(
                        ACCOUNTS_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                await self._run_step("Account", ACCOUNT_SOQL, _accounts)

                # Step 5: Incremental sync for Contacts
                async def _contacts() -> None:
                    self.logger.info("Syncing Contacts and sales contact edges (incremental)...")
                    contacts_sync_point = await self.records_sync_point.read_sync_point(CONTACTS_SYNC_POINT_KEY)
                    contacts_last_ts_ms = contacts_sync_point.get("lastSyncTimestamp")
                    base_contacts_soql = await self._readable_soql(api_version, "Contact", CONTACT_SOQL)
                    if contacts_last_ts_ms:
                        soql_datetime = to_soql_datetime(contacts_last_ts_ms)
                        soql_contacts_query = f"{base_contacts_soql} WHERE LastModifiedDate >= {soql_datetime} ORDER BY LastModifiedDate ASC"
                        self.logger.debug("Incremental contacts sync: fetching since %s", soql_datetime)
                    else:
                        soql_contacts_query = f"{base_contacts_soql} ORDER BY LastModifiedDate ASC"
                        self.logger.debug("Full contacts sync: no previous sync point")
                    await self._sync_contacts(
                        self._soql_query_paginated(api_version=api_version, q=soql_contacts_query),
                    )
                    await self._save_step_checkpoint(
                        CONTACTS_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                await self._run_step("Contact", CONTACT_SOQL, _contacts)

                # Step 6: Incremental sync for Leads
                async def _leads() -> None:
                    self.logger.info("Syncing Leads and sales lead edges (incremental)...")
                    leads_sync_point = await self.records_sync_point.read_sync_point(LEADS_SYNC_POINT_KEY)
                    leads_last_ts_ms = leads_sync_point.get("lastSyncTimestamp")
                    base_leads_soql = await self._readable_soql(api_version, "Lead", LEAD_SOQL)
                    if leads_last_ts_ms:
                        soql_datetime = to_soql_datetime(leads_last_ts_ms)
                        soql_leads_query = f"{base_leads_soql} WHERE LastModifiedDate >= {soql_datetime} ORDER BY LastModifiedDate ASC"
                        self.logger.debug("Incremental leads sync: fetching since %s", soql_datetime)
                    else:
                        soql_leads_query = f"{base_leads_soql} ORDER BY LastModifiedDate ASC"
                        self.logger.debug("Full leads sync: no previous sync point")
                    await self._sync_leads(
                        self._soql_query_paginated(api_version=api_version, q=soql_leads_query),
                    )
                    await self._save_step_checkpoint(
                        LEADS_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                await self._run_step("Lead", LEAD_SOQL, _leads)

                # Step 7: Incremental sync for Products
                # 7.1 Ensure product record group exists (org -> record group BELONGS_TO + org -> record group PERMISSION)
                # Its readers (the users who may read Product2) are written by the
                # permission step; None keeps them until then.
                async def _products() -> None:
                    await self.data_entities_processor.on_new_record_groups([(self._product_record_group(), None)])
                    self.logger.debug("Product record group ensured.")

                    self.logger.info("Syncing Products (incremental)...")
                    products_sync_point = await self.records_sync_point.read_sync_point(PRODUCTS_SYNC_POINT_KEY)
                    products_last_ts_ms = await self._since(api_version, "Product2", products_sync_point)
                    base_products_soql = await self._readable_soql(api_version, "Product2", PRODUCT_SOQL)
                    await self._sync_products(
                        self._get_updated_product(api_version, products_last_ts_ms, base_products_soql),
                    )
                    await self._save_step_checkpoint(
                        PRODUCTS_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                await self._run_step("Product2", PRODUCT_SOQL, _products)

                # Step 8: Incremental sync for Opportunities as deals, record groups per account, dealOf/dealInfo/permission edges
                newly_synced_opp_ids: set[str] = set()
                async def _opportunities() -> None:
                    nonlocal newly_synced_opp_ids
                    self.logger.info("Syncing Opportunities (deals) (incremental)...")
                    opportunities_sync_point = await self.records_sync_point.read_sync_point(DEALS_SYNC_POINT_KEY)
                    opportunities_last_ts_ms = await self._since(api_version, "Opportunity", opportunities_sync_point)
                    base_opportunities_soql = self._with_attribute_fields(
                        "Opportunity", await self._readable_soql(api_version, "Opportunity", OPPORTUNITY_SOQL),
                    )
                    _opp_extra_where: list[str] = _date_bound_conditions(
                        "CreatedDate", opp_case_created_after_ms, opp_case_created_before_ms
                    )
                    opp_pages = self._get_updated_deal(
                        api_version,
                        opportunities_last_ts_ms,
                        base_opportunities_soql,
                        extra_where_conditions=_opp_extra_where,
                        updated_after_ms=opp_case_updated_after_ms,
                        updated_before_ms=opp_case_updated_before_ms,
                    )
                    # The FeedItem/FeedComment OR-branches in the incremental path can resurface
                    # parents whose LastModifiedDate is outside the configured updated_at window.
                    # Apply the per-page filter here so it runs regardless of the sync-point branch.
                    if opp_case_updated_after_ms or opp_case_updated_before_ms:
                        opp_pages = self._filter_pages_by_last_modified(
                            opp_pages, opp_case_updated_after_ms, opp_case_updated_before_ms,
                        )
                    newly_synced_opp_ids = await self._sync_opportunities(opp_pages)
                    await self._write_again_by_id(
                        api_version, RecordType.DEAL, base_opportunities_soql, SalesforceOpportunity, self._sync_opportunities,
                    )
                    await self._save_step_checkpoint(
                        DEALS_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                attribute_steps_ok["Opportunity"] = await self._run_step("Opportunity", OPPORTUNITY_SOQL, _opportunities)

                # Step 8.5: Sync soldIn edges (Product -> Deal) from OpportunityLineItems
                async def _line_items() -> None:
                    self.logger.info("Syncing soldIn edges (Product -> Deal) from OpportunityLineItems...")
                    products_sync_point = await self.records_sync_point.read_sync_point(SOLD_IN_SYNC_POINT_KEY)
                    products_last_ts_ms = await self._since(api_version, "OpportunityLineItem", products_sync_point)
                    base_sold_in_soql = await self._readable_soql(api_version, "OpportunityLineItem", LINE_ITEM_SOQL)
                    if products_last_ts_ms:
                        soql_datetime = to_soql_datetime(products_last_ts_ms)
                        soql_sold_in_query = f"{base_sold_in_soql} WHERE LastModifiedDate > {soql_datetime} ORDER BY LastModifiedDate ASC"
                        self.logger.debug("Incremental OpportunityLineItem sync: fetching since %s", soql_datetime)
                    else:
                        soql_sold_in_query = f"{base_sold_in_soql} ORDER BY LastModifiedDate ASC"
                        self.logger.debug("Full OpportunityLineItem sync: no product sync point filter")
                    await self._sync_sold_in_edges(
                        self._soql_query_paginated(
                            api_version=api_version, q=soql_sold_in_query, queryAll=True,
                        ),
                        api_version,
                    )
                    await self._save_step_checkpoint(
                        SOLD_IN_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                await self._run_step("OpportunityLineItem", LINE_ITEM_SOQL, _line_items)

                # Step 9: Incremental sync for Cases
                # 9.1 make a record group for cases with no account id
                newly_synced_case_ids: set[str] = set()
                async def _cases() -> None:
                    nonlocal newly_synced_case_ids
                    org_permission = Permission(
                        entity_type=EntityType.ORG,
                        type=PermissionType.READ,
                    )
                    record_group = RecordGroup(
                        name="Unlinked Cases",
                        external_group_id="UNASSIGNED-CASE",
                        group_type=RecordGroupType.CASE,
                        connector_name=self.connector_name,
                        connector_id=self.connector_id,
                    )
                    await self.data_entities_processor.on_new_record_groups([(record_group, [org_permission])])
                    self.logger.debug(f"Ensured case record group for cases with no account id.")

                    # 9.2 sync cases
                    self.logger.info("Syncing Cases (incremental)...")
                    cases_sync_point = await self.records_sync_point.read_sync_point(CASES_SYNC_POINT_KEY)
                    cases_last_ts_ms = await self._since(api_version, "Case", cases_sync_point)
                    base_cases_soql = self._with_attribute_fields(
                        "Case", await self._readable_soql(api_version, "Case", CASE_SOQL),
                    )
                    _case_extra_where: list[str] = _date_bound_conditions(
                        "CreatedDate", opp_case_created_after_ms, opp_case_created_before_ms
                    )
                    case_pages = self._get_updated_case(
                        api_version,
                        cases_last_ts_ms,
                        base_cases_soql,
                        extra_where_conditions=_case_extra_where,
                        updated_after_ms=opp_case_updated_after_ms,
                        updated_before_ms=opp_case_updated_before_ms,
                    )
                    if opp_case_updated_after_ms or opp_case_updated_before_ms:
                        case_pages = self._filter_pages_by_last_modified(
                            case_pages, opp_case_updated_after_ms, opp_case_updated_before_ms,
                        )
                    newly_synced_case_ids = await self._sync_cases(case_pages)
                    await self._write_again_by_id(
                        api_version, RecordType.CASE, base_cases_soql, SalesforceCase, self._sync_cases,
                    )
                    await self._save_step_checkpoint(
                        CASES_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                attribute_steps_ok["Case"] = await self._run_step("Case", CASE_SOQL, _cases)

                # Collect parent IDs that became eligible for the first time in this cycle.
                # Used by the task and file sync steps to backfill pre-existing children whose
                # LastModifiedDate predates the sync point cursor.
                newly_synced_parent_ids: Set[str] = (
                    newly_synced_account_ids
                    | newly_synced_opp_ids
                    | newly_synced_case_ids
                )
                if newly_synced_parent_ids:
                    self.logger.info(
                        "Newly eligible parents this cycle: %d "
                        "(%d accounts, %d opportunities, %d cases) — "
                        "will backfill their pre-existing tasks and files",
                        len(newly_synced_parent_ids),
                        len(newly_synced_account_ids),
                        len(newly_synced_opp_ids),
                        len(newly_synced_case_ids),
                    )

                # Step 10: Sync Tasks
                # 10.1 make a record group for tasks with no account id
                async def _tasks() -> None:
                    org_permission = Permission(
                        entity_type=EntityType.ORG,
                        type=PermissionType.READ,
                    )
                    record_group = RecordGroup(
                        name="Unlinked Tasks",
                        external_group_id="UNASSIGNED-TASK",
                        group_type=RecordGroupType.TASK,
                        connector_name=self.connector_name,
                        connector_id=self.connector_id,
                    )
                    await self.data_entities_processor.on_new_record_groups([(record_group, [org_permission])])
                    self.logger.debug(f"Ensured task record group for tasks with no account id.")

                    self.logger.info("Syncing Tasks (incremental)...")
                    tasks_sync_point = await self.records_sync_point.read_sync_point(TASKS_SYNC_POINT_KEY)
                    tasks_last_ts_ms = await self._since(api_version, "Task", tasks_sync_point)
                    base_tasks_soql = self._with_attribute_fields(
                        "Task", await self._readable_soql(api_version, "Task", TASK_SOQL),
                    )
                    await self._sync_tasks(
                        self._get_updated_task(
                            api_version,
                            tasks_last_ts_ms,
                            base_tasks_soql,
                            newly_synced_parent_ids=newly_synced_parent_ids | await self._owed_to("Task"),
                        ),
                        created_after_ms=opp_case_created_after_ms,
                        created_before_ms=opp_case_created_before_ms,
                        updated_after_ms=opp_case_updated_after_ms,
                        updated_before_ms=opp_case_updated_before_ms,
                    )
                    await self._write_again_by_id(
                        api_version, RecordType.TASK, base_tasks_soql, SalesforceTask, self._sync_tasks,
                    )
                    await self._save_step_checkpoint(
                        TASKS_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                attribute_steps_ok["Task"] = await self._run_step("Task", TASK_SOQL, _tasks)
                if attribute_steps_ok["Task"]:
                    await self._settle_owed("Task")

                # Step 11: Sync Files
                async def _files() -> None:
                    self.logger.info("Syncing Files (incremental)...")
                    files_sync_point = await self.records_sync_point.read_sync_point(FILES_SYNC_POINT_KEY)
                    files_last_ts_ms = files_sync_point.get("lastSyncTimestamp")
                    layout = await self.records_sync_point.read_sync_point(FILES_LAYOUT_SYNC_POINT_KEY) or {}
                    if (layout.get("version") or 0) < FILES_LAYOUT_VERSION:
                        # Files stored by older versions sit in the org-wide files group: read every
                        # file once so each moves under the record it is attached to.
                        files_last_ts_ms = None
                    await self._sync_files(
                        api_version=api_version,
                        file_records_pages=self._get_updated_file(
                            api_version,
                            files_last_ts_ms,
                            # A parent that moved to another record group takes its files along.
                            newly_synced_parent_ids=(
                                newly_synced_parent_ids | self._moved_parents | await self._owed_to("ContentVersion")
                            ),
                        ),
                        created_after_ms=opp_case_created_after_ms,
                        created_before_ms=opp_case_created_before_ms,
                        updated_after_ms=opp_case_updated_after_ms,
                        updated_before_ms=opp_case_updated_before_ms,
                    )
                    await self._save_step_checkpoint(
                        FILES_SYNC_POINT_KEY,
                        {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
                    )
                    await self._save_step_checkpoint(
                        FILES_LAYOUT_SYNC_POINT_KEY, {"version": FILES_LAYOUT_VERSION},
                    )
                if await self._run_step("ContentVersion", FILE_LINKS_SELECT, _files):
                    await self._settle_owed("ContentVersion")

                # Step 11.5: take out what Salesforce deleted since the last sync (getDeleted),
                # before the permission step asks Salesforce about those records.
                self.logger.info("Removing records deleted in Salesforce...")
                deletions = self._deletions(api_version)
                for sobject in DELETION_TRACKED:
                    async with self._object_step(f"deleted {sobject}"):
                        # Read per object: an earlier object's failed read makes this run incomplete.
                        await deletions.run_one(
                            api_version, sobject, run_started_ms, mode=self._deletions_start(),
                        )
                async with self._object_step("deleted Account groups"):
                    await deletions.release_held_account_groups()
                if self._full_run_parents is None:
                    # A full sync unlinks every copy it did not write; an incremental one checks
                    # that each stored file is still on its record. That check removes what it does
                    # not find, so a run that did not read everything leaves it to the next run.
                    async with self._object_step("file links"):
                        await self._settle_private_files(
                            await self._file_links(api_version).run(remove=self._read_everything)
                        )

                # Step 12: Sync permissions edges
                self.logger.info("Syncing permissions edges...")
                await self._sync_permissions_edges(api_version=api_version)

                # A date filter reads only part of the records, so such a run never completes a values chunk.
                coverage_complete = bool(
                    reads_every_record and all(attribute_steps_ok.values()) and self._read_everything
                    and not self._failed_steps
                    and not any((opp_case_created_after_ms, opp_case_created_before_ms,
                                 opp_case_updated_after_ms, opp_case_updated_before_ms))
                )

                if self._failed_steps:
                    # Records it wrote have their access; the run still read only part of Salesforce.
                    raise IncompleteSyncError(
                        f"Salesforce sync incomplete: could not read {', '.join(self._failed_steps)}"
                    )
                self.logger.info("Salesforce full sync completed.")

            # The runner logs a failed run once (sync_run.end).
            finally:
                self._full_run_parents = None
                if coverage_due:
                    await self._finish_attribute_coverage(
                        complete=coverage_complete,
                        read={sobject for sobject, ok in attribute_steps_ok.items() if ok},
                    )

    async def get_updated_record_ids(
            self,
            since_timestamp_ms: int,
            record_types: Optional[List[str]] = None,
        ) -> Set[str]:
            """
            Get record IDs that have updated discussions, comments, or call logs since a timestamp.
            This queries:
            1. FeedItems (Chatter posts) created/modified since the cutoff
            2. FeedComments (replies to Chatter) created since the cutoff
            3. Tasks (Call logs) created/modified since the cutoff
            """
            if not self.data_source:
                self.logger.error("get_updated_record_ids: data source not initialized")
                return set()

            api_version = await self._get_api_version()
            cutoff_datetime = to_soql_datetime(since_timestamp_ms)
            updated_record_ids: Set[str] = set()

            # ── Query 1: FeedItems created or modified since cutoff ──────────────
            # FeedItems track Chatter posts, tracked field changes, content posts, etc.
            # ParentId points to the parent record (Opportunity, Account, Case, etc.)
            feeditem_soql = (
                "SELECT ParentId, Parent.Type "
                "FROM FeedItem "
                f"WHERE (CreatedDate >= {cutoff_datetime} OR LastModifiedDate >= {cutoff_datetime})"
            )

            if record_types:
                # Filter by parent object type (e.g. only Opportunities and Cases)
                type_list = ", ".join(f"'{t}'" for t in record_types)
                feeditem_soql += f" AND Parent.Type IN ({type_list})"

            try:
                async for page in self._soql_query_paginated(
                    api_version=api_version, q=feeditem_soql,
                ):
                    for row in page:
                        parent_id = row.get("ParentId")
                        if parent_id:
                            updated_record_ids.add(parent_id)
                self.logger.info(
                    f"Found {len(updated_record_ids)} records with updated FeedItems since {cutoff_datetime}"
                )
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error querying FeedItems: {e}")

            # ── Query 2: FeedComments created since cutoff ────────────────────────
            # FeedComments are replies to FeedItems. We need to join back to FeedItem
            # to get the ParentId (the actual record ID).
            # Note: FeedComment.FeedItemId -> FeedItem.Id -> FeedItem.ParentId
            feedcomment_soql = (
                "SELECT FeedItemId "
                "FROM FeedComment "
                f"WHERE CreatedDate >= {cutoff_datetime}"
            )

            try:
                feed_item_ids: List[str] = []
                async for page in self._soql_query_paginated(
                    api_version=api_version, q=feedcomment_soql,
                ):
                    for row in page:
                        fid = row.get("FeedItemId")
                        if fid:
                            feed_item_ids.append(fid)

                if feed_item_ids:
                    # Batch lookup of FeedItem.ParentId for these FeedItems.
                    # Salesforce allows up to ~4000 items in an IN clause; batch at
                    # 500 for safety (same as the existing pattern).
                    BATCH_SIZE = 500
                    for i in range(0, len(feed_item_ids), BATCH_SIZE):
                        batch = feed_item_ids[i : i + BATCH_SIZE]
                        in_clause = ", ".join(f"'{fid}'" for fid in batch)

                        lookup_soql = (
                            f"SELECT ParentId, Parent.Type FROM FeedItem WHERE Id IN ({in_clause})"
                        )
                        if record_types:
                            type_list = ", ".join(f"'{t}'" for t in record_types)
                            lookup_soql += f" AND Parent.Type IN ({type_list})"

                        async for lookup_page in self._soql_query_paginated(
                            api_version=api_version, q=lookup_soql,
                        ):
                            for row in lookup_page:
                                parent_id = row.get("ParentId")
                                if parent_id:
                                    updated_record_ids.add(parent_id)

                self.logger.info(
                    f"Found {len(updated_record_ids)} total records after including FeedComment updates"
                )
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error querying FeedComments: {e}")

            # ── Query 3: Tasks (Call logs) created or modified since cutoff ──────
            # TaskSubtype = 'Call' identifies call logs
            # WhatId points to the parent record (Opportunity, Case, Account, etc.)
            task_soql = (
                "SELECT WhatId, What.Type "
                "FROM Task "
                f"WHERE TaskSubtype = 'Call' "
                f"AND (CreatedDate >= {cutoff_datetime} OR LastModifiedDate >= {cutoff_datetime})"
            )

            if record_types:
                type_list = ", ".join(f"'{t}'" for t in record_types)
                task_soql += f" AND What.Type IN ({type_list})"

            try:
                async for page in self._soql_query_paginated(
                    api_version=api_version, q=task_soql,
                ):
                    for row in page:
                        what_id = row.get("WhatId")
                        if what_id:
                            updated_record_ids.add(what_id)
                self.logger.info(
                    f"Found {len(updated_record_ids)} total records after including Call logs"
                )
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error querying Tasks: {e}")

            # ── Query 4: Comments on Call logs ────────────────────────────────────
            # Call logs can have FeedComments too — we need to find Tasks that have
            # new comments, then add their WhatId to the set.
            # Strategy: Query FeedComments where ParentId (the Task.Id) is a Call Task,
            # then look up the Task to get WhatId.
            call_comment_soql = (
                "SELECT FeedItemId "
                "FROM FeedComment "
                f"WHERE CreatedDate >= {cutoff_datetime}"
            )

            try:
                feed_item_ids_for_calls: List[str] = []
                async for page in self._soql_query_paginated(
                    api_version=api_version, q=call_comment_soql,
                ):
                    for row in page:
                        fid = row.get("FeedItemId")
                        if fid:
                            feed_item_ids_for_calls.append(fid)

                if feed_item_ids_for_calls:
                    BATCH_SIZE = 500
                    for i in range(0, len(feed_item_ids_for_calls), BATCH_SIZE):
                        batch = feed_item_ids_for_calls[i : i + BATCH_SIZE]
                        in_clause = ", ".join(f"'{fid}'" for fid in batch)

                        # Find FeedItems whose Parent is a Task with TaskSubtype = 'Call'
                        lookup_soql = (
                            f"SELECT ParentId, Parent.Type FROM FeedItem WHERE Id IN ({in_clause}) "
                            f"AND Parent.Type = 'Task'"
                        )

                        task_ids: List[str] = []
                        async for lookup_page in self._soql_query_paginated(
                            api_version=api_version, q=lookup_soql,
                        ):
                            for row in lookup_page:
                                pid = row.get("ParentId")
                                if pid:
                                    task_ids.append(pid)

                        if task_ids:
                            # Fetch the WhatId for these Tasks (filtering TaskSubtype = Call)
                            task_in_clause = ", ".join(f"'{tid}'" for tid in task_ids)
                            task_lookup_soql = (
                                f"SELECT WhatId, What.Type FROM Task "
                                f"WHERE Id IN ({task_in_clause}) AND TaskSubtype = 'Call'"
                            )
                            if record_types:
                                type_list = ", ".join(f"'{t}'" for t in record_types)
                                task_lookup_soql += f" AND What.Type IN ({type_list})"

                            async for task_page in self._soql_query_paginated(
                                api_version=api_version, q=task_lookup_soql,
                            ):
                                for row in task_page:
                                    what_id = row.get("WhatId")
                                    if what_id:
                                        updated_record_ids.add(what_id)

                self.logger.info(
                    f"Found {len(updated_record_ids)} total records after including Call log comments"
                )
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error querying Call log comments: {e}")

            self.logger.info(
                f"get_updated_record_ids complete: {len(updated_record_ids)} unique record IDs "
                f"with updated activity since {cutoff_datetime}"
            )
            return updated_record_ids

    def user_to_app_user(self, user: SalesforceUser) -> AppUser:
        return AppUser(
            app_name=self.connector_name,
            connector_id=self.connector_id,
            source_user_id=user.Id,
            email=user.Email or "",
            first_name=user.FirstName or "",
            last_name=user.LastName or "",
            full_name=f"{user.FirstName or ''} {user.LastName or ''}".strip(),
            org_id=self.data_entities_processor.org_id,
            title=user.Title,
            source_created_at=_parse_salesforce_timestamp(user.CreatedDate) or None,
            source_updated_at=_parse_salesforce_timestamp(user.LastModifiedDate) or None,
        )

    def role_to_app_role(self, role: SalesforceRole) -> AppRole:
        return AppRole(
            app_name=self.connector_name,
            connector_id=self.connector_id,
            source_role_id=role.Id,
            name=role.Name or "",
            org_id=self.data_entities_processor.org_id,
            parent_role_id=role.ParentRoleId,
            source_updated_at=_parse_salesforce_timestamp(role.SystemModstamp),
        )

    async def _sync_user_list(self, api_version: str, run_started_ms: int) -> None:
        """The users changed since the last run, linked unless they cannot sign in, then the ineligible withdrawn."""
        user_sync_point = await self.user_sync_point.read_sync_point(USERS_SYNC_POINT_KEY)
        last_sync_ts_ms = user_sync_point.get("lastSyncTimestamp")
        base_soql = (
            "SELECT Id, FirstName, LastName, Email, Phone, MobilePhone, Title, IsActive, UserType, CreatedDate, "
            "LastModifiedDate, UserRoleId FROM User"
        )
        if last_sync_ts_ms:
            soql_datetime = to_soql_datetime(last_sync_ts_ms)
            soql_query = f"{base_soql} WHERE LastModifiedDate >= {soql_datetime} ORDER BY LastModifiedDate ASC"
            self.logger.debug("Incremental user sync: fetching users modified since %s", soql_datetime)
        else:
            soql_query = f"{base_soql} ORDER BY LastModifiedDate ASC"
            self.logger.debug("Full user sync: no previous sync point, fetching all users")
        # One snapshot for the linking, the withdrawal and the checkpoint: read twice, a user unfrozen in between
        # would be skipped here and missing from the checkpoint, so never linked again.
        frozen = await self._eligibility(api_version).frozen_user_ids()
        if frozen is None:
            # Unknown is not empty: a frozen user would be linked, so nobody is, and these users are read again.
            await self._withdraw_ineligible_users(api_version, set(), None)
            await self._register_authenticated_identity(api_version)
            return
        self._soql_cut = False
        # A full read lists every user whatever the status; an incremental one only the changed ones.
        listing = self._user_listing = SourceUserListing(includes_inactive=not last_sync_ts_ms)
        inactive_user_ids = await self._sync_users(
            self._soql_query_paginated(api_version=api_version, q=soql_query), listing, frozen=frozen,
        )
        if self._soql_cut:
            listing.cut("the user query said more follows with no way to continue")
        else:
            listing.finish()
            if last_sync_ts_ms:
                await self._settle_authenticator(api_version, listing)
        await self._withdraw_ineligible_users(api_version, inactive_user_ids, frozen)
        await self._register_authenticated_identity(api_version)
        await self.user_sync_point.update_sync_point(
            USERS_SYNC_POINT_KEY,
            {"lastSyncTimestamp": checkpoint_for(run_started_ms)},
        )

    async def _sync_users(
        self, user_records_pages: SalesforceRawPageStream, listing: SourceUserListing | None = None,
        frozen: set[str] | None = None,
    ) -> set[str]:
        """Sync users from Salesforce, committing each Salesforce page in its own
        transaction.  Per-page commit semantics: a crash mid-stream leaves earlier
        pages persisted; the sync point is only advanced if every page completes.

        Returns the ids of the users who are not linked to the connector (see
        ``_withdraw_ineligible_users``): inactive ones cannot sign in, and a user of a type
        outside ``READER_USER_TYPES`` is nobody's account (a site's guest user)."""
        try:
            total = 0
            inactive: set[str] = set()
            async for page in user_records_pages:
                if not page:
                    continue
                parsed_users = [SalesforceUser.model_validate(r) for r in page]
                if listing is not None:
                    for u in parsed_users:
                        listing.add_row(u.Email, u.Id)
                # A frozen user cannot sign in either, so it is not linked: linked, a frozen duplicate of an active
                # user's address would read as that address changing hands and take the active user's access.
                app_users = []
                for u in parsed_users:
                    if u.IsActive is not False and u.UserType in READER_USER_TYPES:
                        if u.Id not in (frozen or ()):
                            app_users.append(self.user_to_app_user(u))
                    elif u.Id:
                        inactive.add(u.Id)
                if app_users:
                    await self.data_entities_processor.on_new_app_users(app_users)
                    total += len(app_users)
            self.logger.info("Finished syncing %d Salesforce users (%d not linked)", total, len(inactive))
            return inactive
        except Exception as e:
            self.logger.debug(f"Error syncing users: {e}", exc_info=True)
            raise

    def _deletions(self, api_version: str) -> SalesforceDeletions:
        def list_ids(soql: str, *, query_all: bool) -> SalesforceRawPageStream:
            return self._soql_query_paginated(api_version=api_version, q=soql, queryAll=query_all)
        return SalesforceDeletions(
            data_source=self.data_source,
            processor=self.data_entities_processor,
            data_store_provider=self.data_store_provider,
            sync_point=self.records_sync_point,
            connector_id=self.connector_id,
            logger=self.logger,
            now_ms=lambda: get_epoch_timestamp_in_ms(),
            list_ids=list_ids,
        )

    def _file_links(self, api_version: str) -> SalesforceFileLinks:
        def rows(soql: str) -> SalesforceRawPageStream:
            return self._soql_query_paginated(api_version=api_version, q=soql)
        return SalesforceFileLinks(rows, self.data_entities_processor, self.data_store_provider,
                                   self.connector_id, self.logger)

    async def _ensure_files_group(self) -> str:
        """The record group for files whose record has none stored. It has no audience of its own: a file is read by
        whoever reads the record it is attached to. [] clears the org-wide READ older versions gave this group."""
        external_id = f"{self.data_entities_processor.org_id}-files"
        await self.data_entities_processor.on_new_record_groups([(RecordGroup(
            name="Salesforce Files",
            external_group_id=external_id,
            group_type=RecordGroupType.SALESFORCE_FILE,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            is_internal=True,
        ), [])])
        return external_id

    async def _write_with_its_files(self, record: Record, stored: dict[str, Any]) -> None:
        """Write a stored deal, case or task (``stored``: its node) again, and file its files with it.

        A file takes its access from its record only while both are in one record group, and otherwise from its own
        group: left behind there it would be open to all who read the account, and in "Unlinked Deals" to everybody. So
        when the record changes its group, its files first go to the files group, which nobody reads, and to the new group
        after it. No write in between opens them, and none of it waits for the file step, which Salesforce may refuse.
        That a move is under way is noted first: where it stops half way, the next sync begins with the rest."""
        files: list[Record] = []
        if stored.get("externalGroupId") != record.external_record_group_id:
            files = await self.data_entities_processor.get_records_by_parent(
                self.connector_id, record.external_record_id, RecordType.FILE.value,
            )
        if files:
            await self.records_sync_point.update_sync_point(FILES_LAYOUT_SYNC_POINT_KEY, {"withRecords": False})
            await self._file_in(await self._ensure_files_group(), files, record.record_type)
        await self.data_entities_processor.on_record_content_update(record)
        if files:
            await self._file_in(record.external_record_group_id, files, record.record_type)
            await self.records_sync_point.update_sync_point(FILES_LAYOUT_SYNC_POINT_KEY, {"withRecords": True})

    async def _file_in(self, group: str, files: list[Record], on: RecordType) -> None:
        """Put these files, stored below a record of type ``on``, in a record group. A private one keeps its readers."""
        for file in files:
            copy = await self.data_entities_processor.get_file_record_by_id(file.id)
            if copy is None:
                continue
            copy.external_record_group_id = group
            copy.parent_record_type = on
            copy.inherit_permissions = await self._takes_access_from_record(file.id)
            await self.data_entities_processor.on_record_metadata_update(copy)

    async def _file_with_their_records(self) -> None:
        """Put each stored file that is in another record group than its record in that one (``_write_with_its_files``):
        older versions left it behind until a file step ran, and so does a sync that stops between two writes. It asks
        Salesforce nothing. The files are looked through once, and again after a move that did not end or while a sync still
        owes some. Without a licence key no access is written, and there is none to put right."""
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return
        layout = await self.records_sync_point.read_sync_point(FILES_LAYOUT_SYNC_POINT_KEY) or {}
        if layout.get("withRecords") and not await self._owed_to("ContentVersion"):
            return
        files: dict[str, list[Record]] = defaultdict(list)
        for file in await self.data_entities_processor.get_records_by_record_type(self.connector_id, RecordType.FILE):
            if file.parent_external_record_id and not file.is_deleted:
                files[file.parent_external_record_id].append(file)
        async with self.data_store_provider.transaction() as tx_store:
            nodes = await _get_nodes_by_field_in_batched(
                tx_store, collection=CollectionNames.RECORDS.value, field="externalRecordId", values=sorted(files),
            )
        for node in nodes:
            group = node.get("externalGroupId")
            if group and node.get("connectorId") == self.connector_id and not in_connector_trash(node):
                await self._file_in(
                    group, [f for f in files[node["externalRecordId"]] if f.external_record_group_id != group],
                    RecordType(node["recordType"]),
                )
        await self.records_sync_point.update_sync_point(FILES_LAYOUT_SYNC_POINT_KEY, {"withRecords": True})

    async def _feed_pages(self, api_version: str, q: str) -> SalesforceRawPageStream:
        """Pages of a FeedItem or FeedComment query that finds deals and cases whose
        discussion changed. Two answers mean the org will never list them, and the rest of
        the sync goes on without: no Chatter in the org (INVALID_TYPE), and a connected user
        without View All Data, whom Salesforce does not let list posts (the admin is told).
        Any other failure raises, so the step's checkpoint stays and the next sync reads again."""
        try:
            async for page in self._soql_query_paginated(api_version=api_version, q=q):
                yield page
        except Exception as e:
            answer = salesforce_error(e)
            if answer is not None and answer.error_code == "INVALID_TYPE":
                self.logger.debug("This Salesforce org has no Chatter: %s", answer)
                return
            if answer is not None and answer.error_code == "MALFORMED_QUERY" and (
                "View All Data" in answer.detail or "filter by Id" in answer.detail
            ):
                self.logger.warning("Chatter posts cannot be listed by the connected user: %s", answer)
                self._problems.note(CHATTER_NEEDS_VIEW_ALL)
                return
            raise

    async def _email_pages(self, api_version: str, q: str) -> SalesforceRawPageStream:
        """Pages of an EmailMessage query. An org without Enhanced Email, or a connected user
        who cannot read EmailMessage, answers INVALID_TYPE: there are no email-linked files to
        find, and the read is done. Any other failure raises, so the step reads again."""
        try:
            async for page in self._soql_query_paginated(api_version=api_version, q=q):
                yield page
        except Exception as e:
            answer = salesforce_error(e)
            if answer is not None and answer.error_code == "INVALID_TYPE":
                log_event(self.logger, "salesforce.object.absent", sobject="EmailMessage")
                return
            raise

    def _eligibility(self, api_version: str) -> SalesforceEligibility:
        def rows(soql: str) -> SalesforceRawPageStream:
            return self._soql_query_paginated(api_version=api_version, q=soql)
        return SalesforceEligibility(rows, self.logger,
                                     on_unreadable=lambda what: self._problems.note(unreadable_list(what)))

    async def _eligible_emails(self, api_version: str, frozen: Optional[set[str]]) -> Optional[set[str]]:
        """Lower-cased emails of the Salesforce users who can sign in; None when unreadable."""
        emails: set[str] = set()
        try:
            async for page in self._soql_query_paginated(api_version=api_version, q=READERS_SOQL):
                emails.update(
                    u["Email"].lower() for u in page
                    if u.get("Email") and u.get("Id") not in (frozen or set())
                )
        except Exception as e:  # unknown, so nobody is withdrawn
            self.logger.warning("Could not list the active Salesforce users: %s", e)
            self._problems.note(unreadable_list("active users"))
            return None
        return emails

    async def _settle_authenticator(self, api_version: str, listing: SourceUserListing) -> None:
        """An incremental user read lists only changed users, so the authenticator's own User row is
        looked up by email, active or not: found, they are PRESENT; not found, ABSENT. A lookup that
        fails or is cut leaves them UNKNOWN."""
        email = await self.authenticator_email()
        if not email or listing.presence(email) is not Presence.UNKNOWN:
            return
        quoted = email.replace("\\", "\\\\").replace("'", "\\'")
        cut_before, self._soql_cut = self._soql_cut, False
        try:
            found = await self._fetch_first_record(
                api_version=api_version, soql=f"SELECT Id FROM User WHERE Email = '{quoted}' LIMIT 1",
            )
        except Exception as e:
            self.logger.warning("Could not look up the authenticator among the Salesforce users: %s", e)
            return
        finally:
            lookup_cut, self._soql_cut = self._soql_cut, cut_before or self._soql_cut
        if found:
            listing.settle(email, Presence.PRESENT)
        elif not lookup_cut:  # a lookup cut before any record arrived did not show they are absent
            listing.settle(email, Presence.ABSENT)

    async def _withdraw_ineligible_users(
        self, api_version: str, inactive_user_ids: set[str], frozen: Optional[set[str]],
    ) -> None:
        """Take the connector away from users who cannot sign in to Salesforce: inactive and
        frozen ones (``frozen``, None when unreadable; both read in full every sync, as
        freezing does not change the User row). A user unfrozen since the last sync is
        linked again. A list that cannot be read withdraws nobody on its account."""
        eligibility = self._eligibility(api_version)
        # Read in full every sync: an install upgraded from a version that linked inactive
        # users never sees them again in the incremental user list.
        inactive = await eligibility.inactive_user_ids()
        point = await self.user_sync_point.read_sync_point(FROZEN_USERS_SYNC_POINT_KEY) or {}
        previously_frozen = set(point.get("userIds") or [])
        ineligible = set(inactive_user_ids) | (inactive or set()) | (frozen or set())
        if ineligible:
            # Salesforce emails are not unique: a PipesHub user keeps the connector while any
            # Salesforce user with their email can still sign in.
            eligible = await self._eligible_emails(api_version, frozen)
            if eligible is not None:
                stored = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
                gone = [u for u in stored
                        if u.source_user_id in ineligible and (u.email or "").lower() not in eligible]
                if gone:
                    # Their grants go too: the product group keeps its stored list when its
                    # readers cannot be read. A user linked again gets them back from the
                    # permission step, which reads every linked user on every sync.
                    await self.data_entities_processor.withdraw_app_user_access(
                        self.connector_id, gone, drop_grants=True)
        if frozen is None:
            return
        thawed = sorted(previously_frozen - frozen)
        if thawed:
            safe = _sanitize_soql_ids_batch(thawed, self.logger, "unfrozen users")
            if safe:
                ids_clause = "','".join(safe)
                soql = (
                    "SELECT Id, FirstName, LastName, Email, Phone, MobilePhone, Title, IsActive, UserType, CreatedDate, "
                    f"LastModifiedDate, UserRoleId FROM User WHERE Id IN ('{ids_clause}')"
                )
                await self._sync_users(self._soql_query_paginated(api_version=api_version, q=soql))
        await self.user_sync_point.update_sync_point(
            FROZEN_USERS_SYNC_POINT_KEY, {"userIds": sorted(frozen)},
        )

    def _parse_opportunities(
        self, acc: SalesforceAccount
    ) -> Tuple[Optional[int], bool]:
        """
        Parse Opportunities subquery on a SalesforceAccount (already sorted by CloseDate ASC).
        Returns (end_time_ms, active_customer):
        - end_time_ms: first won opportunity CloseDate (epoch ms), or None.
        - active_customer: True if any opportunity has IsClosed == False.
        """
        opportunities = acc.Opportunities or {}
        records = opportunities.get("records") or []
        end_time_ms: Optional[int] = None
        active_customer = False
        for opp in records:
            if opp.get("IsClosed") is False:
                active_customer = True
            if end_time_ms is None and opp.get("IsWon") is True:
                close_date = opp.get("CloseDate")
                parsed = _parse_salesforce_timestamp(close_date)
                if parsed is not None:
                    end_time_ms = parsed
        return (end_time_ms, active_customer)

    async def _get_account_ids_for_opportunities(self, opportunity_ids: set) -> Dict[str, str]:
        """
        Bulk-fetch AccountId for a set of Opportunity IDs.
        Returns a mapping of opportunity_id -> account_id.
        """
        return await self._get_account_ids_for_object(
            object_name="Opportunity",
            ids=opportunity_ids,
            log_context="opportunity account lookup",
        )

    async def _get_account_ids_for_cases(self, case_ids: set) -> Dict[str, str]:
        """
        Bulk-fetch AccountId for a set of Case IDs.
        Returns a mapping of case_id -> account_id.
        """
        return await self._get_account_ids_for_object(
            object_name="Case",
            ids=case_ids,
            log_context="case account lookup",
        )

    async def _get_account_ids_for_object(
        self,
        object_name: str,
        ids: set,
        log_context: str,
    ) -> Dict[str, str]:
        """
        Generic bulk-fetch of AccountId for a set of IDs of a given Salesforce object.

        Issues one SOQL query per 500-ID batch; batches are streamed sequentially and
        each page is processed page-by-page to keep memory bounded.

        Returns a mapping of object_id -> account_id (entries with null AccountId
        are omitted).
        """
        if not ids:
            return {}
        api_version = await self._get_api_version()
        _BATCH = 500
        id_list = list(ids)

        queries: List[str] = []
        for i in range(0, len(id_list), _BATCH):
            safe_ids = _sanitize_soql_ids_batch(
                id_list[i : i + _BATCH], self.logger, log_context,
            )
            if not safe_ids:
                continue
            ids_clause = "','".join(safe_ids)
            queries.append(
                f"SELECT Id, AccountId FROM {object_name} WHERE Id IN ('{ids_clause}')"
            )

        result: Dict[str, str] = {}
        for q in queries:
            async for page in self._soql_query_paginated(api_version=api_version, q=q):
                for rec in page:
                    if rec.get("Id") and rec.get("AccountId"):
                        result[rec["Id"]] = rec["AccountId"]
        return result

    def _build_product_record(self, product: SalesforceProduct, list_price: Optional[float] = None) -> ProductRecord:
        """
        Build a ProductRecord from a raw Salesforce Product2 API row.

        Expected keys: Id, Name, ProductCode, Family, IsActive,
        StockKeepingUnit, CreatedDate, LastModifiedDate.
        list_price is optionally provided from a PricebookEntry lookup.
        """
        product_id = product.Id
        weburl = HttpUrl(f"{self.salesforce_instance_url}/{product_id}")
        product_record = ProductRecord(
            record_name=product.Name or "",
            record_type=RecordType.PRODUCT,
            record_group_type=RecordGroupType.PRODUCT,
            external_record_id=product_id,
            external_revision_id=product.SystemModstamp,
            external_record_group_id=self.data_entities_processor.org_id + "-product",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            product_code=product.ProductCode,
            product_family=product.Family,
            is_active=product.IsActive,
            sku=product.StockKeepingUnit,
            list_price=list_price,
            source_created_at=_parse_salesforce_timestamp(product.CreatedDate),
            source_updated_at=_parse_salesforce_timestamp(product.LastModifiedDate),
            preview_renderable=False,
            weburl=str(weburl) if weburl is not None else None,
        )
        return product_record

    def _build_deal_record(self, opp: SalesforceOpportunity) -> DealRecord:
        """
        Build a DealRecord from a raw Salesforce Opportunity API row.

        Expected keys: Id, Name, AccountId, Account (nested), StageName, Amount, ExpectedRevenue,
        CloseDate, Probability, Type, OwnerId, IsWon, IsClosed, CreatedDate, LastModifiedDate.
        """
        opp_id = opp.Id
        account_id = "UNASSIGNED-DEAL"
        if opp.AccountId and (opp.Account or {}).get("Name"):
            account_id = opp.AccountId
        last_modified_epoch = _parse_salesforce_timestamp(opp.LastModifiedDate)
        latest_comment_epoch: Optional[int] = opp.latest_comment_epoch
        effective_revision_epoch: Optional[int] = max(
            filter(lambda x: x is not None, [last_modified_epoch, latest_comment_epoch]),
            default=None,
        )
        weburl = (
            str(HttpUrl(f"{self.salesforce_instance_url}/{opp_id}"))
            if self.salesforce_instance_url and opp_id
            else None
        )
        deal_record = DealRecord(
            record_name=opp.Name or "",
            record_type=RecordType.DEAL,
            record_group_type=RecordGroupType.DEAL,
            external_record_id=opp_id,
            external_record_group_id=account_id,
            version=1,
            external_revision_id=str(effective_revision_epoch) if effective_revision_epoch is not None else None,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            org_id=self.data_entities_processor.org_id,
            name=opp.Name or "",
            amount=float(opp.Amount) if opp.Amount is not None else None,
            expected_revenue=float(opp.ExpectedRevenue) if opp.ExpectedRevenue is not None else None,
            expected_close_date=str(opp.CloseDate) if opp.CloseDate else None,
            conversion_probability=float(opp.Probability) if opp.Probability is not None else None,
            type=opp.Type,
            owner_id=opp.OwnerId,
            is_won=opp.IsWon,
            is_closed=opp.IsClosed,
            created_date=str(opp.CreatedDate) if opp.CreatedDate else None,
            close_date=str(opp.CloseDate) if opp.CloseDate else None,
            source_attributes=self._custom_attributes("Opportunity", opp.sf_custom_fields),
            source_created_at=_parse_salesforce_timestamp(opp.CreatedDate),
            source_updated_at=last_modified_epoch,
            inherit_permissions=False,
            preview_renderable=False,
            weburl=weburl,
        )
        return deal_record

    @staticmethod
    def _case_state_category(case_row: SalesforceCase) -> StateCategory | None:
        """IsClosed is set by the org's own case status definitions, so it decides
        done; an open case's status names only how far it got."""
        if case_row.IsClosed is None:
            return None
        if case_row.IsClosed:
            return StateCategory.DONE
        category = state_category_of(map_status(case_row.Status))
        if category in (None, StateCategory.DONE.value, StateCategory.CANCELLED.value):
            return StateCategory.OPEN
        return StateCategory(category)

    def _build_case_record(self, case_row: SalesforceCase) -> TicketRecord:
        """
        Build a TicketRecord (CASE) from a raw Salesforce Case API row.

        Expected keys: Id, Status, Priority, Type, Owner (nested), Contact (nested),
        CreatedBy (nested), AccountId, SystemModstamp, CreatedDate, LastModifiedDate.
        """
        case_id = case_row.Id

        case_number = case_row.CaseNumber
        case_name = case_row.Subject or f"Case {case_number}"
        account = case_row.AccountId or None
        external_record_group_id = account if account else "UNASSIGNED-CASE"
        weburl = None
        if self.salesforce_instance_url and case_id:
            try:
                weburl = HttpUrl(f"{self.salesforce_instance_url}/{case_id}")
            except Exception:
                pass
        owner = case_row.Owner or {}
        reporter = case_row.Contact or {}
        created_by = case_row.CreatedBy or {}
        system_modstamp_epoch = _parse_salesforce_timestamp(case_row.SystemModstamp)
        latest_feeditem_epoch: Optional[int] = case_row.latest_comment_epoch
        effective_revision_epoch: Optional[int] = max(
            filter(lambda x: x is not None, [system_modstamp_epoch, latest_feeditem_epoch]),
            default=None,
        )
        case_record = TicketRecord(
            record_name=case_name,
            record_type=RecordType.CASE,
            record_group_type=RecordGroupType.CASE,
            external_record_id=case_id,
            external_record_group_id=external_record_group_id,
            external_revision_id=str(effective_revision_epoch) if effective_revision_epoch is not None else None,
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            status=case_row.Status,
            state_category=self._case_state_category(case_row),
            priority=case_row.Priority,
            type=case_row.Type,
            assignee=owner.get("Name"),
            assignee_email=owner.get("Email"),
            reporter_name=reporter.get("Name"),
            reporter_email=reporter.get("Email"),
            creator_name=created_by.get("Name"),
            creator_email=created_by.get("Email"),
            source_attributes=self._custom_attributes("Case", case_row.sf_custom_fields),
            source_created_at=_parse_salesforce_timestamp(case_row.CreatedDate),
            source_updated_at=_parse_salesforce_timestamp(case_row.LastModifiedDate),
            inherit_permissions=False,
            preview_renderable=False,
            weburl=str(weburl) if weburl is not None else None,
        )
        return case_record

    def _build_task_record(
        self,
        task_row: SalesforceTask,
        opp_account_map: Optional[Dict[str, str]] = None,
        case_account_map: Optional[Dict[str, str]] = None,
    ) -> TicketRecord:
        """
        Build a TicketRecord (TASK) from a raw Salesforce Task API row.

        Expected keys: Id, Subject, Status, Priority, TaskSubtype, WhatId, What (nested),
        Owner (nested), CreatedBy (nested), SystemModstamp, ActivityDate, CreatedDate,
        LastModifiedDate.

        opp_account_map and case_account_map are pre-fetched bulk lookups
        (opportunity_id -> account_id, case_id -> account_id) supplied by the
        caller to avoid per-task Salesforce API calls (N+1 problem).
        """
        task_id = task_row.Id
        what_id = task_row.WhatId or None
        what_obj = task_row.What
        what_type = (what_obj.get("Type") if what_obj else None) or None
        _WHAT_TYPE_TO_RECORD_TYPE: Dict[str, RecordType] = {
            "Opportunity": RecordType.DEAL,
            "Case": RecordType.CASE,
            "Product2": RecordType.PRODUCT,
        }
        parent_id = None
        parent_record_type: Optional[RecordType] = None
        if what_type in ("Opportunity", "Case", "Product2"):
            parent_id = what_id
            parent_record_type = _WHAT_TYPE_TO_RECORD_TYPE.get(what_type)
            external_record_group_id = "UNASSIGNED-TASK"
            if what_type == "Product2":
                external_record_group_id = self.data_entities_processor.org_id + "-product"
            elif what_type == "Opportunity":
                account_id = (opp_account_map or {}).get(what_id) if what_id else None
                if account_id:
                    external_record_group_id = account_id
                else:
                    external_record_group_id = "UNASSIGNED-DEAL"
            elif what_type == "Case":
                account_id = (case_account_map or {}).get(what_id) if what_id else None
                if account_id:
                    external_record_group_id = account_id
                else:
                    external_record_group_id = "UNASSIGNED-CASE"
        elif what_type == "Account":
            external_record_group_id = what_id
        else:
            external_record_group_id = "UNASSIGNED-TASK"
        weburl = None
        if self.salesforce_instance_url and task_id:
            try:
                weburl = HttpUrl(f"{self.salesforce_instance_url}/{task_id}")
            except Exception:
                pass
        subject = task_row.Subject or ""
        record_name = subject if subject else f"Task {task_id}"
        owner = task_row.Owner or {}
        created_by = task_row.CreatedBy or {}
        task_record = TicketRecord(
            record_name=record_name,
            record_type=RecordType.TASK,
            record_group_type=RecordGroupType.TASK,
            external_record_id=task_id,
            external_record_group_id=external_record_group_id,
            parent_external_record_id=parent_id,
            parent_record_type=parent_record_type,
            external_revision_id=task_row.SystemModstamp or None,
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            status=task_row.Status,
            priority=task_row.Priority,
            type=task_row.TaskSubtype,
            assignee=owner.get("Name"),
            assignee_email=owner.get("Email"),
            creator_name=created_by.get("Name"),
            creator_email=created_by.get("Email"),
            due_date=_parse_salesforce_timestamp(task_row.ActivityDate),
            source_attributes=self._custom_attributes("Task", task_row.sf_custom_fields),
            source_created_at=_parse_salesforce_timestamp(task_row.CreatedDate),
            source_updated_at=_parse_salesforce_timestamp(task_row.LastModifiedDate),
            preview_renderable=False,
            inherit_permissions=False,
            weburl=str(weburl) if weburl is not None else None,
        )
        return task_record

    def _build_file_record(
        self,
        meta: Optional[SalesforceContentVersion],
        ext_id: str,
        parent_id: Optional[str] = None,
        external_record_group_id: Optional[str] = None,
        parent_record_type: Optional[RecordType] = None,
    ) -> Optional[FileRecord]:
        """
        Build a FileRecord from a Salesforce ContentVersion metadata model.

        Args:
            meta: ContentVersion row (fields: Id, ContentDocumentId, PathOnClient, Title,
                  ContentSize, FileExtension, Checksum, LastModifiedDate, CreatedDate).
            ext_id: The ContentVersionId used as external_record_id.
            parent_id: Optional external record ID of the linked parent (Opportunity/Case/Task).
            external_record_group_id: Optional external group ID for the record group.
            parent_record_type: Optional RecordType of the parent record.

        Returns FileRecord, or None if meta is missing required fields.
        """
        if meta is None or not meta.Id:
            return None
        doc_id = meta.ContentDocumentId or ext_id
        mime_type = mimetypes.guess_type(meta.PathOnClient or "")[0] or MimeTypes.UNKNOWN.value
        cv_id = meta.Id
        weburl = HttpUrl(f"{self.salesforce_instance_url}/{doc_id}")
        file_record = FileRecord(
            id=str(uuid4()),
            record_name=meta.PathOnClient or meta.Title or "Unknown",
            record_type=RecordType.FILE,
            record_group_type=RecordGroupType.SALESFORCE_FILE,
            external_record_id=ext_id,
            external_revision_id=cv_id,
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            weburl=str(weburl) if weburl is not None else None,
            size_in_bytes=meta.ContentSize,
            extension=meta.FileExtension,
            md5_hash=meta.Checksum,
            mime_type=mime_type,
            is_file=True,
            source_updated_at=_parse_salesforce_timestamp(meta.LastModifiedDate),
            source_created_at=_parse_salesforce_timestamp(meta.CreatedDate),
            external_record_group_id=external_record_group_id,
            parent_external_record_id=parent_id,
            parent_record_type=parent_record_type,
        )
        return file_record

    async def _fetch_salesforce_record_if_updated(
        self,
        external_id: str,
        record_type: str,
        since_timestamp_ms: int,
        api_version: str,
    ) -> Optional[Record]:
        """
        Query Salesforce for a single record by external ID and return a fully-built
        Record if it was modified after since_timestamp_ms, or None otherwise.

        For each supported type the method:
        1. Converts since_timestamp_ms to a SOQL datetime string.
        2. Runs a typed SOQL query filtered by Id (or ContentDocumentId for FILE)
           and LastModifiedDate >= soql_datetime.
        3. If the result has no rows returns None.
        4. Builds and returns the typed record using the appropriate _build_* method.
        """
        soql_datetime = to_soql_datetime(since_timestamp_ms)

        try:
            if record_type == RecordType.DEAL:
                safe_id = _sanitize_soql_id(external_id)
                soql = (
                    "SELECT Id, Name, AccountId, Account.Name, StageName, Amount, ExpectedRevenue, CloseDate, "
                    "Probability, Type, Description, OwnerId, Owner.Name, IsWon, IsClosed, "
                    f"CreatedDate, LastModifiedDate FROM Opportunity "
                    f"WHERE Id = '{safe_id}' AND LastModifiedDate >= {soql_datetime}"
                )
                soql = await self._readable_soql(api_version, "Opportunity", soql)
                row = await self._fetch_first_record(api_version=api_version, soql=soql)
                if row is None:
                    return None
                return self._build_deal_record(SalesforceOpportunity.model_validate(row))

            elif record_type == RecordType.CASE:
                safe_id = _sanitize_soql_id(external_id)
                soql = (
                    "SELECT Id, CaseNumber, Subject, Status, Priority, Type, OwnerId, Owner.Email, "
                    "Owner.Name, AccountId, Contact.Email, Contact.Name, CreatedBy.Email, "
                    "CreatedBy.Name, CreatedDate, LastModifiedDate, SystemModstamp, IsClosed FROM Case "
                    f"WHERE Id = '{safe_id}' AND LastModifiedDate >= {soql_datetime}"
                )
                soql = await self._readable_soql(api_version, "Case", soql)
                row = await self._fetch_first_record(api_version=api_version, soql=soql)
                if row is None:
                    return None
                return self._build_case_record(SalesforceCase.model_validate(row))

            elif record_type == RecordType.TASK:
                safe_id = _sanitize_soql_id(external_id)
                soql = (
                    "SELECT Id, Subject, Status, Priority, ActivityDate, Description, WhoId, "
                    "WhatId, What.Name, What.Type, OwnerId, TaskSubtype, "
                    "Owner.Name, Owner.Email, CreatedBy.Name, CreatedBy.Email, "
                    f"CreatedDate, LastModifiedDate, SystemModstamp FROM Task "
                    f"WHERE Id = '{safe_id}' AND LastModifiedDate >= {soql_datetime}"
                )
                soql = await self._readable_soql(api_version, "Task", soql)
                row = await self._fetch_first_record(api_version=api_version, soql=soql)
                if row is None:
                    return None
                return self._build_task_record(SalesforceTask.model_validate(row))

            elif record_type == RecordType.FILE:
                # external_record_id is "{doc_id}-{linked_entity_id}" (linked) or just doc_id (unlinked)
                doc_id = external_id.split("-")[0]
                safe_doc_id = _sanitize_soql_id(doc_id)
                soql = (
                    "SELECT Id, ContentDocumentId, Title, PathOnClient, ContentSize, "
                    "FileExtension, FileType, LastModifiedDate, CreatedDate, Checksum "
                    f"FROM ContentVersion WHERE IsLatest = true "
                    f"AND ContentDocumentId = '{safe_doc_id}' AND LastModifiedDate >= {soql_datetime}"
                )
                row = await self._fetch_first_record(api_version=api_version, soql=soql)
                if row is None:
                    return None
                return self._build_file_record(
                    SalesforceContentVersion.model_validate(row),
                    ext_id=external_id,
                )

            elif record_type == RecordType.PRODUCT:
                safe_id = _sanitize_soql_id(external_id)
                soql = (
                    "SELECT Id, Name, ProductCode, Family, IsActive, "
                    "StockKeepingUnit, CreatedDate, LastModifiedDate, SystemModstamp FROM Product2 "
                    f"WHERE Id = '{safe_id}' AND LastModifiedDate >= {soql_datetime}"
                )
                soql = await self._readable_soql(api_version, "Product2", soql)
                row = await self._fetch_first_record(api_version=api_version, soql=soql)
                if row is None:
                    return None
                return self._build_product_record(SalesforceProduct.model_validate(row))
            else:
                self.logger.warning(
                    "Unsupported record type for staleness check: %s (external_id=%s)",
                    record_type,
                    external_id,
                )
                return None

        except ValueError as e:
            self.logger.warning(
                "Invalid Salesforce ID for staleness check, skipping record %s (%s): %s",
                external_id,
                record_type,
                e,
            )
            return None
        except Exception as e:
            log_skipped_part(
                self.logger, e, "Error checking if record %s (%s) is updated: %s",
                external_id,
                record_type,
                e,
            )
            return None

    async def _get_updated_deal(
        self,
        api_version: str,
        opportunities_last_ts_ms: Optional[int],
        base_opportunities_soql: str,
        extra_where_conditions: Optional[List[str]] = None,
        updated_after_ms: Optional[int] = None,
        updated_before_ms: Optional[int] = None,
    ) -> AsyncGenerator[List[SalesforceOpportunity], None]:
        """Stream Opportunity records for incremental sync.

        When a sync point timestamp is available, yields the deduplicated union of:
        - Opportunities whose LastModifiedDate >= cutoff (direct edits)
        - Opportunities that have new Chatter posts (FeedItem) since the cutoff
        - Opportunities that have new Chatter replies (FeedComment) since the cutoff

        The two `*_dates` queries (small payload — `(ParentId, CreatedDate)` only) are
        drained up-front into the `latest_feed_epoch` map so the three record-bearing
        queries can stream through a running `seen` set.

        extra_where_conditions: additional SOQL condition strings (no WHERE keyword) ANDed
        into every query — used to push user-configured date filters (e.g. CreatedDate >=)
        down to Salesforce rather than filtering in Python.

        updated_after_ms / updated_before_ms: when set and no sync point exists (full scan),
        AND LastModifiedDate >= / <= <date> into the SOQL so Salesforce filters server-side
        instead of downloading all records and discarding them in Python.  Not applied to
        the FeedItem/FeedComment OR-branches in the incremental path because those branches
        intentionally resurface old parents that have new Chatter activity.
        """
        extra = extra_where_conditions or []

        if opportunities_last_ts_ms:
            soql_datetime = to_soql_datetime(opportunities_last_ts_ms)

            soql_modified = (
                f"{base_opportunities_soql} "
                f"{_compose_soql_where(f'SystemModstamp >= {soql_datetime}', *extra)} "
                f"ORDER BY LastModifiedDate ASC"
            )
            soql_feeditems = (
                f"{base_opportunities_soql} "
                f"{_compose_soql_where(f'Id IN (SELECT ParentId FROM FeedItem WHERE SystemModstamp >= {soql_datetime})', 'IsDeleted = false', *extra)}"
            )
            soql_feedcomments = (
                f"{base_opportunities_soql} "
                f"{_compose_soql_where(f'Id IN (SELECT ParentId FROM FeedComment WHERE SystemModstamp >= {soql_datetime})', 'IsDeleted = false', *extra)}"
            )
            soql_item_dates = (
                f"SELECT ParentId, CreatedDate, SystemModstamp FROM FeedItem "
                f"WHERE SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp DESC"
            )
            soql_comment_dates = (
                f"SELECT ParentId, CreatedDate, SystemModstamp FROM FeedComment "
                f"WHERE SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp DESC"
            )

            # Drain the two small *_dates queries fully (payload is just ParentId + CreatedDate
            # so memory is bounded by |distinct ParentId|, not record size).
            latest_feed_epoch: Dict[str, int] = {}
            async for date_page in self._feed_pages(
                api_version=api_version, q=soql_item_dates,
            ):
                _accumulate_latest_feed_epoch(
                    [SalesforceFeedRecord.model_validate(r) for r in date_page],
                    latest_feed_epoch,
                )
            async for date_page in self._feed_pages(
                api_version=api_version, q=soql_comment_dates,
            ):
                _accumulate_latest_feed_epoch(
                    [SalesforceFeedRecord.model_validate(r) for r in date_page],
                    latest_feed_epoch,
                )

            # Stream the three record-bearing queries through a running `seen` set.
            seen: Set[str] = set()
            total_modified = total_feeditems = total_feedcomments = 0

            async for page in self._soql_query_paginated(
                api_version=api_version, q=soql_modified,
            ):
                total_modified += len(page)
                opps = self._dedupe_and_enrich_opps(page, seen, latest_feed_epoch)
                if opps:
                    yield opps

            async for page in self._feed_pages(
                api_version=api_version, q=soql_feeditems,
            ):
                total_feeditems += len(page)
                opps = self._dedupe_and_enrich_opps(page, seen, latest_feed_epoch)
                if opps:
                    yield opps

            async for page in self._feed_pages(
                api_version=api_version, q=soql_feedcomments,
            ):
                total_feedcomments += len(page)
                opps = self._dedupe_and_enrich_opps(page, seen, latest_feed_epoch)
                if opps:
                    yield opps

            self.logger.info(
                "Incremental opportunities: %d modified, %d from FeedItem, "
                "%d from FeedComment, %d unique after dedupe",
                total_modified, total_feeditems, total_feedcomments, len(seen),
            )
            return

        full_extra = list(extra) + _date_bound_conditions(
            "LastModifiedDate", updated_after_ms, updated_before_ms
        )
        soql_full = (
            f"{base_opportunities_soql} "
            f"{_compose_soql_where(*full_extra)} "
            f"ORDER BY LastModifiedDate ASC"
        ).strip()
        self.logger.debug("Full deals sync: no previous sync point")
        async for page in self._soql_query_paginated(api_version=api_version, q=soql_full):
            yield [SalesforceOpportunity.model_validate(r) for r in page]

    @staticmethod
    def _dedupe_and_enrich_opps(
        page: SalesforceRawPage,
        seen: Set[str],
        latest_feed_epoch: Dict[str, int],
    ) -> List[SalesforceOpportunity]:
        """Drop duplicates against `seen`, fold `_latest_comment_epoch` into each row,
        and return the page's typed survivors."""
        survivors: List[SalesforceOpportunity] = []
        for row in page:
            opp_id = row.get("Id")
            if not opp_id or opp_id in seen:
                continue
            seen.add(opp_id)
            row["_latest_comment_epoch"] = latest_feed_epoch.get(opp_id)
            survivors.append(SalesforceOpportunity.model_validate(row))
        return survivors

    async def _get_updated_product(
        self,
        api_version: str,
        products_last_ts_ms: Optional[int],
        base_products_soql: str,
    ) -> AsyncGenerator[List[SalesforceProduct], None]:
        """Stream Product2 records for incremental sync, one Salesforce page per yield.

        Returns products modified since the last sync point, or all products
        when no sync point is available.
        """
        if products_last_ts_ms:
            soql_datetime = to_soql_datetime(products_last_ts_ms)
            soql = f"{base_products_soql} WHERE SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp ASC"
            self.logger.debug("Incremental products sync: fetching since %s", soql_datetime)
        else:
            soql = f"{base_products_soql} ORDER BY LastModifiedDate ASC"
            self.logger.debug("Full products sync: no previous sync point")

        async for page in self._soql_query_paginated(api_version=api_version, q=soql):
            yield [SalesforceProduct.model_validate(r) for r in page]

    async def _get_updated_case(
        self,
        api_version: str,
        cases_last_ts_ms: Optional[int],
        base_cases_soql: str,
        extra_where_conditions: Optional[List[str]] = None,
        updated_after_ms: Optional[int] = None,
        updated_before_ms: Optional[int] = None,
    ) -> AsyncGenerator[List[SalesforceCase], None]:
        """Stream Case records for incremental sync.  Same shape as `_get_updated_deal`:
        the small `*_dates` queries are drained up-front into `latest_feed_epoch`, then
        the three record-bearing queries stream through a running `seen` set.

        extra_where_conditions: additional SOQL condition strings (no WHERE keyword) ANDed
        into every query — used to push user-configured date filters (e.g. CreatedDate >=)
        down to Salesforce rather than filtering in Python.

        updated_after_ms / updated_before_ms: when set and no sync point exists (full scan),
        AND LastModifiedDate >= / <= <date> into the SOQL so Salesforce filters server-side
        instead of downloading all records and discarding them in Python.  Not applied to
        the FeedItem/FeedComment OR-branches in the incremental path because those branches
        intentionally resurface old parents that have new Chatter activity.
        """
        extra = extra_where_conditions or []

        if cases_last_ts_ms:
            soql_datetime = to_soql_datetime(cases_last_ts_ms)

            soql_modified = (
                f"{base_cases_soql} "
                f"{_compose_soql_where(f'SystemModstamp >= {soql_datetime}', *extra)} "
                f"ORDER BY LastModifiedDate ASC"
            )
            soql_feeditems = (
                f"{base_cases_soql} "
                f"{_compose_soql_where(f'Id IN (SELECT ParentId FROM FeedItem WHERE SystemModstamp >= {soql_datetime})', 'IsDeleted = false', *extra)}"
            )
            soql_feedcomments = (
                f"{base_cases_soql} "
                f"{_compose_soql_where(f'Id IN (SELECT ParentId FROM FeedComment WHERE SystemModstamp >= {soql_datetime})', 'IsDeleted = false', *extra)}"
            )
            soql_item_dates = (
                f"SELECT ParentId, CreatedDate, SystemModstamp FROM FeedItem "
                f"WHERE SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp DESC"
            )
            soql_comment_dates = (
                f"SELECT ParentId, CreatedDate, SystemModstamp FROM FeedComment "
                f"WHERE SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp DESC"
            )

            latest_feed_epoch: Dict[str, int] = {}
            async for date_page in self._feed_pages(
                api_version=api_version, q=soql_item_dates,
            ):
                _accumulate_latest_feed_epoch(
                    [SalesforceFeedRecord.model_validate(r) for r in date_page],
                    latest_feed_epoch,
                )
            async for date_page in self._feed_pages(
                api_version=api_version, q=soql_comment_dates,
            ):
                _accumulate_latest_feed_epoch(
                    [SalesforceFeedRecord.model_validate(r) for r in date_page],
                    latest_feed_epoch,
                )

            seen: Set[str] = set()
            total_modified = total_feeditems = total_feedcomments = 0

            async for page in self._soql_query_paginated(
                api_version=api_version, q=soql_modified,
            ):
                total_modified += len(page)
                cases = self._dedupe_and_enrich_cases(page, seen, latest_feed_epoch)
                if cases:
                    yield cases

            async for page in self._feed_pages(
                api_version=api_version, q=soql_feeditems,
            ):
                total_feeditems += len(page)
                cases = self._dedupe_and_enrich_cases(page, seen, latest_feed_epoch)
                if cases:
                    yield cases

            async for page in self._feed_pages(
                api_version=api_version, q=soql_feedcomments,
            ):
                total_feedcomments += len(page)
                cases = self._dedupe_and_enrich_cases(page, seen, latest_feed_epoch)
                if cases:
                    yield cases

            self.logger.info(
                "Incremental cases: %d modified, %d from FeedItem, "
                "%d from FeedComment, %d unique after dedupe",
                total_modified, total_feeditems, total_feedcomments, len(seen),
            )
            return

        full_extra = list(extra) + _date_bound_conditions(
            "LastModifiedDate", updated_after_ms, updated_before_ms
        )
        soql_full = (
            f"{base_cases_soql} "
            f"{_compose_soql_where(*full_extra)} "
            f"ORDER BY LastModifiedDate ASC"
        ).strip()
        self.logger.debug("Full cases sync: no previous sync point")
        async for page in self._soql_query_paginated(api_version=api_version, q=soql_full):
            yield [SalesforceCase.model_validate(r) for r in page]

    @staticmethod
    def _dedupe_and_enrich_cases(
        page: SalesforceRawPage,
        seen: Set[str],
        latest_feed_epoch: Dict[str, int],
    ) -> List[SalesforceCase]:
        """Drop duplicates against `seen`, fold `_latest_comment_epoch` into each row,
        and return the page's typed survivors."""
        survivors: List[SalesforceCase] = []
        for row in page:
            case_id = row.get("Id")
            if not case_id or case_id in seen:
                continue
            seen.add(case_id)
            row["_latest_comment_epoch"] = latest_feed_epoch.get(case_id)
            survivors.append(SalesforceCase.model_validate(row))
        return survivors

    async def _get_updated_task(
        self,
        api_version: str,
        tasks_last_ts_ms: Optional[int],
        base_tasks_soql: str,
        newly_synced_parent_ids: Optional[Set[str]] = None,
    ) -> AsyncGenerator[List[SalesforceTask], None]:
        """Stream Task records for incremental sync.

        Pass 1 — timestamp filter: yields tasks modified since the last sync point (or all
        tasks when no sync point is available), one Salesforce page per yield.

        Pass 2 — parent backfill (only on incremental runs): for each ID in
        `newly_synced_parent_ids`, yields tasks whose WhatId matches, regardless of
        LastModifiedDate, deduplicated against Pass 1 via a running `seen_ids` set.
        """
        if tasks_last_ts_ms:
            soql_datetime = to_soql_datetime(tasks_last_ts_ms)
            # SystemModstamp: every change moves it, an undelete included (LastModifiedDate may not).
            soql = f"{base_tasks_soql} WHERE SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp ASC"
            self.logger.debug("Incremental tasks sync: fetching since %s", soql_datetime)
        else:
            soql = f"{base_tasks_soql} ORDER BY LastModifiedDate ASC"
            self.logger.debug("Full tasks sync: no previous sync point")

        seen_ids: Set[str] = set()
        pass1_count = 0

        async for page in self._soql_query_paginated(api_version=api_version, q=soql):
            survivors: List[SalesforceTask] = []
            for r in page:
                task = SalesforceTask.model_validate(r)
                if task.Id and task.Id not in seen_ids:
                    seen_ids.add(task.Id)
                    survivors.append(task)
            pass1_count += len(survivors)
            if survivors:
                yield survivors

        # Supplemental pass: only needed on incremental runs — on a full scan every task is
        # already returned, so the backfill would add nothing.
        if not (tasks_last_ts_ms and newly_synced_parent_ids):
            self.logger.debug("Tasks pass 1: %d unique", pass1_count)
            return

        safe_ids = _sanitize_soql_ids_batch(list(newly_synced_parent_ids), self.logger, "task backfill")

        def _backfill_query(ids_clause: str) -> str:
            return f"{base_tasks_soql} WHERE WhatId IN ('{ids_clause}') ORDER BY LastModifiedDate ASC"

        # The task query carries the custom fields too, so a fixed count of ids could push it past the URI limit.
        queries: List[str] = [
            _backfill_query("','".join(batch))
            for batch in id_batches(query_bytes(_backfill_query("")), safe_ids, 500)
        ]

        supplemental_count = 0
        for q in queries:
            async for page in self._soql_query_paginated(api_version=api_version, q=q):
                survivors = []
                for r in page:
                    task = SalesforceTask.model_validate(r)
                    if task.Id and task.Id not in seen_ids:
                        seen_ids.add(task.Id)
                        survivors.append(task)
                supplemental_count += len(survivors)
                if survivors:
                    yield survivors

        self.logger.info(
            "Tasks: %d from pass 1, %d backfilled from %d newly eligible parents",
            pass1_count, supplemental_count, len(newly_synced_parent_ids),
        )

    async def _get_updated_file(
        self,
        api_version: str,
        files_last_ts_ms: Optional[int],
        newly_synced_parent_ids: Optional[Set[str]] = None,
    ) -> AsyncGenerator[List[SalesforceContentVersion], None]:
        """Stream ContentVersion records for incremental sync.

        Pass 1 — timestamp filter: yields the latest version of files modified since the
        last sync point (or all latest-version files when no sync point is available),
        one Salesforce page per yield.

        Pass 2 — parent backfill (only on incremental runs): for each ID in
        `newly_synced_parent_ids`, walks ContentDocumentLink (direct + email-message
        chain) and yields the resulting ContentVersions in pages, deduplicated against
        Pass 1 via a running `seen_doc_ids` set.
        """
        base_files_soql = (
            "SELECT Id, ContentDocumentId, Title, PathOnClient, ContentSize, "
            "FileExtension, FileType, LastModifiedDate, CreatedDate, Checksum "
            "FROM ContentVersion WHERE IsLatest = true"
        )

        if files_last_ts_ms:
            soql_datetime = to_soql_datetime(files_last_ts_ms)
            # SystemModstamp, as for tasks: a file restored from the recycle bin keeps its LastModifiedDate.
            soql = f"{base_files_soql} AND SystemModstamp >= {soql_datetime} ORDER BY SystemModstamp ASC"
            self.logger.debug("Incremental files sync: fetching since %s", soql_datetime)
        else:
            soql = f"{base_files_soql} ORDER BY LastModifiedDate ASC"
            self.logger.debug("Full files sync: no previous sync point")

        # Track ContentDocumentIds seen in Pass 1 so Pass 2 can dedupe against
        # the file backfill set. Pass 1 itself yields every row from Salesforce
        # (matching the legacy "return everything" behaviour); per-record dedup
        # against the graph store is the consumer's job.
        seen_doc_ids: Set[str] = set()
        pass1_count = 0

        async for page in self._soql_query_paginated(api_version=api_version, q=soql):
            cvs: List[SalesforceContentVersion] = [
                SalesforceContentVersion.model_validate(r) for r in page
            ]
            for cv in cvs:
                if cv.ContentDocumentId:
                    seen_doc_ids.add(cv.ContentDocumentId)
            pass1_count += len(cvs)
            if cvs:
                yield cvs

        # Supplemental pass: only needed on incremental runs.  On a full scan every
        # ContentVersion is already included so the backfill would add nothing.
        if not (files_last_ts_ms and newly_synced_parent_ids):
            self.logger.debug("Files pass 1: %d unique ContentDocumentIds", pass1_count)
            return

        _BATCH = 500
        parent_ids = list(newly_synced_parent_ids)

        def _build_in_queries(
            source_ids: List[str],
            build_query: Callable[[str], str],
            context: str,
        ) -> List[str]:
            """Chunk *source_ids* into _BATCH-sized IN-clauses and feed each clause to
            *build_query* to produce the final SOQL string.  Invalid IDs are dropped
            via `_sanitize_soql_ids_batch`."""
            queries: List[str] = []
            for i in range(0, len(source_ids), _BATCH):
                safe_ids = _sanitize_soql_ids_batch(
                    source_ids[i : i + _BATCH], self.logger, context,
                )
                if not safe_ids:
                    continue
                queries.append(build_query("','".join(safe_ids)))
            return queries

        # Step 1a: files directly linked to newly eligible parents
        # (ContentDocumentLink.LinkedEntityId ∈ {Opp, Case, Account IDs}).
        # Stream new ContentDocumentIds into a single bounded set; flush to Step 2 in
        # batches to keep memory bounded by the size of one SOQL IN-batch.
        new_doc_ids_buffer: List[str] = []
        direct_link_count = 0
        backfill_count = 0

        async def _flush_doc_buffer_through_step2() -> AsyncGenerator[List[SalesforceContentVersion], None]:
            """Drain `new_doc_ids_buffer` in IN-batches, fetching each ContentVersion
            page from Step 2 and yielding it.  Clears the buffer in place."""
            nonlocal backfill_count
            if not new_doc_ids_buffer:
                return
            step2_queries = _build_in_queries(
                new_doc_ids_buffer,
                lambda ids: (
                    f"{base_files_soql} "
                    f"AND ContentDocumentId IN ('{ids}') "
                    f"ORDER BY LastModifiedDate ASC"
                ),
                "file backfill step 2",
            )
            new_doc_ids_buffer.clear()
            for q in step2_queries:
                async for cv_page in self._soql_query_paginated(api_version=api_version, q=q):
                    cvs: List[SalesforceContentVersion] = []
                    for r in cv_page:
                        cv = SalesforceContentVersion.model_validate(r)
                        if cv.ContentDocumentId:
                            cvs.append(cv)
                    if cvs:
                        backfill_count += len(cvs)
                        yield cvs

        step1a_queries = _build_in_queries(
            parent_ids,
            lambda ids: (
                "SELECT ContentDocumentId FROM ContentDocumentLink "
                f"WHERE LinkedEntityId IN ('{ids}')"
            ),
            "file backfill step 1a",
        )
        for q in step1a_queries:
            async for link_page in self._soql_query_paginated(api_version=api_version, q=q):
                for row in link_page:
                    doc_id = row.get("ContentDocumentId")
                    if doc_id and doc_id not in seen_doc_ids:
                        seen_doc_ids.add(doc_id)
                        new_doc_ids_buffer.append(doc_id)
                        direct_link_count += 1
                        if len(new_doc_ids_buffer) >= _BATCH:
                            async for cv_page in _flush_doc_buffer_through_step2():
                                yield cv_page

        # Step 1b: files linked via EmailMessage -> Task -> newly eligible parent.
        # Chain: ContentDocumentLink.LinkedEntityId = EmailMessage.Id,
        #        EmailMessage.ActivityId = Task.Id, Task.WhatId IN newly_synced_parent_ids.
        # Walk the chain in reverse, draining each hop into a bounded ID buffer that
        # flushes when it hits _BATCH so we never accumulate more than one IN-batch worth.
        step1b_task_queries = _build_in_queries(
            parent_ids,
            lambda ids: f"SELECT Id FROM Task WHERE WhatId IN ('{ids}')",
            "file backfill step 1b task",
        )

        # A task that came back or moved is owed the files of its own email too.
        task_ids_buffer: List[str] = [parent_id for parent_id in parent_ids if parent_id.startswith("00T")]
        email_message_ids_buffer: List[str] = []
        email_chain_doc_count = 0
        total_task_ids = len(task_ids_buffer)

        async def _drain_email_buffer_to_doc_buffer() -> AsyncGenerator[List[SalesforceContentVersion], None]:
            """Resolve `email_message_ids_buffer` -> ContentDocumentIds and append to
            `new_doc_ids_buffer`, flushing through Step 2 whenever full.  Clears the
            email buffer in place."""
            nonlocal email_chain_doc_count
            if not email_message_ids_buffer:
                return
            step1b_link_queries = _build_in_queries(
                email_message_ids_buffer,
                lambda ids: (
                    "SELECT ContentDocumentId FROM ContentDocumentLink "
                    f"WHERE LinkedEntityId IN ('{ids}')"
                ),
                "file backfill step 1b link",
            )
            email_message_ids_buffer.clear()
            for q in step1b_link_queries:
                async for link_page in self._soql_query_paginated(api_version=api_version, q=q):
                    for row in link_page:
                        doc_id = row.get("ContentDocumentId")
                        if doc_id and doc_id not in seen_doc_ids:
                            seen_doc_ids.add(doc_id)
                            new_doc_ids_buffer.append(doc_id)
                            email_chain_doc_count += 1
                            if len(new_doc_ids_buffer) >= _BATCH:
                                async for cv_page in _flush_doc_buffer_through_step2():
                                    yield cv_page

        async def _drain_task_buffer_to_email_buffer() -> AsyncGenerator[List[SalesforceContentVersion], None]:
            """Resolve `task_ids_buffer` -> EmailMessage IDs and append to
            `email_message_ids_buffer`, draining the email buffer whenever full.
            Clears the task buffer in place."""
            if not task_ids_buffer:
                return
            step1b_email_queries = _build_in_queries(
                task_ids_buffer,
                lambda ids: (
                    f"SELECT Id FROM EmailMessage WHERE ActivityId IN ('{ids}')"
                ),
                "file backfill step 1b email",
            )
            task_ids_buffer.clear()
            for q in step1b_email_queries:
                async for em_page in self._email_pages(api_version, q):
                    for row in em_page:
                        em_id = row.get("Id")
                        if em_id:
                            email_message_ids_buffer.append(em_id)
                            if len(email_message_ids_buffer) >= _BATCH:
                                async for cv_page in _drain_email_buffer_to_doc_buffer():
                                    yield cv_page

        for q in step1b_task_queries:
            async for task_page in self._soql_query_paginated(api_version=api_version, q=q):
                for row in task_page:
                    if row.get("Id"):
                        task_ids_buffer.append(row["Id"])
                        total_task_ids += 1
                        if len(task_ids_buffer) >= _BATCH:
                            async for cv_page in _drain_task_buffer_to_email_buffer():
                                yield cv_page

        # Final flush: drain partial buffers (left over after the streaming pages above).
        async for cv_page in _drain_task_buffer_to_email_buffer():
            yield cv_page
        async for cv_page in _drain_email_buffer_to_doc_buffer():
            yield cv_page
        async for cv_page in _flush_doc_buffer_through_step2():
            yield cv_page

        self.logger.info(
            "Supplemental file backfill: %d new ContentDocumentIds "
            "(%d via direct link, %d via email-message chain, %d tasks resolved) "
            "from %d newly eligible parents — emitted %d ContentVersions",
            direct_link_count + email_chain_doc_count,
            direct_link_count,
            email_chain_doc_count,
            total_task_ids,
            len(newly_synced_parent_ids),
            backfill_count,
        )

    async def _get_updated_account(
        self, api_version: str, soql_datetime: str, soql_accounts_query: str
    ) -> AsyncGenerator[List[SalesforceAccount], None]:
        """Stream Account records for incremental sync.

        Step 1 collects changed Account IDs (small payload — just IDs) from two sources:
        accounts modified directly, plus accounts whose Opportunities changed.  Step 2
        fetches the full Account records in IN-batches of 500 and yields each Salesforce
        page as it arrives.
        """
        ids_from_accounts: Set[str] = set()

        # Step 1a: Accounts changed directly.
        query_a = f"SELECT Id FROM Account WHERE SystemModstamp >= {soql_datetime}"
        async for page in self._soql_query_paginated(api_version=api_version, q=query_a):
            for rec in page:
                rec_id = rec.get("Id")
                if rec_id:
                    ids_from_accounts.add(rec_id)

        # Step 1b: Accounts with changed Opportunities.
        query_b = f"SELECT AccountId FROM Opportunity WHERE SystemModstamp >= {soql_datetime}"
        async for page in self._soql_query_paginated(api_version=api_version, q=query_b):
            for rec in page:
                aid = rec.get("AccountId")
                if aid:
                    ids_from_accounts.add(aid)

        if not ids_from_accounts:
            self.logger.debug("Incremental account sync: no changed account IDs")
            return

        # Step 2: Fetch full records in IN-batches (Salesforce limit 500).
        id_list = list(ids_from_accounts)
        batch_size = 500
        total_emitted = 0
        for i in range(0, len(id_list), batch_size):
            safe_ids = _sanitize_soql_ids_batch(
                id_list[i : i + batch_size], self.logger, "incremental account sync",
            )
            if not safe_ids:
                continue
            in_clause = "','".join(safe_ids)
            main_query = f"{soql_accounts_query} WHERE Id IN ('{in_clause}')"
            async for page in self._soql_query_paginated(api_version=api_version, q=main_query):
                accs = [SalesforceAccount.model_validate(r) for r in page]
                if accs:
                    total_emitted += len(accs)
                    yield accs

        self.logger.info(
            "Incremental account sync: fetched %d accounts for %d changed IDs",
            total_emitted, len(ids_from_accounts),
        )

    async def _sync_accounts(
        self, account_records_pages: AsyncGenerator[List[SalesforceAccount], None],
    ) -> Set[str]:
        """Sync Salesforce accounts page-by-page.

        Per page: build org nodes + record groups, look up existing-org keys for the
        page (delete stale prospect/customer/dealOf edges), then upsert orgs and create
        new edges in a single per-page transaction.  Cross-page state is the running
        `external_org_key_by_name` map (so brand-new accounts upserted in earlier pages
        are recognized as existing in later pages) and `newly_synced_account_ids`.

        Per-page commit semantics: a crash mid-stream leaves earlier pages persisted;
        the sync point is only advanced if every page completes.

        Returns the set of Salesforce Account IDs created for the first time across all
        pages — used by the caller to trigger supplemental task/file backfills.
        """
        newly_synced_account_ids: set[str] = set()
        org_id = self.data_entities_processor.org_id

        # One-time setup: snapshot existing external orgs into a name -> _key map.
        # Updated in place each page so that newly upserted orgs are recognized as
        # existing on subsequent pages (correct delete-then-recreate behaviour).
        async with self.data_store_provider.transaction() as tx_store:
            # Unknown is not empty: a failed read would re-create every account.
            all_orgs = await tx_store.get_all_orgs(raise_on_error=True)
            own_orgs = await self._own_external_orgs(tx_store, all_orgs or [])
        external_org_key_by_name: Dict[str, str] = {o["name"]: o["_key"] for o in accounts_last(own_orgs)}

        total_orgs = 0
        total_record_groups = 0

        async for page in account_records_pages:
            page_new: set[str] = set()
            orgs_with_edges: List[Tuple[Org, RecordGroup, Dict, Optional[Dict]]] = []
            record_groups_with_perms: list[tuple[RecordGroup, Optional[list[Permission]]]] = []

            for acc in page:
                # A long nested Opportunities list comes back in pages of its own.
                acc.Opportunities = await self._complete_child_list(acc.Opportunities)
            for acc in page:
                try:
                    account_id = acc.Id
                    if not account_id:
                        continue
                    acc_type = acc.Type
                    rating = acc.Rating
                    created_date = acc.CreatedDate
                    account_name = acc.Name or ""
                    start_time_ms = _parse_salesforce_timestamp(created_date)
                    end_time_ms, active_customer = self._parse_opportunities(acc)

                    org_node = self._create_org(
                        name=account_name,
                        is_external=True,
                        website=acc.Website,
                        industry=acc.Industry,
                        ownership_type=acc.Ownership,
                        phone=acc.Phone,
                        duns_id=acc.DunsNumber,
                        source_created_at=start_time_ms,
                        source_updated_at=_parse_salesforce_timestamp(acc.LastModifiedDate),
                    )
                    record_group = RecordGroup(
                        name=account_name or account_id,
                        external_group_id=account_id,
                        group_type=RecordGroupType.SALESFORCE_ORG,
                        connector_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_created_at=start_time_ms,
                        source_updated_at=_parse_salesforce_timestamp(acc.LastModifiedDate),
                    )
                    # None keeps the account's readers: the permission step writes them
                    # from UserRecordAccess, and [] would clear them until it runs.
                    record_groups_with_perms.append((record_group, None))
                    # The edge schemas need non-null timestamps; an account without dates gets now.
                    edge_created_ms = start_time_ms or get_epoch_timestamp_in_ms()
                    edge_updated_ms = _parse_salesforce_timestamp(acc.LastModifiedDate) or edge_created_ms
                    prospect_edge = {
                        "to_id": org_node.id,
                        "rating": rating,
                        "type": acc_type,
                        "externalId": account_id,
                        "startTime": start_time_ms,
                        "endTime": end_time_ms,
                        "createdAtTimestamp": edge_created_ms,
                        "updatedAtTimestamp": edge_updated_ms,
                    }
                    customer_edge: Optional[Dict] = None
                    if end_time_ms is not None:
                        customer_edge = {
                            "to_id": org_node.id,
                            "rating": rating,
                            "type": acc_type,
                            "activeCustomer": active_customer,
                            "externalId": account_id,
                            "since": end_time_ms,
                            "createdAtTimestamp": edge_created_ms,
                            "updatedAtTimestamp": edge_updated_ms,
                        }
                    orgs_with_edges.append((org_node, record_group, prospect_edge, customer_edge))
                except Exception as e:
                    self._skip_record("account", acc.Id, e)
                    continue

            if not orgs_with_edges:
                continue

            if record_groups_with_perms:
                await self.data_entities_processor.on_new_record_groups(
                    record_groups_with_perms,
                )
                total_record_groups += len(record_groups_with_perms)

            async def write_orgs(
                tx_store: TransactionStore, orgs_with_edges: list[tuple[Org, RecordGroup, dict, dict | None]],
                page_new: set[str] = page_new,
            ) -> None:
                nonlocal external_org_key_by_name
                all_orgs = await tx_store.get_all_orgs(is_external=True, raise_on_error=True)
                external_org_key_by_name = {
                    o["name"]: o.get("id", o.get("_key"))
                    for o in accounts_last(await self._own_external_orgs(tx_store, all_orgs))
                }
                external_keys = set(external_org_key_by_name.values())
                account_owners: dict[str, set[str | None]] | None = None
                delete_tasks = []
                for org, rg, _, _ in orgs_with_edges:
                    existing_key = external_org_key_by_name.get(org.name)
                    adopted = False
                    if existing_key is not None and existing_key == extracted_organization_id(org_id, org.name):
                        # Extraction's node found by its exact name: claimed only as below, once per page.
                        existing_key = None
                    if existing_key is None:
                        # A node documents named before the CRM synced the
                        # account (KG-13 3b): the account takes it over, so
                        # those records link to it. Only extraction's own
                        # deterministic key, never another account's.
                        extracted = extracted_organization_id(org_id, org.name)
                        # Not a node another account holds, nor one taken earlier in this page.
                        if extracted in external_keys:
                            if account_owners is None:
                                account_owners = await self._account_org_owners(tx_store)
                            holders = account_owners.get(extracted, set())
                            if holders <= {rg.external_group_id}:
                                existing_key = extracted
                                adopted = not holders  # a rename of its holder is not a first sync
                                external_keys.discard(extracted)
                    if existing_key is not None:
                        org.id = existing_key
                        delete_tasks.append(tx_store.delete_edges_to(
                            to_id=existing_key,
                            to_collection=CollectionNames.ORGS.value,
                            collection=CollectionNames.PROSPECT.value,
                        ))
                        delete_tasks.append(tx_store.delete_edges_to(
                            to_id=existing_key,
                            to_collection=CollectionNames.ORGS.value,
                            collection=CollectionNames.CUSTOMER.value,
                        ))
                        delete_tasks.append(tx_store.delete_edges_from(
                            rg.id,
                            CollectionNames.RECORD_GROUPS.value,
                            CollectionNames.DEAL_OF.value,
                        ))
                    if (existing_key is None or adopted) and rg.external_group_id:
                        # An adopted node is old, but the account is first synced now.
                        page_new.add(rg.external_group_id)
                if delete_tasks:
                    for _del in delete_tasks:
                        await _del

                await tx_store.batch_upsert_orgs(
                    [org.to_arango_org() for org, _, _, _ in orgs_with_edges]
                )

                # Mark these orgs as "existing" for subsequent pages.
                for org, _, _, _ in orgs_with_edges:
                    external_org_key_by_name[org.name] = org.id

                prospect_edges = []
                customer_edges = []
                dealof_edges = []
                for org, rg, prospect_edge_attrs, customer_edge_attrs in orgs_with_edges:
                    prospect_edges.append({
                        **prospect_edge_attrs,
                        "to_id": org.id,
                        "to_collection": CollectionNames.ORGS.value,
                        "from_id": org_id,
                        "from_collection": CollectionNames.ORGS.value,
                    })
                    if customer_edge_attrs:
                        customer_edges.append({
                            **customer_edge_attrs,
                            "to_id": org.id,
                            "to_collection": CollectionNames.ORGS.value,
                            "from_id": org_id,
                            "from_collection": CollectionNames.ORGS.value,
                        })
                    dealof_edges.append({
                        "from_id": rg.id,
                        "from_collection": CollectionNames.RECORD_GROUPS.value,
                        "to_id": org.id,
                        "to_collection": CollectionNames.ORGS.value,
                        "createdAtTimestamp": prospect_edge_attrs.get("createdAtTimestamp"),
                        "updatedAtTimestamp": prospect_edge_attrs.get("updatedAtTimestamp"),
                    })

                await tx_store.batch_create_edges(
                    prospect_edges, collection=CollectionNames.PROSPECT.value,
                )
                if customer_edges:
                    await tx_store.batch_create_edges(
                        customer_edges, collection=CollectionNames.CUSTOMER.value,
                    )
                if dealof_edges:
                    await tx_store.batch_create_edges(
                        dealof_edges, collection=CollectionNames.DEAL_OF.value,
                    )

            await self.data_store_provider.execute_in_transaction(write_orgs, orgs_with_edges)
            # An account is new only once its org is written, so its children are owed here,
            # before the next page, which may fail.
            newly_synced_account_ids |= page_new
            await self._owe_children(tasks=page_new, files=page_new)

            total_orgs += len(orgs_with_edges)

        self.logger.info(
            "Synced %d account orgs (%d record groups), %d newly created",
            total_orgs, total_record_groups, len(newly_synced_account_ids),
        )
        return newly_synced_account_ids

    async def _sync_contacts(
        self, contact_records_pages: SalesforceRawPageStream,
    ) -> None:
        """Sync Salesforce Contacts page-by-page.  Each page opens its own transaction:
        looks up existing People + Orgs, deletes stale contact/memberOf edges, upserts
        the changed people, and recreates the edges.  Cross-page state is just two
        running counters."""
        org_id = self.data_entities_processor.org_id
        total_changed = 0
        total_unchanged = 0

        async for raw_page in contact_records_pages:
            page = [SalesforceContact.model_validate(r) for r in raw_page]
            contact_with_edges: List[Tuple[Person, Dict, Optional[Dict]]] = []

            for contact in page:
                try:
                    contact_id = contact.Id
                    if not contact_id:
                        continue
                    email = contact.Email
                    if not email:
                        self.logger.warning(
                            "Skipping contact %s: email not available (required for Person node)",
                            contact_id,
                        )
                        continue

                    since_ms = _parse_salesforce_timestamp(contact.CreatedDate)
                    contact_updated_ms = _parse_salesforce_timestamp(contact.LastModifiedDate)
                    # The person and edge schemas need non-null timestamps; a contact without dates gets now.
                    edge_created_ms = since_ms or get_epoch_timestamp_in_ms()
                    edge_updated_ms = contact_updated_ms or edge_created_ms

                    person = self._create_person(
                        email=email,
                        org_id=org_id,
                        first_name=contact.FirstName,
                        last_name=contact.LastName,
                        phone=contact.Phone,
                        created_at=edge_created_ms,
                        updated_at=edge_updated_ms,
                    )

                    contact_edge = {
                        "to_id": person.id,
                        "description": contact.Description,
                        "leadSource": contact.LeadSource,
                        "since": since_ms,
                        "externalId": contact_id,
                        "createdAtTimestamp": edge_created_ms,
                        "updatedAtTimestamp": edge_updated_ms,
                    }
                    member_of_edge: Optional[Dict] = None
                    account_obj = contact.Account or {}
                    account_name = account_obj.get("Name")
                    if account_name:
                        member_of_edge = {
                            "from_id": person.id,
                            "accountName": account_name,
                            "title": contact.Title,
                            "department": contact.Department,
                            "createdAtTimestamp": edge_created_ms,
                            "updatedAtTimestamp": edge_updated_ms,
                        }
                    contact_with_edges.append((person, contact_edge, member_of_edge))
                except Exception as e:
                    self._skip_record("contact", contact.Id, e)
                    continue

            if not contact_with_edges:
                continue

            email_to_contact_ids: DefaultDict[str, List[str]] = defaultdict(list)
            for p, dup_contact_edge, _ in contact_with_edges:
                email_to_contact_ids[p.email.lower()].append(
                    dup_contact_edge.get("externalId") if dup_contact_edge else None
                )
            for dup_contact_ids in email_to_contact_ids.values():
                if len(dup_contact_ids) > 1:
                    self.logger.warning(
                        "Multiple Salesforce Contacts %s share an email. If only some of them "
                        "changed, their CONTACT/MEMBER_OF edges may be dropped this sync.",
                        dup_contact_ids,
                    )

            async def write_contacts(
                tx_store: TransactionStore, contact_with_edges: list[tuple[Person, dict, dict | None]]
            ) -> tuple[list[tuple[Person, dict, dict | None]], set[str]]:
                all_emails = [p.email.lower() for p, _, _ in contact_with_edges]
                all_account_names = list({
                    moe.get("accountName")
                    for _, sce, moe in contact_with_edges
                    if sce and moe and moe.get("accountName")
                })

                people_coro = tx_store.get_nodes_by_field_in(
                    collection=CollectionNames.PEOPLE.value,
                    field="email",
                    values=all_emails,
                    raise_on_error=True,
                )
                orgs_coro = (
                    tx_store.get_nodes_by_field_in(
                        collection=CollectionNames.ORGS.value,
                        field="name",
                        values=all_account_names,
                        raise_on_error=True,
                    )
                    if all_account_names
                    else asyncio.gather()
                )
                existing_people_result, existing_orgs_result = await asyncio.gather(
                    people_coro, orgs_coro
                )
                parent_org_id = self._get_parent_org_id()
                email_map = {
                    (node.get("email") or "").lower(): node
                    for node in (existing_people_result or [])
                    if parent_org_id is None or node.get("orgId") == parent_org_id
                }
                org_name_map = {
                    node.get("name"): node
                    for node in accounts_last(await self._own_external_orgs(tx_store, existing_orgs_result or []))
                }

                unchanged_emails: set = set()
                delete_tasks = []
                for person, contact_edge, _ in contact_with_edges:
                    node = email_map.get(person.email.lower())
                    if node:
                        person.id = node.get("id") or node.get("_key")
                        stored_updated = node.get("updatedAtTimestamp")
                        incoming_updated = contact_edge.get("updatedAtTimestamp") if contact_edge else None
                        if (
                            stored_updated is not None
                            and incoming_updated is not None
                            and stored_updated == incoming_updated
                        ):
                            unchanged_emails.add(person.email.lower())
                            continue
                        delete_tasks.append(tx_store.delete_edges_to(
                            to_id=person.id,
                            to_collection=CollectionNames.PEOPLE.value,
                            collection=CollectionNames.CONTACT.value,
                        ))
                        delete_tasks.append(tx_store.delete_edges_from(
                            from_id=person.id,
                            from_collection=CollectionNames.PEOPLE.value,
                            collection=CollectionNames.MEMBER_OF.value,
                        ))
                if delete_tasks:
                    for _del in delete_tasks:
                        await _del

                changed_contacts = [
                    (p, sce, moe)
                    for p, sce, moe in contact_with_edges
                    if p.email.lower() not in unchanged_emails
                ]
                if changed_contacts:
                    await tx_store.batch_upsert_people([p for p, _, _ in changed_contacts])

                contact_edges = []
                member_of_edges = []
                for person, contact_edge, member_of_edge in changed_contacts:
                    if contact_edge:
                        contact_edge["to_id"] = person.id
                        contact_edges.append({
                            "from_id": org_id,
                            "from_collection": CollectionNames.ORGS.value,
                            "to_collection": CollectionNames.PEOPLE.value,
                            **contact_edge,
                        })
                    if member_of_edge and contact_edge:
                        # Read, not popped: a re-run after a deadlock reads it again.
                        account_name = member_of_edge.get("accountName")
                        if account_name:
                            org_node = org_name_map.get(account_name)
                            if org_node:
                                member_of_edges.append({
                                    **{k: v for k, v in member_of_edge.items() if k != "accountName"},
                                    # After the edge's own fields: person.id is the stored one by now.
                                    "from_id": person.id,
                                    "from_collection": CollectionNames.PEOPLE.value,
                                    "to_id": org_node.get("id") or org_node.get("_key"),
                                    "to_collection": CollectionNames.ORGS.value,
                                })

                if contact_edges:
                    await tx_store.batch_create_edges(
                        contact_edges, collection=CollectionNames.CONTACT.value,
                    )
                if member_of_edges:
                    await tx_store.batch_create_edges(
                        member_of_edges, collection=CollectionNames.MEMBER_OF.value,
                    )
                return changed_contacts, unchanged_emails

            changed_contacts, unchanged_emails = await self.data_store_provider.execute_in_transaction(write_contacts, contact_with_edges)

            total_changed += len(changed_contacts)
            total_unchanged += len(unchanged_emails)

        self.logger.info(
            "Synced %d contact person nodes and contact edges (%d unchanged, skipped)",
            total_changed, total_unchanged,
        )

    async def _sync_leads(
        self, lead_records_pages: SalesforceRawPageStream,
    ) -> None:
        """Sync Salesforce Leads page-by-page.  Each page opens its own transaction:
        looks up existing People, deletes stale lead edges, upserts the people, and
        recreates the edges.

        lead edge fields: Company, Title, Status, Rating, Industry, LeadSource,
        AnnualRevenue, ExternalId, startTime (CreatedDate), endTime (ConvertedDate).
        """
        org_id = self.data_entities_processor.org_id
        total = 0

        async for raw_page in lead_records_pages:
            page = [SalesforceLead.model_validate(r) for r in raw_page]
            lead_with_edges: List[Tuple[Person, Dict]] = []
            for lead in page:
                try:
                    lead_id = lead.Id
                    if not lead_id:
                        continue
                    is_converted = bool(lead.ConvertedContactId)
                    start_time_ms = _parse_salesforce_timestamp(lead.CreatedDate)
                    end_time_ms = (
                        _parse_salesforce_timestamp(lead.ConvertedDate)
                        if is_converted else None
                    )
                    # The person and edge schemas need non-null timestamps; a lead without dates gets now.
                    edge_created_ms = start_time_ms or get_epoch_timestamp_in_ms()
                    edge_updated_ms = _parse_salesforce_timestamp(lead.LastModifiedDate) or edge_created_ms
                    edge_attrs = {
                        "company": lead.Company,
                        "title": lead.Title,
                        "status": lead.Status,
                        "rating": lead.Rating,
                        "industry": lead.Industry,
                        "leadSource": lead.LeadSource,
                        "annualRevenue": lead.AnnualRevenue,
                        "externalId": lead_id,
                        "startTime": start_time_ms,
                        "endTime": end_time_ms,
                        "createdAtTimestamp": edge_created_ms,
                        "updatedAtTimestamp": edge_updated_ms,
                    }
                    lead_email = lead.Email
                    if not lead_email:
                        self.logger.warning(
                            f"Skipping lead {lead_id}: missing email required for Person node",
                        )
                        continue
                    person = self._create_person(
                        email=lead_email,
                        org_id=org_id,
                        first_name=lead.FirstName,
                        last_name=lead.LastName,
                        phone=lead.Phone,
                        created_at=edge_created_ms,
                        updated_at=edge_updated_ms,
                    )
                    lead_with_edges.append((person, edge_attrs))
                except Exception as e:
                    self._skip_record("lead", lead.Id, e)
                    continue

            if not lead_with_edges:
                continue

            async def write_leads(tx_store: TransactionStore, lead_with_edges: list[tuple[Person, dict]]) -> None:
                all_emails = [p.email.lower() for p, _ in lead_with_edges]
                existing_people = await tx_store.get_nodes_by_field_in(
                    collection=CollectionNames.PEOPLE.value,
                    field="email",
                    values=all_emails,
                    raise_on_error=True,
                )
                parent_org_id = self._get_parent_org_id()
                email_map = {
                    (node.get("email") or "").lower(): node
                    for node in (existing_people or [])
                    if parent_org_id is None or node.get("orgId") == parent_org_id
                }

                ids_to_delete = []
                for person, _ in lead_with_edges:
                    node = email_map.get(person.email.lower())
                    if node:
                        person.id = node.get("id") or node.get("_key")
                        ids_to_delete.append(person.id)

                if ids_to_delete:
                    await asyncio.gather(*[
                        tx_store.delete_edges_to(
                            to_id=pid,
                            to_collection=CollectionNames.PEOPLE.value,
                            collection=CollectionNames.LEAD.value,
                        )
                        for pid in ids_to_delete
                    ])

                await tx_store.batch_upsert_people([p for p, _ in lead_with_edges])

                edges = [
                    {
                        "from_id": org_id,
                        "from_collection": CollectionNames.ORGS.value,
                        "to_id": p.id,
                        "to_collection": CollectionNames.PEOPLE.value,
                        **e,
                    }
                    for p, e in lead_with_edges
                ]
                await tx_store.batch_create_edges(edges, collection=CollectionNames.LEAD.value)

            await self.data_store_provider.execute_in_transaction(write_leads, lead_with_edges)

            total += len(lead_with_edges)

        self.logger.info("Synced %d lead person nodes and lead edges", total)

    async def _fetch_standard_pricebook_prices(
        self, api_version: str, product_ids: List[str]
    ) -> Dict[str, float]:
        """Batch-fetch UnitPrice from the Standard Pricebook for the given Product2 Ids.

        Returns a dict mapping Product2Id -> UnitPrice.  Bounded by the size of
        `product_ids` (one Salesforce page worth), so safe to materialize.
        """
        if not product_ids:
            return {}
        try:
            safe_ids = _sanitize_soql_ids_batch(
                product_ids, self.logger, "standard pricebook prices",
            )
            if not safe_ids:
                return {}
            id_list = ", ".join(f"'{pid}'" for pid in safe_ids)
            soql = (
                f"SELECT Product2Id, UnitPrice FROM PricebookEntry "
                f"WHERE Product2Id IN ({id_list}) AND Pricebook2.IsStandard = true AND IsActive = true"
            )
            price_map: Dict[str, float] = {}
            async for page in self._soql_query_paginated(api_version=api_version, q=soql):
                for row in page:
                    pid = row.get("Product2Id")
                    price = row.get("UnitPrice")
                    if pid and price is not None:
                        price_map[pid] = price
            return price_map
        except Exception as exc:
            self.logger.warning("Failed to fetch standard pricebook prices: %s", exc)
            return {}

    async def _sync_products(
        self, product_records_pages: AsyncGenerator[List[SalesforceProduct], None],
    ) -> None:
        """Sync Salesforce Product2 records page-by-page.  Each page batch-fetches its
        own standard pricebook prices and existing-record set, then commits."""
        if not self.data_source:
            self.logger.error("Salesforce data source not initialized")
            return

        api_version = await self._get_api_version()
        total = 0
        total_new = 0
        total_updated = 0

        async for page in product_records_pages:
            page_product_ids = [p.Id for p in page if p.Id]
            if not page_product_ids:
                continue

            price_map = await self._fetch_standard_pricebook_prices(
                api_version, page_product_ids,
            )

            records: List[Record] = []
            for product in page:
                try:
                    if not product.Id:
                        continue
                    record = self._build_product_record(
                        product, list_price=price_map.get(product.Id),
                    )
                    if self.indexing_filters and self.indexing_filters.is_enabled(
                        IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False,
                    ):
                        record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                    records.append(record)
                except Exception as e:
                    self._skip_record("product", product.Id, e)
                    continue

            if not records:
                continue

            async with self.data_store_provider.transaction() as tx_store:
                existing_nodes = await tx_store.get_nodes_by_field_in(
                    collection=CollectionNames.RECORDS.value,
                    field="externalRecordId",
                    values=[r.external_record_id for r in records if r.external_record_id],
                    raise_on_error=True,
                )
            stored_by_ext = {
                node.get("externalRecordId"): node
                for node in (existing_nodes or [])
                if node.get("externalRecordId") and node.get("connectorId") == self.connector_id
            }
            new_records = [r for r in records if r.external_record_id not in stored_by_ext]
            update_records = [
                r for r in records
                if r.external_record_id in stored_by_ext
                and not self._unchanged(stored_by_ext[r.external_record_id], r)
            ]

            if new_records:
                await self.data_entities_processor.on_new_records(
                    [(r, []) for r in new_records],
                )
            for record in update_records:
                await self.data_entities_processor.on_record_content_update(record)
            self._note_written(records)

            total += len(records)
            total_new += len(new_records)
            total_updated += len(update_records)

        self.logger.info(
            "Synced %d product records (%d new, %d updated).",
            total, total_new, total_updated,
        )

    async def _sync_opportunities(
        self,
        opportunity_records_pages: AsyncGenerator[List[SalesforceOpportunity], None],
    ) -> Set[str]:
        """Sync Salesforce Opportunities page-by-page.

        One-time setup: ensure the "Unlinked Deals" record group exists.

        Per page: build deal records + deal_info edges, look up existing records,
        partition into new/updated, persist, and create deal_info edges in a per-page
        transaction.  Cross-page state is `newly_synced_opp_ids` which is returned
        at the end for the caller's task/file backfill.
        """
        org_permission = Permission(
            entity_type=EntityType.ORG, type=PermissionType.READ,
        )
        record_group = RecordGroup(
            name="Unlinked Deals",
            external_group_id="UNASSIGNED-DEAL",
            group_type=RecordGroupType.DEAL,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
        )
        await self.data_entities_processor.on_new_record_groups(
            [(record_group, [org_permission])],
        )
        self.logger.debug("Ensured unassigned deal record group.")

        org_id = self.data_entities_processor.org_id
        newly_synced_opp_ids: set[str] = set()
        total = 0
        total_new = 0
        total_updated = 0

        async for page in opportunity_records_pages:
            opportunity_with_edges: List[Tuple[Record, Dict]] = []
            records: List[Record] = []

            for opp in page:
                if not opp.Id:
                    continue
                record = self._build_deal_record(opp)
                if self.indexing_filters and self.indexing_filters.is_enabled(
                    IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False,
                ):
                    record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                records.append(record)
                deal_info_edge = {
                    "stage": opp.StageName or "",
                    # The edge schema needs non-null timestamps; an opportunity without dates gets now.
                    "createdAtTimestamp": _parse_salesforce_timestamp(opp.CreatedDate) or get_epoch_timestamp_in_ms(),
                    "updatedAtTimestamp": _parse_salesforce_timestamp(opp.LastModifiedDate) or get_epoch_timestamp_in_ms(),
                }
                opportunity_with_edges.append((record, deal_info_edge))

            if not records:
                continue

            async with self.data_store_provider.transaction() as tx_store:
                opp_existing_nodes = await tx_store.get_nodes_by_field_in(
                    collection=CollectionNames.RECORDS.value,
                    field="externalRecordId",
                    values=[r.external_record_id for r in records if r.external_record_id],
                    raise_on_error=True,
                )
            opp_stored = {
                node.get("externalRecordId"): node
                for node in (opp_existing_nodes or [])
                if node.get("externalRecordId") and node.get("connectorId") == self.connector_id
                # One restored in Salesforce is new again: its files went to our trash with it, so they are owed too.
                and not in_connector_trash(node)
            }
            new_opp_records = [r for r in records if r.external_record_id not in opp_stored]
            update_opp_records = [
                r for r in records
                if r.external_record_id in opp_stored and not self._unchanged(opp_stored[r.external_record_id], r)
            ]
            self._note_written(records)
            moved = self._note_moves(opp_stored, records)
            new_ids = {r.external_record_id for r in new_opp_records if r.external_record_id}
            await self._owe_children(tasks=new_ids, files=new_ids | moved)

            if new_opp_records:
                await self.data_entities_processor.on_new_records(
                    [(r, []) for r in new_opp_records],
                )
            for record in update_opp_records:
                await self._write_with_its_files(record, opp_stored[record.external_record_id])

            newly_synced_opp_ids.update(
                r.external_record_id for r in new_opp_records if r.external_record_id
            )

            async def write_deal_info(
                tx_store: TransactionStore, opportunity_with_edges: list[tuple[Record, dict]]
            ) -> None:
                existing_records_list = await asyncio.gather(*[
                    tx_store.get_record_by_external_id(
                        connector_id=record.connector_id,
                        external_id=record.external_record_id,
                    )
                    for record, _ in opportunity_with_edges
                ])
                ext_id_to_existing = {
                    existing.external_record_id: existing
                    for existing in existing_records_list
                    if existing is not None
                }

                delete_tasks = []
                for record, _ in opportunity_with_edges:
                    existing = ext_id_to_existing.get(record.external_record_id)
                    if existing is not None:
                        record.id = existing.id
                        delete_tasks.append(tx_store.delete_edges_to(
                            to_id=record.id,
                            to_collection=CollectionNames.RECORDS.value,
                            collection=CollectionNames.DEAL_INFO.value,
                        ))
                if delete_tasks:
                    for _del in delete_tasks:
                        await _del

                deal_info_edges = []
                for record, deal_info_edge in opportunity_with_edges:
                    existing = ext_id_to_existing.get(record.external_record_id)
                    if existing is None:
                        continue
                    if deal_info_edge:
                        deal_info_edges.append({
                            "from_id": org_id,
                            "from_collection": CollectionNames.ORGS.value,
                            "to_id": record.id,
                            "to_collection": CollectionNames.RECORDS.value,
                            **deal_info_edge,
                        })
                if deal_info_edges:
                    await tx_store.batch_create_edges(
                        deal_info_edges, collection=CollectionNames.DEAL_INFO.value,
                    )

            await self.data_store_provider.execute_in_transaction(write_deal_info, opportunity_with_edges)

            total += len(records)
            total_new += len(new_opp_records)
            total_updated += len(update_opp_records)

        self.logger.info(
            "Synced %d deal records (%d new, %d updated).",
            total, total_new, total_updated,
        )
        return newly_synced_opp_ids

    async def _sync_sold_in_edges(
        self,
        line_item_records_pages: SalesforceRawPageStream,
        api_version: str,
    ) -> None:
        """Sync soldIn edges (Product -> Deal) from OpportunityLineItem records.

        Page-streaming structure: each page of incoming line items contributes its
        (OpportunityId, Product2Id) pairs into a running set; the SOQL fan-out + edge
        write happens once at the end (after the input stream completes) because
        soldIn edges aggregate quantities/prices across ALL line items per pair, so
        they can only be written when every page has been seen.
        """
        unique_pairs: Set[Tuple[str, str]] = set()
        page_count = 0
        async for raw_page in line_item_records_pages:
            page_count += 1
            for raw_sold_in in raw_page:
                sold_in = SalesforceLineItem.model_validate(raw_sold_in)
                product2 = sold_in.Product2 or {}
                product2_id = product2.get("Id")
                opp_id = sold_in.OpportunityId
                if product2_id and opp_id:
                    unique_pairs.add((opp_id, product2_id))

        if not unique_pairs:
            self.logger.info(
                "No valid (OpportunityId, Product2Id) pairs found in %d line-item pages",
                page_count,
            )
            return

        SOQL_IN_BATCH = 500
        unique_opp_ids = sorted({oid for oid, _ in unique_pairs})
        unique_product2_ids = sorted({pid for _, pid in unique_pairs})

        # Stream the per-batch fan-out queries through the running aggregation
        # rather than buffering raw rows.  queryAll=True captures soft-deleted
        # line items as well.
        items_by_pair: DefaultDict[Tuple[str, str], List[SalesforceLineItemEdge]] = defaultdict(list)
        queries: List[str] = []
        for i in range(0, len(unique_opp_ids), SOQL_IN_BATCH):
            safe_ids = _sanitize_soql_ids_batch(
                unique_opp_ids[i : i + SOQL_IN_BATCH], self.logger, "soldIn bulk query",
            )
            if not safe_ids:
                continue
            opp_ids_clause = "','".join(safe_ids)
            queries.append(await self._readable_soql(
                api_version, "OpportunityLineItem",
                "SELECT Id, OpportunityId, Product2Id, Quantity, UnitPrice, TotalPrice, "
                "IsDeleted, CreatedDate, LastModifiedDate "
                f"FROM OpportunityLineItem WHERE OpportunityId IN ('{opp_ids_clause}')",
            ))

        for q in queries:
            async for page in self._soql_query_paginated(
                api_version=api_version, q=q, queryAll=True,
            ):
                for item in page:
                    li = SalesforceLineItemEdge.model_validate(item)
                    pair_key = (li.OpportunityId, li.Product2Id)
                    if pair_key in unique_pairs:
                        items_by_pair[pair_key].append(li)

        async with self.data_store_provider.transaction() as tx_store:
            product_nodes = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORDS.value,
                field="externalRecordId",
                values=unique_product2_ids,
                raise_on_error=True,
            )
            deal_nodes = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORDS.value,
                field="externalRecordId",
                values=unique_opp_ids,
                raise_on_error=True,
            )
        product_internal_id_map: Dict[str, str] = {
            node.get("externalRecordId"): (node.get("id") or node.get("_key"))
            for node in (product_nodes or [])
            if node.get("externalRecordId") and (node.get("id") or node.get("_key"))
            and node.get("connectorId") == self.connector_id
        }
        deal_internal_id_map: Dict[str, str] = {
            node.get("externalRecordId"): (node.get("id") or node.get("_key"))
            for node in (deal_nodes or [])
            if node.get("externalRecordId") and (node.get("id") or node.get("_key"))
            and node.get("connectorId") == self.connector_id
        }

        # Build deal_groups using pre-fetched internal IDs (no per-item DB calls)
        # {opp_external_id: (deal_internal_id, {product_internal_id: [SoldInLineData]})}
        deal_groups: Dict[str, Tuple[str, DefaultDict[str, List[SoldInLineData]]]] = {}

        for (opp_id, product2_id), items in items_by_pair.items():
            if not items:
                continue
            product_internal_id = product_internal_id_map.get(product2_id)
            if not product_internal_id:
                self.logger.debug("No DB record for product2_id=%s, skipping", product2_id)
                continue
            deal_internal_id = deal_internal_id_map.get(opp_id)
            if not deal_internal_id:
                self.logger.debug("No DB record for opp_id=%s, skipping", opp_id)
                continue
            if opp_id not in deal_groups:
                deal_groups[opp_id] = (deal_internal_id, defaultdict(list))
            _, by_product = deal_groups[opp_id]
            for item in items:
                by_product[product_internal_id].append(
                    SoldInLineData(
                        quantity=float(item.Quantity) if item.Quantity is not None else None,
                        unitPrice=float(item.UnitPrice) if item.UnitPrice is not None else None,
                        totalPrice=float(item.TotalPrice) if item.TotalPrice is not None else None,
                        isDeleted=item.IsDeleted or False,
                        sourceCreatedAtTimestamp=_parse_salesforce_timestamp(item.CreatedDate),
                        sourceUpdatedAtTimestamp=_parse_salesforce_timestamp(item.LastModifiedDate),
                    )
                )

        # Build final edge list; to_id is embedded so the delete step can reuse it
        final_sold_in_items: List[Tuple[str, List[SoldInEdgeData]]] = []
        for deal_internal_id, by_product in deal_groups.values():
            if not by_product:
                continue
            edges_list: List[SoldInEdgeData] = []
            for product_id, raw_lines in by_product.items():
                created_timestamps = [
                    row.sourceCreatedAtTimestamp
                    for row in raw_lines
                    if row.sourceCreatedAtTimestamp is not None
                ]
                updated_timestamps = [
                    row.sourceUpdatedAtTimestamp
                    for row in raw_lines
                    if row.sourceUpdatedAtTimestamp is not None
                ]
                min_created_ts = min(created_timestamps) if created_timestamps else None
                max_updated_ts = max(updated_timestamps) if updated_timestamps else None
                quantities     = [row.quantity          for row in raw_lines]
                unit_prices    = [row.unitPrice         for row in raw_lines]
                total_prices   = [row.totalPrice        for row in raw_lines]
                is_deleted_flags = [row.isDeleted for row in raw_lines]
                # Parallel arrays must stay in sync; log loudly if they diverge.
                lengths = {len(quantities), len(unit_prices), len(total_prices), len(is_deleted_flags)}
                if len(lengths) != 1:
                    self.logger.error(
                        "soldIn parallel-array length mismatch for product=%s deal=%s: "
                        "quantities=%d unitPrices=%d totalPrices=%d isDeletedFlags=%d — skipping edge",
                        product_id, deal_internal_id,
                        len(quantities), len(unit_prices), len(total_prices), len(is_deleted_flags),
                    )
                    continue
                edge_data = SoldInEdgeData(
                    from_id=product_id,
                    from_collection=CollectionNames.RECORDS.value,
                    to_id=deal_internal_id,
                    to_collection=CollectionNames.RECORDS.value,
                    quantities=quantities if any(v is not None for v in quantities) else None,
                    unitPrices=unit_prices if any(v is not None for v in unit_prices) else None,
                    totalPrices=total_prices if any(v is not None for v in total_prices) else None,
                    isDeletedFlags=is_deleted_flags,
                    createdAtTimestamp=min_created_ts,
                    updatedAtTimestamp=max_updated_ts,
                    sourceUpdatedAtTimestamp=max_updated_ts,
                )
                edges_list.append(edge_data)
            final_sold_in_items.append((deal_internal_id, edges_list))

        if final_sold_in_items:
            async def write_sold_in(tx_store: TransactionStore) -> None:
                delete_tasks = [
                    tx_store.delete_edge(
                        from_id=edge.from_id,
                        from_collection=edge.from_collection,
                        to_id=edge.to_id,
                        to_collection=CollectionNames.RECORDS.value,
                        collection=CollectionNames.SOLD_IN.value,
                    )
                    for _, edges_list in final_sold_in_items
                    for edge in edges_list
                ]
                if delete_tasks:
                    for _del in delete_tasks:
                        await _del

                all_sold_in_edges = [
                    edge.model_dump(exclude_none=True)
                    for _, edges_list in final_sold_in_items
                    for edge in edges_list
                ]
                if all_sold_in_edges:
                    await tx_store.batch_create_edges(
                        all_sold_in_edges,
                        collection=CollectionNames.SOLD_IN.value,
                    )

            await self.data_store_provider.execute_in_transaction(write_sold_in)

        self.logger.info(
            "Synced soldIn edges for %d unique deals (total %d edges)",
            len(final_sold_in_items),
            sum(len(edges) for _, edges in final_sold_in_items),
        )

    async def _sync_cases(
        self, case_records_pages: AsyncGenerator[List[SalesforceCase], None],
    ) -> Set[str]:
        """Sync Salesforce Cases page-by-page as ticket records.

        Per page: build records, batch-fetch existing externalRecordIds for this page,
        partition into new/updated, persist, and continue.  Returns the running set
        of newly-created Case IDs across all pages for the caller's task/file backfill.
        """
        newly_synced_case_ids: set[str] = set()
        total = 0
        total_new = 0
        total_updated = 0

        async for page in case_records_pages:
            records: List[Record] = []
            for case_row in page:
                try:
                    if not case_row.Id:
                        continue
                    record = self._build_case_record(case_row)
                    if self.indexing_filters and self.indexing_filters.is_enabled(
                        IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False,
                    ):
                        record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                    records.append(record)
                except Exception as e:
                    self._skip_record("case", case_row.Id, e)
                    continue

            if not records:
                continue

            async with self.data_store_provider.transaction() as tx_store:
                case_existing_nodes = await tx_store.get_nodes_by_field_in(
                    collection=CollectionNames.RECORDS.value,
                    field="externalRecordId",
                    values=[r.external_record_id for r in records if r.external_record_id],
                    raise_on_error=True,
                )
            case_stored = {
                node.get("externalRecordId"): node
                for node in (case_existing_nodes or [])
                if node.get("externalRecordId") and node.get("connectorId") == self.connector_id
                and not in_connector_trash(node)  # restored in Salesforce, as for deals
            }
            new_case_records = [r for r in records if r.external_record_id not in case_stored]
            update_case_records = [
                r for r in records
                if r.external_record_id in case_stored and not self._unchanged(case_stored[r.external_record_id], r)
            ]
            self._note_written(records)
            moved = self._note_moves(case_stored, records)
            new_ids = {r.external_record_id for r in new_case_records if r.external_record_id}
            await self._owe_children(tasks=new_ids, files=new_ids | moved)
            if new_case_records:
                await self.data_entities_processor.on_new_records(
                    [(r, []) for r in new_case_records],
                )
            for record in update_case_records:
                await self._write_with_its_files(record, case_stored[record.external_record_id])

            newly_synced_case_ids.update(
                r.external_record_id for r in new_case_records if r.external_record_id
            )
            total += len(records)
            total_new += len(new_case_records)
            total_updated += len(update_case_records)

        self.logger.info(
            "Synced %d case records (%d new, %d updated).",
            total, total_new, total_updated,
        )
        return newly_synced_case_ids

    async def _sync_tasks(
        self,
        task_records_pages: AsyncGenerator[List[SalesforceTask], None],
        created_after_ms: Optional[int] = None,
        updated_after_ms: Optional[int] = None,
        created_before_ms: Optional[int] = None,
        updated_before_ms: Optional[int] = None,
    ) -> None:
        """Sync Salesforce Tasks page-by-page as ticket records.

        Per page: scope DB lookups to this page's WhatIds, parent-entity filter +
        date filter, batch-fetch parent Account IDs (concurrent SOQL fan-out bounded
        per page), build records, partition new/updated, persist.

        Date filters take a (after_ms, before_ms) pair per column to support all of
        the framework's datetime operators (is_after, is_before, is_between, last_N_days).
        """
        def _task_passes_date_filter(task: SalesforceTask) -> bool:
            if not _ts_in_bounds(
                _parse_salesforce_timestamp(task.CreatedDate),
                created_after_ms,
                created_before_ms,
            ):
                return False
            if not _ts_in_bounds(
                _parse_salesforce_timestamp(task.LastModifiedDate),
                updated_after_ms,
                updated_before_ms,
            ):
                return False
            return True

        total = 0
        total_new = 0
        total_updated = 0

        async for task_records in task_records_pages:
            if not task_records:
                continue

            non_account_what_ids: set[str] = set()
            account_what_ids: set[str] = set()
            for _task in task_records:
                if not _task.WhatId:
                    continue
                if (_task.What or {}).get("Type") == "Account":
                    account_what_ids.add(_task.WhatId)
                else:
                    non_account_what_ids.add(_task.WhatId)

            async with self.data_store_provider.transaction() as tx_store:
                _all_candidate_nodes = await _get_nodes_by_field_in_batched(
                    tx_store,
                    collection=CollectionNames.RECORDS.value,
                    field="externalRecordId",
                    values=list(non_account_what_ids),
                )
                candidate_nodes = [
                    n for n in (_all_candidate_nodes or [])
                    # A parent in our trash is not synced: one that comes back owes its children (_owe_children).
                    if n.get("connectorId") == self.connector_id and not in_connector_trash(n)
                ]
                _all_account_group_nodes = await _get_nodes_by_field_in_batched(
                    tx_store,
                    collection=CollectionNames.RECORD_GROUPS.value,
                    field="externalGroupId",
                    values=list(account_what_ids),
                    return_fields=["externalGroupId", "groupType", "connectorId"],
                )
                account_group_nodes = [
                    n for n in (_all_account_group_nodes or [])
                    if n.get("connectorId") == self.connector_id
                ]

                async def _has_belongs_to_edge(node: dict) -> bool:
                    internal_id = node.get("id") or node.get("_key")
                    if not internal_id:
                        return False
                    edges = await tx_store.get_edges_from_node(
                        from_node_id=f"{CollectionNames.RECORDS.value}/{internal_id}",
                        edge_collection=CollectionNames.BELONGS_TO.value,
                        raise_on_error=True,
                    )
                    return bool(edges)

                _EDGE_CHECK_BATCH = 500
                synced_nodes = []
                for _i in range(0, len(candidate_nodes), _EDGE_CHECK_BATCH):
                    _batch = candidate_nodes[_i : _i + _EDGE_CHECK_BATCH]
                    _flags = await asyncio.gather(*[_has_belongs_to_edge(n) for n in _batch])
                    synced_nodes.extend(n for n, ok in zip(_batch, _flags) if ok)

            synced_external_ids: set[str] = self._in_run_scope({
                node["externalRecordId"]
                for node in synced_nodes
                if node.get("externalRecordId")
            })
            synced_account_ids: set[str] = {
                node["externalGroupId"]
                for node in (account_group_nodes or [])
                if node.get("externalGroupId")
                and node.get("groupType") == RecordGroupType.SALESFORCE_ORG.value
            }

            before_count = len(task_records)
            kept_tasks = [
                task for task in task_records
                if (
                    # Unassigned tasks (no WhatId): include only when they pass date filters.
                    (not task.WhatId and _task_passes_date_filter(task))
                    # Opportunity/Case/Task-parented tasks: date filters are applied at the
                    # parent level (only Opportunities/Cases within the date window are
                    # synced). Once a parent is synced, all its child tasks are included
                    # unconditionally.
                    or (
                        task.WhatId
                        and (task.What or {}).get("Type") != "Account"
                        and task.WhatId in synced_external_ids
                    )
                    # Account parents: Accounts have no date-scoped sync of their own, so
                    # date filters are applied directly to the task.
                    or (
                        task.WhatId
                        and (task.What or {}).get("Type") == "Account"
                        and task.WhatId in synced_account_ids
                        and _task_passes_date_filter(task)
                    )
                )
            ]
            self.logger.debug(
                "Parent-entity filter: kept %d/%d tasks", len(kept_tasks), before_count,
            )
            if not kept_tasks:
                continue

            opp_ids = {
                t.WhatId for t in kept_tasks
                if t.WhatId and (t.What or {}).get("Type") == "Opportunity"
            }
            case_ids = {
                t.WhatId for t in kept_tasks
                if t.WhatId and (t.What or {}).get("Type") == "Case"
            }
            opp_account_map, case_account_map = await asyncio.gather(
                self._get_account_ids_for_opportunities(opp_ids),
                self._get_account_ids_for_cases(case_ids),
            )

            records: List[Record] = []
            for task_row in kept_tasks:
                try:
                    if not task_row.Id:
                        continue
                    record = self._build_task_record(task_row, opp_account_map, case_account_map)
                    if self.indexing_filters and self.indexing_filters.is_enabled(
                        IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False,
                    ):
                        record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                    records.append(record)
                except Exception as e:
                    self._skip_record("task", task_row.Id, e)
                    continue

            if not records:
                continue

            async with self.data_store_provider.transaction() as tx_store:
                task_existing_nodes = await _get_nodes_by_field_in_batched(
                    tx_store,
                    collection=CollectionNames.RECORDS.value,
                    field="externalRecordId",
                    values=[r.external_record_id for r in records if r.external_record_id],
                )
            # externalRecordId → graph node row (``SalesforceRawRecord``-shaped dict).
            # Values use plain ``Dict`` because nested projections differ by stored
            # record; only metadata such as id / _key / externalRecordId /
            # externalGroupId / connectorId is relied on below — no shared model fits.
            task_existing_by_ext_id: Dict[str, Dict] = {
                node.get("externalRecordId"): node
                for node in (task_existing_nodes or [])
                if node.get("externalRecordId") and node.get("connectorId") == self.connector_id
            }
            # One restored in Salesforce is new again, as for deals, and its files are owed.
            restored = {ext_id for ext_id, node in task_existing_by_ext_id.items() if in_connector_trash(node)}
            new_task_records = [
                r for r in records
                if r.external_record_id not in task_existing_by_ext_id or r.external_record_id in restored
            ]
            update_task_records = [
                r for r in records
                if r.external_record_id in task_existing_by_ext_id and r.external_record_id not in restored
                and not self._unchanged(task_existing_by_ext_id[r.external_record_id], r)
            ]
            self._note_written(records)
            await self._owe_children(files=self._note_moves(task_existing_by_ext_id, records) | restored)

            if new_task_records:
                await self.data_entities_processor.on_new_records(
                    [(r, []) for r in new_task_records],
                )
            for record in update_task_records:
                existing_node = task_existing_by_ext_id.get(record.external_record_id)
                existing_internal_id = existing_node.get("id") or existing_node.get("_key") if existing_node else None
                existing_rg_ext_id = existing_node.get("externalGroupId") if existing_node else None
                if existing_internal_id:
                    record.id = existing_internal_id
                if existing_rg_ext_id and existing_rg_ext_id != record.external_record_group_id:
                    await self.data_store_provider.execute_in_transaction(
                        lambda tx_store, record_id: tx_store.delete_edges_from(
                            record_id,
                            CollectionNames.RECORDS.value,
                            CollectionNames.BELONGS_TO.value,
                        ),
                        record.id,
                    )
                await self._write_with_its_files(record, existing_node or {})

            total += len(records)
            total_new += len(new_task_records)
            total_updated += len(update_task_records)

        self.logger.info(
            "Synced %d task records (%d new, %d updated).",
            total, total_new, total_updated,
        )

    async def _handle_record_updates(self, record_update: RecordUpdate) -> None:
        """
        Handle different types of record updates (content changed, metadata changed).

        A failed write is re-raised: the files checkpoint is saved after this
        returns, so swallowing it would move the checkpoint past a change that
        was never stored.
        """
        try:
            if record_update.is_deleted and record_update.external_record_id:
                # The update carries the source's id; records are deleted by their key.
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, record_update.external_record_id
                )
                if existing_record:
                    await self.data_entities_processor.on_record_deleted(record_id=existing_record.id)
            elif record_update.is_updated and record_update.record:
                if record_update.content_changed:
                    self.logger.debug(f"Content changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_record_content_update(record_update.record)
                if record_update.metadata_changed:
                    self.logger.debug(f"Metadata changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_record_metadata_update(record_update.record)
        except Exception as e:
            self.logger.debug(f"Error handling record updates: {e}", exc_info=True)
            raise

    async def _sync_files(
        self,
        api_version: str,
        file_records_pages: AsyncGenerator[List[SalesforceContentVersion], None],
        created_after_ms: Optional[int] = None,
        updated_after_ms: Optional[int] = None,
        created_before_ms: Optional[int] = None,
        updated_before_ms: Optional[int] = None,
    ) -> None:
        """Sync Salesforce Files page-by-page.

        Per page: build a per-page `files_by_doc_id` map, drain the
        ContentDocumentLink lookups sequentially (one IN-batch at a time),
        resolve EmailMessage->Task, scope DB lookups to this page's linked IDs,
        run the parent-entity filter, build records, and persist new/updated
        records.

        Files whose parent (LinkedEntityId) is an Account are included only when the
        Account has already been synced by this connector AND the file itself passes
        the configured date filters.
        """
        IN_CLAUSE_BATCH_SIZE = 500
        PARENT_TYPES = {"Opportunity", "Task", "Case", "Account"}
        _LINKED_TYPE_TO_RECORD_TYPE: Dict[str, RecordType] = {
            "Opportunity": RecordType.DEAL,
            "Case": RecordType.CASE,
            "Task": RecordType.TASK,
        }

        def _file_passes_date_filter(meta: Optional[SalesforceContentVersion]) -> bool:
            if meta is None:
                return True
            if not _ts_in_bounds(
                _parse_salesforce_timestamp(meta.CreatedDate),
                created_after_ms,
                created_before_ms,
            ):
                return False
            if not _ts_in_bounds(
                _parse_salesforce_timestamp(meta.LastModifiedDate),
                updated_after_ms,
                updated_before_ms,
            ):
                return False
            return True

        try:
            await self._ensure_files_group()

            org_id = self.data_entities_processor.org_id
            total_new = 0
            total_updated = 0

            users: dict[str, AppUser] = {}
            async for file_records in file_records_pages:
                if not file_records:
                    continue

                files_by_doc_id: Dict[str, SalesforceContentVersion] = {}
                for cv in file_records:
                    if cv.ContentDocumentId:
                        files_by_doc_id[cv.ContentDocumentId] = cv
                unique_doc_ids = list(files_by_doc_id.keys())
                if not unique_doc_ids:
                    continue

                # Concurrent fan-out for ContentDocumentLink lookups, bounded per page.
                link_queries: List[str] = []
                for i in range(0, len(unique_doc_ids), IN_CLAUSE_BATCH_SIZE):
                    safe_doc_ids = _sanitize_soql_ids_batch(
                        unique_doc_ids[i : i + IN_CLAUSE_BATCH_SIZE],
                        self.logger, "sync files link query",
                    )
                    if not safe_doc_ids:
                        continue
                    in_list = ", ".join(f"'{d_id}'" for d_id in safe_doc_ids)
                    link_queries.append(
                        f"{FILE_LINKS_SELECT} WHERE ContentDocumentId IN ({in_list})"
                    )

                links_map: DefaultDict[str, List[SalesforceContentDocumentLink]] = defaultdict(list)
                link_rows: defaultdict[str, list[SalesforceRawRecord]] = defaultdict(list)
                docs_with_any_links: Set[str] = set()
                email_message_ids: Set[str] = set()
                for q in link_queries:
                    async for link_page in self._soql_query_paginated(
                        api_version=api_version, q=q,
                    ):
                        for row in link_page:
                            link = SalesforceContentDocumentLink.model_validate(row)
                            doc_id = link.ContentDocumentId
                            if not doc_id:
                                continue
                            links_map[doc_id].append(link)
                            link_rows[doc_id].append(row)
                            docs_with_any_links.add(doc_id)
                            linked_entity_type = link.LinkedEntity.Type if link.LinkedEntity else None
                            linked_entity_id = link.LinkedEntityId
                            if linked_entity_type == "EmailMessage" and linked_entity_id:
                                email_message_ids.add(linked_entity_id)

                # Resolve EmailMessage -> Task IDs (sequential drain).
                email_to_task_map: Dict[str, str] = {}
                if email_message_ids:
                    email_message_ids_list = list(email_message_ids)
                    email_queries: List[str] = []
                    for i in range(0, len(email_message_ids_list), IN_CLAUSE_BATCH_SIZE):
                        safe_ids = _sanitize_soql_ids_batch(
                            email_message_ids_list[i : i + IN_CLAUSE_BATCH_SIZE],
                            self.logger, "sync files email message lookup",
                        )
                        if not safe_ids:
                            continue
                        ids_clause = "','".join(safe_ids)
                        email_queries.append(
                            f"SELECT Id, ActivityId FROM EmailMessage WHERE Id IN ('{ids_clause}')"
                        )
                    for q in email_queries:
                        async for em_page in self._soql_query_paginated(
                            api_version=api_version, q=q,
                        ):
                            for row in em_page:
                                if row.get("ActivityId"):
                                    email_to_task_map[row["Id"]] = row["ActivityId"]

                non_account_linked_ids: Set[str] = set()
                account_linked_ids: Set[str] = set()
                for _links in links_map.values():
                    for _link in _links:
                        _lid = _link.LinkedEntityId
                        _ltype = _link.LinkedEntity.Type if _link.LinkedEntity else None
                        if not _lid:
                            continue
                        # EmailMessage must be resolved before the PARENT_TYPES guard —
                        # "EmailMessage" is not in PARENT_TYPES, so checking that first
                        # would skip the resolution and the task ID would never be added.
                        if _ltype == "EmailMessage":
                            _task_id = email_to_task_map.get(_lid)
                            if _task_id:
                                non_account_linked_ids.add(_task_id)
                        elif _ltype not in PARENT_TYPES:
                            continue
                        elif _ltype == "Account":
                            account_linked_ids.add(_lid)
                        else:
                            non_account_linked_ids.add(_lid)

                async with self.data_store_provider.transaction() as tx_store:
                    _all_candidate_nodes = await _get_nodes_by_field_in_batched(
                        tx_store,
                        collection=CollectionNames.RECORDS.value,
                        field="externalRecordId",
                        values=list(non_account_linked_ids),
                    )
                    _candidate_nodes = [
                        n for n in (_all_candidate_nodes or [])
                        # A parent in our trash is not synced: one that comes back owes its children (_owe_children).
                        if n.get("connectorId") == self.connector_id and not in_connector_trash(n)
                    ]
                    _all_account_group_nodes = await _get_nodes_by_field_in_batched(
                        tx_store,
                        collection=CollectionNames.RECORD_GROUPS.value,
                        field="externalGroupId",
                        values=list(account_linked_ids),
                        return_fields=["externalGroupId", "groupType", "connectorId"],
                    )
                    _account_group_nodes = [
                        n for n in (_all_account_group_nodes or [])
                        if n.get("connectorId") == self.connector_id
                    ]

                    async def _has_belongs_to_edge(node: dict) -> bool:
                        internal_id = node.get("id") or node.get("_key")
                        if not internal_id:
                            return False
                        edges = await tx_store.get_edges_from_node(
                            from_node_id=f"{CollectionNames.RECORDS.value}/{internal_id}",
                            edge_collection=CollectionNames.BELONGS_TO.value,
                            raise_on_error=True,
                        )
                        return bool(edges)

                    _EDGE_CHECK_BATCH = 500
                    _synced_nodes = []
                    for _i in range(0, len(_candidate_nodes), _EDGE_CHECK_BATCH):
                        _batch = _candidate_nodes[_i : _i + _EDGE_CHECK_BATCH]
                        _flags = await asyncio.gather(*[_has_belongs_to_edge(n) for n in _batch])
                        _synced_nodes.extend(n for n, ok in zip(_batch, _flags) if ok)

                synced_external_ids: Set[str] = {
                    node["externalRecordId"]
                    for node in _synced_nodes
                    if node.get("externalRecordId") and node.get("connectorId") == self.connector_id
                }
                synced_external_ids = self._in_run_scope(synced_external_ids)
                # A file is filed in its parent's record group, so that it takes its audience
                # from the parent record (a parent in another group lends it none).
                parent_group_by_ext: dict[str, Optional[str]] = {
                    node["externalRecordId"]: node.get("externalGroupId")
                    for node in _synced_nodes
                    if node.get("externalRecordId")
                }
                synced_account_ids: Set[str] = {
                    node["externalGroupId"]
                    for node in (_account_group_nodes or [])
                    if node.get("externalGroupId")
                    and node.get("groupType") == RecordGroupType.SALESFORCE_ORG.value
                    and node.get("connectorId") == self.connector_id
                }

                all_records: List[Tuple[FileRecord, str]] = []
                private_grants: dict[str, list[Permission]] = {}  # by the id of the copy
                private_docs: dict[str, list[str] | None] = {}
                for doc_id in docs_with_any_links:
                    private_to = SalesforceFileLinks.private_readers(link_rows[doc_id])
                    for link in links_map[doc_id]:
                        linked_entity_id = link.LinkedEntityId
                        linked_entity_type = link.LinkedEntity.Type if link.LinkedEntity else None
                        if linked_entity_type == "EmailMessage":
                            task_id = email_to_task_map.get(linked_entity_id)
                            if not task_id:
                                continue
                            linked_entity_id = task_id
                            linked_entity_type = "Task"
                        if linked_entity_type not in PARENT_TYPES:
                            continue
                        if linked_entity_type == "Account":
                            if linked_entity_id not in synced_account_ids:
                                continue
                            if not _file_passes_date_filter(files_by_doc_id.get(doc_id)):
                                continue
                        elif linked_entity_id not in synced_external_ids:
                            continue

                        file_parent_record_type: Optional[RecordType] = None
                        if linked_entity_type == "Account":
                            parent_id = None
                            external_record_group_id = linked_entity_id
                        else:
                            parent_id = linked_entity_id
                            # Without a stored group the file stays in the files group, which
                            # has no audience: nobody reads it rather than everybody.
                            external_record_group_id = (
                                parent_group_by_ext.get(linked_entity_id) or f"{org_id}-files"
                            )
                            file_parent_record_type = _LINKED_TYPE_TO_RECORD_TYPE.get(linked_entity_type)

                        external_record_id = f"{doc_id}-{linked_entity_id}"
                        meta = files_by_doc_id.get(doc_id)
                        rec = self._build_file_record(
                            meta, external_record_id, parent_id,
                            external_record_group_id, file_parent_record_type,
                        )
                        if rec:
                            if private_to is not None:
                                rec.inherit_permissions = False
                                private_grants[external_record_id] = await self._private_file_grants(private_to, users)
                                private_docs[doc_id[:15]] = [grant.email for grant in private_grants[external_record_id]]
                            all_records.append((rec, external_record_id))

                for doc_id in (set(files_by_doc_id.keys()) - docs_with_any_links):
                    meta = files_by_doc_id.get(doc_id)
                    rec = self._build_file_record(
                        meta, doc_id,
                        external_record_group_id=f"{org_id}-files",
                    )
                    if rec:
                        all_records.append((rec, doc_id))

                manual_indexing = bool(self.indexing_filters and self.indexing_filters.is_enabled(
                    IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False,
                ))
                new_records_batch: List[Tuple[FileRecord, List[Permission]]] = []
                page_updated = 0
                for rec, ext_id in all_records:
                    if not rec:
                        continue
                    if manual_indexing:
                        rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                    existing = await self.data_entities_processor.get_record_by_external_id(
                        self.connector_id, ext_id,
                    )
                    if existing is None or in_connector_trash(existing):
                        if existing is not None:
                            # Back in Salesforce. Left at 0, the version is worked out from the stored record.
                            rec.version = 0
                        new_records_batch.append((rec, private_grants.get(ext_id, [])))
                        continue

                    # Private when it was last written: a full sync has no memory of it (_remember_private_files).
                    opened = (
                        self._full_run_parents is not None and rec.inherit_permissions
                        and not await self._takes_access_from_record(existing.id)
                    )
                    content_changed = (getattr(existing, "md5_hash", None) != rec.md5_hash)
                    metadata_changed = (
                        getattr(existing, "record_name", None) != rec.record_name
                        or getattr(existing, "external_revision_id", None) != rec.external_revision_id
                        or getattr(existing, "source_updated_at", None) != rec.source_updated_at
                        or getattr(existing, "size_in_bytes", None) != rec.size_in_bytes
                        or getattr(existing, "mime_type", None) != rec.mime_type
                        or getattr(existing, "weburl", None) != rec.weburl
                        # Moved to another record or record group: its audience changed.
                        or getattr(existing, "external_record_group_id", None) != rec.external_record_group_id
                        or getattr(existing, "parent_external_record_id", None) != rec.parent_external_record_id
                    )
                    if not metadata_changed:
                        # The lookup above returns a base Record, which has no extension. If the file
                        # record is missing or can't be read, the file can't be shown unchanged, so update it.
                        try:
                            existing_file = await self.data_entities_processor.get_file_record_by_id(existing.id)
                        except GraphQueryError as read_error:
                            self.logger.warning(f"Updating {ext_id}: its stored file record could not be read: {read_error}")
                            existing_file = None
                        metadata_changed = existing_file is None or existing_file.extension != rec.extension
                    # Stored while manual indexing was on, which is now off: index it, as a
                    # full sync does for the other record types.
                    held_back = (
                        not manual_indexing
                        and getattr(existing, "indexing_status", None) == ProgressStatus.AUTO_INDEX_OFF.value
                    )
                    if content_changed or metadata_changed or held_back:
                        rec.id = existing.id
                        rec.version = getattr(existing, "version", 0) + (1 if content_changed or metadata_changed else 0)
                        record_update = RecordUpdate(
                            record=rec,
                            is_new=False,
                            is_updated=True,
                            is_deleted=False,
                            metadata_changed=metadata_changed,
                            content_changed=content_changed or held_back,
                            permissions_changed=False,
                            external_record_id=ext_id,
                        )
                        await self._handle_record_updates(record_update)
                        page_updated += 1
                    elif self._full_run_parents is not None:
                        # A full sync unlinks every node it did not write once it ends, so an
                        # unchanged file is written again: its links only, indexing left as is.
                        rec.id = existing.id
                        rec.version = getattr(existing, "version", 0)
                        await self.data_entities_processor.on_record_metadata_update(rec)
                    if ext_id in private_grants or opened:
                        rec.id = existing.id
                        await self._write_file_access(rec, private_grants.get(ext_id, []))

                for i in range(0, len(new_records_batch), 100):
                    await self.data_entities_processor.on_new_records(
                        new_records_batch[i : i + 100],
                    )
                await self._remember_private_files(private_docs)

                total_new += len(new_records_batch)
                total_updated += page_updated

            self.logger.info(
                "Synced Salesforce files: %d new, %d updated", total_new, total_updated,
            )

        except Exception as e:
            self.logger.debug(f"Failed to sync Salesforce files: {str(e)}", exc_info=True)
            raise

    def _product_record_group(self) -> RecordGroup:
        return RecordGroup(
            name="Products",
            external_group_id=self.data_entities_processor.org_id + "-product",
            group_type=RecordGroupType.PRODUCT,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
        )

    async def run_incremental_sync(self) -> None:
        """
        Run an incremental sync of all Salesforce data.

        This delegates to ``run_sync``, which is already fully incremental:
        every one of the 12 data steps reads its own named sync-point timestamp
        and only fetches records changed since the last successful run.  The
        first call after a connector install (or a sync-point reset) therefore
        performs a full bootstrap; subsequent scheduled calls are lightweight.
        """
        self.logger.info("Starting Salesforce incremental sync.")
        await self.run_sync()  # logs and reports its own failure
        self.logger.info("Salesforce incremental sync completed.")

    def handle_webhook_notification(self, notification: Dict) -> None:
        """
        Handles webhook notifications from Salesforce.

        Args:
            notification: The webhook notification payload
        """
        self.logger.info("Salesforce webhook received.")
        self.request_sync()

    async def cleanup(self) -> None:
        """
        Cleanup resources used by the connector.
        """
        self.logger.info("Cleaning up Salesforce connector resources.")
        self.data_source = None
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def reindex_records(self, records: List[Record]) -> None:
        """
        Reindex records from Salesforce.

        For each record, checks whether Salesforce has a newer version by comparing
        the stored external_revision_id (epoch ms string for DEAL/CASE) against the
        record's current LastModifiedDate. Records that have been updated are rebuilt
        and sent to on_record_content_update; unchanged records are batched and sent
        to reindex_existing_records.
        """
        try:
            await self._reinitialize_token_if_needed()
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} Salesforce records")

            if not self.data_source:
                raise Exception("Salesforce client not initialized. Call init() first.")

            api_version = await self._get_api_version()
            to_reindex: List[Record] = []

            for record in records:
                # external_revision_id is stored as str(epoch_ms) for DEAL and CASE.
                # For TASK/PRODUCT it is a SystemModstamp string; for FILE a ContentVersionId.
                # Non-numeric values fall back to since_ms=0 → always re-fetch and rebuild.
                since_ms: Optional[int] = None
                if record.external_revision_id:
                    try:
                        since_ms = int(record.external_revision_id)
                    except (ValueError, TypeError):
                        pass

                updated_record = await self._fetch_salesforce_record_if_updated(
                    record.external_record_id, record.record_type, since_ms or 0, api_version
                )

                if updated_record:
                    # A reindex refreshes what the record says. Its record group, which decides who
                    # reads it, is the sync's, read with its parent (a task's account, a file's
                    # record); so is a file's parent, which this one-row rebuild does not know.
                    if record.external_record_group_id:
                        updated_record.external_record_group_id = record.external_record_group_id
                    if record.record_type == RecordType.FILE:  # it may be private on its record
                        updated_record.inherit_permissions = await self._takes_access_from_record(record.id)
                    if not updated_record.parent_external_record_id and record.parent_external_record_id:
                        parent = await self.data_entities_processor.get_record_by_external_id(
                            self.connector_id, record.parent_external_record_id,
                        )
                        updated_record.parent_external_record_id = record.parent_external_record_id
                        updated_record.parent_record_type = parent.record_type if parent else None
                    await self.data_entities_processor.on_record_content_update(updated_record)
                else:
                    to_reindex.append(record)

            if to_reindex:
                await self.data_entities_processor.reindex_existing_records(to_reindex)

            self.logger.debug(
                "Reindex complete: %s updated, %s reindexed as-is",
                len(records) - len(to_reindex),
                len(to_reindex),
            )

        except Exception as e:
            self.logger.error(f"Error during Salesforce reindex: {e}", exc_info=True)
            raise

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> None:
        """Salesforce connector does not support dynamic filter options yet."""
        raise NotImplementedError("Salesforce connector does not support dynamic filter options")

    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor,
        **kwargs: Any,
    ) -> "BaseConnector":
        """
        Factory method to create a Salesforce connector instance.

        Args:
            logger: Logger instance
            data_store_provider: Data store provider for database operations
            config_service: Configuration service for accessing credentials
            connector_id: The connector instance ID
            scope: Connector scope (passed by ConnectorFactory)
            created_by: User id who created the connector (passed by ConnectorFactory)

        Returns:
            Initialized SalesforceConnector instance
        """
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )