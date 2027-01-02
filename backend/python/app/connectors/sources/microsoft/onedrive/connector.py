import asyncio
import base64
import binascii
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from http import HTTPStatus
from logging import Logger
from typing import (
    Any,
    AsyncGenerator,
    Awaitable,
    Callable,
    Dict,
    List,
    NoReturn,
    Optional,
    Tuple,
    override,
)

from aiolimiter import AsyncLimiter
from azure.core.exceptions import ClientAuthenticationError
from azure.identity.aio import CertificateCredential, ClientSecretCredential
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from kiota_abstractions.base_request_configuration import RequestConfiguration
from msgraph import GraphServiceClient
from msgraph.generated.groups.groups_request_builder import GroupsRequestBuilder
from msgraph.generated.models.drive_item import DriveItem
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.subscription import Subscription
from msgraph.generated.users.item.drive.drive_request_builder import (
    DriveRequestBuilder as UserDriveRequestBuilder,
)
from msgraph.generated.users.users_request_builder import UsersRequestBuilder

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.base.connector.connector_service import (
    ActionItem,
    BaseConnector,
    ConnectionCheckResult,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.data_store.graph_data_store import (
    is_retryable,
    is_timeout,
)
from app.connectors.core.base.error.stream_errors import (
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.base.source_metadata import (
    ItemMetadata,
    apply_source_metadata,
    held_metadata,
    source_metadata,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO, IconPaths
from app.connectors.core.registry.auth_builder import AuthBuilder, AuthType
from app.connectors.core.registry.connector_builder import (
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOperator,
    FilterSettingsUnavailableError,
    FilterType,
    IndexingFilterKey,
    SyncFilterKey,
    load_connector_filters,
    read_saved_filters,
)
from app.connectors.core.registry.folder_id_scope import remove_contents_first
from app.connectors.core.registry.types import (
    FileContentValidationRule,
    ValidationRuleType,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.run_context import (
    log_sync_finished,
    note_failed_records,
    note_unread_parts,
    unread_parts,
    withhold_from_reindex,
)
from app.connectors.sources.microsoft.common.account_check import (
    withdraw_unconfirmed_accounts,
)
from app.connectors.sources.microsoft.common.apps import OneDriveApp
from app.connectors.sources.microsoft.common.graph_people import source_person
from app.connectors.sources.microsoft.common.msgraph_client import (
    MSGraphClient,
    RecordUpdate,
    UserListing,
    list_deleted_users,
)
from app.connectors.sources.microsoft.common.outlook_constants import (
    is_expired_delta_link_error,
)
from app.connectors.sources.microsoft.common.sharepoint_permission_scope import (
    ListUniquePermissions,
    SharePointAccessError,
    SharePointPermissionScopeReader,
    SharePointRestError,
    SharePointToken,
)
from app.connectors.sources.microsoft.sharepoint_online.container_tracker import (
    ContainerTracker,
)
from app.connectors.sources.microsoft.sharepoint_online.drive_reconciler import (
    DriveReconciler,
    Unlisted,
)
from app.ee.permission_sync.onedrive import (
    MAX_PAGE_ATTEMPTS,
    SHAREPOINT_HEALTH_FORBIDDEN,
    SHAREPOINT_HEALTH_REFUSED,
    GraphReadFailedError,
    LicenceGateUnreadable,
    OneDrivePermissionsMixin,
    _read_failure,
)
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.models.entities import (
    AppUser,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    in_connector_trash,
    is_live_record,
)
from app.services.graph_db.errors import is_write_conflict
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.microsoft.send_safe_middleware import credential_graph_adapter
from app.utils.error_class import (
    classify_error,
    failure_reason,
    log_skipped_part,
    retry_later,
)
from app.utils.streaming import create_stream_record_response, stream_content
from app.utils.time_conversion import get_epoch_timestamp_in_ms


def get_azure_error_payload(error: Exception) -> Dict[str, Any]:
    """Return Azure error payload JSON when present."""
    response = getattr(error, "response", None)
    if response is None:
        return {}
    try:
        payload = response.json()
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def sanitize_azure_error(error: Exception) -> str:
    """Extract Azure `error_description` if available, else return full error."""
    payload = get_azure_error_payload(error)
    description = payload.get("error_description")
    if isinstance(description, str) and description.strip():
        return description.strip()
    return str(error).strip()


def sanitize_graph_error(error: ODataError) -> str:
    """Return useful Graph error fields without SDK internals or request IDs."""
    graph_error = error.error
    error_code = graph_error.code.strip() if graph_error and graph_error.code else ""
    error_message = graph_error.message.strip() if graph_error and graph_error.message else ""
    status_code = error.response_status_code

    details = ": ".join(part for part in (error_code, error_message) if part)
    if status_code:
        return f"{details or 'Microsoft Graph request failed'} (HTTP {status_code})"
    return details or "Microsoft Graph request failed"


class DrivePageIncompleteError(Exception):
    """A change on this delta page could not be fully applied; the page must be read again."""


# How a drive's stored records were written, kept per drive (``_drive_permissions_key``).
# "mode" is INHERITANCE once every record was written knowing whether it inherits,
# apart from the items listed in "recheck". No mode, as for a drive synced before
# a certificate was configured, means records carry a copy of their effective access.
PERMISSION_MODE_INHERITANCE = "inheritance"
PERMISSION_MODE_ITEM_ACL = "itemAcl"
# Items written without knowing whether they inherit are read again next run; past
# this many, the drive is rewritten in full instead.
MAX_RECHECK_ITEMS = 1000
# How many deletions Graph has not confirmed ("unconfirmedDeletions") a drive's run asks about again.
MAX_UNCONFIRMED_DELETIONS_ASKED = 50
# How long before a client certificate expires the instance card asks for a new one.
CERTIFICATE_EXPIRY_WARNING = timedelta(days=30)
CERTIFICATE_SETUP_DOCS_URL = "https://docs.pipeshub.com/connectors/microsoft-365/one-drive#switch-to-certificate-sign-in"
# How often a connector still signing in with a client secret reminds its admin about certificates.
CERTIFICATE_REMINDER_INTERVAL_MS = 7 * 24 * 3600 * 1000
# How many users the setup form's connection check tries before it finds one with a OneDrive.
SHAREPOINT_CHECK_USERS = 10

# The owner of each OneDrive synced so far, as "<drive id>|<owner's user id>", so a drive that no user's sync
# reaches any more can be checked for deletion.
KNOWN_DRIVES_KEY = "onedrive-known-drives"

# Answered by _check_and_fetch_updated_record for a record the reindex must not send for indexing: one deleted or out of
# the sync's scope, which is removed instead.
NOT_REINDEXED = ("not-reindexed",)


def _drive_permissions_key(drive_id: str) -> str:
    return generate_record_sync_point_key("drivePermissions", "drives", drive_id)


@dataclass
class _DeltaCursor:
    """Where a pass over a drive's delta pages keeps its place."""

    key: str
    next_field: str
    held_field: str
    held_attempts_field: str
    # Where the pass's delta link is kept for the next run; None when it is thrown away.
    delta_field: str | None
    # The sync point as read at the start of the run.
    state: dict[str, Any]
    # Written with each page that commits.
    on_progress: dict[str, Any] = field(default_factory=dict[str, Any])

    def held_attempts(self, url: str) -> int:
        """Runs that already failed on this page, when it is the page the pass is held at."""
        if self.state.get(self.held_field) == url:
            return int(self.state.get(self.held_attempts_field) or 0)
        return 0


def _decode_pem(value: object, marker: str) -> str | None:
    """A PEM block as uploaded, or base64 of one; None when it is neither."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if not text.startswith("-----BEGIN"):
        try:
            text = base64.b64decode(text, validate=True).decode("utf-8").strip()
        except (binascii.Error, UnicodeDecodeError):
            return None
    return text.replace("\r\n", "\n") if f"-----BEGIN {marker}" in text else None


def has_certificate_fields(auth_config: dict[str, Any]) -> bool:
    return any(isinstance(auth_config.get(key), str) and auth_config[key].strip() for key in ("certificate", "privateKey"))


def certificate_problem(auth_config: dict[str, Any]) -> str | None:
    """What is wrong with the uploaded certificate and key, in words for the user; None when they can be used.

    Checked here rather than left to Microsoft's sign-in, whose errors don't say
    which of the two uploads is wrong.
    """
    certificate_text = _decode_pem(auth_config.get("certificate"), "CERTIFICATE")
    if certificate_text is None:
        return "The client certificate is missing or is not a PEM certificate (BEGIN CERTIFICATE)."
    key = auth_config.get("privateKey")
    key_text = _decode_pem(key, "PRIVATE KEY")
    if key_text is None:
        any_pem = _decode_pem(key, "") or ""
        if "BEGIN RSA PRIVATE KEY" in any_pem:
            return ("The private key is in RSA (PKCS#1) format; upload it as PKCS#8: "
                    "openssl pkcs8 -topk8 -nocrypt -in privatekey.key -out privatekey-pkcs8.key")
        if "BEGIN ENCRYPTED PRIVATE KEY" in any_pem:
            return "The private key is encrypted; upload it unencrypted (openssl pkcs8 -topk8 -nocrypt)."
        return "The private key is missing or is not a PKCS#8 PEM key (BEGIN PRIVATE KEY)."
    try:
        certificate = x509.load_pem_x509_certificate(certificate_text.encode("utf-8"))
    except ValueError:
        return "The client certificate could not be read; upload the PEM file of the certificate registered on the app."
    try:
        private_key = serialization.load_pem_private_key(key_text.encode("utf-8"), password=None)
    except (ValueError, TypeError):
        return "The private key could not be read as an unencrypted PKCS#8 key."
    spki = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if certificate.public_key().public_bytes(*spki) != private_key.public_key().public_bytes(*spki):
        return "The private key does not belong to the client certificate; upload the key the certificate was made with."
    now = datetime.now(timezone.utc)
    if certificate.not_valid_after_utc <= now:
        return f"The client certificate expired on {certificate.not_valid_after_utc:%Y-%m-%d}; upload a current one."
    if certificate.not_valid_before_utc > now:
        return f"The client certificate is not valid until {certificate.not_valid_before_utc:%Y-%m-%d}."
    return None


def certificate_pem(auth_config: dict[str, Any]) -> bytes | None:
    """Private key and certificate as one PEM, as Azure's CertificateCredential reads them; None when unusable."""
    if certificate_problem(auth_config) is not None:
        return None
    certificate = _decode_pem(auth_config.get("certificate"), "CERTIFICATE")
    private_key = _decode_pem(auth_config.get("privateKey"), "PRIVATE KEY")
    return f"{private_key}\n{certificate}\n".encode("utf-8")


# Microsoft Entra ID sign-in errors that are about the tenant or application id, not the secret or certificate.
_TENANT_ERRORS = ("AADSTS90002", "AADSTS900021", "AADSTS900023")
_APPLICATION_ERRORS = ("AADSTS700016",)


def _sign_in_rejection(kind: str, reason: str) -> str:
    if reason.startswith(_TENANT_ERRORS):
        return f"Microsoft Entra ID doesn't know this Directory (Tenant) ID: {reason}"
    if reason.startswith(_APPLICATION_ERRORS):
        return f"Microsoft Entra ID doesn't know this Application (Client) ID in the tenant: {reason}"
    return f"Microsoft Entra ID rejected the {kind}: {reason}"


def certificate_expiry(auth_config: dict[str, Any]) -> datetime | None:
    """When the uploaded client certificate expires; None when there is none that can be read."""
    certificate_text = _decode_pem(auth_config.get("certificate"), "CERTIFICATE")
    if certificate_text is None:
        return None
    try:
        return x509.load_pem_x509_certificate(certificate_text.encode("utf-8")).not_valid_after_utc
    except ValueError:
        return None


def onedrive_config_action_items(auth_config: dict[str, Any], now: datetime | None = None) -> list[ActionItem]:
    """What the admin has to do about saved OneDrive auth settings."""
    now = now or datetime.now(timezone.utc)
    if not has_certificate_fields(auth_config):
        if not auth_config.get("clientSecret"):
            return []
        return [ActionItem(
            code="certificate_sign_in",
            title="Switch to certificate sign-in",
            message=(
                "Upload a client certificate and its private key, and grant the app the Sites.Read.All "
                "application permission of the SharePoint API with admin consent."
            ),
            action="authenticate",
            docs_url=CERTIFICATE_SETUP_DOCS_URL,
        )]
    problem = certificate_problem(auth_config)
    if problem:
        return [ActionItem(
            code="certificate_unusable",
            severity="error",
            title="The client certificate can't be used",
            message=problem,
            action="authenticate",
            docs_url=CERTIFICATE_SETUP_DOCS_URL,
        )]
    expires = certificate_expiry(auth_config)
    if expires is not None and expires - now <= CERTIFICATE_EXPIRY_WARNING:
        return [ActionItem(
            code="certificate_expiring",
            title="The client certificate expires soon",
            message=(
                f"The client certificate expires on {expires:%Y-%m-%d}. Register a new one on the app "
                "(Certificates & secrets) and upload it with its private key before then."
            ),
            action="authenticate",
            docs_url=CERTIFICATE_SETUP_DOCS_URL,
        )]
    return []


def graph_credential(auth_config: dict[str, Any]) -> ClientSecretCredential | CertificateCredential:
    """How the connector signs in to Microsoft Graph.

    The client secret when there is one, so a connector set up before certificates
    were supported signs in exactly as it did; otherwise the certificate.
    """
    tenant_id = auth_config.get("tenantId")
    client_id = auth_config.get("clientId")
    client_secret = auth_config.get("clientSecret")
    if not (tenant_id and client_id):
        raise ValueError("Incomplete OneDrive credentials. Ensure tenantId and clientId are configured.")
    if client_secret:
        return ClientSecretCredential(tenant_id=tenant_id, client_id=client_id, client_secret=client_secret)
    pem = certificate_pem(auth_config)
    if pem is not None:
        return CertificateCredential(tenant_id=tenant_id, client_id=client_id, certificate_data=pem)
    if has_certificate_fields(auth_config):
        raise ValueError(f"Incomplete OneDrive credentials. {certificate_problem(auth_config)}")
    raise ValueError(
        "Incomplete OneDrive credentials. Configure a client secret, or a client certificate and its PKCS#8 private key."
    )


@dataclass
class OneDriveCredentials:
    tenant_id: str
    client_id: str
    client_secret: str
    has_admin_consent: bool = False


class OneDriveUserStatus(str, Enum):
    AVAILABLE = "available"
    NOT_PROVISIONED = "not_provisioned"
    LOCKED = "locked"
    UNKNOWN_ERROR = "unknown_error"


# Title/message templates for each non-AVAILABLE OneDriveUserStatus, used by
# _notify_onedrive_user_failures. Kept next to the enum so a new status is a
# visible reminder to add its notification copy here too.
ONEDRIVE_USER_FAILURE_NOTIFICATIONS: Dict[OneDriveUserStatus, Tuple[str, str]] = {
    OneDriveUserStatus.NOT_PROVISIONED: (
        "OneDrive not provisioned for some users",
        "OneDrive is not provisioned or licensed for these users, so they were not synced: {emails}.",
    ),
    OneDriveUserStatus.LOCKED: (
        "OneDrive blocked for some users",
        "OneDrive is archived, or blocked for these users, so they were not synced: {emails}.",
    ),
    OneDriveUserStatus.UNKNOWN_ERROR: (
        "Some OneDrive users could not be synced",
        "OneDrive availability could not be checked for these users: {emails}. "
        "This may be a transient error; they will be picked up by a later sync if the issue resolves.",
    ),
}


@ConnectorBuilder("OneDrive")\
    .in_group("Microsoft 365")\
    .with_description("Sync files and folders from OneDrive")\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_resilience_config(
        # The vendor's quota is the org's shared budget (app.services.rate_budget.families), which this policy
        # takes from; the rate is this process's own cap when that budget is unreachable. Retries stay the
        # connector's own (max_retries 0), as before.
        rate_limit=10,
        max_retries=0,
    )\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH_ADMIN_CONSENT).fields([
            AuthField(
                name="clientId",
                display_name="Application (Client) ID",
                placeholder="Enter your Azure AD Application ID",
                description="The Application (Client) ID from Azure AD App Registration"
            ),
            AuthField(
                name="clientSecret",
                display_name="Client Secret",
                placeholder="Enter your Azure AD Client Secret",
                description=(
                    "The client secret this connector was set up with. New OneDrive connectors sign in with "
                    "a client certificate instead; upload one below and clear the secret to switch."
                ),
                field_type="PASSWORD",
                required=False,
                is_secret=True,
                saved_only=True,
            ),
            AuthField(
                name="tenantId",
                display_name="Directory (Tenant) ID",
                placeholder="Enter your Azure AD Tenant ID",
                description="The Directory (Tenant) ID from Azure AD"
            ),
            AuthField(
                name="hasAdminConsent",
                display_name="Has Admin Consent",
                description="Check if admin consent has been granted for the application",
                field_type="CHECKBOX",
                required=True,
                default_value=False
            ),
            AuthField(
                name="certificate",
                display_name="Client Certificate",
                placeholder="Click to upload certificate file (.crt, .cer, or .pem)",
                description=(
                    "The certificate registered on the app (Certificates & secrets), with its private key below. "
                    "Also grant the app the Sites.Read.All application permission of the SharePoint API (not "
                    "Microsoft Graph)."
                ),
                field_type="FILE",
                required=True,
                required_unless_saved="clientSecret",
                min_length=0,
                accepted_file_types=[".crt", ".cer", ".pem"],
                validation_rules=[
                    FileContentValidationRule(
                        type=ValidationRuleType.TEXT_CONTAINS,
                        pattern="-----BEGIN CERTIFICATE-----",
                        error_message="Invalid certificate format. Must contain BEGIN CERTIFICATE marker.",
                    ),
                    FileContentValidationRule(
                        type=ValidationRuleType.TEXT_CONTAINS,
                        pattern="-----END CERTIFICATE-----",
                        error_message="Invalid certificate format. Must contain END CERTIFICATE marker.",
                    ),
                ],
                is_secret=True,
            ),
            AuthField(
                name="privateKey",
                display_name="Private Key (PKCS#8)",
                placeholder="Click to upload private key file (.key or .pem)",
                description="The unencrypted PKCS#8 private key of the client certificate.",
                field_type="FILE",
                required=True,
                required_unless_saved="clientSecret",
                min_length=0,
                accepted_file_types=[".key", ".pem"],
                validation_rules=[
                    FileContentValidationRule(
                        type=ValidationRuleType.TEXT_NOT_CONTAINS,
                        pattern="-----BEGIN RSA PRIVATE KEY-----",
                        error_message=(
                            "Private key must be in PKCS#8 format, not RSA. Convert with: "
                            "openssl pkcs8 -topk8 -inform PEM -outform PEM -in privatekey.key "
                            "-out privatekey.key -nocrypt"
                        ),
                    ),
                    FileContentValidationRule(
                        type=ValidationRuleType.TEXT_CONTAINS,
                        pattern="-----BEGIN PRIVATE KEY-----",
                        error_message="Invalid private key format. Must contain BEGIN PRIVATE KEY marker.",
                    ),
                ],
                is_secret=True,
            ),
        ])
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.ONEDRIVE.value))
        .add_documentation_link(DocumentationLink(
            "Azure AD App Registration Setup",
            "https://docs.microsoft.com/en-us/azure/active-directory/develop/quickstart-register-app",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/microsoft-365/one-drive',
            'pipeshub'
        ))
        .add_filter_field(CommonFields.modified_date_filter("Filter files and folders by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter files and folders by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(CommonFields.file_extension_filter())
        .add_filter_field(FilterField(
            name="shared",
            display_name="Index Shared Items",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of shared items",
            default_value=True
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
    )\
    .build_decorator()
class OneDriveConnector(OneDrivePermissionsMixin, BaseConnector):
    def __init__(self, logger: Logger, data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider, config_service: ConfigurationService, connector_id: str,
        scope: str, created_by: str) -> None:
        super().__init__(OneDriveApp(connector_id), logger, data_entities_processor, data_store_provider, config_service, connector_id, scope, created_by)

        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider
            )
        # Initialize sync points
        self.drive_delta_sync_point = _create_sync_point(SyncDataPointType.RECORDS)
        self.user_sync_point = _create_sync_point(SyncDataPointType.USERS)
        self.user_group_sync_point = _create_sync_point(SyncDataPointType.GROUPS)
        self.connector_id = connector_id
        self.source_accounts = data_entities_processor.source_accounts(
            connector_id, deleted_users=lambda: list_deleted_users(self.msgraph_client.client)
        )

        # Batch processing configuration
        self.batch_size = 100
        self.max_concurrent_batches = 1 # set to 1 for now to avoid write write conflicts for small number of records
        self.onedrive_users_synced = 0

        self.rate_limiter = AsyncLimiter(50, 1)  # 50 requests per second
        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()
        self.client: GraphServiceClient | None = None
        self.msgraph_client: MSGraphClient | None = None
        self.scope_reader: SharePointPermissionScopeReader | None = None
        self._user_drive_ids: dict[str, str] = {}
        self._drives_read: dict[str, str] = {}  # drive id -> owner's user id, for the drives synced in this run
        self._full_sync_incomplete = False
        self._changes_passed_over = 0  # by this run
        self._records_passed_over: set[tuple[str | None, str]] = set()  # (drive id, item id) of those with a record
        self._unsynced_drive_owners: set[str] = set()  # source user ids whose drive this run skipped or failed
        # Source user ids of the active users this run synced drives for; None until the run reads them.
        self._drive_owners_in_scope: set[str] | None = None
        # Per drive, items written without knowing whether they inherit, until saved to be read again.
        # Kept across a run reset: a reindex running beside the sync may still be filling them.
        self._items_without_known_inheritance: dict[str, set[str]] = {}
        # Per drive, UniqueId -> item id of items written as inheriting on a full read's answer.
        self._inheriting_from_full_read: dict[str, dict[str, str]] = {}
        self._reset_permission_scopes()

    async def init(self) -> bool:
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        if not config:
            self.logger.error("OneDrive config not found")
            return False

        self.config = {"credentials": config}
        auth_config = config.get("auth", {})
        try:
            self.credential = graph_credential(auth_config)
        except ValueError as credentials_error:
            self.logger.error(f"❌ {credentials_error}")
            raise

        # Pre-initialize the credential to establish HTTP session
        # This prevents "HTTP transport has already been closed" errors
        try:
            await self.credential.get_token("https://graph.microsoft.com/.default")
            self.logger.info("✅ Credential initialized and HTTP session established")
        except Exception as token_error:
            self.logger.error(f"❌ Failed to initialize credential: {token_error}")
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title="OneDrive authentication failed",
                message=(
                    "Unable to authenticate using current credentials. Please verify the connector authentication credentials."
                ),
                payload={
                    "connector_id": self.connector_id,
                    "connector_name": self.connector_name.value,
                    "connector_scope": self.scope,
                },
                recipient_user_ids=[self.created_by],
            )
            raise ValueError(f"Failed to initialize OneDrive credential: {sanitize_azure_error(token_error)}")

        self.client = GraphServiceClient(
            request_adapter=credential_graph_adapter(self.credential, resilience=self.resilience)
        )
        self.msgraph_client = MSGraphClient(self.connector_name, self.connector_id, self.client, self.logger)
        self.scope_reader = self._build_scope_reader(auth_config)
        return True

    def _build_scope_reader(self, auth_config: dict[str, Any]) -> SharePointPermissionScopeReader | None:
        """A reader of SharePoint unique permissions, when a usable certificate is configured."""
        if not has_certificate_fields(auth_config):
            self.logger.info(
                "No client certificate configured: every OneDrive item keeps the access list OneDrive reports "
                "for it, with no inheritance from its folder. Upload a certificate and grant the SharePoint "
                "Sites.Read.All application permission to have items inherit their folder's access."
            )
            return None
        pem = certificate_pem(auth_config)
        if pem is None:
            self.logger.warning(
                f"⚠️ {certificate_problem(auth_config)} Every OneDrive item keeps the access list OneDrive "
                "reports for it, with no inheritance from its folder."
            )
            return None
        tenant_id, client_id = auth_config["tenantId"], auth_config["clientId"]

        async def sharepoint_token(resource: str) -> SharePointToken:
            # A fresh credential per token: one kept across runs days apart can find its transport closed.
            async with CertificateCredential(tenant_id=tenant_id, client_id=client_id, certificate_data=pem) as credential:
                token = await credential.get_token(f"{resource}/.default")
            return SharePointToken(token=token.token, expires_on=token.expires_on)

        return SharePointPermissionScopeReader(sharepoint_token, self.rate_limiter)

    def _reset_permission_scopes(self) -> None:
        """Forget what SharePoint said about unique permissions, at the start of a run."""
        # Per drive, for this run; None when it couldn't be read.
        self._drive_scopes: dict[str, ListUniquePermissions | None] = {}
        self._unified_groups: dict[str, bool | None] = {}
        self._m365_group_owners: dict[str, list[AppUser]] = {}
        # Drives that had a record written this run without knowing whether it inherits.
        self._item_acl_drives: set[str] = set()
        # Set once SharePoint refuses the app itself; no list is asked again this run.
        self._sharepoint_refusal: str | None = None
        self._unreadable_drives_logged: set[str] = set()
        # What SharePoint said to the certificate this run; None when it wasn't asked.
        self._sharepoint_health: str | None = None

    async def _collect_action_items(self) -> None:
        """Set what needs the admin's attention after this run, which the runner stores with its outcome.

        What SharePoint said is kept from run to run: a run that didn't ask it leaves the card as it was.
        """
        try:
            auth_config = getattr(self, "config", {}).get("credentials", {}).get("auth", {})
            items = onedrive_config_action_items(auth_config)
            if self.scope_reader is None:
                self.last_action_items = items
                return
            key = generate_record_sync_point_key("permissionNotices", "connector", "sharepoint")
            health = self._sharepoint_health
            if health is None:
                health = (await self.drive_delta_sync_point.read_sync_point(key) or {}).get("health")
            else:
                await self.drive_delta_sync_point.update_sync_point(key, {"health": health})
            if health == SHAREPOINT_HEALTH_REFUSED:
                items.append(ActionItem(
                    code="sharepoint_refused",
                    severity="error",
                    title="SharePoint refused the app",
                    message=(
                        "Grant the app the Sites.Read.All application permission of the SharePoint API with admin "
                        "consent, and check that the certificate uploaded here is registered on the app and has "
                        "not expired."
                    ),
                    action="authenticate",
                    docs_url=CERTIFICATE_SETUP_DOCS_URL,
                ))
            elif health == SHAREPOINT_HEALTH_FORBIDDEN:
                items.append(ActionItem(
                    code="sharepoint_permission_missing",
                    severity="error",
                    title="Grant the SharePoint permission",
                    message=(
                        "Grant the app the Sites.Read.All application permission of the SharePoint API (not "
                        "Microsoft Graph) with admin consent."
                    ),
                    docs_url=CERTIFICATE_SETUP_DOCS_URL,
                ))
            self.last_action_items = items
        except Exception as e:
            self.logger.debug(f"Could not work out the connector's action items: {e}")

    async def _remind_about_certificate(self) -> None:
        """Remind the admin of a connector without a certificate what one would add, at most once a week.

        From any run, scheduled ones included, so the admin hears of it without opening the
        connector; the time it was last sent is kept in a sync point, so restarts don't repeat it.
        """
        key = generate_record_sync_point_key("permissionNotices", "connector", "certificate")
        try:
            auth_config = getattr(self, "config", {}).get("credentials", {}).get("auth", {})
            if self.scope_reader is not None or has_certificate_fields(auth_config):
                return
            last_sent = (await self.drive_delta_sync_point.read_sync_point(key) or {}).get("lastSentAt")
            now = get_epoch_timestamp_in_ms()
            if isinstance(last_sent, (int, float)) and now - last_sent < CERTIFICATE_REMINDER_INTERVAL_MS:
                return
            outcome = await self.notify_and_wait(
                type=NotificationType.CONNECTOR_INFO,
                severity=NotificationSeverity.INFO,
                title="OneDrive: switch to certificate sign-in",
                message=(
                    "Recommended: upload a client certificate and its private key on the connector, and grant the "
                    "app the Sites.Read.All application permission of the SharePoint API. The connector page links "
                    "to the steps."
                ),
                payload={
                    "connector_id": self.connector_id,
                    "connector_name": self.connector_name.value,
                    "connector_scope": self.scope,
                },
                recipient_user_ids=[self.created_by],
            )
            if outcome is NotificationOutcome.SENT:
                await self.drive_delta_sync_point.update_sync_point(key, {"lastSentAt": now})
        except Exception as e:
            self.logger.debug(f"The certificate reminder was not sent: {e}")

    async def _note_sharepoint_refusal(self, error: Exception) -> None:
        if self._sharepoint_refusal is not None:
            return
        self._sharepoint_refusal = str(error)
        self._sharepoint_health = SHAREPOINT_HEALTH_REFUSED
        self.logger.warning(
            f"⚠️ SharePoint refused the app (no Sites.Read.All grant in its token, or a certificate it doesn't "
            f"accept), so for the rest of this run OneDrive items "
            f"keep the access list OneDrive reports for each, with no inheritance from their folder: {error}"
        )
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.WARNING,
            title="OneDrive can't read inherited permissions",
            message=(
                "SharePoint refused the app. Grant it the Sites.Read.All application permission of the SharePoint "
                "API with admin consent, and check that the certificate uploaded to the connector is registered on "
                "the app and has not expired."
            ),
            payload={
                "connector_id": self.connector_id,
                "connector_name": self.connector_name.value,
                "connector_scope": self.scope,
            },
            recipient_user_ids=[self.created_by],
        )

    async def _notify_sharepoint_permission_missing(self) -> None:
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.WARNING,
            title="OneDrive can't read inherited permissions",
            message=(
                "SharePoint denied the app access to OneDrive sites. Grant the app the Sites.Read.All application "
                "permission of the SharePoint API (not Microsoft Graph) with admin consent."
            ),
            payload={
                "connector_id": self.connector_id,
                "connector_name": self.connector_name.value,
                "connector_scope": self.scope,
            },
            recipient_user_ids=[self.created_by],
        )

    def _queue_unknown_inheritance(self, drive_id: str | None, item_id: str | None) -> None:
        if not (drive_id and item_id):
            return
        unknown = self._items_without_known_inheritance.setdefault(drive_id, set())
        # One past the limit is enough to tell the drive needs a full rewrite instead.
        if len(unknown) <= MAX_RECHECK_ITEMS:
            unknown.add(item_id)

    async def _out_of_scope_update(self, item: DriveItem, *, known_stored: bool) -> RecordUpdate | None:
        """What an item the sync leaves out means for its record: one stored from when it was in scope (a rename, say)
        leaves like a deleted one, as its access is no longer kept up to date. None when nothing is stored."""
        # A failed read must raise: None would read as "nothing stored", and the page is saved past the item.
        if not known_stored and await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, item.id, raise_on_error=True
        ) is None:
            return None
        return RecordUpdate(
            record=None,
            external_record_id=item.id,
            is_new=False,
            is_updated=False,
            is_deleted=True,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False
        )

    def _pass_over_change(self) -> None:
        """Count a change the drive's sync goes on without: delta names the item again only once it changes, so the run
        ends ``partial`` and says so. Outside a run (a reindex) it counts nothing."""
        before = unread_parts()
        note_unread_parts()
        self._changes_passed_over += unread_parts() - before

    async def _process_delta_item(
        self,
        item: DriveItem,
        *,
        hold_page_on_incomplete_walk: bool = True,
        unresolved_access: list[str] | None = None,
        sync_filters: FilterCollection | None = None,
        known_stored: bool = False,
    ) -> Optional[RecordUpdate]:
        """
        Process a single delta item and detect changes. ``sync_filters`` are the instance's own unless given;
        ``known_stored``: the caller holds the item's record, so one out of scope is not looked up first.

        Returns:
            RecordUpdate object containing the record and change information; None when the item
            is out of the sync's scope and nothing is stored for it, or it could not be processed
        """
        try:
            # Before the filters: OneDrive for Business sends deleted items without a
            # name or dates, which the filters would read as "doesn't match" and skip.
            if hasattr(item, 'deleted') and item.deleted is not None:
                self.logger.debug(f"Item {item.id} has been deleted")
                return RecordUpdate(
                    record=None,
                    external_record_id=item.id,
                    is_new=False,
                    is_updated=False,
                    is_deleted=True,
                    metadata_changed=False,
                    content_changed=False,
                    permissions_changed=False
                )

            if not self._pass_date_filters(item, sync_filters):
                self.logger.debug(f"Skipping item {item.name} (ID: {item.id}) due to date filters.")
                self.progress.note_filtered("date")
                return await self._out_of_scope_update(item, known_stored=known_stored)

            if not self._pass_extension_filter(item, sync_filters):
                self.logger.debug(f"Skipping item {item.name} (ID: {item.id}) due to extention filters.")
                self.progress.note_filtered("extension")
                return await self._out_of_scope_update(item, known_stored=known_stored)

            # A file with no extension is not synced, whatever the filters.
            if item.folder is None and "." not in item.name:
                return await self._out_of_scope_update(item, known_stored=known_stored)

            # Get existing record if any
            existing_record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, item.id
            )
            existing_file_record = None
            if existing_record:
                try:
                    existing_file_record = await self.data_entities_processor.get_file_record_by_id(existing_record.id)
                except GraphQueryError as read_error:
                    # Without the stored hashes a content change can't be seen, so read the page again.
                    if hold_page_on_incomplete_walk:
                        raise DrivePageIncompleteError(
                            f"stored file record of item {item.id} could not be read"
                        ) from read_error
                    raise


            # Detect changes
            # An item back from the recycle bin is written as new: only that write takes its record out of our trash.
            is_new = existing_record is None or in_connector_trash(existing_record)
            is_updated = False
            metadata_changed = False
            content_changed = False
            permissions_changed = False
            is_shared_folder = False
            is_shared_folder = (
                item.folder is not None and  # It's a folder
                hasattr(item, 'shared') and item.shared is not None  # Has shared property
            )

            if not is_new:
                # Check for metadata changes
                if (existing_record.external_revision_id != item.e_tag or
                    existing_record.record_name != item.name or
                    existing_record.updated_at != int(item.last_modified_date_time.timestamp() * 1000)):
                    metadata_changed = True
                    is_updated = True


                if existing_file_record:
                    # Check for content changes (different hash)
                    if item.file and hasattr(item.file, 'hashes'):
                        current_hash = item.file.hashes.quick_xor_hash if item.file.hashes else None
                        if existing_file_record.quick_xor_hash != current_hash:
                            content_changed = True
                            is_updated = True

            # Create/update file record
            signed_url = None
            if item.file is not None:
                signed_url = await self.msgraph_client.get_signed_url(
                    item.parent_reference.drive_id,
                    item.id,
                )

            is_shared = hasattr(item, 'shared') and item.shared is not None

            file_record = FileRecord(
                id=existing_record.id if existing_record else str(uuid.uuid4()),
                record_name=item.name,
                record_type=RecordType.FILE,
                record_group_type=RecordGroupType.DRIVE,
                parent_record_type=RecordType.FILE,
                external_record_id=item.id,
                external_revision_id=item.e_tag,
                version=0 if is_new else existing_record.version + 1,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                created_at=int(item.created_date_time.timestamp() * 1000),
                updated_at=int(item.last_modified_date_time.timestamp() * 1000),
                source_created_at=int(item.created_date_time.timestamp() * 1000),
                source_updated_at=int(item.last_modified_date_time.timestamp() * 1000),
                weburl=item.web_url,
                signed_url=signed_url,
                is_shared=is_shared,
                mime_type=item.file.mime_type if item.file else MimeTypes.FOLDER.value,
                parent_external_record_id=item.parent_reference.id if item.parent_reference else None,
                external_record_group_id=item.parent_reference.drive_id if item.parent_reference else None,
                size_in_bytes=item.size,
                is_file=item.folder is None,
                extension=item.name.split(".")[-1] if "." in item.name else None,
                path=item.parent_reference.path if item.parent_reference else None,
                etag=item.e_tag,
                ctag=item.c_tag,
                quick_xor_hash=item.file.hashes.quick_xor_hash if item.file and item.file.hashes else None,
                crc32_hash=item.file.hashes.crc32_hash if item.file and item.file.hashes else None,
                sha1_hash=item.file.hashes.sha1_hash if item.file and item.file.hashes else None,
                sha256_hash=item.file.hashes.sha256_hash if item.file and item.file.hashes else None,
                authored_by=source_person(item.created_by),
                last_modified_by=source_person(item.last_modified_by),
            )
            held = held_metadata(existing_record)
            fields = await self._metadata_reader().fields_for(
                item.parent_reference.drive_id if item.parent_reference else "",
                item.id,
                held,
                changed=file_record.is_file and (is_new or metadata_changed or content_changed),
            )
            if apply_source_metadata(file_record, existing_record, fields):
                is_updated = True
                metadata_changed = True

            permission_failure = None
            # An item that inherits has no grants of its own: Graph would list its parent's.
            inheritance = await self._inherits_parent_access(item)
            inherits = inheritance is True
            permission_result = []
            if not inherits:
                try:
                    permission_result = await self.msgraph_client.get_file_permission(
                        item.parent_reference.drive_id if item.parent_reference else None,
                        item.id,
                        raise_on_error=True,
                    )
                except Exception as read_error:
                    permission_failure = _read_failure(f"permissions of item {item.id}", read_error)
                    self.logger.warning(str(permission_failure))
                    file_record.adds_permissions = True     # what it has stored stays, and was not read

            if permission_failure and is_new:
                # A new file saved with no access stays that way until it next changes.
                if not permission_failure.permanent and hold_page_on_incomplete_walk:
                    raise DrivePageIncompleteError(f"access of new item {item.id} could not be read")
                if unresolved_access is not None:
                    unresolved_access.append(item.id)

            unread_owners: list[GraphReadFailedError] = []
            try:
                new_permissions = await self._convert_to_permissions(permission_result, unread_owners=unread_owners)
            except Exception as state_error:
                # The account state could not be read, so no grant can be judged: the page is read again rather than
                # moved past an item it did not save, which an unchanged item never brings back.
                if hold_page_on_incomplete_walk:
                    raise DrivePageIncompleteError(f"account state for item {item.id} could not be read") from state_error
                raise
            if unread_owners:
                # Some groups' owners could not be read. The page is read again while that may help; then the item is
                # saved with its other grants, and its access is read again on later runs until they can be read.
                if hold_page_on_incomplete_walk and not all(failure.permanent for failure in unread_owners):
                    raise DrivePageIncompleteError(f"who item {item.id} is shared with could not be read") from unread_owners[0]
                if unresolved_access is None:
                    raise unread_owners[0]  # a reindex: the item keeps its stored access
                self.logger.warning(f"Item {item.id}: {unread_owners[0]}; saved without that share, to be read again")
                unresolved_access.append(item.id)

            if permission_failure is None:
                # Graph's list is the item's whole effective access and does not say which
                # grants were inherited. Only SharePoint's unique-permission flag does:
                # matching the parent is not inheritance, a later parent share would leak in.
                file_record.inherit_permissions = inherits
                file_record.rewrite_permissions = True
                permissions_changed = True
                if existing_record:
                    is_updated = True
            elif inheritance is False and self.scope_reader is not None:
                # SharePoint says the item no longer takes its folder's access, often to narrow it.
                # A stored inherit edge would keep the folder's audience; without it the stored
                # grants (none, if it inherited) stand until its own list can be read.
                file_record.inherit_permissions = False
                if not is_new:
                    metadata_changed = True
                    is_updated = True
                    if unresolved_access is not None and item.id:
                        unresolved_access.append(item.id)
            else:
                file_record.inherit_permissions = await self.data_entities_processor.inheritance_when_unreadable(
                    CollectionNames.RECORDS.value, None if is_new else existing_record.id
                )

            if not is_new and existing_record.is_shared != is_shared_folder:
                metadata_changed = True
                is_updated = True
                if item.folder is not None:
                    # The walk runs only when the shared flag flips; saving the folder now
                    # would stop it from ever running again for the files it missed.
                    if permission_failure and not permission_failure.permanent and hold_page_on_incomplete_walk:
                        raise DrivePageIncompleteError(f"access of folder {item.id} could not be read")
                    walk = await self._update_folder_children_permissions(
                        drive_id=item.parent_reference.drive_id,
                        folder_id=item.id
                    )
                    if walk.temporary and hold_page_on_incomplete_walk:
                        raise DrivePageIncompleteError(f"access of some items inside folder {item.id} could not be read")
                    if unresolved_access is not None:
                        unresolved_access.extend(walk.hidden_items)
                    if permission_failure:
                        unresolved = [item.id, *walk.unread_items]
                        for unlisted_folder in walk.unlisted_folders:
                            unresolved.extend(r.external_record_id for r in await self._stored_descendants(unlisted_folder))
                        if unresolved_access is not None:
                            unresolved_access.extend(unresolved)
                        self.logger.warning(
                            f"❌ The access of folder {item.id} could not be read; {unresolved} keep their stored access "
                            "and are read again on later runs until it can be read."
                        )
                    elif not walk.complete:
                        await self._settle_unread_children(walk, item.id, new_permissions, unshared=existing_record.is_shared)


            return RecordUpdate(
                record=file_record,
                is_new=is_new,
                is_updated=is_updated and not is_new,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,
                permissions_changed=permissions_changed,
                # old_permissions=existing_record.permissions if existing_record else None,
                new_permissions=new_permissions
            )

        except DrivePageIncompleteError:
            raise
        except LicenceGateUnreadable as e:
            # Not dropped with the page saved past it: the page is read again, or the run stops.
            if hold_page_on_incomplete_walk:
                raise DrivePageIncompleteError(f"access limit unreadable for item {item.id}") from e
            raise
        except Exception as ex:
            if hold_page_on_incomplete_walk and self._may_pass(ex):
                # Not skipped with the page saved past it: delta lists the item again only once it changes.
                raise DrivePageIncompleteError(f"item {item.id} could not be processed just now") from ex
            log_skipped_part(self.logger, ex, f"❌ Error processing delta item {item.id}: {ex}")
            # Whatever access it has stored is read again, so a rewrite of the drive can't skip it.
            self._queue_unknown_inheritance(item.parent_reference.drive_id if item.parent_reference else None, item.id)
            await self._keep_stored_item(getattr(item, "id", None))
            self._pass_over_change()
            return None

    def _permissions_equal(self, old_perms: List[Permission], new_perms: List[Permission]) -> bool:
        """
        Compare two lists of permissions to detect changes.
        """
        if len(old_perms) != len(new_perms):
            return False

        # Create sets of permission tuples for comparison
        old_set = {(p.external_id, p.email, p.type, p.entity_type) for p in old_perms}
        new_set = {(p.external_id, p.email, p.type, p.entity_type) for p in new_perms}

        return old_set == new_set

    def _pass_date_filters(self, item: DriveItem, filters: FilterCollection | None = None) -> bool:
        """
        Checks if the DriveItem passes the CREATED and MODIFIED date filters (this instance's own unless given).
        Relies on client-side filtering since OneDrive Delta API does not support $filter.
        """
        sync_filters = self.sync_filters if filters is None else filters
        # 1. ALWAYS Allow Folders
        # We must sync folders regardless of date to ensure the directory structure
        # exists for any new files that might be inside them.
        if item.folder is not None:
            return True

        # 2. Check Created Date Filter
        created_filter = sync_filters.get(SyncFilterKey.CREATED)
        if created_filter:
            created_after_iso, created_before_iso = created_filter.get_datetime_iso()

            # Use _parse_datetime to get millisecond timestamps for easy comparison
            item_ts = self._parse_datetime(item.created_date_time)
            start_ts = self._parse_datetime(created_after_iso)
            end_ts = self._parse_datetime(created_before_iso)

            if item_ts is not None:
                if start_ts and item_ts < start_ts:
                    return False
                if end_ts and item_ts > end_ts:
                    return False

        # 3. Check Modified Date Filter
        modified_filter = sync_filters.get(SyncFilterKey.MODIFIED)
        if modified_filter:
            modified_after_iso, modified_before_iso = modified_filter.get_datetime_iso()

            # Use _parse_datetime to get millisecond timestamps
            item_ts = self._parse_datetime(item.last_modified_date_time)
            start_ts = self._parse_datetime(modified_after_iso)
            end_ts = self._parse_datetime(modified_before_iso)

            if item_ts is not None:
                if start_ts and item_ts < start_ts:
                    return False
                if end_ts and item_ts > end_ts:
                    return False

        return True

    def _pass_extension_filter(self, item: DriveItem, filters: FilterCollection | None = None) -> bool:
        """
        Checks if the DriveItem passes the file extensions filter (this instance's own unless given).

        For MULTISELECT filters:
        - Operator IN: Only allow files with extensions in the selected list
        - Operator NOT_IN: Allow files with extensions NOT in the selected list

        Folders always pass this filter to maintain directory structure.
        """
        # 1. ALWAYS Allow Folders
        if item.folder is not None:
            return True

        # 2. Get the extensions filter
        sync_filters = self.sync_filters if filters is None else filters
        extensions_filter = sync_filters.get(SyncFilterKey.FILE_EXTENSIONS)

        # If no filter configured or filter is empty, allow all files
        if extensions_filter is None or extensions_filter.is_empty():
            return True

        # 3. Get the file extension from the item
        # The extension is stored without the dot (e.g., "pdf", "docx")
        file_extension = None
        if item.name and "." in item.name:
            file_extension = item.name.rsplit(".", 1)[-1].lower()

        # Files without extensions: behavior depends on operator
        # If using IN operator and file has no extension, it won't match any allowed extensions
        # If using NOT_IN operator and file has no extension, it passes (not in excluded list)
        if file_extension is None:
            operator = extensions_filter.get_operator()
            operator_str = operator.value if hasattr(operator, 'value') else str(operator)
            if operator_str == FilterOperator.NOT_IN:
                return True
            return False

        # 4. Get the list of extensions from the filter value
        allowed_extensions = extensions_filter.value
        if not isinstance(allowed_extensions, list):
            return True  # Invalid filter value, allow the file

        # Normalize extensions (lowercase, without dots)
        normalized_extensions = [ext.lower().lstrip(".") for ext in allowed_extensions]

        # 5. Apply the filter based on operator
        operator = extensions_filter.get_operator()
        operator_str = operator.value if hasattr(operator, 'value') else str(operator)

        if operator_str == FilterOperator.IN:
            # Only allow files with extensions in the list
            return file_extension in normalized_extensions
        elif operator_str == FilterOperator.NOT_IN:
            # Allow files with extensions NOT in the list
            return file_extension not in normalized_extensions

        # Unknown operator, default to allowing the file
        return True

    async def _process_delta_items_generator(
        self,
        delta_items: List[dict],
        *,
        hold_page_on_incomplete_walk: bool = True,
        unresolved_access: list[str] | None = None,
    ) -> AsyncGenerator[Tuple[FileRecord, List[Permission], RecordUpdate], None]:
        """
        Process delta items and yield records with their permissions.
        This allows non-blocking processing of large datasets.

        Yields:
            Tuple of (FileRecord, List[Permission], RecordUpdate)
        """
        for item in delta_items:
            try:
                record_update = await self._process_delta_item(
                    item, hold_page_on_incomplete_walk=hold_page_on_incomplete_walk, unresolved_access=unresolved_access
                )

                if record_update:
                    if record_update.is_deleted:
                        # For deleted items, yield with empty permissions
                        yield (None, [], record_update)
                    elif record_update.record:
                        files_disabled = not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
                        shared_disabled = record_update.record.is_shared and not self.indexing_filters.is_enabled(IndexingFilterKey.SHARED, default=True)

                        if files_disabled or shared_disabled:
                            record_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value


                        yield (record_update.record, record_update.new_permissions or [], record_update)

                # Allow other tasks to run
                await asyncio.sleep(0)

            except (DrivePageIncompleteError, LicenceGateUnreadable):
                raise
            except Exception as e:
                log_skipped_part(self.logger, e, f"❌ Error processing item in generator: {e}")
                await self._keep_stored_item(getattr(item, "id", None))
                self._pass_over_change()
                continue

    async def _stored_descendants(self, folder_id: str) -> list[Record]:
        # get_records_by_parent returns base Records, which carry no is_file, so every
        # child is looked up in turn; a file simply has no children.
        found: list[Record] = []
        seen = {folder_id}
        pending = [folder_id]
        while pending:
            children = await self.data_entities_processor.get_records_by_parent(self.connector_id, pending.pop())
            for child in children:
                if child.external_record_id in seen:
                    continue
                seen.add(child.external_record_id)
                found.append(child)
                pending.append(child.external_record_id)
        return found

    def _may_pass(self, error: Exception) -> bool:
        """Whether reading the page again may bring the change through. ``retry_later`` knows a store that did not answer;
        the store itself knows a write that lost to another writer or ran out of time waiting for its lock."""
        processor = self.data_entities_processor
        return retry_later(error) or is_retryable(processor, error) or is_timeout(processor, error, explicit=True)

    async def _handle_record_updates(self, record_update: RecordUpdate, *, hold_page_on_failure: bool = False) -> None:
        """
        Handle different types of record updates (new, updated, deleted).
        Publishes appropriate events based on the type of change.

        With ``hold_page_on_failure``, a store that could not answer just now raises DrivePageIncompleteError, so the
        page is read again; any other failure is logged and the change is left out. A failed look-up of a deleted
        item holds the page whatever the error: it says nothing about the item, and delta reports a deletion once.
        """
        looking_up = record_update.is_deleted
        try:
            if record_update.is_deleted:
                # A failed read must raise: None would read as "already gone", and the page is saved past the item.
                dbRecord = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, record_update.external_record_id, raise_on_error=True
                )
                if dbRecord:
                    looking_up = False
                    await self.data_entities_processor.on_record_deleted(
                        record_id=dbRecord.id
                    )

            elif record_update.is_new:
                # Handle new record - this will be done through the normal flow
                self.logger.debug(f"New record detected: {record_update.record.record_name}")

            elif record_update.is_updated:
                # Handle updates based on what changed
                if record_update.metadata_changed:
                    self.logger.debug(f"Metadata changed for record: {record_update.record.record_name}")
                    record = record_update.record
                    if record_update.content_changed and isinstance(record, FileRecord):
                        # The content write below stores the hash: stored here, a page read again because that write failed
                        # would see the new hash and leave the old text in search.
                        record = record.model_copy(update={"quick_xor_hash": None})
                    await self.data_entities_processor.on_record_metadata_update(
                        record, content_follows=record_update.content_changed
                    )

                if record_update.permissions_changed:
                    self.logger.debug(f"Permissions changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_updated_record_permissions(
                        record_update.record,
                        record_update.new_permissions
                    )

                if record_update.content_changed:
                    self.logger.debug(f"Content changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_record_content_update(record_update.record)

        except Exception as e:
            if hold_page_on_failure and (looking_up or self._may_pass(e)):
                raise DrivePageIncompleteError(
                    f"the change of item {record_update.external_record_id} could not be saved just now"
                ) from e
            log_skipped_part(self.logger, e, f"❌ Error handling record updates: {e}")
            self._pass_over_record(record_update.record)

    async def _save_new_records(self, records: list[tuple[FileRecord, list[Permission]]], *, hold_page_on_failure: bool) -> None:
        """Save a batch of a delta page. With ``hold_page_on_failure`` a batch that fails raises DrivePageIncompleteError, so
        the page is read again; without, its files are saved one by one and only those that still fail are left out. A store
        that does not answer, or times out on every one of several files, holds the page however often it was tried: that
        is no fault of a file."""
        try:
            await self._save_and_count_refused(records, sent_again_if_failed=not hold_page_on_failure)
            return
        except Exception as e:
            if hold_page_on_failure:
                raise DrivePageIncompleteError("new items could not be saved just now") from e
            self.logger.warning("OneDrive items could not be saved together; saving them one by one: %s", failure_reason(e))
        failed: list[tuple[Record, Exception]] = []
        for tried, (record, permissions) in enumerate(records, start=1):
            try:
                await self._save_and_count_refused([(record, permissions)])
            except Exception as e:
                if classify_error(e) == "unavailable":
                    note_failed_records(len(records) - tried)
                    raise DrivePageIncompleteError("new items could not be saved: the store does not answer") from e
                failed.append((record, e))
        # One file that always times out must not hold its drive for good; the store is at fault when none gets through.
        # A write that lost to another writer is about its rows, not the store, however many files it happens to.
        if len(failed) == len(records) > 1 and all(self._may_pass(e) and not is_write_conflict(e) for _, e in failed):
            raise DrivePageIncompleteError("new items could not be saved: the store times out") from failed[0][1]
        for record, e in failed:
            log_skipped_part(self.logger, e, f"❌ Item {record.external_record_id} could not be saved; the sync goes on without it")
            self._pass_over_record(record)

    async def _save_and_count_refused(
        self, records: list[tuple[FileRecord, list[Permission]]], *, sent_again_if_failed: bool = False,
    ) -> None:
        """Save new files. One the schema refuses is left out without an error, so it is passed over here."""
        refused = set((await self.data_entities_processor.on_new_records(
            records, report=True, sent_again_if_failed=sent_again_if_failed,
        )).quarantined)
        for record, _ in records:
            if record.id in refused:
                self._pass_over_record(record)

    def _pass_over_record(self, record: Record | None) -> None:
        # The same run can read a drive twice (a change of how its access is stored): one file counts once.
        item = (record.external_record_group_id, record.external_record_id) if record is not None else None
        if item is None or item not in self._records_passed_over:
            self._pass_over_change()
        if record is not None:
            self._records_passed_over.add(item)
            self._queue_unknown_inheritance(record.external_record_group_id, record.external_record_id)
            if record.id:
                self._keep_stored_record(record.id)

    async def _run_sync_with_yield(self, user_id: str) -> None:
        """
        Synchronizes drive contents using delta API with yielding for non-blocking operation.

        Args:
            user_id: The user identifier
        """
        try:
            self.logger.debug(f"Starting sync for user {user_id}")

            # Get current sync state
            root_url = f"/users/{user_id}/drive/root/delta"
            sync_point_key = generate_record_sync_point_key(RecordType.DRIVE.value, "users", user_id)
            sync_point = await self.drive_delta_sync_point.read_sync_point(sync_point_key)
            pending_access: list[str] = []
            if sync_point and sync_point.get('pendingAccessReads'):
                pending_access = await self._retry_pending_access_reads(sync_point['pendingAccessReads'], sync_point_key)

            # Create RecordGroup if sync_point doesn't exist (first sync)
            if not sync_point:
                drive = None
                try:
                    # Get user drive information
                    drive = await self.msgraph_client.get_user_drive(user_id)
                    # Get user info (email and display name)
                    user_info = await self.msgraph_client.get_user_info(user_id)

                    if user_info:
                        # Create RecordGroup for the user's OneDrive
                        display_name = user_info.get('display_name')
                        user_email = user_info.get('email', user_id)

                        if display_name:
                            record_group_name = f"{display_name}'s OneDrive"
                        else:
                            record_group_name = f"OneDrive - {user_email}"

                        record_group = RecordGroup(
                            external_group_id=drive.id,
                            name=record_group_name,
                            group_type=RecordGroupType.DRIVE,
                            connector_name=self.connector_name,
                            connector_id=self.connector_id,
                            web_url=getattr(drive, 'web_url', None),
                            description=f"OneDrive for {display_name or user_email}",
                        )

                        # The object id lets a re-used address's new holder keep their own drive (see SourceAccounts).
                        owner_permission = Permission(
                            email=user_email,
                            external_id=user_id,
                            type=PermissionType.OWNER,
                            entity_type=EntityType.USER
                        )

                        # Save the RecordGroup
                        await self.data_entities_processor.on_new_record_groups([(record_group, [owner_permission])])
                        self.logger.debug(f"Created RecordGroup for user {user_id} with drive ID {drive.id}")
                    else:
                        self.logger.warning(f"Could not fetch user info for {user_id}, skipping RecordGroup creation")
                        await self._keep_stored_record_group(getattr(drive, "id", None))
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error creating RecordGroup for user {user_id}: {e}")
                    # Continue with sync even if RecordGroup creation fails
                    await self._keep_stored_record_group(getattr(drive, "id", None) or self._user_drive_ids.get(user_id))

            # A next link is there only while a pass over the changes was cut short: reading goes on from it. From the delta
            # link the pages before it would be read again, and a page that keeps failing would never use up its attempts,
            # as each page read before it starts the count again.
            resume_link = sync_point.get('nextLink') if sync_point else None
            delta_link = sync_point.get('deltaLink') if sync_point else None
            url = resume_link or delta_link
            enumerates_drive = not url
            whole_drive = "{+baseurl}" + root_url
            if not url:
                url = whole_drive
            # Graph answers a delta link with the sharing-changes preference only if the link was made
            # with it (410 Resync required otherwise), so the preference follows the link.
            sharing_changes = bool(sync_point and sync_point.get("sharingChanges"))
            if enumerates_drive and self.scope_reader is not None:
                sharing_changes = True
                await self.drive_delta_sync_point.update_sync_point(sync_point_key, {"sharingChanges": True})

            drive_id = await self._user_drive_id(user_id)
            if drive_id:
                self._drives_read[drive_id] = user_id
            permission_state: dict[str, Any] = {}
            if drive_id:
                try:
                    permission_key = _drive_permissions_key(drive_id)
                    permission_state = await self.drive_delta_sync_point.read_sync_point(permission_key) or {}
                    if enumerates_drive and self.scope_reader is not None:
                        # A first sync reads every item, so with a certificate it leaves the drive in inheritance mode.
                        permission_state["enumerating"] = True
                        await self.drive_delta_sync_point.update_sync_point(permission_key, {"enumerating": True})
                except Exception as e:
                    # The drive still syncs; how its records were written is brought up to date on a later run.
                    self.logger.warning(f"⚠️ Could not read how user {user_id}'s OneDrive records were written: {e}")
                    drive_id = None

            try:
                if drive_id and permission_state.get("recheck") and self.scope_reader is not None:
                    try:
                        await self._recheck_item_access(drive_id, permission_state)
                    except Exception as e:
                        self.logger.warning(f"⚠️ Could not read again the access of queued items of OneDrive {drive_id}: {e}")

                pending_access = await self._sync_delta_pages(
                    user_id,
                    url,
                    _DeltaCursor(
                        key=sync_point_key,
                        next_field="nextLink",
                        held_field="heldPage",
                        held_attempts_field="heldPageAttempts",
                        delta_field="deltaLink",
                        state=sync_point or {},
                    ),
                    pending_access,
                    show_sharing_changes=sharing_changes,
                    if_expired=[
                        *([delta_link] if resume_link and delta_link else []), *([] if enumerates_drive else [whole_drive]),
                    ],
                )

                if drive_id:
                    await self._verify_scanned_inheritance(drive_id)
                    await self._settle_permission_mode(user_id, drive_id, permission_state, pending_access)
            finally:
                if drive_id:
                    self._forget_drive_scope(drive_id)
                    try:
                        await self._save_items_without_known_inheritance(drive_id)
                    except Exception as e:
                        log_skipped_part(self.logger, e, f"❌ Could not queue items of OneDrive {drive_id} to be read again: {e}")

            self.logger.info(f"Completed delta sync for user {user_id}")

        except Exception as ex:
            self.logger.debug(f"❌ Error in delta sync for user {user_id}: {ex}")
            raise

    async def _sync_delta_pages(
        self, user_id: str, url: str, cursor: "_DeltaCursor", pending_access: list[str], *, show_sharing_changes: bool = False,
        if_expired: list[str] | None = None,
    ) -> list[str]:
        """Read a drive's delta pages from ``url`` and apply them; returns the items whose access is still to be read.
        ``if_expired``: the links to start from, in turn, when Graph no longer knows ``url``. The last one lists the whole
        drive, which reports no deletions: what the drive no longer has is then removed before the new link is saved, also
        by a later run that goes on with that listing (``fullListing``). What is still unsettled after the last attempt is
        asked about by every later run (``unconfirmedDeletions``)."""
        sync_point_key = generate_record_sync_point_key(RecordType.DRIVE.value, "users", user_id)
        batch_records = []
        batch_count = 0
        removal_due = bool(cursor.state.get("fullListing"))
        listed: set[str] = set()

        while True:
            # Fetch delta changes
            # An item that breaks inheritance changes only its sharing. While items are stored as
            # inheriting, delta must report that, or the item keeps its folder's audience.
            try:
                result = await self.msgraph_client.get_delta_response(url, show_sharing_changes=show_sharing_changes)
            except ODataError as e:
                if not if_expired or not is_expired_delta_link_error(e):
                    raise
                url, *if_expired = if_expired
                removal_due = removal_due or not if_expired
                self.logger.warning(
                    f"The saved position in user {user_id}'s OneDrive changes has expired; reading "
                    f"{'them again from the delta link' if if_expired else 'the whole drive again'}"
                )
                continue
            if_expired = None
            # Graph can send an empty page with a nextLink, and the last page of a
            # no-change sync is empty too; both links still have to be followed or saved.
            drive_items = result.get('drive_items') or []
            if removal_due:
                listed.update(item.id for item in drive_items if item.id)

            # A page held for a temporary failure is replayed a bounded number of
            # times, so one unreadable file can't stop this drive from syncing.
            attempts_so_far = cursor.held_attempts(url)
            unresolved_access: list[str] = []
            may_hold = attempts_so_far + 1 < MAX_PAGE_ATTEMPTS

            held_page = {cursor.held_field: url, cursor.held_attempts_field: attempts_so_far + 1}
            page_items = self._process_delta_items_generator(
                drive_items,
                hold_page_on_incomplete_walk=may_hold,
                unresolved_access=unresolved_access,
            )
            try:
                processed = [entry async for entry in page_items]
            except DrivePageIncompleteError:
                await self.drive_delta_sync_point.update_sync_point(cursor.key, sync_point_data=held_page)
                raise

            # Saved before any record: once one is stored, a replay no longer sees the
            # item as new, and a saved shared flag won't start the folder walk again.
            if unresolved_access:
                pending_access = sorted(set(pending_access) | set(unresolved_access))
                await self.drive_delta_sync_point.update_sync_point(
                    sync_point_key, sync_point_data={"pendingAccessReads": pending_access}
                )

            try:
                for file_record, permissions, record_update in processed:
                    # A deletion or an update is applied at once
                    if record_update.is_deleted or record_update.is_updated:
                        await self._handle_record_updates(record_update, hold_page_on_failure=may_hold)
                        continue

                    if file_record:
                        # Add to batch
                        batch_records.append((file_record, permissions))
                        batch_count += 1

                        # Process batch when it reaches the size limit
                        if batch_count >= self.batch_size:
                            await self._save_new_records(batch_records, hold_page_on_failure=may_hold)
                            batch_records = []
                            batch_count = 0

                            # Allow other operations to proceed
                            await asyncio.sleep(0.1)

                # Process remaining records in batch
                if batch_records:
                    await self._save_new_records(batch_records, hold_page_on_failure=may_hold)
                    batch_records = []
                    batch_count = 0
            except DrivePageIncompleteError:
                await self.drive_delta_sync_point.update_sync_point(cursor.key, sync_point_data=held_page)
                raise

            # Update sync state with next_link
            next_link = result.get('next_link')
            if next_link:
                await self.drive_delta_sync_point.update_sync_point(
                    cursor.key,
                    sync_point_data={
                        cursor.next_field: next_link,
                        cursor.held_field: None,
                        cursor.held_attempts_field: 0,
                        **({"fullListing": True} if removal_due else {}),
                        **cursor.on_progress,
                        **({"pendingAccessReads": pending_access} if cursor.key == sync_point_key else {}),
                    }
                )
                url = next_link
            else:
                if cursor.delta_field is None:
                    # This pass's delta link is not kept: the drive's own link stays the one
                    # to resume from, so changes made while this pass ran are still seen.
                    await self.drive_delta_sync_point.update_sync_point(
                        cursor.key,
                        sync_point_data={cursor.next_field: None, cursor.held_field: None, cursor.held_attempts_field: 0},
                    )
                    break
                # No more pages - store deltaLink and clear nextLink
                delta_link = result.get('delta_link', None)
                if not delta_link:
                    # Saving None would make the next run start a fresh delta, which
                    # never reports files deleted since the stored link.
                    self.logger.warning(f"Delta page for user {user_id} had neither a next nor a delta link; keeping the saved checkpoint")
                    break
                unconfirmed: list[str] | None = cursor.state.get("unconfirmedDeletions")
                if removal_due:
                    unconfirmed = await self._remove_unlisted_items(user_id, listed)
                    if unconfirmed and may_hold:
                        await self.drive_delta_sync_point.update_sync_point(cursor.key, sync_point_data=held_page)
                        raise DrivePageIncompleteError("some items the drive no longer lists could not be settled just now")
                    if unconfirmed:
                        note_unread_parts()
                elif unconfirmed:
                    unconfirmed = await self._ask_again_about_deletions(user_id, unconfirmed)
                await self.drive_delta_sync_point.update_sync_point(
                    cursor.key,
                    sync_point_data={
                        cursor.next_field: None,
                        cursor.delta_field: delta_link,
                        cursor.held_field: None,
                        cursor.held_attempts_field: 0,
                        **({"fullListing": None} if removal_due else {}),
                        **({"unconfirmedDeletions": unconfirmed} if unconfirmed is not None else {}),
                        **({"pendingAccessReads": pending_access} if cursor.key == sync_point_key else {}),
                    }
                )
                break
        return pending_access

    async def _ask_about_unlisted_item(self, drive_id: str, item_id: str) -> Unlisted:
        """Whether an item the drive no longer lists is gone: only a 404 says so, and only the item itself that it is not."""
        try:
            async with self.msgraph_client.rate_limiter:
                await self.msgraph_client.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id).get()
        except Exception as e:
            if getattr(e, "response_status_code", None) == HTTPStatus.NOT_FOUND:
                return Unlisted.GONE
            # A refusal (403) says no more about the item than no answer does.
            log_skipped_part(self.logger, e, "OneDrive item %s of drive %s is not listed any more and could not be checked", item_id, drive_id)
            return Unlisted.UNREAD
        return Unlisted.KEPT

    async def _ask_again_about_deletions(self, user_id: str, item_ids: list[str]) -> list[str]:
        """Settle the first ``MAX_UNCONFIRMED_DELETIONS_ASKED`` of the items an earlier listing left out without a clear
        answer. Returns those still open, the ones just asked about last. Never raises: the drive's changes go on."""
        drive_id = await self._user_drive_id(user_id)
        if drive_id is None:
            return item_ids
        still_open = item_ids[MAX_UNCONFIRMED_DELETIONS_ASKED:]
        for item_id in item_ids[:MAX_UNCONFIRMED_DELETIONS_ASKED]:
            try:
                record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, item_id, raise_on_error=True
                )
                if record is None or not is_live_record(record) or record.external_record_group_id != drive_id:
                    continue
                verdict = await self._ask_about_unlisted_item(drive_id, item_id)
                if verdict is Unlisted.GONE:
                    await self.data_entities_processor.on_record_deleted(record_id=record.id)
                elif verdict is Unlisted.UNREAD:
                    still_open.append(item_id)
            except Exception as e:
                log_skipped_part(self.logger, e, "OneDrive item %s of drive %s is not listed any more and could not be settled", item_id, drive_id)
                still_open.append(item_id)
        return still_open

    async def _remove_unlisted_items(self, user_id: str, listed: set[str]) -> list[str]:
        """Remove the drive's records a listing of the whole drive left out and Graph answers 404 for.
        Returns the items still to be settled (Graph answered neither with it nor 404, or it could not be removed):
        no later delta reports that deletion. A store that does not answer, or times out on every one of several, raises."""
        drive_id = await self._user_drive_id(user_id)
        if drive_id is None:
            # The new link is not saved, so the next run looks for them.
            raise DrivePageIncompleteError("what the drive no longer has could not be looked for: its id is not known")

        unsettled: list[str] = []
        gone = 0
        failed: list[Exception] = []

        async def probe(item_id: str) -> Unlisted:
            nonlocal gone
            verdict = await self._ask_about_unlisted_item(drive_id, item_id)
            if verdict is Unlisted.GONE:
                gone += 1
            elif verdict is Unlisted.UNREAD:
                unsettled.append(item_id)
            return verdict

        def not_removed(record: Record, error: Exception) -> None:
            if classify_error(error) == "unavailable":
                raise error
            unsettled.append(record.external_record_id)
            failed.append(error)
            log_skipped_part(self.logger, error, f"❌ Item {record.external_record_id} could not be removed")
            self._keep_stored_record(record.id)

        await DriveReconciler(self.data_entities_processor, self.connector_id, self.logger).remove_unlisted(
            drive_id, listed, probe, on_failure=not_removed
        )
        if len(failed) > 1 and len(failed) == gone and all(self._may_pass(e) and not is_write_conflict(e) for e in failed):
            raise DrivePageIncompleteError("what the drive no longer has could not be removed: the store times out") from failed[0]
        return unsettled

    async def _user_drive_id(self, user_id: str) -> str | None:
        """The id of a user's OneDrive, which keys what is stored about its permissions."""
        drive_id = self._user_drive_ids.get(user_id)
        if drive_id or self.msgraph_client is None:
            return drive_id
        try:
            drive = await self.msgraph_client.get_user_drive(user_id)
        except Exception as e:
            self.logger.warning(f"⚠️ Could not read the drive id of user {user_id}; its permission mode is left as stored: {e}")
            return None
        drive_id = getattr(drive, 'id', None)
        if isinstance(drive_id, str) and drive_id:
            self._user_drive_ids[user_id] = drive_id
            return drive_id
        return None

    async def _settle_permission_mode(
        self, user_id: str, drive_id: str, permission_state: dict[str, Any], pending_access: list[str]
    ) -> None:
        """After a drive's changes are applied, move it to inheritance mode when it can be.

        A drive whose stored records were written without SharePoint's answer (synced
        before a certificate was added) is enumerated once more, which rewrites every
        record knowing whether it inherits. Not while it reads no access (``_copies_no_source_access``): what such a
        run wrote says nothing about inheritance, and a full sync with a key starts the drive over.
        """
        if await self._copies_no_source_access():
            return
        permission_key = _drive_permissions_key(drive_id)
        if permission_state.get("enumerating") and not permission_state.get("migrationNextLink"):
            # A first sync, or a rewrite whose last step failed, has read every item; those it
            # couldn't tell are queued for recheck.
            await self._adopt_sharing_changes_link(user_id, drive_id, pending_access)
            await self._mark_inheritance_mode(drive_id, permission_state)
            return
        if self.scope_reader is None or (
            permission_state.get("mode") == PERMISSION_MODE_INHERITANCE and not permission_state.get("migrationNextLink")
        ):
            return
        if await self._get_drive_scope(drive_id) is None:
            return

        self.logger.info(
            f"Rewriting the stored access of every item of user {user_id}'s OneDrive so that items inherit "
            "their folder's access; this happens once."
        )
        start = permission_state.get("migrationNextLink") or ("{+baseurl}" + f"/users/{user_id}/drive/root/delta")
        permission_state["enumerating"] = True
        await self.drive_delta_sync_point.update_sync_point(
            permission_key, {"enumerating": True, "migrationNextLink": start}
        )
        try:
            await self._sync_delta_pages(
                user_id,
                start,
                _DeltaCursor(
                    key=permission_key,
                    next_field="migrationNextLink",
                    held_field="migrationHeldPage",
                    held_attempts_field="migrationHeldPageAttempts",
                    delta_field="migrationDeltaLink",
                    state=permission_state,
                    # Restarting from scratch is for a cursor that stopped working, not for failures spread over a long rewrite.
                    on_progress={"migrationFailures": 0},
                ),
                pending_access,
                show_sharing_changes=True,
            )
        except Exception as e:
            stored = await self.drive_delta_sync_point.read_sync_point(permission_key) or {}
            failures = int(stored.get("migrationFailures") or 0) + 1
            restart = failures >= MAX_PAGE_ATTEMPTS
            log_skipped_part(
                self.logger, e, f"❌ Rewriting the stored access of user {user_id}'s OneDrive stopped; it "
                f"{'starts over' if restart else 'resumes'} next run: {e}"
            )
            update: dict[str, Any] = (
                {"migrationFailures": 0, "migrationNextLink": None, "enumerating": False}
                if restart else {"migrationFailures": failures}
            )
            await self.drive_delta_sync_point.update_sync_point(permission_key, update)
            permission_state.update(update)
            return
        await self._adopt_sharing_changes_link(user_id, drive_id, pending_access)
        await self._verify_scanned_inheritance(drive_id)
        await self._mark_inheritance_mode(drive_id, permission_state)

    async def _adopt_sharing_changes_link(self, user_id: str, drive_id: str, pending_access: list[str]) -> None:
        """Make the rewrite's delta link the drive's, once the old link has been read to the end.

        The rewrite asked for sharing changes; a link made without that can't be asked for
        them. The old link is read once more first, so what changed or was deleted before
        the rewrite started is not lost; what it reads again is applied twice, harmlessly.
        """
        user_key = generate_record_sync_point_key(RecordType.DRIVE.value, "users", user_id)
        permission_key = _drive_permissions_key(drive_id)
        new_link = (await self.drive_delta_sync_point.read_sync_point(permission_key) or {}).get("migrationDeltaLink")
        current = await self.drive_delta_sync_point.read_sync_point(user_key) or {}
        if not new_link or current.get("sharingChanges"):
            # The drive's own link already reports sharing changes: it stays, as it was read last.
            await self.drive_delta_sync_point.update_sync_point(permission_key, {"migrationDeltaLink": None})
            return
        old_link = current.get("deltaLink") or current.get("nextLink")
        if old_link:
            await self._sync_delta_pages(
                user_id,
                old_link,
                _DeltaCursor(
                    key=user_key, next_field="nextLink", held_field="heldPage",
                    held_attempts_field="heldPageAttempts", delta_field="deltaLink",
                    # This run has asked about them already.
                    state={**current, "unconfirmedDeletions": None},
                ),
                pending_access,
            )
        await self.drive_delta_sync_point.update_sync_point(
            user_key, {"deltaLink": new_link, "nextLink": None, "sharingChanges": True}
        )
        await self.drive_delta_sync_point.update_sync_point(permission_key, {"migrationDeltaLink": None})

    async def _mark_inheritance_mode(self, drive_id: str, permission_state: dict[str, Any]) -> None:
        unknown = self._items_without_known_inheritance.get(drive_id, set())
        # Read again rather than taken from the start of the run: a reindex may have queued items since.
        stored = await self.drive_delta_sync_point.read_sync_point(_drive_permissions_key(drive_id)) or {}
        recheck = set(stored.get("recheck") or []) | unknown
        update: dict[str, Any] = {"enumerating": False, "migrationNextLink": None, "migrationFailures": 0}
        if len(recheck) <= MAX_RECHECK_ITEMS:
            update.update({"mode": PERMISSION_MODE_INHERITANCE, "recheck": sorted(recheck)})
        else:
            update.update({"mode": PERMISSION_MODE_ITEM_ACL, "recheck": []})
        await self.drive_delta_sync_point.update_sync_point(_drive_permissions_key(drive_id), update)
        permission_state.update(update)
        self._items_without_known_inheritance.pop(drive_id, None)
        if update["mode"] == PERMISSION_MODE_INHERITANCE:
            self.logger.debug(f"✅ OneDrive {drive_id}: items now inherit their folder's access")

    async def _save_items_without_known_inheritance(self, drive_id: str) -> None:
        """Queue the items written without knowing whether they inherit, to be read again.

        Only for a drive in (or moving to) inheritance mode: elsewhere every record
        carries its effective access anyway. Too many to queue, and the drive falls
        back to that mode, to be enumerated again once SharePoint can be read.
        """
        unknown = self._items_without_known_inheritance.pop(drive_id, None)
        if not unknown:
            return
        key = _drive_permissions_key(drive_id)
        state = await self.drive_delta_sync_point.read_sync_point(key) or {}
        if not (state.get("mode") == PERMISSION_MODE_INHERITANCE or state.get("enumerating")):
            return
        recheck = set(state.get("recheck") or []) | unknown
        if len(recheck) <= MAX_RECHECK_ITEMS:
            update: dict[str, Any] = {"recheck": sorted(recheck)}
        else:
            self.logger.warning(
                f"⚠️ {len(recheck)} items of OneDrive {drive_id} were written without knowing whether they inherit; "
                "the drive is rewritten in full once SharePoint can be read again."
            )
            update = {"mode": PERMISSION_MODE_ITEM_ACL, "recheck": [], "enumerating": False, "migrationNextLink": None}
        await self.drive_delta_sync_point.update_sync_point(key, update)

    async def _recheck_item_access(self, drive_id: str, permission_state: dict[str, Any]) -> None:
        """Rewrite the access of items queued because it wasn't known whether they inherit."""
        queued = list(permission_state.get("recheck") or [])
        remaining = await self._reevaluate_item_access(drive_id, queued)
        key = _drive_permissions_key(drive_id)
        # Items queued by a reindex while these were read stay queued.
        stored = await self.drive_delta_sync_point.read_sync_point(key) or {}
        recheck = sorted((set(stored.get("recheck") or []) - set(queued)) | set(remaining))
        await self.drive_delta_sync_point.update_sync_point(key, {"recheck": recheck})
        permission_state["recheck"] = recheck

    def _forget_drive_scope(self, drive_id: str) -> None:
        """Drop what SharePoint said about a drive; full-read answers not yet checked are queued instead."""
        self._drive_scopes.pop(drive_id, None)
        for item_id in self._inheriting_from_full_read.pop(drive_id, {}).values():
            self._queue_unknown_inheritance(drive_id, item_id)

    async def _process_users_in_batches(self, users: List[AppUser]) -> None:
        """
        Process users in concurrent batches for improved performance.

        Args:
            users: List of users to process
        """
        try:
            # A failed read raises: an empty answer would put every user out of scope.
            all_active_users = await self.data_entities_processor.get_all_active_users(raise_on_error=True)
            active_user_emails = {active_user.email.lower() for active_user in all_active_users}

            # Filter users to sync (only active users)
            active_users = [
                user for user in users
                if user.email and user.email.lower() in active_user_emails
            ]

            self.logger.info(f"Found {len(active_users)} active users out of {len(users)} total users")
            self._drive_owners_in_scope = {user.source_user_id for user in active_users if user.source_user_id}

            users_to_sync = []
            failed_users: List[Tuple[str, OneDriveUserStatus]] = []
            for user in active_users:
                try:
                    onedrive_status = await self._user_has_onedrive(user.source_user_id)
                except Exception as e:
                    log_skipped_part(self.logger, e, f"❌ Error checking OneDrive for user {user.source_user_id}, skipping: {e}")
                    failed_users.append((user.email, OneDriveUserStatus.UNKNOWN_ERROR))
                    note_unread_parts()
                    self._unsynced_drive_owners.add(user.source_user_id)
                    continue

                if onedrive_status is OneDriveUserStatus.AVAILABLE:
                    users_to_sync.append(user)
                else:
                    failed_users.append((user.email, onedrive_status))
                    if onedrive_status is OneDriveUserStatus.LOCKED:
                        note_unread_parts()
                        self._unsynced_drive_owners.add(user.source_user_id)
                    self.logger.debug(
                        "Skipping user %s: OneDrive status is %s",
                        user.email,
                        onedrive_status.value,
                    )

            await self._notify_onedrive_user_failures(failed_users)

            self.logger.info(f"Processing {len(users_to_sync)} users with OneDrive out of {len(active_users)} active users")
            self.onedrive_users_synced = len(users_to_sync)
            if len(users_to_sync) == 0:
                await self.notify(
                    type=NotificationType.CONNECTOR_RECORD_SYNC_ERROR,
                    severity=NotificationSeverity.WARNING,
                    title="No OneDrive users synced",
                    message=(
                        "Ensure that your OneDrive users are invited to Pipeshub, and verify that your application has Files.Read.All API permission with admin consent."
                    ),
                    payload={
                        "connector_id": self.connector_id,
                        "connector_name": self.connector_name.value,
                        "connector_scope": self.scope,
                    },
                )

            # Process users in concurrent batches
            self.progress.set_units("user", 0, len(users_to_sync))
            for i in range(0, len(users_to_sync), self.max_concurrent_batches):
                batch = users_to_sync[i:i + self.max_concurrent_batches]

                sync_tasks = [
                    self._run_sync_with_yield(user.source_user_id)
                    for user in batch
                ]

                results = await asyncio.gather(*sync_tasks, return_exceptions=True)
                self.progress.advance_units("user", len(batch))
                gate_failure: LicenceGateUnreadable | None = None
                for user, result in zip(batch, results):
                    if not isinstance(result, BaseException):
                        continue
                    # Also when it held its page (a DrivePageIncompleteError raised from it): the page stays held.
                    cause = result if isinstance(result, LicenceGateUnreadable) else result.__cause__
                    if isinstance(cause, LicenceGateUnreadable):
                        gate_failure = cause
                    else:
                        log_skipped_part(self.logger, result, f"❌ OneDrive of user {user.source_user_id} not synced: {result}")
                    note_unread_parts()
                    drive_id = self._user_drive_ids.get(user.source_user_id)
                    if drive_id:
                        await self._keep_stored_drive(drive_id)
                    else:
                        self._unsynced_drive_owners.add(user.source_user_id)
                if gate_failure is not None:
                    # Its drives kept above; the run fails rather than report a sync whose access limit is unknown.
                    raise gate_failure
                await asyncio.sleep(1)

            self.logger.info("Completed processing all user batches")

        except Exception as e:
            self.logger.debug(f"❌ Error processing users in batches: {e}")
            raise

    async def _keep_stored_drive(self, drive_id: str) -> None:
        """Note a drive's stored record group and records as seen by a full sync in progress:
        the drive was not read through, so what is stored stays and must survive the unlink
        after it. Soft-deleted records too, so a restored item comes back with its edges. When
        they cannot be noted, the run is marked incomplete so nothing is unlinked."""
        try:
            if self.data_entities_processor.full_sync_running(self.connector_id) is not True:
                return
            await self.data_entities_processor.note_kept_record_group(self.connector_id, drive_id)
            page_size = 1000
            after_key: str | None = None
            while True:
                page = await self.data_entities_processor.get_records_in_record_group(
                    self.connector_id, drive_id, page_size, after_key, visibility=RecordVisibility.ALL,
                )
                self.data_entities_processor.note_kept_records(self.connector_id, [record.id for record in page])
                if len(page) < page_size:
                    return
                after_key = page[-1].id
        except Exception as e:
            self.logger.warning(
                "Could not keep the stored records of OneDrive %s; the full sync is incomplete: %s",
                drive_id,
                type(e).__name__,
            )
            self._full_sync_incomplete = True

    async def _keep_stored_record_group(self, drive_id: str | None) -> None:
        """Note a drive's stored record group that could not be rewritten as seen by a full sync
        in progress: an empty drive writes no record that would note it."""
        if not drive_id:
            return
        try:
            if self.data_entities_processor.full_sync_running(self.connector_id) is True:
                await self.data_entities_processor.note_kept_record_group(self.connector_id, drive_id)
        except Exception as e:
            self.logger.warning(
                "Could not keep the stored record group of OneDrive %s; the full sync is incomplete: %s",
                drive_id,
                type(e).__name__,
            )
            self._full_sync_incomplete = True

    async def _keep_stored_item(self, item_id: str | None) -> None:
        """Note a stored item that failed to process as seen by a full sync in progress: it is
        still in the drive. A new item has nothing stored to keep."""
        if not item_id:
            return
        try:
            if self.data_entities_processor.full_sync_running(self.connector_id) is not True:
                return
            record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, item_id)
            if record is not None:
                self.data_entities_processor.note_kept_records(self.connector_id, [record.id])
        except Exception as e:
            self.logger.warning(
                "Could not keep the stored record of OneDrive item %s; the full sync is incomplete: %s",
                item_id,
                type(e).__name__,
            )
            self._full_sync_incomplete = True

    def _keep_stored_record(self, record_id: str) -> None:
        """Note a stored record whose update failed to save as seen by a full sync in progress."""
        try:
            if self.data_entities_processor.full_sync_running(self.connector_id) is True:
                self.data_entities_processor.note_kept_records(self.connector_id, [record_id])
        except Exception as e:
            self.logger.warning(
                "Could not keep stored record %s; the full sync is incomplete: %s", record_id, type(e).__name__,
            )
            self._full_sync_incomplete = True

    async def _keep_stored_group(self, group_id: str) -> None:
        """Note a stored user group whose members could not be read as seen by a full sync in
        progress: it is still in the directory, so its stored members and grants stay."""
        try:
            if self.data_entities_processor.full_sync_running(self.connector_id) is True:
                await self.data_entities_processor.note_kept_user_group(self.connector_id, group_id)
        except Exception as e:
            self.logger.warning(
                "Could not keep stored user group %s; the full sync is incomplete: %s", group_id, type(e).__name__,
            )
            self._full_sync_incomplete = True

    async def _notify_onedrive_user_failures(
        self,
        failed_users: List[Tuple[str, OneDriveUserStatus]],
    ) -> None:
        for status, (title, message_template) in ONEDRIVE_USER_FAILURE_NOTIFICATIONS.items():
            emails = [email for email, reason in failed_users if reason is status]
            if not emails:
                continue

            displayed_emails = ", ".join(emails[:5])
            if len(emails) > 5:
                displayed_emails = f"{displayed_emails}, and {len(emails) - 5} more"

            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=title,
                message=message_template.format(emails=displayed_emails),
                payload={
                    "connector_id": self.connector_id,
                    "connector_name": self.connector_name.value,
                    "connector_scope": self.scope,
                },
            )

    async def _user_has_onedrive(self, user_id: str) -> OneDriveUserStatus:
        """
        Check if a user has OneDrive provisioned.

        Args:
            user_id: The user identifier

        Returns:
            The user's OneDrive availability status.
        """
        try:
            drive = await self.msgraph_client.get_user_drive(user_id)
            drive_id = getattr(drive, 'id', None)
            if isinstance(drive_id, str) and drive_id:
                self._user_drive_ids[user_id] = drive_id
            return OneDriveUserStatus.AVAILABLE
        except ODataError as e:
            error_message = str(e).lower()
            error_code = (e.error.code or "").lower() if e.error else ""

            if (
                e.response_status_code == 404
                or error_code in {
                    "resourcenotfound",
                    "itemnotfound",
                    "request_resourcenotfound",
                }
                or "404" in error_message
            ):
                return OneDriveUserStatus.NOT_PROVISIONED

            if (
                e.response_status_code == 423
                or "resourcelocked" in error_message
            ):
                self.logger.warning(
                    f"⚠️ OneDrive for user {user_id} is locked or blocked (423 resourceLocked), skipping: {e}"
                )
                return OneDriveUserStatus.LOCKED
            raise
        except Exception as e:
            self.logger.debug("❌ Error checking if user has OneDrive: %s", e)
            raise
    
    def _cached_drive_owner(self, drive_id: str) -> str:
        """The user whose drive this run's availability checks resolved to ``drive_id``, or ``""``."""
        return next((user for user, drive in self._user_drive_ids.items() if drive == drive_id), "")

    def _keeps_unreadable_drive(self, drive_id: str, owner: str) -> bool:
        """Whether a stored drive that could not be read is kept: when this run could not verify its
        owner's drives (an active user whose OneDrive was skipped or failed, or any owner while the active
        users are not read) or cannot tell its owner. A drive of an owner outside the active users is not
        synced, so it is left unseen, as when it can be read. Without a remembered owner, a drive that is
        none of the active users' known drives is theirs only if some active user's drive is not known."""
        scope = self._drive_owners_in_scope
        if scope is None:
            return True
        owner = owner or self._cached_drive_owner(drive_id)
        if not owner:
            return any(user not in self._user_drive_ids for user in scope)
        if owner in self._unsynced_drive_owners:
            return True
        return owner in scope and owner not in set(self._drives_read.values())

    async def _remove_deleted_drives(self) -> None:
        """Remove the OneDrives no user's sync reached this run whose owner was deleted and which Graph no longer has.

        A deleted user's OneDrive is no longer synced, but what it shares stays readable until its retention period
        ends; then it goes to the recycle bin and "users will no longer be able to access any shared content in the
        OneDrive" (https://learn.microsoft.com/en-us/sharepoint/retention-and-deletion). Graph answers 404 for a
        drive that doesn't exist (https://learn.microsoft.com/en-us/graph/api/drive-get), but also, in practice,
        for one the app can no longer read. So a drive goes only when all of these agree: it answers 404, its owner
        is gone from the directory (404 on the user: a deleted user is moved to deleted items,
        https://learn.microsoft.com/en-us/graph/api/user-delete), and a drive synced in this run still answers, so
        the app can read drives. Anything else keeps the drive, and it is read again on the next run. A drive kept
        for an error is noted kept for a full sync in progress, unless its owner is outside the active users this
        run synced: such a drive is left unseen, as when it can be read.
        """
        tracker = ContainerTracker(self.drive_delta_sync_point, KNOWN_DRIVES_KEY)
        owners = {drive_id: owner for drive_id, _, owner in (entry.partition("|") for entry in await tracker.known())}
        try:
            # Drives stored before the tracker was kept, or whose tracker a resync deleted, are checked too.
            stored = await self.data_entities_processor.get_nodes_by_filters(
                CollectionNames.RECORD_GROUPS.value,
                {"connectorId": self.connector_id, "groupType": RecordGroupType.DRIVE.value},
                return_fields=["externalGroupId"],
                raise_on_error=True,
            )
        except Exception as e:
            self.logger.warning(f"Could not read the stored OneDrives; only the remembered ones are checked: {e}")
            # The drives to keep cannot be found, and a full sync has already dropped the remembered ones.
            self._full_sync_incomplete = True
            stored = []
        for group in stored:
            owners.setdefault(group.get("externalGroupId") or "", "")
        owners.pop("", None)
        keep = dict(self._drives_read)
        app_reads_drives: bool | None = None
        for drive_id in sorted(set(owners) - set(keep)):
            owner = owners[drive_id]
            keep[drive_id] = owner
            try:
                async with self.msgraph_client.rate_limiter:
                    drive = await self.msgraph_client.client.drives.by_drive_id(drive_id).get()
                user = getattr(getattr(drive, "owner", None), "user", None)
                keep[drive_id] = getattr(user, "id", None) or owner
                if keep[drive_id] in self._unsynced_drive_owners:
                    await self._keep_stored_drive(drive_id)
                continue
            except Exception as e:
                if getattr(e, "response_status_code", None) != HTTPStatus.NOT_FOUND:
                    if self._keeps_unreadable_drive(drive_id, owner):
                        self.logger.warning(f"Could not read OneDrive {drive_id}; keeping its records this run: {e}")
                        await self._keep_stored_drive(drive_id)
                    continue
            # A full sync drops the remembered owners; the drive ids this run resolved still name them.
            owner = owner or self._cached_drive_owner(drive_id)
            if not owner:
                self.logger.warning(f"OneDrive {drive_id} answers 404 and its owner is not known; keeping its records")
                continue
            try:
                owner_status = await self.msgraph_client.get_user_status(owner)
            except Exception as e:
                self.logger.warning(f"Could not read the owner of OneDrive {drive_id}; keeping its records: {e}")
                await self._keep_stored_drive(drive_id)
                continue
            if owner_status != "gone":
                self.logger.warning(
                    f"OneDrive {drive_id} answers 404 but its owner is still in the directory; keeping its records "
                    "(the app may have lost access to it)"
                )
                await self._keep_stored_drive(drive_id)
                continue
            if app_reads_drives is None:
                app_reads_drives = await self._app_reads_a_drive()
            if not app_reads_drives:
                self.logger.warning(f"No synced OneDrive answers either; keeping OneDrive {drive_id} this run")
                await self._keep_stored_drive(drive_id)
                continue
            self.logger.debug(f"OneDrive {drive_id} of a deleted user is gone at the source; removing its records")
            if await self._delete_drive_records(drive_id):
                del keep[drive_id]
        await tracker.remember({f"{drive_id}|{owner}" for drive_id, owner in keep.items()})

    async def _app_reads_a_drive(self) -> bool:
        """Whether some drive synced in this run answers now: a 404 on another drive is then not the app's own access.
        False only when every synced drive fails, or none was synced."""
        for drive_id in sorted(self._drives_read):
            try:
                async with self.msgraph_client.rate_limiter:
                    await self.msgraph_client.client.drives.by_drive_id(drive_id).get()
                return True
            except Exception as e:
                self.logger.warning(f"Synced OneDrive {drive_id} does not answer: {e}")
        return False

    async def _delete_drive_records(self, drive_id: str) -> bool:
        """Delete a drive's record group with its records. True once it is gone (also when it already was); False
        keeps it for the next run."""
        if await self.data_entities_processor.on_record_group_deleted(drive_id, self.connector_id):
            return True
        if await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id) is None:
            return True
        self.logger.warning(f"Deleting the records of OneDrive {drive_id} failed; it is retried on the next run")
        return False

    async def _withdraw_unlisted_app_users(self, users: UserListing) -> None:
        """Take the connector away from stored users (guest accounts included) that are disabled
        or gone, by this listing or by a read of the account (``withdraw_unconfirmed_accounts``).
        Enabling or restoring the account saves the user, and the access, again."""
        await withdraw_unconfirmed_accounts(
            self, self.user_sync_point, self.msgraph_client.get_user_status,
            {u.source_user_id for u in users if u.source_user_id},
            {u.source_user_id for u in users if u.source_user_id and u.is_active is False},
            complete=getattr(users, "complete", True),
        )

    async def _sync_users(self) -> List[AppUser]:
        """
        Syncs OneDrive users.
        """
        try:
            try:
                users = await self.msgraph_client.get_all_users()
            except Exception:
                # A listing that answered nothing vouches for nobody: the stored accounts are read one by one.
                await self._withdraw_unlisted_app_users(UserListing())
                raise
            # A disabled account is not saved, so it has no connector access (enabling it
            # saves the user, and the access, again); its drive is still synced, because
            # what it shared with others stays visible to them.
            enabled = [u for u in users if u.is_active is not False]
            await self.data_entities_processor.on_new_app_users(enabled)
            await self._withdraw_unlisted_app_users(users)
            if not getattr(users, "complete", True):
                # The unlisted users' drives are not synced, so a full sync must not unlink them.
                self._full_sync_incomplete = True
                note_unread_parts()
            self.logger.info(f"✅ Successfully synced {len(users)} users")
            return users
        except ODataError as e:
            self.logger.debug(f"❌ Error syncing OneDrive users: {e}", exc_info=True)
            error_code = (e.error.code or "") if e.error else ""
            if error_code == "Authorization_RequestDenied" or e.response_status_code == 403:
                await self.notify(
                    type=NotificationType.CONNECTOR_USER_SYNC_ERROR,
                    severity=NotificationSeverity.ERROR,
                    title="OneDrive users sync failed",
                    message=(
                        "Please check your authentication credentials are correct and has User.Read.All API permission."
                    ),
                    recipient_user_ids=[self.created_by],
                    payload={
                        "connector_id": self.connector_id,
                        "connector_name": self.connector_name.value,
                        "connector_scope": self.scope,
                    },
                )
            raise
        except Exception as e:
            self.logger.debug(f"❌ Error syncing OneDrive users: {e}", exc_info=True)
            raise

    async def _handle_reindex_event(self, record_id: str) -> None:
        """
        Handle reindexing of a specific record.

        Args:
            record_id: The ID of the record to reindex
        """
        try:
            self.logger.debug(f"Handling reindex event for record {record_id}")

            # Get the record from database
            record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, record_id
            )

            if not record:
                self.logger.warning(f"⚠️ Record {record_id} not found for reindexing")
                return

            # Get fresh data from OneDrive
            drive_id = record.external_record_group_id
            item_id = record.external_record_id

            # Get updated metadata
            async with self.msgraph_client.rate_limiter:
                item = await self.msgraph_client.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id).get()

            if item:
                # Process the updated item
                record_update = await self._process_delta_item(item)

                if record_update and record_update.is_deleted:
                    await self._handle_record_updates(record_update)
                elif record_update:
                    # Send for reindexing
                    await self.data_entities_processor.on_record_content_update(record_update.record)

                    # Update permissions if changed
                    if record_update.permissions_changed:
                        await self.data_entities_processor.on_updated_record_permissions(
                            record_update.record,
                            await self.source_accounts.recheck(record_update.new_permissions or []),
                        )

            self.logger.debug(f"Completed reindex for record {record_id}")

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Error handling reindex event: {e}")

    async def handle_webhook_notification(self, notification: Dict) -> None:
        """
        Handle webhook notifications from Microsoft Graph.

        Args:
            notification: The webhook notification payload
        """
        try:
            self.logger.info("Processing webhook notification")

            # Reinitialize credential if needed (webhooks might arrive after days of inactivity)
            await self._reinitialize_credential_if_needed()

            # Extract relevant information from notification
            resource = notification.get('resource', '')
            notification.get('changeType', '')

            # Parse the resource to get user and item IDs
            # Resource format: "users/{userId}/drive/root" or similar
            parts = resource.split('/')
            EXPECTED_PARTS = 2
            if len(parts) >= EXPECTED_PARTS and parts[0] == 'users':
                user_id = parts[1]

                # Run incremental sync for this user
                await self._run_sync_with_yield(user_id)

            self.logger.info("Webhook notification processed successfully")

        except Exception as e:
            self.logger.error(f"❌ Error handling webhook notification: {e}")

    def _metadata_reader(self) -> ItemMetadata:
        """The source metadata reads of this connector's files, through its current Graph client."""
        reader = getattr(self, "_item_metadata", None)
        if reader is None:
            reader = source_metadata().item_metadata(lambda: self.msgraph_client, self.logger)
            self._item_metadata = reader
        return reader

    async def run_sync(self) -> None:
        """
        Main entry point for the OneDrive connector.
        Implements non-blocking sync with all requested features.
        """
        self._metadata_reader().new_sync()
        try:
            self.logger.info("Starting OneDrive connector sync")

            # Reinitialize credential to prevent "HTTP transport has already been closed" errors
            # This is necessary because the connector instance may be reused across multiple
            # scheduled runs that are days apart, causing the HTTP session to timeout
            await self._reinitialize_credential_if_needed()
            self.onedrive_users_synced = 0
            self._full_sync_incomplete = False
            self._changes_passed_over = 0
            self._records_passed_over = set()
            self._reset_permission_scopes()
            self._unmapped_graph_roles = None

            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "onedrive", self.connector_id, self.logger
            )
            await self._remind_about_certificate()

            # Step 1: Sync users
            self.logger.info("Syncing users...")
            users = await self._sync_users()

            # Step 2: Sync user groups and their members
            self.logger.info("Syncing user groups...")
            await self._sync_user_groups()

            # Step 3: Process user drives with yielding for non-blocking operation
            self.logger.info("Syncing user drives...")
            self._drives_read = {}
            self._unsynced_drive_owners = set()
            self._drive_owners_in_scope = None
            await self._process_users_in_batches(users)
            await self._remove_deleted_drives()
            self.unmapped_graph_roles().report("onedrive.permission_roles_unmapped")

            log_sync_finished(self.logger, "OneDrive connector")
            if unread := unread_parts():
                left_out = self._changes_passed_over
                message = [
                    f"Parts of OneDrive that could not be read (drives, or the user list): {unread - left_out}. "
                    "What was synced before stays searchable, and they are read again on the next sync."
                ] if unread > left_out else []
                if left_out:
                    message.append(
                        f"Changes left out because they could not be saved or read: {left_out}. Each comes back when the "
                        "item next changes in OneDrive, or with a full sync."
                    )
                await self.notify(
                    type=NotificationType.CONNECTOR_SYNC_ERROR,
                    severity=NotificationSeverity.WARNING,
                    title="OneDrive sync finished in part",
                    message=" ".join(message),
                    recipient_user_ids=[self.created_by],
                    payload={
                        "connector_id": self.connector_id,
                        "connector_name": self.connector_name.value,
                        "connector_scope": self.scope,
                    },
                )
            elif self.onedrive_users_synced > 0:
                await self.notify(
                    type=NotificationType.CONNECTOR_SUCCESS,
                    severity=NotificationSeverity.INFO,
                    title="OneDrive sync complete",
                    message="OneDrive sync completed successfully",
                    recipient_user_ids=[self.created_by],
                    payload={
                        "connector_id": self.connector_id,
                        "connector_name": self.connector_name.value,
                        "connector_scope": self.scope,
                    },
                )

        finally:
            await self._collect_action_items()

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that skipped a stored drive, item or group it could not note kept did
        not see it, so nothing is unlinked after it. A skipped node that could be noted kept
        does not make the run incomplete."""
        # No window_start_ms: what the date and extension filters exclude is meant to be unlinked.
        return FullSyncCoverage(complete=not self._full_sync_incomplete)

    async def _reinitialize_credential_if_needed(self) -> None:
        """
        Reinitialize the credential and clients if the HTTP transport has been closed.
        This prevents "HTTP transport has already been closed" errors when the connector
        instance is reused across multiple scheduled runs that are days apart.
        """
        try:
            # Test if the credential is still valid by attempting to get a token
            await self.credential.get_token("https://graph.microsoft.com/.default")
            self.logger.debug("✅ Credential is valid and active")
            return
        except Exception as e:
            self.logger.warning(f"⚠️ Credential needs reinitialization: {e}")

        # Close old credential if it exists
        if hasattr(self, 'credential') and self.credential:
            try:
                await self.credential.close()
            except Exception:
                pass

        # Get credentials from config
        config = self.config.get("credentials", {})
        auth_config = config.get("auth", {})
        try:
            self.credential = graph_credential(auth_config)
        except ValueError as credentials_error:
            raise ValueError(f"Cannot reinitialize: credentials not found in config. {credentials_error}") from credentials_error

        try:
            # Pre-initialize to establish HTTP session
            await self.credential.get_token("https://graph.microsoft.com/.default")
        except Exception as reinit_error:
            self.logger.debug(f"❌ Failed to reinitialize OneDrive credential: {reinit_error}")
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title="OneDrive authentication failed",
                message=(
                    "Unable to re-authenticate the OneDrive connector. "
                    f"The client {'secret' if auth_config.get('clientSecret') else 'certificate'} may have expired. "
                    "Please update the connector credentials."
                ),
                payload={
                    "connector_id": self.connector_id,
                    "connector_name": self.connector_name.value,
                    "connector_scope": self.scope,
                },
                recipient_user_ids=[self.created_by],
            )
            raise

        # Recreate Graph client with new credential
        self.client = GraphServiceClient(
            request_adapter=credential_graph_adapter(self.credential, resilience=self.resilience)
        )
        self.msgraph_client = MSGraphClient(self.connector_name, self.connector_id, self.client, self.logger)

        self.logger.info("✅ Credential successfully reinitialized")

    async def run_incremental_sync(self) -> None:
        """
        Run incremental sync for a specific user or all users.
        Uses the stored delta token to get only changes since last sync.

        Args:
            user_id: Optional user ID to sync. If None, syncs all users.
        """
        try:
            self.logger.info("Starting incremental sync for all users")

            # Reinitialize credential to prevent session timeout issues
            await self._reinitialize_credential_if_needed()
            self._reset_permission_scopes()
            await self._remind_about_certificate()

            # Sync all active users
            users = await self.msgraph_client.get_all_users()
            self._drives_read = {}
            self._unsynced_drive_owners = set()
            self._drive_owners_in_scope = None
            await self._process_users_in_batches(users)
            await self._remove_deleted_drives()

            self.logger.info("Incremental sync completed")

        finally:
            await self._collect_action_items()

    async def cleanup(self) -> None:
        """
        Cleanup resources when shutting down the connector.
        """
        try:
            self.logger.info("Cleaning up OneDrive connector resources")

            # Clear caches
            # self.processed_items.clear()
            # self.permission_cache.clear()

            # Close any open connections in the GraphServiceClient first
            if hasattr(self, 'client') and self.client:
                # GraphServiceClient doesn't have explicit close, but we can clear the reference
                self.client = None

            # Clear msgraph_client reference
            if hasattr(self, 'msgraph_client'):
                self.msgraph_client = None

            # Close the credential last to properly close the HTTP transport
            # This must be done after all API operations are complete
            if hasattr(self, 'credential') and self.credential:
                try:
                    await self.credential.close()
                    self.logger.info("✅ Credential HTTP transport closed successfully")
                except Exception as cred_error:
                    self.logger.warning(f"⚠️ Error closing credential (may already be closed): {cred_error}")
                finally:
                    self.credential = None

            self.logger.info("OneDrive connector cleanup completed")

        except Exception as e:
            self.logger.error(f"❌ Error during cleanup: {e}")

    async def _settle_reindexed_drives(self, drive_ids: set[str | None]) -> None:
        """Queue what a reindex wrote without knowing its inheritance, and drop the scopes it read."""
        for drive_id in drive_ids:
            if not drive_id:
                continue
            self._forget_drive_scope(drive_id)
            await self._save_items_without_known_inheritance(drive_id)

    async def reindex_records(self, records: List[Record]) -> None:
        """Reindex records."""
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} OneDrive records")
            # Read since the last sync started: an owner removed after that must not be granted access again.
            self._m365_group_owners.clear()

            if not self.msgraph_client:
                self.logger.error("MS Graph client not initialized. Call init() first.")
                raise Exception("MS Graph client not initialized. Call init() first.")

            # Check records at source for updates
            org_id = self.data_entities_processor.org_id
            updated_records = []
            non_updated_records = []
            saved: FilterCollection | None = None

            async def saved_filters() -> FilterCollection:
                # This instance's own may be stale, or empty when it has not synced.
                nonlocal saved
                if saved is None:
                    saved, _ = await read_saved_filters(self.config_service, self.connector_id, self.logger)
                return saved

            for record in records:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(
                        org_id, record, saved_filters=saved_filters
                    )
                    if updated_record_data is NOT_REINDEXED:
                        withhold_from_reindex(record.id)  # also when its removal failed: a later try removes it
                        continue
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except FilterSettingsUnavailableError:
                    # Nothing says which of them the filters leave out, so the batch's recovery must not send them as stored.
                    for unchecked in records:
                        withhold_from_reindex(unchecked.id)
                    raise
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
                    continue

            # Update DB only for records that changed at source
            if updated_records:
                # judged while the batch was read; an account admitted meanwhile must not be handed them
                updated_records = [(r, await self.source_accounts.recheck(p)) for r, p in updated_records]
                await self.data_entities_processor.on_new_records(updated_records)
                self.logger.debug(f"Updated {len(updated_records)} records in DB that changed at source")

            # Publish reindex events for non updated records
            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} non updated records")

            await self._settle_reindexed_drives({record.external_record_group_id for record in records})
        except Exception as e:
            self.logger.error(f"Error during OneDrive reindex: {e}", exc_info=True)
            raise

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record, *,
        saved_filters: Callable[[], Awaitable[FilterCollection]] | None = None,
    ) -> Optional[Tuple[Record, List[Permission]]] | tuple[str]:
        """Fetch record from MS Graph and return data for reindexing if changed; NOT_REINDEXED for one that is deleted
        or out of the sync's scope, which is removed instead. ``saved_filters`` reads the filters to judge it by, else
        this instance's own; when they cannot be read the reindex stops."""
        try:
            drive_id = record.external_record_group_id
            item_id = record.external_record_id

            if not drive_id or not item_id:
                self.logger.warning(f"Missing drive_id or item_id for record {record.id}")
                return None

            # Fetch fresh item from MS Graph
            async with self.msgraph_client.rate_limiter:
                item = await self.msgraph_client.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id).get()

            if not item:
                self.logger.warning(f"Item {item_id} not found at source")
                return None

            # Use existing logic to detect changes and transform to FileRecord
            sync_filters = await saved_filters() if saved_filters is not None else None
            record_update = await self._process_delta_item(item, sync_filters=sync_filters, known_stored=True)

            if not record_update:
                return None
            if record_update.is_deleted:
                # As the sync removes it. A folder that still holds records is left for the sync, which places them.
                await remove_contents_first(self.data_entities_processor, self.connector_id, [record], self.logger)
                return NOT_REINDEXED

            # Only return data if there's an actual update (metadata, content, or permissions)
            if record_update.is_updated:
                self.logger.debug(f"Record {item_id} has changed at source. Updating.")
                # Ensure we keep the internal DB ID
                record_update.record.id = record.id
                return (record_update.record, record_update.new_permissions)

            return None

        except FilterSettingsUnavailableError:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking OneDrive record {record.id} at source: {e}")
            return None

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> NoReturn:
        """OneDrive connector does not support dynamic filter options."""
        raise NotImplementedError("OneDrive connector does not support dynamic filter options")

    async def get_signed_url(self, record: Record) -> str:
        """
        Create a signed URL for a specific record.
        """
        try:
            # Reinitialize credential if needed (user might be accessing files after days of inactivity)
            await self._reinitialize_credential_if_needed()

            return await self.msgraph_client.get_signed_url(
                record.external_record_group_id,
                record.external_record_id,
                raise_on_error=True,
            )
        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(
                f"❌ Error creating signed URL for record {record.id}: {e}", exc_info=True
            )
            raise to_stream_error(e, connector=self.display_name) from e

    async def stream_record(self, record: Record) -> StreamingResponse:
        """Stream a record from OneDrive."""
        signed_url = await self.get_signed_url(record)
        if not signed_url:
            raise not_found_at_source(self.display_name)

        return create_stream_record_response(
            stream_content(
                signed_url,
                record_id=record.id,
                file_name=record.record_name,
                connector=self.display_name,
                public_only=public_only_for_scope(self.scope),
            ),
            filename=record.record_name,
            mime_type=record.mime_type,
            fallback_filename=f"record_{record.id}"
        )

    def _parse_datetime(self, dt_obj) -> Optional[int]:
        """Parse datetime object or string to epoch timestamp in milliseconds."""
        if not dt_obj:
            return None
        try:
            if isinstance(dt_obj, str):
                dt = datetime.fromisoformat(dt_obj.replace('Z', '+00:00'))
                if dt.tzinfo is None:  # a filter's date: UTC, without saying so
                    dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt_obj
            return int(dt.timestamp() * 1000)
        except Exception:
            return None

    @classmethod
    @override
    def auth_save_problem(
        cls, auth_config: dict[str, Any], stored_auth_config: dict[str, Any] | None, *, public_only: bool = True
    ) -> str | None:
        """New connectors sign in with a certificate; one already signing in with a client secret keeps it."""
        if (stored_auth_config or {}).get("clientSecret"):
            return None
        if auth_config.get("clientSecret"):
            return (
                "New OneDrive connectors sign in with a client certificate, not a client secret. Upload the "
                "certificate registered on the app (Certificates & secrets) and its private key."
            )
        if not has_certificate_fields(auth_config):
            return "Upload the client certificate registered on the app (Certificates & secrets) and its PKCS#8 private key."
        return certificate_problem(auth_config)

    @classmethod
    @override
    def config_action_items(cls, auth_config: dict[str, Any]) -> list[ActionItem] | None:
        return onedrive_config_action_items(auth_config)

    @classmethod
    async def _sharepoint_access_check(
        cls, graph_sign_in: ClientSecretCredential | CertificateCredential,
        certificate: ClientSecretCredential | CertificateCredential, logger: Logger,
    ) -> ConnectionCheckResult | None:
        """Read one user's OneDrive list over SharePoint REST with the certificate; None when it worked.

        Fails only on SharePoint's own refusal (401 or 403): without that permission every item
        would quietly keep its own access list. Anything that can't be checked lets the save go ahead.
        """
        client = GraphServiceClient(graph_sign_in, scopes=["https://graph.microsoft.com/.default"])
        site_url = list_id = None
        try:
            users = await client.users.get(request_configuration=RequestConfiguration(
                query_parameters=UsersRequestBuilder.UsersRequestBuilderGetQueryParameters(
                    select=["id"], top=SHAREPOINT_CHECK_USERS
                )
            ))
            for user in (users.value if users and users.value else [])[:SHAREPOINT_CHECK_USERS]:
                if not user.id:
                    continue
                try:
                    drive = await client.users.by_user_id(user.id).drive.get(request_configuration=RequestConfiguration(
                        query_parameters=UserDriveRequestBuilder.DriveRequestBuilderGetQueryParameters(select=["id", "sharePointIds"])
                    ))
                except ODataError:
                    continue  # no OneDrive for this user
                ids = getattr(drive, "share_point_ids", None)
                site_url, list_id = getattr(ids, "site_url", None), getattr(ids, "list_id", None)
                if site_url and list_id:
                    break
        except Exception as e:
            logger.warning("OneDrive connection check could not find a OneDrive to check SharePoint with: %r", e)
            return ConnectionCheckResult(success=True, message="Signed in. SharePoint access could not be checked now; the first sync checks it.")
        if not (site_url and list_id):
            return ConnectionCheckResult(
                success=True, message="Signed in. No user has a OneDrive yet to check SharePoint access with; the first sync checks it."
            )

        async def sharepoint_token(resource: str) -> SharePointToken:
            token = await certificate.get_token(f"{resource}/.default")
            return SharePointToken(token=token.token, expires_on=token.expires_on)

        site_url = site_url.rstrip("/")
        reader = SharePointPermissionScopeReader(sharepoint_token, AsyncLimiter(5, 1))
        try:
            await reader.read_item_count(f"{site_url}/_api/web/lists(guid'{list_id}')")
        except SharePointRestError as e:
            if isinstance(e, SharePointAccessError) or e.status_code == HTTPStatus.FORBIDDEN:
                logger.info("OneDrive connection check: SharePoint refused the app: %s", e)
                return ConnectionCheckResult(
                    success=False,
                    message=(
                        "SharePoint refused the app. Grant it the Sites.Read.All application permission of the "
                        "SharePoint API (not Microsoft Graph) with admin consent; a new grant can take a few "
                        "minutes to apply."
                    ),
                )
            logger.warning("OneDrive connection check could not read SharePoint: %r", e)
            return ConnectionCheckResult(success=True, message="Signed in. SharePoint access could not be checked now; the first sync checks it.")
        return None

    @classmethod
    @override
    async def check_connection(
        cls, auth_config: dict[str, Any], logger: Logger, *, public_only: bool = True
    ) -> ConnectionCheckResult:
        """Sign in with the credentials on the setup form before they are saved.

        Fails only on an answer that settles it: credentials Microsoft rejects, or a
        certificate upload that can't be used. A sign-in that can't be tried (the
        network, say) lets the save go ahead, as it did before this check existed.
        """
        with_certificate = has_certificate_fields(auth_config)
        problem = certificate_problem(auth_config) if with_certificate else None
        if problem:
            if auth_config.get("clientSecret"):
                problem = f"{problem} Or remove the certificate and key to sign in with the client secret only."
            return ConnectionCheckResult(success=False, message=problem)
        try:
            graph_sign_in = graph_credential(auth_config)
        except ValueError as e:
            return ConnectionCheckResult(success=False, message=str(e).removeprefix("Incomplete OneDrive credentials. "))
        credentials = [("client secret" if auth_config.get("clientSecret") else "client certificate", graph_sign_in)]
        if with_certificate and auth_config.get("clientSecret"):
            credentials.append(("client certificate", CertificateCredential(
                tenant_id=auth_config["tenantId"], client_id=auth_config["clientId"],
                certificate_data=certificate_pem(auth_config),
            )))

        try:
            for kind, credential in credentials:
                try:
                    await credential.get_token("https://graph.microsoft.com/.default")
                except ClientAuthenticationError as e:
                    reason = (sanitize_azure_error(e).splitlines() or ["no reason given"])[0]
                    logger.info("OneDrive connection check: the %s was rejected: %s", kind, reason)
                    message = _sign_in_rejection(kind, reason)
                    if kind == "client certificate" and auth_config.get("clientSecret"):
                        message = f"{message} Or remove the certificate and key to sign in with the client secret only."
                    return ConnectionCheckResult(success=False, message=message)
                except Exception as e:
                    logger.warning("OneDrive connection check could not sign in with the %s: %r", kind, e)
                    return ConnectionCheckResult(
                        success=True, message=f"Saved without checking the {kind}: Microsoft Entra ID could not be reached."
                    )
            if with_certificate:
                certificate = next(credential for kind, credential in credentials if kind == "client certificate")
                refused = await cls._sharepoint_access_check(graph_sign_in, certificate, logger)
                if refused is not None:
                    return refused
        finally:
            for _, credential in credentials:
                try:
                    await credential.close()
                except Exception:
                    logger.debug("A connection-check credential did not close cleanly", exc_info=True)

        if with_certificate:
            return ConnectionCheckResult(
                success=True,
                message="Signed in, and SharePoint lets the app read which files and folders inherit their access.",
            )
        return ConnectionCheckResult(
            success=True,
            message=(
                "Signed in. Recommended: upload a client certificate and grant the app the SharePoint API's "
                "Sites.Read.All application permission."
            ),
        )

    async def test_connection_and_access(self) -> bool:
        """
        Probe the Microsoft Graph directory permissions used during sync:
          - User.Read.All  → GET /users?$top=1&$select=id
          - Group.Read.All → GET /groups?$top=1&$select=id

        Drive access is checked for each active user during file sync. Microsoft
        Graph can return the same 404 response for an unprovisioned drive and
        insufficient file access, so these cases cannot be distinguished here.

        Returns True only when both directory probes succeed.
        """
        self.logger.info("Testing connection and access to OneDrive")

        scope_probes = [
            ("User.Read.All",  self._probe_users_scope),
            ("Group.Read.All", self._probe_groups_scope),
        ]

        missing_scopes: List[str] = []
        for scope_name, probe in scope_probes:
            try:
                await probe()
                self.logger.info(f"✅ Permission verified: {scope_name}")
            except ODataError as e:
                error_code = (e.error.code or "") if e.error else ""
                if error_code == "Authorization_RequestDenied" or e.response_status_code == 403:
                    missing_scopes.append(scope_name)
                    self.logger.error(
                        f"❌ Missing required Microsoft Graph permission: {scope_name} "
                        f"(Azure error code: {error_code})"
                    )
                else:
                    self.logger.error(
                        f"❌ Unexpected Graph API error while probing {scope_name} "
                        f"(code={error_code}): {e}",
                        exc_info=True,
                    )
                    raise ConnectionError(
                        f"Microsoft Graph error while checking {scope_name}: "
                        f"{sanitize_graph_error(e)}"
                    ) from e
            except Exception as e:
                self.logger.error(
                    f"❌ Error testing {scope_name} permission: {e}",
                    exc_info=True,
                )
                raise ConnectionError(
                    f"Unable to check Microsoft Graph permission {scope_name}: "
                    f"{sanitize_azure_error(e)}"
                ) from e

        if missing_scopes:
            message = (
                f"OneDrive is missing the following Microsoft Graph permissions: "
                f"{', '.join(missing_scopes)}. "
                "Please grant these application permissions in Azure AD and provide admin consent."
            )
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title="OneDrive: missing API permissions",
                message=message,
                recipient_user_ids=[self.created_by],
                payload={
                    "connector_id": self.connector_id,
                    "connector_name": self.connector_name.value,
                    "connector_scope": self.scope,
                },
            )
            raise ConnectionError(message)

        return True

    async def _probe_users_scope(self) -> None:
        """Probe User.Read.All via GET /users?$top=1&$select=id."""
        await self.client.users.get(
            RequestConfiguration(
                query_parameters=UsersRequestBuilder.UsersRequestBuilderGetQueryParameters(
                    top=1, select=["id"]
                )
            )
        )

    async def _probe_groups_scope(self) -> None:
        """Probe Group.Read.All via GET /groups?$top=1&$select=id."""
        await self.client.groups.get(
            RequestConfiguration(
                query_parameters=GroupsRequestBuilder.GroupsRequestBuilderGetQueryParameters(
                    top=1, select=["id"]
                )
            )
        )
    @classmethod
    async def create_connector(cls, logger: Logger,
                               data_store_provider: DataStoreProvider, config_service: ConfigurationService, connector_id: str,
                               scope: str, created_by: str, data_entities_processor, **kwargs) -> BaseConnector:
        return OneDriveConnector(logger, data_entities_processor, data_store_provider, config_service, connector_id, scope, created_by)


# Additional helper class for managing OneDrive subscriptions
class OneDriveSubscriptionManager:
    """
    Manages webhook subscriptions for OneDrive change notifications.
    """

    def __init__(self, msgraph_client: MSGraphClient, logger: Logger) -> None:
        self.client = msgraph_client
        self.logger = logger
        self.subscriptions: Dict[str, str] = {}  # user_id -> subscription_id mapping

    async def create_subscription(self, user_id: str, notification_url: str) -> Optional[str]:
        """
        Create a subscription for a user's OneDrive.

        Args:
            user_id: The user ID to create subscription for
            notification_url: The webhook URL to receive notifications

        Returns:
            Subscription ID if successful, None otherwise
        """
        try:
            expiration_datetime = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()

            subscription = Subscription(
                change_type="updated",
                notification_url=notification_url,
                resource=f"users/{user_id}/drive/root",
                expiration_date_time=expiration_datetime,
                client_state="OneDriveConnector"  # Optional: for security validation
            )

            async with self.client.rate_limiter:
                result = await self.client.client.subscriptions.post(subscription)

            if result and result.id:
                self.subscriptions[user_id] = result.id
                self.logger.info(f"Created subscription {result.id} for user {user_id}")
                return result.id

            return None

        except Exception as e:
            self.logger.error(f"❌ Error creating subscription for user {user_id}: {e}")
            return None

    async def renew_subscription(self, subscription_id: str) -> bool:
        """
        Renew an existing subscription before it expires.

        Args:
            subscription_id: The subscription ID to renew

        Returns:
            True if successful, False otherwise
        """
        try:
            expiration_datetime = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()

            subscription_update = Subscription(
                expiration_date_time=expiration_datetime
            )

            async with self.client.rate_limiter:
                await self.client.client.subscriptions.by_subscription_id(subscription_id).patch(subscription_update)

            self.logger.info(f"Renewed subscription {subscription_id}")
            return True

        except Exception as e:
            self.logger.error(f"❌ Error renewing subscription {subscription_id}: {e}")
            return False

    async def delete_subscription(self, subscription_id: str) -> bool:
        """
        Delete a subscription.

        Args:
            subscription_id: The subscription ID to delete

        Returns:
            True if successful, False otherwise
        """
        try:
            async with self.client.rate_limiter:
                await self.client.client.subscriptions.by_subscription_id(subscription_id).delete()

            # Remove from tracking
            user_id = next((k for k, v in self.subscriptions.items() if v == subscription_id), None)
            if user_id:
                del self.subscriptions[user_id]

            self.logger.info(f"Deleted subscription {subscription_id}")
            return True

        except Exception as e:
            self.logger.error(f"❌ Error deleting subscription {subscription_id}: {e}")
            return False

    async def renew_all_subscriptions(self) -> None:
        """
        Renew all active subscriptions.
        Should be called periodically (e.g., every 2 days) to prevent expiration.
        """
        try:
            self.logger.info(f"Renewing {len(self.subscriptions)} subscriptions")

            for user_id, subscription_id in self.subscriptions.items():
                await self.renew_subscription(subscription_id)
                # Small delay to avoid rate limiting
                await asyncio.sleep(0.5)

            self.logger.info("Completed subscription renewal")

        except Exception as e:
            self.logger.error(f"❌ Error renewing subscriptions: {e}")

    async def cleanup_subscriptions(self) -> None:
        """
        Clean up all subscriptions during shutdown.
        """
        try:
            self.logger.info("Cleaning up subscriptions")

            for subscription_id in list(self.subscriptions.values()):
                await self.delete_subscription(subscription_id)

            self.subscriptions.clear()
            self.logger.info("Subscription cleanup completed")

        except Exception as e:
            self.logger.error(f"❌ Error during subscription cleanup: {e}")
