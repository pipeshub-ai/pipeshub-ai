import asyncio
import functools
import io
import json
import logging
import re
import tempfile
import uuid
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, AsyncGenerator, Awaitable, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AccessRule,
    CollectionNames,
    PermissionModel,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    RecordTypes,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.constants import IconPaths
from app.connectors.core.base.connector.connector_service import BaseConnector, ConnectorInitError
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_downloadable,
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.registry.auth_builder import (
    AuthType,
)
from app.connectors.core.registry.connector_builder import (
    AuthBuilder,
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO
from app.connectors.core.registry.types import FileContentValidationRule, ValidationRuleType
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.registry.filters import (
    DatetimeOperator,
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    MultiselectOperator,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.sources.google.common.access_problems import (
    AccessProblem,
    classify_access_problem,
    setup_problem_message,
)
from app.connectors.sources.google.common.apps import GmailTeamApp
from app.connectors.sources.google.common.connector_google_exceptions import (
    is_missing_scope_error,
)
from app.connectors.sources.google.common.directory_listing import partial_directory_reason
from app.connectors.sources.google.common.gmail_call_policy import GmailCallPolicy
from app.connectors.sources.google.common.gmail_drive_links import keep_placeholder
from app.connectors.sources.google.common.gmail_endpoint import gmail_api_base_url
from app.connectors.sources.google.common.gmail_errors import GmailFailure, classify, is_refusal
from app.connectors.sources.google.common.gmail_mailbox_sync import (
    GmailMailboxApi,
    GmailMailboxSync,
    MailboxWindow,
    RecordsIncomplete,
)
from app.connectors.sources.google.common.gmail_message_parts import find_message_part, decode_body_data
from app.connectors.sources.google.common.gmail_notices import GmailNotices
from app.connectors.sources.google.common.gmail_sync_health import GmailSyncHealth
from app.connectors.sources.google.common.gmail_received_date_query import (
    build_gmail_received_date_threads_query,
)
from app.connectors.sources.google.common.impersonation import (
    get_impersonation_candidates,
    is_delegation_error,
    resolve_explicit_user,
)
from app.connectors.sources.google.common.scopes import GMAIL_WORKSPACE_DELEGATED_SCOPES
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    http_error_summary,
    sharing_refused,
)
from app.connectors.sources.google.gmail.talon_utils import quotations
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.models.entities import (
    AppUser,
    FileRecord,
    MailRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    User,
    USER_EMAIL_PLACEHOLDER,
)
from app.ee.permission_sync.gmail_team import GmailWorkspacePermissionsMixin
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.google.google import GOOGLE_HTTP_NUM_RETRIES, GoogleClient
from app.sources.external.google.admin.admin import GoogleAdminDataSource
from app.sources.external.google.drive.drive import GoogleDriveDataSource
from app.sources.external.google.gmail.gmail import GoogleGmailDataSource
from app.utils.error_class import error_text, log_skipped_part
from app.utils.filename_utils import temp_path_for
from app.utils.logging_fields import log_fields
from app.utils.mail_address import split_address_header
from app.utils.pdf_stream_conversion import libreoffice_to_pdf
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import get_epoch_timestamp_in_ms, parse_timestamp

if TYPE_CHECKING:
    from app.connectors.core.thread_pool import ThreadPoolLease

# Maximum concurrent borrows from the shared connector thread pool.
_GMAIL_TEAM_MAX_CONCURRENCY = 4

# The mailboxes the last complete directory listing had, kept in the users sync point.
_MAILBOXES_SYNC_POINT_KEY = "mailboxes"

# With a mailbox's key after it: the Drive files stored for this delegated mailbox are its owner's alone. Kept there too.
_DRIVE_FILES_SYNC_POINT_KEY = "driveFilesOwnerOnly/"

# How many of the people an incomplete directory listing leaves out are looked up in one run.
_MAX_ACCOUNTS_LOOKED_UP = 50
_KEPT_RECORDS_PAGE = 1000

# Bytes fetched per MediaIoBaseDownload.next_chunk() call. The library default is
# 100 MB, which buffers a whole slice in memory before any of it reaches the
# client and keeps one executor thread busy for that entire transfer.
_GMAIL_DOWNLOAD_CHUNK_SIZE = 4 * 1024 * 1024


# A Drive file attached from more than one mailbox must not share one record.
# The Google user id does not change when the mailbox is renamed.
_DRIVE_ATTACHMENT_MARK = "gdrive:"


def drive_attachment_record_id(google_user_id: str, drive_file_id: str) -> str:
    return f"{_DRIVE_ATTACHMENT_MARK}{google_user_id}:{drive_file_id}"


def parse_drive_attachment_record_id(external_id: str | None) -> tuple[str, str] | None:
    """Google user id and the bare Drive file id, or None."""
    if not external_id or not external_id.startswith(_DRIVE_ATTACHMENT_MARK):
        return None
    user_id, sep, file_id = external_id[len(_DRIVE_ATTACHMENT_MARK):].partition(":")
    if not sep or not user_id or not file_id:
        return None
    return user_id, file_id



def _service_account_client_id(auth: dict) -> str | None:
    """The service account's client ID, from the uploaded key (serviceAccountJson) or the legacy flattened fields."""
    try:
        key = json.loads(auth.get("serviceAccountJson") or "{}")
    except (TypeError, ValueError):
        key = None
    return (key.get("client_id") if isinstance(key, dict) else None) or auth.get("client_id")


@ConnectorBuilder("Gmail Workspace")\
    .in_group("Google Workspace")\
    .with_description("Sync emails and messages from Gmail")\
    .with_categories(["Email"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_resilience_config(
        # The vendor's quota is the org's shared budget (app.services.rate_budget.families), which this policy
        # takes from; the rate is this process's own cap when that budget is unreachable. Retries stay the
        # connector's own (max_retries 0), as before.
        rate_limit=100,
        max_retries=0,
    )\
    .with_auth([
        AuthBuilder.type(AuthType.CUSTOM).fields([
                AuthField(
                    name="adminEmail",
                    display_name="Admin Email",
                    placeholder="admin@yourdomain.com",
                    description="Google Workspace administrator email address used for domain-wide delegation.",
                    field_type="TEXT",
                    required=True,
                ),
                AuthField(
                    name="serviceAccountJson",
                    display_name="Service Account JSON",
                    placeholder="Click to upload service account JSON file",
                    description="Upload the service account JSON key file from Google Cloud Console. Go to IAM & Admin > Service Accounts > Keys to create one.",
                    field_type="FILE",
                    required=True,
                    min_length=0,
                    accepted_file_types=[".json"],
                    validation_rules=[
                        FileContentValidationRule(
                            type=ValidationRuleType.JSON_VALID,
                            error_message="File must be valid JSON.",
                        ),
                        FileContentValidationRule(
                            type=ValidationRuleType.JSON_HAS_FIELDS,
                            required_fields=["type", "client_id", "project_id"],
                            error_message="Missing required fields: {missing}",
                        ),
                        FileContentValidationRule(
                            type=ValidationRuleType.JSON_FIELD_EQUALS,
                            field="type",
                            value="service_account",
                            error_message=(
                                "This is not a Google Cloud Service Account JSON file. "
                                "The 'type' field must be 'service_account'."
                            ),
                        ),
                    ],
                    is_secret=True,
                ),
            ])
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.GOOGLE_MAIL.value))
        .with_realtime_support(True)
        .add_documentation_link(DocumentationLink(
            "Gmail API Setup",
            "https://developers.google.com/workspace/guides/auth-overview",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/google-workspace/gmail/gmail',
            'pipeshub'
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.RECEIVED_DATE.value,
            display_name="Received Date",
            description="Filter emails by received date. Defaults to last 90 days.",
            filter_type=FilterType.DATETIME,
            category=FilterCategory.SYNC,
            default_operator=DatetimeOperator.LAST_90_DAYS.value,
            default_value=None
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.USERS.value,
            display_name="Mailboxes",
            filter_type=FilterType.MULTISELECT,
            category=FilterCategory.SYNC,
            description="Select the mailboxes to sync, such as a shared helpdesk@ account. "
            "Leave empty to sync all mailboxes.",
            option_source_type=OptionSourceType.DYNAMIC,
            default_operator=MultiselectOperator.IN.value
        ))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(FilterField(
            name=IndexingFilterKey.MAILS.value,
            display_name="Index Emails",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of email messages",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name=IndexingFilterKey.ATTACHMENTS.value,
            display_name="Index Attachments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of email attachments",
            default_value=True
        ))
        .with_webhook_config(False, [])
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .add_sync_custom_field(CommonFields.batch_size_field())
        .with_sync_support(True)
        .with_agent_support(True)
    )\
    .build_decorator()
class GoogleGmailTeamConnector(GmailWorkspacePermissionsMixin, BaseConnector):
    def __init__(
        self,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
    ) -> None:
        super().__init__(
            GmailTeamApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider
            )

        # Initialize sync points
        self.gmail_delta_sync_point = _create_sync_point(SyncDataPointType.RECORDS)
        self.user_sync_point = _create_sync_point(SyncDataPointType.USERS)
        self.user_group_sync_point = _create_sync_point(SyncDataPointType.GROUPS)
        self.connector_id = connector_id
        self.source_accounts = data_entities_processor.source_accounts(connector_id)

        # Batch processing configuration
        self.batch_size = 100
        self.max_concurrent_batches = 3
        # Shared by the mailboxes synced at once: their record writes take turns (see GmailMailboxSync).
        self._mailbox_write_lock = asyncio.Lock()

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

        # Google clients and data sources (initialized in init())
        self.admin_client: Optional[GoogleClient] = None
        self.gmail_client: Optional[GoogleClient] = None
        self.admin_data_source: Optional[GoogleAdminDataSource] = None
        self.gmail_data_source: Optional[GoogleGmailDataSource] = None
        self.config: Optional[Dict] = None
        logging.getLogger('googleapiclient.http').setLevel(logging.ERROR)

        # Acquired in init(), once the factory has injected the shared pool.
        self._gmail_executor: ThreadPoolLease | None = None

        # Store synced users for use in batch processing
        self.synced_users: List[AppUser] = []
        # This sync's user listing: each user's primary email and aliases (but the admin's aliases: a creator using
        # one is the admin), so a creator the directory lists is never linked to the admin.
        self._user_listing: SourceUserListing | None = None
        self.synced_user_emails: set[str] = set()  # confirmed workspace members, used to prioritize impersonation candidates
        # The delegates' grants of each mailbox this run found delegated (Gmail mail delegation). Such a mailbox is synced
        # for its delegates even when its owner has no PipesHub account, as a shared helpdesk@ account usually has none.
        self._delegates: dict[str, list[Permission]] = {}

        # What the current run could not do; decides its outcome and what a full sync may remove.
        self._sync_health = GmailSyncHealth()

    async def init(self) -> bool:
        """Initialize the Google Gmail workspace connector with service account credentials and services."""
        try:
            self._gmail_executor = self._thread_lease(_GMAIL_TEAM_MAX_CONCURRENCY)
            if gmail_api_base_url():
                self.logger.warning(
                    "Gmail calls for this connector go to %s (GMAIL_GOOGLE_API_BASE_URL), not to Google: "
                    "only a test deployment should set it.", gmail_api_base_url()
                )

            # Load connector config
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config"
            )
            if not config:
                self.logger.error("Google Gmail workspace config not found")
                return False

            self.config = {"credentials": config}

            # Extract service account credentials JSON from config
            # GoogleClient.build_from_services expects credentials in 'auth' field
            credentials_json = config.get("auth", {})
            if not credentials_json:
                self.logger.error(
                    "Service account credentials not found in config. Ensure credentials JSON is configured under 'auth' field."
                )
                raise ConnectorInitError(
                    "Service account credentials not found. Upload the service account's JSON key in the "
                    "connector's settings."
                )

            # Extract admin email from credentials JSON
            admin_email = credentials_json.get("adminEmail")
            if not admin_email:
                self.logger.error(
                    "Admin email not found in credentials. Ensure adminEmail is set in credentials JSON."
                )
                raise ConnectorInitError(
                    "Admin email not found. Enter a Google Workspace administrator's email in the connector's "
                    "settings."
                )

            # Initialize Google Admin Client using build_from_services
            try:
                self.admin_client = await GoogleClient.build_from_services(
                    service_name="admin",
                    logger=self.logger,
                    config_service=self.config_service,
                    is_individual=False,  # This is a workspace connector
                    version="directory_v1",
                    connector_instance_id=self.connector_id,
                    api_base_url=gmail_api_base_url(),
                )

                # Create Google Admin Data Source from the client
                self.admin_data_source = GoogleAdminDataSource(
                    self.admin_client.get_client(),
                    executor=self._gmail_executor,
                )

                self.logger.info(
                    "✅ Google Admin client and data source initialized successfully"
                )
            except Exception as e:
                self.logger.error(
                    f"❌ Failed to initialize Google Admin client: {e}",
                    exc_info=True
                )
                self._raise_setup_problem(e, credentials_json)
                raise ValueError(f"Failed to initialize Google Admin client: {e}") from e

            # Initialize Google Gmail Client using build_from_services
            try:
                self.gmail_client = await GoogleClient.build_from_services(
                    service_name="gmail",
                    logger=self.logger,
                    config_service=self.config_service,
                    is_individual=False,  # This is a workspace connector
                    version="v1",
                    connector_instance_id=self.connector_id,
                    api_base_url=gmail_api_base_url(),
                    delegated_scopes=GMAIL_WORKSPACE_DELEGATED_SCOPES["gmail"],
                )

                # Create Google Gmail Data Source from the client
                self.gmail_data_source = GoogleGmailDataSource(
                    self.gmail_client.get_client(),
                    executor=self._gmail_executor,
                    resilience=self.resilience,
                )

                self.logger.info(
                    "✅ Google Gmail client and data source initialized successfully"
                )
            except Exception as e:
                self.logger.error(
                    f"❌ Failed to initialize Google Gmail client: {e}",
                    exc_info=True
                )
                self._raise_setup_problem(e, credentials_json)
                raise ValueError(f"Failed to initialize Google Gmail client: {e}") from e

            self.logger.info("✅ Google Gmail workspace connector initialized successfully")
            return True

        except Exception as ex:
            self.logger.error(f"❌ Error initializing Google Gmail workspace connector: {ex}", exc_info=True)
            raise

    @staticmethod
    def _raise_setup_problem(error: Exception, auth: dict) -> None:
        """Raise what an admin must fix (such as a key that is not a key file) in words they can act on."""
        message = setup_problem_message(classify_access_problem(error, personal=False),
                                        apis="Gmail API and the Admin SDK API", admin_email=auth.get("adminEmail"),
                                        client_id=_service_account_client_id(auth))
        if message:
            raise ConnectorInitError(message) from error

    async def _stale_drive_attachments(
        self, drive_file_id: str, mailbox_email: str, scoped_id: str
    ) -> list[Record]:
        """Records of this file stored under the bare Drive id or the mailbox email prefix."""
        out: list[Record] = []
        for stale_id in (drive_file_id, f"{mailbox_email}:{drive_file_id}"):
            if not stale_id or stale_id == scoped_id:
                continue
            stale = await self._get_existing_record(stale_id)
            if stale is not None:
                out.append(stale)
        return out

    async def _delete_stale_drive_attachment(
        self, drive_file_id: str, mailbox_email: str, scoped_id: str
    ) -> None:
        """Drop records stored under the bare Drive id or the mailbox email prefix."""
        for stale in await self._stale_drive_attachments(drive_file_id, mailbox_email, scoped_id):
            await self.data_entities_processor.on_record_deleted(record_id=stale.id)

    async def _get_existing_record(self, external_record_id: str) -> Optional[Record]:
        """Get existing record from data store."""
        try:
            return await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=external_record_id
            )
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error getting existing record {external_record_id}: {e}")
            return None

    async def _mailbox_external_group_id(
        self, user_email: str, label_ids: list[str] | None, owner: str | None = None,
    ) -> str:
        """Mailbox record-group external id from Gmail labelIds (same rule as MailRecord). ``owner``: the mailbox's
        key (``_mailbox_owner``) when the caller already read it."""
        owner = owner or await self._mailbox_owner(user_email)
        labels = label_ids or []
        if "SENT" in labels:
            return f"{owner}:SENT"
        if "INBOX" in labels:
            return f"{owner}:INBOX"
        return f"{owner}:OTHERS"

    async def _mailbox_owner(self, user_email: str) -> str:
        """What a mailbox's groups and sync point are keyed by: the address or, for an address another account held
        before, the address and the Directory id of the account holding it now. The earlier account's mail stays in
        the address's own groups, which grant nobody once the address changed hands, so the new holder reads only its
        own mail. Groups written before an address changed hands keep their keys."""
        if not user_email:
            return user_email
        await self.source_accounts.ensure_loaded([user_email])
        holders = self.source_accounts.holder_ids(user_email)
        # shortcut: Google lists one account per primary address, so several holders do not arise here; were they
        # listed, impersonating the address reads one mailbox, keyed by all of them together.
        return f"{user_email}#{'+'.join(sorted(holders))}" if holders else user_email

    async def _process_gmail_message(
        self,
        user_email: str,
        message: Dict,
        thread_id: str,
        *,
        mailbox_owner: str | None = None,
    ) -> Optional[RecordUpdate]:
        """
        Process a single Gmail message and create a MailRecord.

        Args:
            user_email: Email of the user who owns the message
            message: Message data from Gmail API
            thread_id: Thread ID this message belongs to
            mailbox_owner: The mailbox's key (``_mailbox_owner``) when the caller already read it

        Returns:
            RecordUpdate object or None
        """
        try:
            # Extract message metadata
            message_id = message.get('id')
            if not message_id:
                return None

            # Extract labelIds from message
            label_ids = message.get('labelIds', [])
            internal_date = message.get('internalDate')  # Epoch milliseconds as string

            # Determine external_record_group_id based on labelIds (SENT or INBOX)
            external_record_group_id = await self._mailbox_external_group_id(user_email, label_ids, mailbox_owner)

            # Parse headers
            payload = message.get('payload', {})
            headers = payload.get('headers', [])
            parsed_headers = self._parse_gmail_headers(headers)

            # Extract header fields
            subject = parsed_headers.get('subject', '(No Subject)')
            from_email = parsed_headers.get('from', '')
            to_emails_str = parsed_headers.get('to', '')
            cc_emails_str = parsed_headers.get('cc', '')
            bcc_emails_str = parsed_headers.get('bcc', '')
            internet_message_id = parsed_headers.get('message-id', '')

            # Parse email lists
            to_emails = self._parse_email_list(to_emails_str)
            cc_emails = self._parse_email_list(cc_emails_str)
            bcc_emails = self._parse_email_list(bcc_emails_str)

            # Convert internal_date to milliseconds
            source_created_at = None
            if internal_date:
                try:
                    source_created_at = int(internal_date)
                except (ValueError, TypeError):
                    source_created_at = get_epoch_timestamp_in_ms()
            else:
                source_created_at = get_epoch_timestamp_in_ms()

            # Check for existing record
            existing_record = await self._get_existing_record(message_id)
            is_new = existing_record is None
            is_updated = False
            metadata_changed = False
            content_changed = False

            if not is_new:
                # Check if thread_id/external_record_group_id changed (metadata change)
                current_external_group_id = external_record_group_id
                existing_external_group_id = existing_record.external_record_group_id if hasattr(existing_record, 'external_record_group_id') else None
                if existing_external_group_id and current_external_group_id != existing_external_group_id:
                    metadata_changed = True
                    is_updated = True
                    self.logger.debug(f"Gmail message {message_id} external_record_group_id changed: {existing_external_group_id} -> {current_external_group_id}")

            record_id = existing_record.id if existing_record else str(uuid.uuid4())

            # Create MailRecord
            mail_record = MailRecord(
                id=record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=subject[:255] if subject else "(No Subject)",  # Truncate if too long
                record_type=RecordType.MAIL,
                record_group_type=RecordGroupType.MAILBOX,
                external_record_id=message_id,
                external_record_group_id=external_record_group_id,
                thread_id=thread_id,
                label_ids=label_ids,
                version=0 if is_new else existing_record.version + 1,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                created_at=get_epoch_timestamp_in_ms(),
                updated_at=get_epoch_timestamp_in_ms(),
                source_created_at=source_created_at,
                source_updated_at=source_created_at,
                mime_type=MimeTypes.GMAIL.value,
                weburl=f"https://mail.google.com/mail?authuser={USER_EMAIL_PLACEHOLDER}#all/{message_id}",
                inherit_permissions=True,
                preview_renderable=False,
                subject=subject,
                from_email=from_email,
                to_emails=to_emails,
                cc_emails=cc_emails,
                bcc_emails=bcc_emails,
                internet_message_id=internet_message_id,
            )

            # The mailbox record group holds the owner's grant. A message inherits
            # from its label, which inherits from that mailbox.
            permissions: list[Permission] = []

            self.logger.debug(
                f"Processed message {message_id} in thread {thread_id}: "
                f"{subject[:50]}..."
            )

            return RecordUpdate(
                record=mail_record,
                is_new=is_new,
                is_updated=is_updated,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,  # Gmail messages are immutable
                permissions_changed=bool(permissions),
                new_permissions=permissions,
                external_record_id=message_id,
            )

        except Exception as e:
            log_skipped_part(
                self.logger, e, f"Error processing Gmail message {message.get('id', 'unknown')}: {e}"
            )
            return None

    def _scoped_drive_attachment_id(
        self, drive_file_id: str, mailbox_email: str | None, google_user_id: str | None = None
    ) -> str | None:
        user_id = google_user_id or (getattr(self, "_google_user_id_by_email", {}) or {}).get(
            (mailbox_email or "").lower()
        )
        if not user_id or not drive_file_id:
            self.logger.warning("Skipping Drive attachment %s: no Google user id for its mailbox", drive_file_id)
            return None
        return drive_attachment_record_id(user_id, drive_file_id)

    def _extract_attachment_infos(
        self,
        message: Dict,
        mailbox_email: str | None = None,
        google_user_id: str | None = None,
        keep_drive_record_id: str | None = None,
    ) -> List[Dict]:
        """Extract attachment info from Gmail message payload.

        Args:
            message: Message data from Gmail API

        Returns:
            List of attachment info dictionaries with stable IDs
        """
        attachment_infos = []
        payload = message.get('payload', {})
        parts = payload.get('parts', [])
        message_id = message.get('id')
        logger = self.logger  # Capture logger for nested functions

        def extract_drive_file_ids_from_content(body_data: str) -> List[str]:
            """Extract Drive file IDs from base64-encoded body content.

            Matches the pattern used in gmail_user_service.py get_file_ids method.
            """
            if not body_data:
                return []
            try:
                decoded_data = decode_body_data(body_data).decode('UTF-8')

                # Match Drive file URLs: https://drive.google.com/file/d/{file_id}/view?usp=drive_web
                # This matches the exact pattern used in gmail_user_service.py
                file_ids = re.findall(
                    r'https://drive\.google\.com/file/d/([^/]+)/view\?usp=drive_web',
                    decoded_data
                )

                return file_ids
            except Exception as e:
                logger.warning(f"Failed to decode content for Drive file extraction: {str(e)}")
                return []

        def process_part_for_drive_files(part: Dict) -> List[str]:
            """Recursively process parts to extract Drive file IDs from body content.

            Matches the pattern used in gmail_user_service.py get_file_ids method.
            """
            if not isinstance(part, dict):
                return []

            file_ids = []

            # Check for body data
            body = part.get("body", {})
            if isinstance(body, dict) and body.get("data"):
                mime_type = part.get("mimeType", "")
                if "text/html" in mime_type or "text/plain" in mime_type:
                    file_ids.extend(extract_drive_file_ids_from_content(body["data"]))

            # Recursively process nested parts
            parts = part.get("parts", [])
            if isinstance(parts, list):
                for nested_part in parts:
                    file_ids.extend(process_part_for_drive_files(nested_part))

            return file_ids

        def extract_attachments(parts_list) -> List[Dict]:
            """Recursively extract attachments from message parts."""
            attachments = []
            seen_drive_file_ids = set()  # Track to avoid duplicates

            for part in parts_list:
                if not isinstance(part, dict):
                    continue
                body = part.get('body', {})
                part_id = part.get('partId', 'unknown')
                mime_type = part.get('mimeType', '')

                # Check if this part is a regular attachment (has filename)
                if part.get('filename'):
                    attachment_id = body.get('attachmentId')
                    drive_file_id = body.get('driveFileId')  # For attachments >25MB

                    # Handle Drive attachments (>25MB) with driveFileId in body
                    if drive_file_id:
                        seen_drive_file_ids.add(drive_file_id)
                        stable_drive_id = (
                            keep_drive_record_id
                            if keep_drive_record_id and drive_file_id == keep_drive_record_id
                            else self._scoped_drive_attachment_id(drive_file_id, mailbox_email, google_user_id)
                        )
                        if not stable_drive_id:
                            continue
                        attachments.append({
                            'attachmentId': None,  # Not available for Drive files
                            'driveFileId': drive_file_id,  # Use Drive file ID
                            'stableAttachmentId': stable_drive_id,
                            'partId': part_id,
                            'filename': part.get('filename'),
                            'mimeType': mime_type,
                            'size': body.get('size', 0),
                            'isDriveFile': True
                        })
                    # Handle regular attachments (≤25MB)
                    elif attachment_id:
                        # Construct stable ID using message_id + partId
                        stable_attachment_id = f"{message_id}~{part_id}"

                        attachments.append({
                            'attachmentId': attachment_id,  # Volatile - for downloading
                            'driveFileId': None,  # Not a Drive file
                            'stableAttachmentId': stable_attachment_id,  # Stable - for record ID
                            'partId': part_id,
                            'filename': part.get('filename'),
                            'mimeType': mime_type,
                            'size': body.get('size', 0),
                            'isDriveFile': False
                        })

                # Recursively check nested parts
                if part.get('parts'):
                    attachments.extend(extract_attachments(part.get('parts')))

            return attachments

        # First, extract regular attachments (with filename) and Drive attachments with driveFileId in body
        attachment_infos = extract_attachments(parts)
        seen_drive_file_ids = {att.get('driveFileId') for att in attachment_infos if att.get('driveFileId')}

        # Then, extract Drive file IDs from message body content (matching gmail_user_service.py pattern)
        # Start processing from the payload (matching gmail_user_service.py get_file_ids)
        if isinstance(payload, dict):

            all_drive_file_ids = process_part_for_drive_files(payload)
            # Remove duplicates while preserving order (matching gmail_user_service.py)
            unique_drive_file_ids = list(dict.fromkeys(all_drive_file_ids))

            for drive_file_id in unique_drive_file_ids:
                if drive_file_id and drive_file_id not in seen_drive_file_ids:
                    seen_drive_file_ids.add(drive_file_id)
                    stable_drive_id = (
                        keep_drive_record_id
                        if keep_drive_record_id and drive_file_id == keep_drive_record_id
                        else self._scoped_drive_attachment_id(drive_file_id, mailbox_email, google_user_id)
                    )
                    if not stable_drive_id:
                        continue
                    attachment_infos.append({
                        'attachmentId': None,  # Not available for Drive files
                        'driveFileId': drive_file_id,  # Use Drive file ID
                        'stableAttachmentId': stable_drive_id,
                        'partId': 'unknown',  # Not associated with a specific part
                        'filename': None,  # Filename not available from link, will be fetched from Drive API
                        'mimeType': 'application/vnd.google-apps.file',  # Default for Drive files
                        'size': 0,  # Size not available from link, will be fetched from Drive API
                        'isDriveFile': True
                    })

        return attachment_infos

    async def _process_gmail_message_generator(
        self,
        messages: List[Dict],
        user_email: str,
        thread_id: str,
        *,
        mailbox_owner: str | None = None,
    ) -> AsyncGenerator[Optional[RecordUpdate], None]:
        """
        Process Gmail messages and yield RecordUpdate objects.
        Generator for non-blocking processing of large datasets.

        Args:
            messages: List of Gmail message dictionaries
            user_email: Email of the user who owns the messages
            thread_id: Thread ID these messages belong to
        """
        for message in messages:
            try:
                message_update = await self._process_gmail_message(
                    user_email,
                    message,
                    thread_id,
                    mailbox_owner=mailbox_owner,
                )

                if message_update:
                    if message_update.record and not self.indexing_filters.is_enabled(IndexingFilterKey.MAILS, default=True):
                        message_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

                    yield message_update

                # Allow other tasks to run
                await asyncio.sleep(0)

            except Exception as e:
                log_skipped_part(self.logger, e, f"Error processing message in generator: {e}")
                continue

    async def _process_gmail_attachment(
        self,
        user_email: str,
        message_id: str,
        attachment_info: Dict,
        parent_mail_permissions: List[Permission],
        external_record_group_id: str,
        read_again: list[str] | None = None,
    ) -> Optional[RecordUpdate]:
        """
        Process a single Gmail attachment and create a FileRecord.

        Args:
            user_email: Email of the user who owns the message
            message_id: ID of the parent message
            attachment_info: Attachment metadata dict with attachmentId, driveFileId, filename, mimeType, size
            parent_mail_permissions: Permissions from parent mail (attachments inherit these)
            external_record_group_id: Mailbox group key from parent message labelIds (matches MailRecord)
            read_again: Gets the Drive file id when Google did not answer for a linked file just now
                (`keep_placeholder`): the message is to be read again on a later sync

        Returns:
            RecordUpdate object or None
        """
        try:

            attachment_id = attachment_info.get('attachmentId')
            drive_file_id = attachment_info.get('driveFileId')
            filename = attachment_info.get('filename') or 'unnamed_attachment'  # Handle None case
            mime_type = attachment_info.get('mimeType', 'application/octet-stream')
            size = attachment_info.get('size', 0)
            stable_attachment_id = attachment_info.get('stableAttachmentId')
            is_drive_file = attachment_info.get('isDriveFile', False)

            # Must have either attachmentId (regular) or driveFileId (Drive)
            if not stable_attachment_id:
                return None

            if not is_drive_file and not attachment_id:
                return None

            # For Drive files, always fetch metadata from Drive API
            drive_file_unopenable = False
            drive_lookup_error: Exception | None = None
            if is_drive_file and drive_file_id:
                try:
                    # Create Drive client for the user (same pattern as _create_user_gmail_datasource)
                    user_drive_client = await GoogleClient.build_from_services(
                        service_name="drive",
                        logger=self.logger,
                        config_service=self.config_service,
                        is_individual=False,  # Workspace connector
                        version="v3",
                        user_email=user_email,  # Use this user's credentials
                        connector_instance_id=self.connector_id,
                        api_base_url=gmail_api_base_url(),
                        delegated_scopes=GMAIL_WORKSPACE_DELEGATED_SCOPES["drive"],
                    )


                    drive_service = user_drive_client.get_client()

                    # Fetch file metadata. get_media()/execute() is a synchronous HTTP
                    # call, so run it off the event loop to avoid blocking other work.
                    metadata_request = drive_service.files().get(
                        fileId=drive_file_id,
                        fields="id,name,mimeType,size",
                        supportsAllDrives=True,
                    )
                    drive_data_source = GoogleDriveDataSource(
                        drive_service,
                        executor=self._gmail_executor,
                    )
                    file_metadata = await drive_data_source.execute(
                        functools.partial(metadata_request.execute, num_retries=GOOGLE_HTTP_NUM_RETRIES)
                    )

                    if file_metadata:
                        filename = file_metadata.get("name", "unnamed_attachment")
                        mime_type = file_metadata.get("mimeType", "application/octet-stream")
                        size = int(file_metadata.get("size", 0))
                        self.logger.debug(
                            f"✅ Fetched Drive file metadata for {drive_file_id}: {filename} ({size} bytes, {mime_type})"
                        )
                except Exception as e:
                    if is_missing_scope_error(e) or classify_access_problem(
                        e, personal=False, impersonating_admin=False
                    ) is AccessProblem.DELEGATION:
                        # A record here could never be downloaded, so it would only
                        # sit in the index as a failed file. A delegation grant without the
                        # Drive scope fails here while minting the token (unauthorized_client),
                        # not on the call: this client asks for the Drive scope alone, and the
                        # mailbox it was built for has just been read with the Gmail scope.
                        self.logger.log(
                            self._sync_health.drive_skip_level(),
                            f"Skipping the Google Drive file {drive_file_id} linked from message "
                            f"{message_id}: this Gmail connection is allowed to read mail but "
                            "not Google Drive, so the file can't be opened. The email itself "
                            f"is still indexed. ({http_error_summary(e)})"
                        )
                        drive_file_unopenable = True
                    elif sharing_refused(e):
                        # A 404, or a 403 whose every reason is a permission refusal of this file: the
                        # mailbox owner cannot open it, so it could never be downloaded or indexed. Any
                        # other refusal (a quota, domainPolicy, no reason) keeps the record below.
                        self.logger.debug(
                            f"Skipping the Google Drive file {drive_file_id} linked from message "
                            f"{message_id}: the mailbox owner cannot open it. The email itself is "
                            f"still indexed. ({http_error_summary(e)})"
                        )
                        drive_file_unopenable = True
                    else:
                        drive_lookup_error = e

            older: list[Record] = []
            if is_drive_file and drive_file_id and stable_attachment_id != drive_file_id:
                if drive_lookup_error is None:
                    # Before a skip too: a record under an older id keeps the content and access it had
                    # when the file could still be opened.
                    await self._delete_stale_drive_attachment(drive_file_id, user_email, stable_attachment_id)
                else:
                    # A failed read keeps it: it moves to the scoped id on a read that describes the file.
                    older = await self._stale_drive_attachments(drive_file_id, user_email, stable_attachment_id)
            if drive_file_unopenable:
                return None

            # Check for existing record
            existing_record = await self._get_existing_record(stable_attachment_id)
            if drive_lookup_error is not None:
                stored = [r for r in (existing_record, *older) if r is not None]
                if not keep_placeholder(
                    self.logger, drive_file_id, message_id, drive_lookup_error, stored[0] if stored else None,
                    read_again, scoped_missing=existing_record is None,
                ):
                    if stored:
                        # Not written, so a full sync in progress would unlink them afterwards.
                        self.data_entities_processor.note_kept_records(self.connector_id, [r.id for r in stored])
                    return None
            is_new = existing_record is None
            is_updated = False
            metadata_changed = False
            content_changed = False  # Gmail attachments are immutable

            # Extract file extension from filename
            extension = None
            if filename and '.' in filename:
                extension = filename.rsplit('.', 1)[-1].lower()

            record_id = existing_record.id if existing_record else str(uuid.uuid4())

            # Create FileRecord
            # Drive files use gdrive:{googleUserId}:{fileId}. Regular attachments use messageId~partId.
            file_record = FileRecord(
                id=record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=filename,
                record_type=RecordType.FILE,
                record_group_type=RecordGroupType.MAILBOX,
                external_record_id=stable_attachment_id,  # driveFileId for Drive files, stable ID for regular
                external_record_group_id=external_record_group_id,
                parent_external_record_id=message_id,
                parent_record_type=RecordType.MAIL,
                version=0 if is_new else existing_record.version + 1,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                created_at=get_epoch_timestamp_in_ms(),
                updated_at=get_epoch_timestamp_in_ms(),
                source_created_at=get_epoch_timestamp_in_ms(),
                source_updated_at=get_epoch_timestamp_in_ms(),
                mime_type=mime_type,
                weburl=f"https://mail.google.com/mail?authuser={USER_EMAIL_PLACEHOLDER}#all/{message_id}",
                inherit_permissions=True,
                size_in_bytes=size,
                extension=extension,
                is_file=True,
                is_dependent_node=True,
                access_rule=AccessRule.PARENT_AND_GRANT if is_drive_file else AccessRule.OPEN,
            )

            # Check indexing filter for attachments
            if not self.indexing_filters.is_enabled(IndexingFilterKey.ATTACHMENTS, default=True):
                file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            # An attachment inherits from its message. The copied grant is not written.
            del parent_mail_permissions
            # A Drive file is not part of the mail: a mailbox's delegates may "manage your email only"
            # (https://support.google.com/mail/answer/138350), and Drive shares the file by its own list. So reading
            # the mail is not enough (the access rule above): it takes this grant too, which only the owner gets.
            # shortcut: a delegate who may open the file in Drive does not read it here either.
            scoped = parse_drive_attachment_record_id(stable_attachment_id)
            attachment_permissions: list[Permission] = (
                [self._create_owner_permission(user_email, scoped[0] if scoped else None)] if is_drive_file else [])

            attachment_identifier = drive_file_id if is_drive_file else attachment_id
            self.logger.debug(
                f"Processed attachment {attachment_identifier} ({'Drive' if is_drive_file else 'Gmail'}): "
                f"{filename} ({size} bytes)"
            )

            return RecordUpdate(
                record=file_record,
                is_new=is_new,
                is_updated=is_updated,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,  # Gmail attachments are immutable
                permissions_changed=bool(attachment_permissions),
                new_permissions=attachment_permissions,
                external_record_id=stable_attachment_id,
            )

        except Exception as e:
            attachment_identifier = attachment_info.get('driveFileId') or attachment_info.get('attachmentId', 'unknown')
            log_skipped_part(self.logger, e, f"Error processing Gmail attachment {attachment_identifier}: {e}")
            return None

    async def _process_gmail_attachment_generator(
        self,
        user_email: str,
        message_id: str,
        attachment_infos: List[Dict],
        parent_mail_permissions: List[Permission],
        external_record_group_id: str,
        read_again: list[str] | None = None,
    ) -> AsyncGenerator[Optional[RecordUpdate], None]:
        """
        Process Gmail attachments and yield RecordUpdate objects.
        Generator for non-blocking processing of large datasets.

        Args:
            user_email: Email of the user who owns the message
            message_id: ID of the parent message
            attachment_infos: List of attachment metadata dictionaries
            parent_mail_permissions: Permissions from parent mail (attachments inherit these)
            external_record_group_id: Mailbox group key from parent message labelIds
        """
        for attach_info in attachment_infos:
            try:
                attach_update = await self._process_gmail_attachment(
                    user_email,
                    message_id,
                    attach_info,
                    parent_mail_permissions,
                    external_record_group_id,
                    read_again,
                )

                if attach_update:
                    if attach_update.record and not self.indexing_filters.is_enabled(IndexingFilterKey.ATTACHMENTS, default=True):
                        attach_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

                    yield attach_update

                # Allow other tasks to run
                await asyncio.sleep(0)

            except Exception as e:
                log_skipped_part(self.logger, e, f"Error processing attachment in generator: {e}")
                continue

    async def _run_sync_with_yield(self, user_email: str, source_user_id: str | None = None) -> None:
        """Syncs one user's mailbox: a full read, or the changes since the last sync (`GmailMailboxSync`)."""
        self.logger.debug(f"Starting sync for user {user_email}")
        user_gmail_datasource = await self._create_user_gmail_client(user_email)

        async def datasource() -> GoogleGmailDataSource:
            return user_gmail_datasource

        received = self.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
        window = MailboxWindow(
            q=build_gmail_received_date_threads_query(received),
            start_ms=received.get_datetime_start() if received else None,
            end_ms=received.get_datetime_end() if received else None,
        )

        async def build_records(message: Dict, thread_id: str) -> list[tuple[Record, list[Permission]]]:
            return await self._records_for_message(user_email, message, thread_id)

        owner = await self._mailbox_owner(user_email)
        mailbox = GmailMailboxSync(
            mailbox=owner,
            api=GmailMailboxApi(datasource, user_email, GmailCallPolicy(self.logger)),
            build_records=build_records,
            processor=self.data_entities_processor,
            connector_id=self.connector_id,
            sync_point=self.gmail_delta_sync_point,
            sync_point_key=generate_record_sync_point_key(RecordType.MAIL.value, "user", owner),
            health=self._sync_health,
            logger=self.logger,
            window=window,
            batch_size=self.batch_size,
            write_lock=self._mailbox_write_lock,
        )
        await mailbox.run()
        self.logger.info(f"Finished sync for user {source_user_id}: {mailbox.stats}")

    async def _records_for_message(
        self, user_email: str, message: Dict, thread_id: str
    ) -> list[tuple[Record, list[Permission]]]:
        """A message's record followed by its attachments' records, with the indexing filters applied."""
        out: list[tuple[Record, list[Permission]]] = []
        read_again: list[str] = []
        try:
            owner = await self._mailbox_owner(user_email)
        except Exception as e:
            # Read here, not per message: the message path logs a failure and builds nothing, which the mailbox sync
            # would take for a message with no records and move past. Incomplete, the thread is read again next sync.
            self.logger.warning("Could not read the account state of a mailbox; thread %s is read again: %s",
                                thread_id, error_text(e))
            raise RecordsIncomplete([]) from e
        async for mail_update in self._process_gmail_message_generator(
            [message], user_email, thread_id, mailbox_owner=owner,
        ):
            if not mail_update or not mail_update.record:
                continue
            mail_record = mail_update.record
            out.append((mail_record, mail_update.new_permissions or []))
            attachment_infos = self._extract_attachment_infos(message, user_email)
            out.extend([
                (attach_update.record, attach_update.new_permissions or [])
                async for attach_update in self._process_gmail_attachment_generator(
                    user_email,
                    mail_record.external_record_id,
                    attachment_infos,
                    mail_update.new_permissions or [],
                    mail_record.external_record_group_id,
                    read_again,
                )
                if attach_update and attach_update.record
            ])
        if read_again:
            raise RecordsIncomplete(out)
        return out

    async def _process_users_in_batches(self, users: List[AppUser]) -> None:
        """Syncs the mailboxes of people who have a PipesHub account and whose Google account can sign in, a few
        at a time. A mailbox that fails is recorded (`_sync_health`) and the others go on."""
        all_active_users = await self.data_entities_processor.get_all_active_users()
        active_user_emails = {active_user.email.lower() for active_user in all_active_users}

        active_users = self._mailboxes_to_read(users, active_user_emails)
        self.logger.info(f"Found {len(active_users)} active users out of {len(users)} total users")
        if not active_users:
            self.logger.warning("No active users to process")
            return

        self._google_user_id_by_email = {
            user.email.lower(): user.source_user_id
            for user in active_users
            if user.email and user.source_user_id
        }
        async def sync_mailbox(user: AppUser) -> None:
            with log_fields(source_user_id=user.source_user_id):
                await self._run_sync_with_yield(user.email, user.source_user_id)

        self.progress.set_units("mailbox", 0, len(active_users))
        for i in range(0, len(active_users), self.max_concurrent_batches):
            batch = active_users[i:i + self.max_concurrent_batches]
            self.logger.debug(f"Processing batch {i // self.max_concurrent_batches + 1} with {len(batch)} users")
            results = await asyncio.gather(
                *(sync_mailbox(user) for user in batch), return_exceptions=True
            )
            for user, result in zip(batch, results):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    failure = self._sync_health.record(user.email, result, "mailbox")
                    self.logger.warning(f"❌ Mailbox of user {user.source_user_id} not synced ({failure.value}): {error_text(result)}")
            self.progress.advance_units("mailbox", len(batch))
            await asyncio.sleep(1)  # Sleep between batches to prevent overwhelming the API

        self.logger.info("Completed processing all user batches")

    async def _create_user_gmail_client(self, user_email: str) -> GoogleGmailDataSource:
        """
        Create impersonated Gmail client for specific user.

        Args:
            user_email: Email of user to impersonate

        Returns:
            GoogleGmailDataSource for the user
        """
        try:
            user_gmail_client = await GoogleClient.build_from_services(
                service_name="gmail",
                logger=self.logger,
                config_service=self.config_service,
                is_individual=False,  # Workspace connector
                version="v1",
                user_email=user_email,  # Impersonate this user
                connector_instance_id=self.connector_id,
                api_base_url=gmail_api_base_url(),
                delegated_scopes=GMAIL_WORKSPACE_DELEGATED_SCOPES["gmail"],
            )

            user_gmail_data_source = GoogleGmailDataSource(
                user_gmail_client.get_client(),
                executor=self._gmail_executor,
                resilience=self.resilience,
            )

            return user_gmail_data_source

        except Exception as e:
            self.logger.debug(f"Error creating Gmail client for a user: {e}")
            raise

    async def _get_gmail_client_for_user(self, user_email: Optional[str] = None) -> GoogleGmailDataSource:
        """
        Get the appropriate Gmail data source. Impersonates user_email when given
        (raising if impersonation fails); otherwise uses the service account
        client. Mirrors the Drive connector's _get_drive_service_for_user.
        """
        if user_email:
            return await self._create_user_gmail_client(user_email)

        if not self.gmail_data_source:
            raise connector_not_ready(self.display_name)
        return self.gmail_data_source

    def _gmail_data_source_for_service(self, gmail_service: object) -> GoogleGmailDataSource:
        if (
            self.gmail_data_source
            and gmail_service is self.gmail_data_source.client
        ):
            return self.gmail_data_source
        return GoogleGmailDataSource(
            gmail_service,
            executor=self._gmail_executor,
            resilience=self.resilience,
        )

    async def _get_gmail_service_with_fallback(
        self,
        candidates: List[User],
        call: Callable[[object, Optional[str]], Awaitable[object]],
    ) -> Tuple[Optional[str], object]:
        """
        Try `call(gmail_service, email)` for each candidate (in order), impersonating
        that user's email. Moves on to the next candidate only when the failure is a
        domain-wide-delegation authorization error ('unauthorized_client') — any other
        failure is raised immediately since trying another user wouldn't help.

        Falls back to the service account once every candidate has failed with a
        delegation error. Returns (resolved_email, call_result) — resolved_email is
        None when it fell back to the service account.
        """
        for user in candidates:
            email = user.email
            if not email:
                continue
            gmail_data_source = await self._get_gmail_client_for_user(email)
            try:
                result = await call(gmail_data_source.client, email)
                return email, result
            except Exception as e:
                if not is_delegation_error(e):
                    raise
                self.logger.warning(
                    "Domain-wide delegation not authorized for this user; trying next impersonation candidate",
                    extra={"target_user_id": user.user_id},
                )
                continue

        if candidates:
            self.logger.warning(
                f"All {len(candidates)} impersonation candidate(s) failed delegation for record; falling back to service account"
            )
        gmail_data_source = await self._get_gmail_client_for_user(None)
        result = await call(gmail_data_source.client, None)
        return None, result

    def _parse_gmail_headers(self, headers: List[Dict]) -> Dict[str, str]:
        """
        Parse Gmail message headers into a dictionary.

        Args:
            headers: List of header dictionaries from Gmail API

        Returns:
            Dictionary mapping header names to values
        """
        parsed_headers = {}

        for header in headers:
            name = header.get('name', '').lower()
            value = header.get('value', '')

            if name in ['subject', 'from', 'to', 'cc', 'bcc', 'message-id', 'date']:
                parsed_headers[name] = value

        return parsed_headers

    def _create_owner_permission(self, user_email: str, source_user_id: str | None = None) -> Permission:
        """
        Create owner permission for the user.

        Args:
            user_email: Email of the user
            source_user_id: The account's Directory id, so the holder of a re-used address gets its grant

        Returns:
            Permission object with OWNER type
        """
        return Permission(
            email=user_email,
            external_id=source_user_id,
            type=PermissionType.OWNER,
            entity_type=EntityType.USER
        )

    def _parse_email_list(self, email_string: str) -> List[str]:
        """
        Parse comma-separated email string into list of emails.

        Args:
            email_string: Comma-separated email addresses

        Returns:
            List of email addresses
        """
        # Not a plain comma split: a quoted display name holds commas ("Doe, John" <j@x.com>).
        return split_address_header(email_string)

    def _extract_email_from_header(self, email_header: str) -> str:
        """
        Extract email address from email header field.
        Handles formats like "Name <email@example.com>" or just "email@example.com".

        Args:
            email_header: Email header value (may contain name and email)

        Returns:
            Extracted email address
        """
        if not email_header:
            return ""

        email_header = email_header.strip()

        # Check if email is in format "Name <email@example.com>"
        if "<" in email_header and ">" in email_header:
            start = email_header.find("<") + 1
            end = email_header.find(">")
            if start > 0 and end > start:
                return email_header[start:end].strip()

        # Otherwise, return the whole string (assuming it's just an email)
        return email_header

    async def _register_authenticated_identity(self) -> None:
        """Record which source account this connector is authenticated as, so a creator whose
        PipesHub email differs still resolves that account's permissions for this connector.
        The service account acts as the configured admin, so that admin is the account."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(self._user_listing)
        admin_email = (((self.config or {}).get("credentials") or {}).get("auth") or {}).get("adminEmail")
        if not self.admin_data_source or not admin_email:
            return
        email, source_user_id = None, None
        try:
            admin = await self.admin_data_source.users_get(userKey=admin_email)
            email, source_user_id = admin.get("primaryEmail"), admin.get("id")
        except Exception as e:
            self.logger.debug("Could not read the Google Workspace admin %s: %s", admin_email, e)
            return
        await self.register_authenticated_source_user(email, source_user_id, listing=self._user_listing)

    async def run_sync(self) -> None:
        """
        Main entry point for the Google Gmail workspace connector.
        Implements workspace sync workflow: users → groups → record groups → process batches.
        A run that could not read part of the Workspace raises at the end, so it is not recorded as a success
        and a full sync removes nothing.
        """
        self._sync_health = GmailSyncHealth()
        try:
            # Needs nothing below, so a run that fails early still removes a link it should not keep.
            await self.drop_authenticator_link_if_listed()

            self.logger.info("Starting Google Gmail workspace connector sync")

            # Load sync and indexing filters
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "gmail", self.connector_id, self.logger
            )

            self.logger.info("Syncing users...")
            async with self.removing_listed_authenticator_link_on_failure():
                await self._sync_users()
            await self._register_authenticated_identity()

            self.logger.info("Syncing user groups...")
            await self._sync_user_groups()

            self.logger.info("Syncing record groups...")
            await self._sync_record_groups(self.synced_users)

            self.logger.info("Processing user mailboxes in batches...")
            await self._process_users_in_batches(self.synced_users)
        except Exception as e:
            self._sync_health.record("workspace", e, "directory")
            await self._report_sync_problems()
            raise
        await self._report_sync_problems()
        self._sync_health.raise_if_incomplete()
        self.logger.info("Google Gmail workspace connector sync completed successfully")

    async def _report_sync_problems(self) -> None:
        if self._sync_health.problems:
            self.last_sync_summary = self._sync_health.summary()
        await GmailNotices(self.notify, self._notification_title, workspace=True).report(self._sync_health)

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        return self._sync_health.coverage()

    async def _sync_users(self) -> None:
        """Sync all users from Google Workspace Admin API."""
        # The directory lists suspended and archived users too.
        listing = self._user_listing = SourceUserListing(includes_inactive=True)
        try:
            if not self.admin_data_source:
                self.logger.debug("Admin data source not initialized. Call init() first.")
                raise ValueError("Admin data source not initialized")

            self.logger.info("Fetching all users from Google Workspace Admin API...")
            all_users: List[AppUser] = []
            page_token: Optional[str] = None
            pages_read = 0
            admin_address = (
                (((self.config or {}).get("credentials") or {}).get("auth") or {}).get("adminEmail") or ""
            ).strip().lower()

            while True:
                try:
                    # Fetch users with pagination
                    result = await self.admin_data_source.users_list(
                        customer="my_customer",
                        projection="full",
                        orderBy="email",
                        pageToken=page_token,
                        maxResults=500  # Maximum allowed by Google Admin API
                    )

                    users_data = result.get("users", [])
                    if not users_data:
                        # An empty page after users may be a cut listing, with or without a token.
                        if result.get("nextPageToken") or pages_read:
                            listing.cut("an empty user page before the end of the listing")
                        break
                    pages_read += 1

                    # Transform Google user dictionaries to AppUser objects
                    for user in users_data:
                        try:
                            # Get email
                            email = user.get("primaryEmail") or user.get("email", "")
                            if not email:
                                self.logger.warning(f"Skipping user without email: {user.get('id')}")
                                listing.add_row(None, user.get("id"))
                                continue
                            listing.add_row(email, user.get("id"))
                            raw_aliases = [*(user.get("aliases") or []), *(user.get("nonEditableAliases") or [])]
                            row_addresses = {a.strip().lower() for a in raw_aliases if isinstance(a, str) and a.strip()}
                            if any(not (isinstance(a, str) and a.strip()) for a in raw_aliases):
                                # An alias it could not read may be the authenticator's address; the user stays.
                                listing.row_failed("a user alias that is not an address")
                            # An alias of the source account itself means the creator is that account's owner.
                            if admin_address not in {email.strip().lower(), *row_addresses}:
                                for alias in row_addresses:
                                    listing.add_row(alias, user.get("id"))

                            # Get full name
                            name_info = user.get("name", {})
                            full_name = name_info.get("fullName", "")
                            if not full_name:
                                given_name = name_info.get("givenName", "")
                                family_name = name_info.get("familyName", "")
                                full_name = f"{given_name} {family_name}".strip()
                            if not full_name:
                                full_name = email  # Fallback to email if no name available

                            # Get title from organizations
                            title = None
                            organizations = user.get("organizations", [])
                            if organizations and len(organizations) > 0:
                                title = organizations[0].get("title")

                            # Suspended and archived accounts cannot sign in to Gmail.
                            is_active = not user.get("suspended", False) and not user.get("archived", False)

                            # Convert creation time to epoch milliseconds
                            source_created_at = None
                            creation_time = user.get("creationTime")
                            if creation_time:
                                try:
                                    source_created_at = parse_timestamp(creation_time)
                                except Exception as e:
                                    self.logger.warning(f"Failed to parse creation time for user {user.get('id')}: {e}")

                            app_user = AppUser(
                                app_name=self.connector_name,
                                connector_id=self.connector_id,
                                source_user_id=user.get("id", ""),
                                email=email,
                                full_name=full_name,
                                is_active=is_active,
                                title=title,
                                source_created_at=source_created_at
                            )
                            all_users.append(app_user)

                        except Exception as e:
                            log_skipped_part(self.logger, e, f"Error processing user {user.get('id', 'unknown')}: {e}")
                            # The creator's own row may be the one lost, which would make them look unlisted.
                            listing.row_failed(str(e))
                            continue

                    # Check for next page
                    page_token = result.get("nextPageToken")
                    if not page_token:
                        break

                    self.logger.debug(f"Fetched {len(users_data)} users (total so far: {len(all_users)})")

                except Exception as e:
                    self.logger.debug(f"Error fetching users page: {e}", exc_info=True)
                    raise

            if not listing.is_cut:
                partial = await partial_directory_reason(self.admin_data_source, admin_address, self.logger)
                if partial:
                    listing.cut(partial)
                else:
                    listing.finish()

            if not all_users:
                self.logger.warning("No users found in Google Workspace")
                self.synced_users = []
                self.synced_user_emails = set()
                return

            # Process all users through the data entities processor
            self.logger.info(f"Processing {len(all_users)} users...")
            await self.data_entities_processor.on_new_app_users(all_users)
            # The listing is done, cut or not: an address it handed to a new account is judged now, as the first grant
            # write would judge it, so the mailbox keys read next name the new account and its grant never reaches the
            # earlier one's. Skipped for a cut listing, the grant write would judge it after the keys were read.
            await self.source_accounts.settle()

            # Store users for use in batch processing
            self.synced_users = all_users
            self.synced_user_emails = {user.email.lower() for user in all_users if user.email}

            self.logger.info(f"✅ Successfully synced {len(all_users)} users")

        except Exception as e:
            self.logger.debug(f"❌ Error syncing users: {e}", exc_info=True)
            raise

    async def _mailbox_record_group_id(self, user_email: str) -> str:
        return f"mailbox:{await self._mailbox_owner(user_email)}"

    @staticmethod
    def _owner_email_from_group(external_group_id: str | None) -> str | None:
        """The mailbox owner encoded in a label or mailbox record-group id."""
        group_id = external_group_id or ""
        if group_id.startswith("mailbox:"):
            owner = group_id.removeprefix("mailbox:")
        else:
            owner, sep, label = group_id.rpartition(":")
            if not (sep and label in {"INBOX", "SENT", "OTHERS"} and "@" in owner):
                return None
        # A domain has no "#": one after the last "@" starts the account id of a re-used address (_mailbox_owner).
        local, at, domain = owner.rpartition("@")
        return f"{local}{at}{domain.partition('#')[0]}" or None

    def _mailbox_selected(self, email: str) -> bool:
        """Whether the Mailboxes filter keeps this mailbox (no filter: every mailbox)."""
        mailboxes = self.sync_filters.get(SyncFilterKey.USERS)
        if not mailboxes or mailboxes.is_empty():
            return True
        selected = {e.lower() for e in mailboxes.get_value()}
        return (email.lower() in selected) != (mailboxes.get_operator() == MultiselectOperator.NOT_IN)

    def _mailboxes_to_read(self, users: list[AppUser], readers: set[str]) -> list[AppUser]:
        """The accounts whose mailbox a run reads: selected, and its owner or a delegate is among ``readers`` (who uses
        PipesHub). A delegated group counts: its members are not looked up here. A suspended or archived account's owner
        cannot read that mailbox in Gmail, so it is not read here."""
        def has_reader(mailbox: str) -> bool:
            return mailbox in readers or any(
                p.entity_type == EntityType.GROUP or p.email in readers for p in self._delegates.get(mailbox, []))

        return [u for u in users if u.email and u.is_active is not False
                and has_reader(u.email.lower()) and self._mailbox_selected(u.email)]

    async def _mailbox_audiences(self, users: list[AppUser]) -> dict[str, list[Permission] | None]:
        """Each mailbox's grants: its owner and accepted delegates. None keeps the stored grants (the delegates could
        not be read; the run is then incomplete). [] for a mailbox nobody may read: its account is suspended or
        archived, or the Mailboxes filter leaves it out (a full sync then unlinks its mail).

        Where Google refuses the list, the owner is alone: it is asked for every account of the directory, also one
        without Gmail, and an admin who turns mail delegation off closes every mailbox to its delegates
        (https://support.google.com/a/answer/7223765; what the API answers then is not documented)."""
        active = {u.email.lower(): u.source_user_id for u in users if u.email and u.is_active is not False}
        audiences: dict[str, list[Permission] | None] = {}
        refused: list[str] = []
        semaphore = asyncio.Semaphore(10)

        async def read(user: AppUser) -> None:
            if user.is_active is False or not self._mailbox_selected(user.email):
                audiences[user.email] = []
                return
            async with semaphore:
                try:
                    delegates = await self._mailbox_delegates(user.email, active)
                    if delegates:
                        await self._keep_drive_files_to_owner(user)
                except Exception as e:
                    if not is_refusal(e):
                        self._sync_health.record(user.email, e, "mailbox delegates")
                        log_skipped_part(self.logger, e, "Could not read the delegates of a mailbox; it keeps its stored access")
                        audiences[user.email] = None
                        return
                    refused.append(http_error_summary(e))
                    delegates = []
            self._delegates[user.email.lower()] = delegates
            audiences[user.email] = [self._create_owner_permission(user.email, user.source_user_id), *delegates]

        await asyncio.gather(*(read(u) for u in users if u.email))
        if refused:
            self.logger.info(f"Google lists no delegates for {len(refused)} mailboxes, so only their owners read them "
                             f"({', '.join(sorted(set(refused)))})")
        return audiences

    async def _keep_drive_files_to_owner(self, user: AppUser) -> None:
        """Before a mailbox's delegates are let in: the Drive files its mail links to, stored before this connector read
        delegates, are open to whoever reads the mail. They get the access ``_process_gmail_attachment`` writes now.
        Once per mailbox, and again after a full sync, which then finds nothing left to change."""
        owner = await self._mailbox_owner(user.email)
        done_key = f"{_DRIVE_FILES_SYNC_POINT_KEY}{owner}"
        skips = self.data_entities_processor.skips_permission_writes
        if await skips(self.connector_id) or await self.user_sync_point.read_sync_point(done_key):
            return
        for label in ("INBOX", "SENT", "OTHERS"):
            after: str | None = None
            while page := await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, f"{owner}:{label}", 500, after
            ):
                after = page[-1].id
                for record in page:
                    # A file inside the mail is "<message>~<part>"; every other one is a Drive file.
                    if (record.record_type == RecordType.FILE and "~" not in record.external_record_id
                            and record.access_rule != AccessRule.PARENT_AND_GRANT):
                        record.access_rule = AccessRule.PARENT_AND_GRANT
                        await self.data_entities_processor.on_updated_record_permissions(
                            record, [self._create_owner_permission(user.email, user.source_user_id)], read_at_source=False)
        if not await skips(self.connector_id):      # it can begin part-way; then some file was not written
            await self.user_sync_point.update_sync_point(done_key, {"done": True})

    def _owner_first(self, record: Record, candidates: list[User]) -> list[User]:
        """Impersonation candidates with the mailbox owner first: the message is read from the owner's mailbox,
        which a delegate's own "me" does not reach (Gmail has no API to open a delegated mailbox as the delegate).
        The caller's access to the record is checked before this."""
        owner = self._owner_email_from_group(record.external_record_group_id)
        if not owner:
            return candidates
        return [User(email=owner)] + [c for c in candidates if (c.email or "").lower() != owner.lower()]

    async def _sync_record_groups(self, users: List[AppUser]) -> None:
        """One mailbox record group per user, with Inbox, Sent and Others under it.

        The owner and delegate grants sit on the mailbox. The three labels inherit them. Gmail
        labels are not separate audiences.
        """
        try:
            if not users:
                self.logger.warning("No users provided for record group sync")
                await self._revoke_departed_mailboxes(users)
                return

            self.logger.info(f"Syncing record groups (INBOX and SENT) for {len(users)} users...")
            total_record_groups_processed = 0
            await self._remember_mailboxes_ahead(users)
            self._delegates = {}
            audiences = await self._mailbox_audiences(users)

            for user in users:
                try:
                    if not user.email:
                        self.logger.warning(f"Skipping user without email: {user.source_user_id}")
                        continue

                    self.logger.debug(f"Creating record groups for user: {user.email}")
                    audience = audiences.get(user.email)
                    owner = await self._mailbox_owner(user.email)
                    mailbox_id = f"mailbox:{owner}"
                    mailbox = RecordGroup(
                        name=user.full_name or user.email,
                        org_id=self.data_entities_processor.org_id,
                        external_group_id=mailbox_id,
                        description=f"Mailbox for {user.email}",
                        connector_name=self.connector_name,
                        connector_id=self.connector_id,
                        group_type=RecordGroupType.MAILBOX,
                        permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                        inherit_permissions=False,
                        source_created_at=user.source_created_at,
                    )
                    # Delegates do not read the Drive files its mail links to, so search has to check each record.
                    # No audience: its stored grants stay, and may name delegates.
                    if audience is None or len(audience) > 1:
                        mailbox.permission_model = None
                    labels = [
                        RecordGroup(
                            name=f"{user.full_name} - {label_name}",
                            org_id=self.data_entities_processor.org_id,
                            external_group_id=f"{owner}:{label_name}",
                            parent_external_group_id=mailbox_id,
                            description=f"Gmail label: {label_name}",
                            connector_name=self.connector_name,
                            connector_id=self.connector_id,
                            group_type=RecordGroupType.MAILBOX,
                            inherit_permissions=True,
                            source_created_at=user.source_created_at,
                        )
                        for label_name in ["INBOX", "SENT", "OTHERS"]
                    ]

                    # A suspended or archived account cannot read its mail in Gmail: its grants are taken off the
                    # mailbox (the records stay, and the grants come back when the account is reinstated).
                    await self.data_entities_processor.on_new_record_groups(
                        [(mailbox, audience)]
                        + [(label, []) for label in labels]
                    )
                    total_record_groups_processed += 1 + len(labels)

                except Exception as e:
                    self._sync_health.record(user.email, e, "mailbox group")
                    log_skipped_part(
                        self.logger, e, f"Error processing record groups for user {user.source_user_id}: {e}"
                    )
                    continue

            await self._revoke_departed_mailboxes(users)
            self.logger.info(
                f"✅ Successfully synced {total_record_groups_processed} record groups "
                f"for {len(users)} users"
            )

        except Exception as e:
            self.logger.debug(f"❌ Error syncing record groups: {e}", exc_info=True)
            raise

    async def _revoke_departed_mailboxes(self, users: List[AppUser]) -> None:
        """People the directory no longer lists (deleted from the Workspace) lose their mailbox grant: Google
        deletes their mail. The records stay until a full sync removes what it did not see. Only mailboxes this connector
        listed before are acted on. A listing that may leave people out proves nobody gone: then an account goes only
        once Google does not find it."""
        current = {user.email.lower(): user.source_user_id or "" for user in users if user.email}
        if not current and not self._listing_may_leave_people_out():
            return
        if (remembered := await self._remembered_mailboxes()) is None:
            return
        known, looked_up_to, whole = remembered
        gone = known.keys() - current.keys()
        if self._listing_may_leave_people_out():
            gone, looked_up_to = await self._accounts_google_does_not_find({e: known[e] for e in gone if known[e]}, looked_up_to)
        kept = known.keys() - current.keys() - gone
        # The Mailboxes filter closes a mailbox whether or not this listing shows its owner.
        excluded = {email for email in kept if not self._mailbox_selected(email)}
        closing = gone | excluded
        stored: dict[str, str] | None = None
        if closing:
            try:        # by lower case: a group is stored under the address as Google wrote it
                stored = {group_id.lower(): group_id for group_id in await self._stored_mailbox_groups()}
            except Exception as e:      # the grants are taken off by the address alone, and again next run
                kept |= gone
                log_skipped_part(self.logger, e, f"Could not read which mailboxes are stored: {e}")
                self._sync_health.record("", e, "departed mailbox")
        for email in sorted(closing):
            self.logger.debug("Removing the grants of a mailbox whose owner is gone or that the filter leaves out")
            try:
                group_id = await self._mailbox_record_group_id(email)
                if stored is not None:
                    # Remembered before it is written, so a mailbox whose write failed is not stored: none is made here.
                    group_id = stored.get(group_id.lower())
                if group_id:
                    await self._grant_mailbox_to_nobody(email, group_id)
            except Exception as e:
                kept.add(email)         # still known, so the next run tries it again
                log_skipped_part(self.logger, e, f"Could not take the grant off a departed or left-out mailbox: {e}")
                self._sync_health.record(email, e, "departed mailbox")
        await self._save_remembered_mailboxes({**{email: known[email] for email in kept}, **current}, looked_up_to, whole=whole)
        await self._keep_mailboxes_left_out(kept - excluded)
        await self._remove_earlier_mailboxes(users)

    async def _remember_mailboxes_ahead(self, users: list[AppUser]) -> None:
        """Saved before the mailbox groups are written: a run that ends in between leaves no mailbox stored whose owner
        is not remembered. A failed write raises, before any group is written."""
        current = {user.email.lower(): user.source_user_id or "" for user in users if user.email}
        if (remembered := await self._remembered_mailboxes()) is None:
            return
        known, looked_up_to, whole = remembered
        await self._save_remembered_mailboxes({**known, **current}, looked_up_to, whole=whole)

    async def _remembered_mailboxes(self) -> tuple[dict[str, str], str, bool] | None:
        """Whose mailboxes were listed (address -> account id, "" when not known), up to which address the last look-up
        went, and whether nobody with a stored mailbox can be missing. None when somebody can and the listing may leave
        people out too: then nothing is saved."""
        stored = await self.user_sync_point.read_sync_point(_MAILBOXES_SYNC_POINT_KEY) or {}
        account_of = {email: account for account, _, email in (a.partition(" ") for a in stored.get("accounts") or [])}
        known = {email: account_of.get(email, "") for email in stored.get("emails") or []}
        if not (known and stored.get("keepOnFullSync")):
            # Not saved yet, lost, or saved by an earlier version, which may lack somebody: whoever has a mailbox stored
            # is looked for once, since what this run saves is taken for complete by the next ones.
            try:
                known = {**dict.fromkeys((await self._stored_mailbox_groups()).values(), ""), **known}
            except Exception as e:
                log_skipped_part(self.logger, e, f"Could not read whose mailboxes are stored: {e}")
                self._sync_health.record("", e, "mailbox left out of the listing")
                return None if self._listing_may_leave_people_out() else (known, stored.get("lookedUpTo") or "", False)
        return known, stored.get("lookedUpTo") or "", True

    async def _save_remembered_mailboxes(self, account_of: dict[str, str], looked_up_to: str, *, whole: bool) -> None:
        # Kept by a full sync's preparation, or a grant that could not be taken off would be forgotten there. Not marked
        # while somebody may be missing (``whole``): the next run then reads the stored mailboxes again.
        await self.user_sync_point.update_sync_point(_MAILBOXES_SYNC_POINT_KEY, {
            "keepOnFullSync": whole, "emails": sorted(account_of), "lookedUpTo": looked_up_to,
            "accounts": [f"{account} {email}" for email, account in sorted(account_of.items()) if account],
        })

    def _listing_may_leave_people_out(self) -> bool:
        listing = self._user_listing
        return listing is None or listing.is_cut or listing.lost_rows

    async def _stored_mailbox_groups(self) -> dict[str, str]:
        """Each stored mailbox and label group's id, with the lowercased address it belongs to. A failed read raises."""
        groups = await self.data_entities_processor.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value,
            {"connectorId": self.connector_id, "groupType": RecordGroupType.MAILBOX.value},
            ["externalGroupId"], raise_on_error=True,
        )
        ids = [group.get("externalGroupId") or "" for group in groups]
        return {group_id: owner.lower() for group_id in ids if (owner := self._owner_email_from_group(group_id))}

    async def _keep_mailboxes_left_out(self, left_out: set[str]) -> None:
        """A full sync unlinks what it did not see. The mailboxes, with their mail, of the people a listing may have
        left out were not read, not gone: they stay linked. Everything else is still
        unlinked, so a listing that always leaves people out holds up nobody else's."""
        processor = self.data_entities_processor
        if not (self._listing_may_leave_people_out() and processor.full_sync_running(self.connector_id)):
            return
        try:
            for group_id, owner in (await self._stored_mailbox_groups()).items():
                if owner not in left_out:
                    continue
                await processor.note_kept_record_group(self.connector_id, group_id)
                after: str | None = None
                while True:
                    page = await processor.get_records_in_record_group(
                        self.connector_id, group_id, limit=_KEPT_RECORDS_PAGE, after_key=after
                    )
                    processor.note_kept_records(self.connector_id, [record.id for record in page])
                    if len(page) < _KEPT_RECORDS_PAGE:
                        break
                    after = page[-1].id
        except Exception as e:      # recorded, so this full sync unlinks nothing
            log_skipped_part(self.logger, e, f"Could not keep the mailboxes the user listing may have left out: {e}")
            self._sync_health.record("", e, "mailbox left out of the listing")

    async def _accounts_google_does_not_find(self, accounts: dict[str, str], after: str) -> tuple[set[str], str]:
        """Which of ``accounts`` (address -> account id) Google does not find. Looked up by id: the address may belong to
        another account by now. An account that is found, refused or could not be read is not among them. At most
        ``_MAX_ACCOUNTS_LOOKED_UP`` a run, going on behind the address ``after``; also returns where the next run goes on."""
        turn = sorted(accounts, key=lambda email: (email <= after, email))[:_MAX_ACCOUNTS_LOOKED_UP]
        gone: set[str] = set()
        for email in turn:
            try:
                await self.admin_data_source.users_get(userKey=accounts[email])
            except Exception as e:
                failure = classify(e)
                if failure is GmailFailure.NOT_FOUND:
                    gone.add(email)
                else:
                    self.logger.debug("Could not look up a user the directory listing left out: %s", failure.value)
        return gone, turn[-1] if turn else after

    async def _grant_mailbox_to_nobody(self, email: str, external_group_id: str) -> None:
        await self.data_entities_processor.on_new_record_groups([(
            RecordGroup(
                name=email,
                org_id=self.data_entities_processor.org_id,
                external_group_id=external_group_id,
                description=f"Mailbox for {email}",
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.MAILBOX,
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                inherit_permissions=False,
            ),
            [],
        )])

    async def _remove_earlier_mailboxes(self, users: list[AppUser]) -> None:
        """Once an address passed to a new account, every earlier account's mailbox goes with its labels and mail:
        nobody can read them, and Google deletes a deleted user's "Gmail messages and attachments"
        (https://knowledge.workspace.google.com/admin/users/delete-or-remove-a-user-from-your-organization).
        The mailboxes are found in the graph, so lost or partial saved state leaves none behind. Only a re-used address
        removes anything, never the mailbox of the account holding it now, and one that could not be removed is found
        and tried again on the next run.

        The address's own mailbox also holds the present holder's mail when the address changed hands before mailboxes
        were keyed by account. It grants nobody at once, and goes once the holder's mailbox was read in full under its
        own key, which moves that mail with its records. A holder whose mailbox this run does not read moves nothing, so
        there it goes at once, as it does while grants are not written: taking its grants off would be skipped."""
        current: dict[str, str] = {}
        for user in users:
            if not user.email:
                continue
            try:
                key = await self._mailbox_record_group_id(user.email)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Could not read which account holds an address; its earlier mailboxes wait: {e}")
                self._sync_health.record(user.email, e, "earlier mailbox")
                continue
            if key != f"mailbox:{user.email}":
                current[user.email.lower()] = key
        if not current:
            return          # no address reads as re-used: nothing to look for
        stored = await self.data_entities_processor.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value,
            {"connectorId": self.connector_id, "groupType": RecordGroupType.MAILBOX.value},
            ["externalGroupId"], raise_on_error=True,
        )
        by_address: dict[str, set[str]] = {}
        for group in stored:
            external_id = group.get("externalGroupId") or ""
            if external_id.startswith("mailbox:") and (owner := self._owner_email_from_group(external_id)):
                by_address.setdefault(owner.lower(), set()).add(external_id)
        waiting: set[str] = set()       # addresses whose holder's mail may still have to move
        if any(f"mailbox:{address}" in {g.lower() for g in by_address.get(address, ())} for address in current) \
                and not await self.data_entities_processor.skips_permission_writes(self.connector_id):
            try:
                readers = {u.email.lower() for u in await self.data_entities_processor.get_all_active_users(raise_on_error=True)
                           if u.email}
                waiting = {u.email.lower() for u in self._mailboxes_to_read(users, readers)}
            except Exception as e:
                # Not known whose mailbox is read: each address's own mailbox grants nobody and none is removed unread.
                log_skipped_part(self.logger, e, f"Could not read who uses PipesHub; earlier mailboxes wait: {e}")
                self._sync_health.record("", e, "earlier mailbox")
                waiting = set(current)
        for address, holder_group in sorted(current.items()):
            try:
                await self._remove_earlier_mailboxes_of(address, holder_group, by_address.get(address, set()),
                                                        may_move=address in waiting)
            except Exception as e:
                # One address failing leaves the others, and everyone's mail after them, to go on.
                log_skipped_part(self.logger, e, f"Could not settle the earlier mailboxes of a re-used address: {e}")
                self._sync_health.record(address, e, "earlier mailbox")

    async def _remove_earlier_mailboxes_of(
        self, address: str, holder_group: str, group_ids: set[str], *, may_move: bool,
    ) -> None:
        """``may_move``: the holder's mail may still have to move out of the address's own mailbox."""
        for group_id in sorted(group_ids):
            if group_id.lower() == holder_group.lower():
                continue
            if (group_id.lower() == f"mailbox:{address}" and may_move
                    and not await self._mailbox_read_in_full(holder_group.removeprefix("mailbox:"))):
                await self._grant_mailbox_to_nobody(address, group_id)
                continue
            if await self.data_entities_processor.on_record_group_deleted(group_id, self.connector_id):
                self.logger.debug("Removed the mailbox of an earlier account of a re-used address")
            else:
                # The group was in the store a moment ago, so this is a failed delete, not one already done.
                self.logger.warning(
                    "Could not remove the mailbox of an earlier account of a re-used address; retrying next run"
                )
                self._sync_health.record(address, RuntimeError("the mailbox group was not removed"), "earlier mailbox")

    async def _mailbox_read_in_full(self, owner: str) -> bool:
        """Whether the mailbox keyed ``owner`` was read to its end with nothing left to read again (the state
        ``GmailMailboxSync`` keeps)."""
        state = await self.gmail_delta_sync_point.read_sync_point(
            generate_record_sync_point_key(RecordType.MAIL.value, "user", owner)) or {}
        return bool(state.get("historyId")) and not any(
            state.get(k) for k in ("fullSyncHistoryId", "fullSyncReconcile", "retryThreads", "retryMessages"))

    async def test_connection_and_access(self) -> bool:
        """Reads the admin's directory entry and mailbox. Raises ConnectorInitError with what to fix when Google
        refuses the setup (key, delegation, scopes, admin account, API turned off); returns False otherwise."""
        self.logger.info("Testing connection and access to Google Gmail workspace account")
        auth = ((self.config or {}).get("credentials") or {}).get("auth") or {}
        admin_email = auth.get("adminEmail")
        try:
            if not self.gmail_data_source or not self.admin_data_source or not self.gmail_client \
                    or not self.admin_client:
                self.logger.error("Gmail Workspace clients not initialized. Call init() first.")
                return False
            policy = GmailCallPolicy(self.logger, max_wait_s=15)
            await policy.run(lambda: self.admin_data_source.users_get(userKey=admin_email), "directory check")
            await policy.run(lambda: self.gmail_data_source.users_get_profile(userId=admin_email), "mailbox check")
            return True
        except Exception as e:
            self.logger.error(f"❌ Gmail Workspace connection test failed ({classify(e).value}): {error_text(e)}")
            self._raise_setup_problem(e, auth)
            if is_source_outage(e):
                raise
            return False

    def get_signed_url(self, record: Record) -> Optional[str]:
        """Get a signed URL for a specific record."""
        raise NotImplementedError("get_signed_url is not yet implemented for Google Gmail workspace")

    def _extract_body_from_payload(self, payload: dict) -> str:
        """
        Recursively search for body content in a nested Gmail payload.
        """
        mime_type = payload.get("mimeType")
        body_data = payload.get("body", {}).get("data", "")

        # Base Case: Found the content
        # You can prioritize 'text/html' by checking for it first in the parts loop
        if mime_type in ["text/html", "text/plain"] and body_data:
            return body_data

        # Recursive Step: Look into parts
        if "parts" in payload:
            parts = payload.get("parts", [])

            # Strategy: Try to find HTML first for better formatting
            for part in parts:
                if part.get("mimeType") == "text/html":
                    content = self._extract_body_from_payload(part)
                    if content:
                        return content

            # Fallback: Find anything else (like text/plain)
            for part in parts:
                content = self._extract_body_from_payload(part)
                if content:
                    return content

        return ""

    async def _stream_from_drive(
        self,
        drive_file_id: str,
        record: Record,
        file_name: str,
        mime_type: str,
        convertTo: Optional[str] = None,
        user_email: Optional[str] = None
    ) -> StreamingResponse:
        """
        Stream a file from Google Drive (used for Drive attachments and as fallback).

        Args:
            drive_file_id: Google Drive file ID
            record: Record object
            file_name: Name of the file
            mime_type: MIME type of the file
            convertTo: Optional format to convert to (e.g., "application/pdf")
            user_email: Email of the user who owns the file (for OAuth credentials)

        Returns:
            StreamingResponse with file content
        """
        try:
            # With no user_email the Gmail side has already fallen back to the admin's
            # mailbox (_get_gmail_service_with_fallback), so Drive acts as the admin too.
            # A service account acting as itself can't see anyone's Drive files.
            drive_client = await GoogleClient.build_from_services(
                service_name="drive",
                logger=self.logger,
                config_service=self.config_service,
                is_individual=False,
                version="v3",
                user_email=user_email,
                connector_instance_id=self.connector_id,
                api_base_url=gmail_api_base_url(),
                delegated_scopes=GMAIL_WORKSPACE_DELEGATED_SCOPES["drive"],
            )
            drive_service = drive_client.get_client()
            self.logger.debug(
                f"Using delegated Drive access as {'the mailbox user' if user_email else 'the admin'} for {drive_file_id}"
            )

            drive_data_source = GoogleDriveDataSource(
                drive_service,
                executor=self._gmail_executor,
            )

            if convertTo == MimeTypes.PDF.value:
                with tempfile.TemporaryDirectory() as temp_dir:
                    temp_file_path = temp_path_for(temp_dir, file_name)

                    # Download from Drive to temp file
                    with open(temp_file_path, "wb") as f:
                        request = drive_service.files().get_media(
                            fileId=drive_file_id, supportsAllDrives=True
                        )
                        downloader = MediaIoBaseDownload(f, request, chunksize=_GMAIL_DOWNLOAD_CHUNK_SIZE)

                        done = False
                        while not done:
                            # next_chunk() performs the HTTP range request synchronously, so
                            # calling it here would freeze the event loop for the whole
                            # round-trip and stall every other request in the process.
                            status, done = await drive_data_source.execute(
                                downloader.next_chunk
                            )
                            self.logger.debug(
                                f"Download {int(status.progress() * 100)}%."
                            )

                    # Convert to PDF
                    pdf_path = await self._convert_to_pdf(
                        temp_file_path, temp_dir
                    )
                    return create_stream_record_response(
                        open(pdf_path, "rb"),
                        filename=f"{Path(file_name).stem}",
                        mime_type="application/pdf",
                        fallback_filename=f"record_{record.id}"
                    )

            # Use the same streaming logic as Drive downloads
            async def file_stream() -> AsyncGenerator[bytes, None]:
                buffer = io.BytesIO()
                chunk_count = 0
                total_bytes = 0
                try:
                    request = drive_service.files().get_media(
                        fileId=drive_file_id, supportsAllDrives=True
                    )
                    downloader = MediaIoBaseDownload(buffer, request, chunksize=_GMAIL_DOWNLOAD_CHUNK_SIZE)
                    done = False

                    self.logger.debug(f"Starting Drive file stream for {drive_file_id}")

                    while not done:
                        try:
                            # next_chunk() performs the HTTP range request synchronously, so
                            # calling it here would freeze the event loop for the whole
                            # round-trip and stall every other request in the process.
                            status, done = await drive_data_source.execute(
                                downloader.next_chunk
                            )
                            progress = int(status.progress() * 100)
                            self.logger.debug(
                                f"Download {progress}%."
                            )

                            buffer.seek(0)
                            content = buffer.read()

                            if content:  # Only yield if we have data
                                chunk_count += 1
                                total_bytes += len(content)
                                self.logger.debug(
                                    f"Yielding chunk {chunk_count}, size: {len(content)} bytes, total: {total_bytes} bytes"
                                )
                                yield content

                            # Clear buffer for next chunk
                            buffer.seek(0)
                            buffer.truncate(0)

                            # Yield control back to event loop
                            await asyncio.sleep(0)

                        except HttpError as http_error:
                            self.logger.error(f"HTTP error during Drive download: {str(http_error)}")
                            raise map_source_status(
                                http_error.resp.status, connector=self.display_name
                            ) from http_error
                        except Exception as chunk_error:
                            self.logger.error(f"Error downloading chunk: {str(chunk_error)}")
                            raise to_stream_error(
                                chunk_error, connector=self.display_name
                            ) from chunk_error

                    self.logger.debug(
                        f"Drive file stream completed: {chunk_count} chunks, {total_bytes} total bytes"
                    )

                except HTTPException:
                    raise
                except Exception as stream_error:
                    self.logger.error(f"Error in file stream: {str(stream_error)}", exc_info=True)
                    raise to_stream_error(
                        stream_error, connector=self.display_name
                    ) from stream_error
                finally:
                    self.logger.debug(f"Closing buffer for Drive file {drive_file_id}")
                    buffer.close()

            return create_stream_record_response(
                file_stream(),
                filename=file_name,
                mime_type=mime_type,
                fallback_filename=f"record_{record.id}"
            )

        except HTTPException:
            raise
        except Exception as drive_error:
            self.logger.error(f"Failed to stream Drive file {drive_file_id}: {str(drive_error)}")
            raise to_stream_error(drive_error, connector=self.display_name) from drive_error

    async def _convert_to_pdf(self, file_path: str, temp_dir: str) -> str:
        """Convert ``file_path``, an absolute path inside a private temp dir, to PDF."""
        return await libreoffice_to_pdf(file_path, temp_dir)

    async def _stream_call(self, gmail_data_source: GoogleGmailDataSource, request: object, what: str) -> Dict:
        """One read for preview or indexing, retried through a brief rate limit or outage."""
        policy = GmailCallPolicy(self.logger, max_wait_s=60)
        return await policy.run(
            lambda: gmail_data_source.execute(
                functools.partial(request.execute, num_retries=GOOGLE_HTTP_NUM_RETRIES)
            ),
            what,
        )

    async def _stream_mail_record(
        self,
        gmail_service,
        message_id: str,
        record: Record,
        gmail_data_source: Optional[GoogleGmailDataSource] = None,
    ) -> StreamingResponse:
        try:
            gmail_data_source = gmail_data_source or self.gmail_data_source
            if not gmail_data_source:
                raise connector_not_ready(self.display_name)
            # 1. Fetch message. execute() is a synchronous HTTP call, so run it off
            # the event loop to avoid blocking other work.
            request = (
                gmail_service.users()
                .messages()
                .get(userId="me", id=message_id, format="full")
            )
            message = await self._stream_call(gmail_data_source, request, "message read")

            # 2. Extract payload (HTML)
            mail_content_base64 = self._extract_body_from_payload(message.get("payload", {}))
            raw_html = decode_body_data(mail_content_base64).decode("utf-8", errors="replace")


            latest_reply_html = ""

            if raw_html:
                try:
                    latest_reply_html = quotations.extract_from_html(raw_html)
                except Exception as extract_error:
                    self.logger.warning(
                        f"Failed to extract latest reply from HTML for message {message_id}: {extract_error}"
                    )
                    latest_reply_html = raw_html
                if not latest_reply_html:
                    latest_reply_html = raw_html


            async def message_stream() -> AsyncGenerator[bytes, None]:
                yield latest_reply_html.encode("utf-8")

            return create_stream_record_response(
                message_stream(),
                filename=f"{record.record_name}",
                mime_type="text/html",
                fallback_filename=f"record_{record.id}"
            )

        except HTTPException:
            raise
        except HttpError as http_error:
            self.logger.error(f"Failed to fetch mail content for {message_id}: {str(http_error)}")
            raise map_source_status(
                http_error.resp.status, connector=self.display_name
            ) from http_error
        except Exception as mail_error:
            self.logger.error(f"Failed to fetch mail content: {str(mail_error)}")
            raise to_stream_error(mail_error, connector=self.display_name) from mail_error

    async def _stream_attachment_record(
        self,
        gmail_service,
        file_id: str,
        record: Record,
        file_name: str,
        mime_type: str,
        convertTo: Optional[str] = None,
        user_email: Optional[str] = None,
        gmail_data_source: Optional[GoogleGmailDataSource] = None,
    ) -> StreamingResponse:
        """
        Stream attachment content from Gmail with Drive fallback.

        Args:
            gmail_service: Raw Gmail API service client
            file_id: Attachment ID, Drive file ID, or combined messageId~partId
            record: Record object
            file_name: Name of the file
            mime_type: MIME type of the file
            convertTo: Optional format to convert to (e.g., "application/pdf")
            user_email: Email of the user who owns the file (for Drive OAuth credentials)

        Returns:
            StreamingResponse with attachment content
        """
        gmail_data_source = gmail_data_source or self.gmail_data_source
        if not gmail_data_source:
            raise connector_not_ready(self.display_name)
        parsed_drive = parse_drive_attachment_record_id(file_id)
        if parsed_drive is not None:
            _user_id, bare_drive_file_id = parsed_drive
            self.logger.debug(f"Detected Drive file ID: {bare_drive_file_id}, using Drive API")
            return await self._stream_from_drive(
                bare_drive_file_id, record, file_name, mime_type, convertTo, user_email
            )
        # Records written before the scoped id stored the bare Drive file id.
        if "~" not in file_id:
            self.logger.debug(f"Detected legacy Drive file ID: {file_id}, using Drive API")
            return await self._stream_from_drive(
                file_id, record, file_name, mime_type, convertTo, user_email
            )

        # Get parent message record using parent_external_record_id
        message_id = None
        if record.parent_external_record_id:
            parent_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=record.connector_id,
                external_record_id=record.parent_external_record_id
            )
            if parent_record:
                message_id = parent_record.external_record_id
                self.logger.debug(f"Found parent message ID: {message_id} from parent_external_record_id")

        if not message_id:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="Parent message not found for attachment"
            )

        # Check if file_id is a combined ID (messageId~partId format)
        actual_attachment_id = file_id
        if "~" in file_id:
            file_message_id, part_id = file_id.split("~", 1)

            # Use the message_id from parent record, but validate it matches
            if file_message_id != message_id:
                self.logger.warning(
                    f"Message ID mismatch: file_id has {file_message_id}, parent has {message_id}. Using parent message_id."
                )

            # Fetch the message to get the actual attachment ID
            try:
                request = (
                    gmail_service.users()
                    .messages()
                    .get(userId="me", id=message_id, format="full")
                )
                message = await self._stream_call(gmail_data_source, request, "message read")
            except HttpError as access_error:
                self.logger.error(f"Failed to fetch message {message_id}: {str(access_error)}")
                raise map_source_status(
                    access_error.resp.status, connector=self.display_name
                ) from access_error

            if not message or "payload" not in message:
                self.logger.error(f"Message or payload not found for message ID {message_id}")
                raise not_found_at_source(self.display_name)

            part = find_message_part(message["payload"].get("parts"), part_id)
            if part is None:
                self.logger.error(f"Part {part_id} not found in message {message_id}")
                raise not_found_at_source(self.display_name)
            actual_attachment_id = part.get("body", {}).get("attachmentId")
            if not actual_attachment_id:
                raise not_downloadable(
                    "This attachment has no downloadable content in Gmail.",
                    connector=self.display_name,
                )
            self.logger.debug(f"Found attachment ID: {actual_attachment_id}")

        # Try to get the attachment from Gmail
        try:
            request = (
                gmail_service.users()
                .messages()
                .attachments()
                .get(userId="me", messageId=message_id, id=actual_attachment_id)
            )
            attachment = await self._stream_call(gmail_data_source, request, "attachment read")

            # Decode the attachment data
            file_data = decode_body_data(attachment["data"])

            if convertTo == MimeTypes.PDF.value:
                with tempfile.TemporaryDirectory() as temp_dir:
                    temp_file_path = temp_path_for(temp_dir, file_name)

                    # Write attachment data to temp file
                    with open(temp_file_path, "wb") as f:
                        f.write(file_data)

                    # Convert to PDF
                    pdf_path = await self._convert_to_pdf(temp_file_path, temp_dir)
                    return create_stream_record_response(
                        open(pdf_path, "rb"),
                        filename=f"{Path(file_name).stem}",
                        mime_type="application/pdf",
                        fallback_filename=f"record_{record.id}"
                    )

            # Return original file if no conversion requested
            return create_stream_record_response(
                iter([file_data]),
                filename=f"{file_name}",
                mime_type="application/octet-stream",
                fallback_filename=f"record_{record.id}"
            )

        except HttpError as gmail_error:
            # Only `messageId~partId` ids reach here — a Drive id returned above.
            # Drive cannot resolve one, and its non-PDF path hands back a lazy
            # StreamingResponse that "succeeds" here and fails only once the
            # router pulls a chunk, turning Gmail's 401/429 into a Drive 404.
            self.logger.error(
                f"Failed to get Gmail attachment {file_id}: {str(gmail_error)}"
            )
            raise map_source_status(
                gmail_error.resp.status, connector=self.display_name
            ) from gmail_error
        except HTTPException:
            raise
        except Exception as attachment_error:
            self.logger.error(f"Error streaming attachment: {str(attachment_error)}")
            raise to_stream_error(
                attachment_error, connector=self.display_name
            ) from attachment_error

    async def stream_record(self, record: Record, user_id: Optional[str] = None, convertTo: Optional[str] = None) -> StreamingResponse:
        """
        Stream a record from Google Gmail.

        Args:
            record: Record object containing file/message information
            user_id: Optional user ID to use for impersonation
            convertTo: Optional format to convert to (e.g., "application/pdf")

        Returns:
            StreamingResponse with file/message content
        """
        try:
            file_id = record.external_record_id
            record_type = record.record_type

            if not file_id:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="File ID not found in record"
                )

            self.logger.debug(f"Streaming Gmail record: {file_id}, type: {record_type}, convertTo: {convertTo}")

            # If the caller already told us exactly who to impersonate, use that
            # directly — no need to search permission holders. Only fall back to the
            # broader candidate search when no user_id was given at all (e.g. the
            # internal indexing stream route, whose JWT carries no user identity).
            preferred_user = await resolve_explicit_user(self.logger, self.data_entities_processor, user_id)
            if preferred_user:
                candidates = [preferred_user]
            else:
                candidates = await get_impersonation_candidates(
                    self.data_entities_processor, record.id, self.synced_user_emails, self.logger
                )
            candidates = self._owner_first(record, candidates)
            if not candidates:
                self.logger.warning(f"No user found with permission to node: {record.id}, falling back to service account")

            # Route to appropriate handler based on record type
            if record_type == RecordTypes.MAIL.value:
                _, response = await self._get_gmail_service_with_fallback(
                    candidates,
                    lambda service, _email: self._stream_mail_record(
                        service,
                        file_id,
                        record,
                        gmail_data_source=self._gmail_data_source_for_service(service),
                    ),
                )
            else:
                # For attachments, get file metadata from record
                file_name = record.record_name or "attachment"
                mime_type = record.mime_type if hasattr(record, 'mime_type') and record.mime_type else "application/octet-stream"

                _, response = await self._get_gmail_service_with_fallback(
                    candidates,
                    lambda service, email: self._stream_attachment_record(
                        service,
                        file_id,
                        record,
                        file_name,
                        mime_type,
                        convertTo,
                        email,
                        gmail_data_source=self._gmail_data_source_for_service(service),
                    ),
                )
            return response

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Error streaming record: {error_text(e)}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def run_incremental_sync(self) -> None:
        """Run incremental sync for Google Gmail workspace."""
        self.logger.info("Running incremental sync for Google Gmail workspace")
        await self.run_sync()


    def handle_webhook_notification(self, notification: Dict) -> None:
        """Handle webhook notifications from Google Gmail."""
        raise NotImplementedError("handle_webhook_notification is not yet implemented for Google Gmail workspace")

    async def reindex_records(self, records: List[Record]) -> None:
        """Reindex records for Google Gmail workspace."""
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} Google Gmail workspace records")

            if not self.gmail_data_source:
                self.logger.error("Gmail data source not initialized. Call init() first.")
                raise Exception("Gmail data source not initialized. Call init() first.")

            # Check records at source for updates
            org_id = self.data_entities_processor.org_id
            updated_records = []
            non_updated_records = []
            for record in records:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(org_id, record)
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {error_text(e)}")
                    continue

            # Update DB only for records that changed at source
            if updated_records:
                await self.data_entities_processor.on_new_records(updated_records, replace_permissions=True)
                self.logger.debug(f"Updated {len(updated_records)} records in DB that changed at source")

            # Publish reindex events for non updated records
            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} non updated records")
        except Exception as e:
            self.logger.error(f"Error during Google Gmail workspace reindex: {error_text(e)}", exc_info=True)
            raise

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record
    ) -> Optional[Tuple[Record, List[Permission]]]:
        """Fetch record from Gmail and return data for reindexing if changed."""
        try:
            external_record_id = record.external_record_id

            if not external_record_id:
                self.logger.warning(f"Missing external_record_id for record {record.id}")
                return None

            candidates = self._owner_first(record, await get_impersonation_candidates(
                self.data_entities_processor, record.id, self.synced_user_emails, self.logger
            ))
            if not candidates:
                self.logger.warning(f"No user found with permission to node: {record.id}")
                return None

            record_type = record.record_type

            async def _check_as_user(
                gmail_service: object, email: Optional[str]
            ) -> Optional[Tuple[Record, List[Permission]]]:
                if not email:
                    # Reindexing always operates as a specific mailbox owner — the
                    # service account has no mailbox of its own to check against.
                    self.logger.warning(f"No delegated user available to check record {record.id} at source")
                    return None
                user_gmail_client = self._gmail_data_source_for_service(gmail_service)
                if record_type == RecordType.MAIL:
                    return await self._check_and_fetch_updated_mail_record(
                        org_id, record, email, user_gmail_client
                    )
                elif record_type == RecordType.FILE:
                    return await self._check_and_fetch_updated_file_record(
                        org_id, record, email, user_gmail_client
                    )
                else:
                    self.logger.warning(f"Unknown record type {record_type} for record {record.id}")
                    return None

            _, result = await self._get_gmail_service_with_fallback(candidates, _check_as_user)
            return result

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking Google Gmail workspace record {record.id} at source: {error_text(e)}")
            return None

    async def _check_and_fetch_updated_mail_record(
        self,
        org_id: str,
        record: Record,
        user_email: str,
        user_gmail_data_source: GoogleGmailDataSource
    ) -> Optional[Tuple[Record, List[Permission]]]:
        """Fetch mail record from Gmail and return data for reindexing if changed."""
        try:
            message_id = record.external_record_id

            if not message_id:
                self.logger.warning(f"Missing message_id for record {record.id}")
                return None

            # Fetch fresh message from Gmail API
            try:
                message = await user_gmail_data_source.users_messages_get(
                    userId=user_email,
                    id=message_id,
                    format="full"
                )
            except HttpError as e:
                if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                    self.logger.warning(f"Message {message_id} not found at source")
                    return None
                raise

            if not message:
                self.logger.warning(f"Message {message_id} not found at source")
                return None

            # Extract thread_id
            thread_id = message.get('threadId')
            if not thread_id:
                self.logger.warning(f"Message {message_id} has no threadId")
                return None

            # Process message using existing function
            record_update = await self._process_gmail_message(
                user_email,
                message,
                thread_id,
            )

            if not record_update or record_update.is_deleted:
                return None

            # Only return data if there's an actual update (metadata, content, or permissions)
            if record_update.is_updated:
                self.logger.debug(f"Record {message_id} has changed at source. Updating.")
                # Ensure we keep the internal DB ID
                record_update.record.id = record.id
                return (record_update.record, record_update.new_permissions)

            return None

        except Exception as e:
            if is_delegation_error(e):
                # Delegation failure, not a real "no change" — let the caller retry with
                # a different impersonation candidate instead of silently treating this
                # record as unchanged.
                raise
            log_skipped_part(self.logger, e, f"Error checking Google Gmail workspace mail record {record.id} at source: {error_text(e)}")
            return None

    async def _check_and_fetch_updated_file_record(
        self,
        org_id: str,
        record: Record,
        user_email: str,
        user_gmail_data_source: GoogleGmailDataSource
    ) -> Optional[Tuple[Record, List[Permission]]]:
        """Fetch file (attachment) record from Gmail and return data for reindexing if changed."""
        try:
            stable_attachment_id = record.external_record_id

            if not stable_attachment_id:
                self.logger.warning(f"Missing stable_attachment_id for record {record.id}")
                return None

            parsed_drive = parse_drive_attachment_record_id(stable_attachment_id)
            legacy_drive_file_id = (
                stable_attachment_id if parsed_drive is None and "~" not in stable_attachment_id else None
            )
            is_drive_file = parsed_drive is not None or legacy_drive_file_id is not None

            if is_drive_file:
                # For Drive files, we need to find the parent message to get permissions
                # Drive files are stored with driveFileId as external_record_id
                parent_message_id = record.parent_external_record_id
                if not parent_message_id:
                    self.logger.warning(f"Drive file {stable_attachment_id} has no parent message ID")
                    return None

                # Fetch parent message to get permissions
                try:
                    parent_message = await user_gmail_data_source.users_messages_get(
                        userId=user_email,
                        id=parent_message_id,
                        format="full"
                    )
                except HttpError as e:
                    if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                        self.logger.warning(f"Parent message {parent_message_id} not found at source")
                        return None
                    raise

                if not parent_message:
                    self.logger.warning(f"Parent message {parent_message_id} not found at source")
                    return None

                # Extract attachment info from parent message
                google_user_id = None
                bare_drive_file_id = legacy_drive_file_id
                if parsed_drive is not None:
                    google_user_id, bare_drive_file_id = parsed_drive
                elif legacy_drive_file_id is not None:
                    google_user_id = (getattr(self, "_google_user_id_by_email", {}) or {}).get(
                        user_email.lower()
                    )
                    if google_user_id is None:
                        for synced in getattr(self, "synced_users", []) or []:
                            if (synced.email or "").lower() == user_email.lower() and synced.source_user_id:
                                google_user_id = synced.source_user_id
                                break
                attachment_infos = self._extract_attachment_infos(
                    parent_message,
                    user_email,
                    google_user_id=google_user_id,
                    keep_drive_record_id=legacy_drive_file_id,
                )

                matching_attachment = None
                for attach_info in attachment_infos:
                    if attach_info.get("driveFileId") == bare_drive_file_id:
                        matching_attachment = attach_info
                        break
                if matching_attachment is not None and legacy_drive_file_id is not None:
                    # Keep this record's id. A new scoped id would be a second record.
                    matching_attachment = dict(matching_attachment)
                    matching_attachment["stableAttachmentId"] = legacy_drive_file_id

                if not matching_attachment:
                    self.logger.warning(f"Drive attachment {stable_attachment_id} not found in parent message {parent_message_id}")
                    return None

                # Get parent mail permissions
                thread_id = parent_message.get('threadId')
                if not thread_id:
                    self.logger.warning(f"Parent message {parent_message_id} has no threadId")
                    return None

                parent_mail_update = await self._process_gmail_message(
                    user_email,
                    parent_message,
                    thread_id,
                )

                parent_mail_permissions = []
                if parent_mail_update and parent_mail_update.new_permissions:
                    parent_mail_permissions = parent_mail_update.new_permissions

                if parent_mail_update and parent_mail_update.record:
                    external_record_group_id = parent_mail_update.record.external_record_group_id
                else:
                    external_record_group_id = await self._mailbox_external_group_id(
                        user_email, parent_message.get("labelIds")
                    )
                # Process Drive attachment
                record_update = await self._process_gmail_attachment(
                    user_email,
                    parent_message_id,
                    matching_attachment,
                    parent_mail_permissions,
                    external_record_group_id,
                )

                if not record_update or record_update.is_deleted:
                    return None

                if record_update.is_updated:
                    self.logger.debug(f"Drive file record {stable_attachment_id} has changed at source. Updating.")
                    record_update.record.id = record.id
                    return (record_update.record, record_update.new_permissions)

                return None

            # Regular attachment: Parse stableAttachmentId to get message_id and part_id
            # Format: message_id~partId
            try:
                message_id, part_id = stable_attachment_id.split("~", 1)
            except ValueError:
                self.logger.warning(f"Could not parse stable_attachment_id for record {record.id}: {stable_attachment_id}")
                return None

            # Get parent message ID (should match, but use from record if available)
            parent_message_id = record.parent_external_record_id
            if not parent_message_id:
                parent_message_id = message_id

            # Fetch parent message from Gmail API
            try:
                parent_message = await user_gmail_data_source.users_messages_get(
                    userId=user_email,
                    id=parent_message_id,
                    format="full"
                )
            except HttpError as e:
                if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                    self.logger.warning(f"Parent message {parent_message_id} not found at source")
                    return None
                raise

            if not parent_message:
                self.logger.warning(f"Parent message {parent_message_id} not found at source")
                return None

            # Extract attachment info from parent message
            attachment_infos = self._extract_attachment_infos(parent_message, user_email)

            # Find matching attachment by stableAttachmentId
            matching_attachment = None
            for attach_info in attachment_infos:
                if attach_info.get('stableAttachmentId') == stable_attachment_id:
                    matching_attachment = attach_info
                    break

            if not matching_attachment:
                self.logger.warning(f"Attachment {stable_attachment_id} not found in parent message {parent_message_id}")
                return None

            # Get parent mail permissions by processing parent message first
            # Extract thread_id from parent message
            thread_id = parent_message.get('threadId')
            if not thread_id:
                self.logger.warning(f"Parent message {parent_message_id} has no threadId")
                return None

            # Process parent message to get permissions
            parent_mail_update = await self._process_gmail_message(
                user_email,
                parent_message,
                thread_id,
            )

            # Get permissions from parent mail update, or use empty list
            parent_mail_permissions = []
            if parent_mail_update and parent_mail_update.new_permissions:
                parent_mail_permissions = parent_mail_update.new_permissions

            if parent_mail_update and parent_mail_update.record:
                external_record_group_id = parent_mail_update.record.external_record_group_id
            else:
                external_record_group_id = await self._mailbox_external_group_id(
                    user_email, parent_message.get("labelIds")
                )
            # Process attachment using existing function
            record_update = await self._process_gmail_attachment(
                user_email,
                parent_message_id,
                matching_attachment,
                parent_mail_permissions,
                external_record_group_id,
            )

            if not record_update or record_update.is_deleted:
                return None

            # Only return data if there's an actual update (metadata, content, or permissions)
            if record_update.is_updated:
                self.logger.debug(f"Record {stable_attachment_id} has changed at source. Updating.")
                # Ensure we keep the internal DB ID
                record_update.record.id = record.id
                return (record_update.record, record_update.new_permissions)

            return None

        except Exception as e:
            if is_delegation_error(e):
                # Delegation failure, not a real "no change" — let the caller retry with
                # a different impersonation candidate instead of silently treating this
                # record as unchanged.
                raise
            log_skipped_part(self.logger, e, f"Error checking Google Gmail workspace file record {record.id} at source: {error_text(e)}")
            return None

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> FilterOptionsResponse:
        """The Workspace's mailboxes for the Mailboxes filter: a page of the directory, or who a search finds."""
        if filter_key != SyncFilterKey.USERS.value:
            raise ValueError(f"Unsupported filter key: {filter_key}")
        cap = max(1, min(limit, 100))
        if not self.admin_data_source:
            return FilterOptionsResponse(success=False, options=[], page=page, limit=cap, has_more=False,
                                         message="Gmail connector is not initialized")
        words = (search or "").lower().split()
        # Google documents "starts with" for one field at a time, and clauses can only be joined with AND, so each field
        # is asked for the first word (https://developers.google.com/workspace/admin/directory/v1/guides/search-users).
        start = words[0].replace("'", "\\'") if words else ""
        queries = [f"{field}:{start}*" for field in ("email", "givenName", "familyName")] if words else [None]
        if len(words) > 1:  # a full name, found also when more people share its first name than one page holds
            last = words[-1].replace("'", "\\'")
            queries.append(f"givenName:{start}* familyName:{last}*")
        try:
            pages = [
                await self.admin_data_source.users_list(
                    customer="my_customer", orderBy="email", query=query,
                    maxResults=100 if words else cap, pageToken=None if words else cursor or None,
                ) for query in queries
            ]
        except Exception as e:
            self.logger.error("Could not list mailboxes for the filter: %s", error_text(e))
            return FilterOptionsResponse(success=False, options=[], page=page, limit=cap, has_more=False,
                                         message="Could not list mailboxes")
        labels: dict[str, str] = {}
        for user in (u for found in pages for u in found.get("users", [])):
            if email := user.get("primaryEmail"):
                name = (user.get("name") or {}).get("fullName")
                labels[email] = f"{name} ({email})" if name else email
        options = [FilterOption(id=email, label=label) for email, label in sorted(labels.items())
                   if all(word in label.lower() for word in words)]
        # shortcut: a search shows its first matches only; more letters narrow it.
        next_token = None if words else pages[0].get("nextPageToken")
        return FilterOptionsResponse(success=True, options=options[:cap], page=page, limit=cap,
                                     has_more=bool(next_token), cursor=next_token)

    async def cleanup(self) -> None:
        """Cleanup resources when shutting down the connector."""
        try:
            self.logger.info("Cleaning up Google Gmail workspace connector resources")

            await self._release_thread_lease()

            # Clear data source references
            if hasattr(self, 'gmail_data_source') and self.gmail_data_source:
                self.gmail_data_source = None

            if hasattr(self, 'admin_data_source') and self.admin_data_source:
                self.admin_data_source = None

            # Close each client's HTTP connections (httplib2 leaves sockets open), then drop it.
            for name in ("gmail_client", "admin_client"):
                client = getattr(self, name, None)
                if client:
                    try:
                        client.get_client().close()
                    except Exception as e:
                        self.logger.warning(f"Could not close the Google {name}: {e}")
                setattr(self, name, None)

            # Clear config
            self.config = None

            self.logger.info("Google Gmail workspace connector cleanup completed")

        except Exception as e:
            self.logger.error(f"❌ Error during cleanup: {e}")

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
        **kwargs,
    ) -> BaseConnector:
        """Create a new instance of the Google Gmail workspace connector."""
        return GoogleGmailTeamConnector(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
