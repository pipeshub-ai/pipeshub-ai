"""Constants shared across all connectors (config paths, OAuth keys, batch sizes)."""

from enum import Enum


class ConfigPaths:
    """Configuration path templates for etcd / configuration service."""
    CONNECTOR_CONFIG_PATH = "/services/connectors/{connector_id}/config"
    OAUTH_CONFIG_PATH = "/services/oauth/{connector_type}"


class OAuthConfigKeys:
    """Standard keys used in OAuth configurations."""
    OAUTH_CONFIG_ID = "oauthConfigId"
    AUTH = "auth"
    CREDENTIALS = "credentials"
    ACCESS_TOKEN = "access_token"
    REFRESH_TOKEN = "refresh_token"
    CONFIG = "config"
    SCOPE = "scope"
    SCOPES = "scopes"  # OAuth permission scopes (plural, different from connector scope)
    TOKEN_ACCESS_TYPE = "tokenAccessType"
    ADDITIONAL_PARAMS = "additionalParams"
    SCOPE_PARAMETER_NAME = "scopeParameterName"
    TOKEN_RESPONSE_PATH = "tokenResponsePath"


class AuthFieldKeys:
    """Common credential / app registration field keys."""
    TENANT_ID = "tenantId"
    CLIENT_ID = "clientId"
    CLIENT_ID_ALT = "client_id"
    CLIENT_SECRET = "clientSecret"
    CLIENT_SECRET_ALT = "client_secret"
    INSTANCE_URL = "instanceUrl"
    INSTANCE_URL_ALT = "instance_url"
    LOGIN_URL = "loginUrl"
    HAS_ADMIN_CONSENT = "hasAdminConsent"
    AUTHORIZE_URL = "authorizeUrl"
    TOKEN_URL = "tokenUrl"
    REDIRECT_URI = "redirectUri"


class OAuthDefaults:
    """Default values for OAuth configuration."""
    MAX_URL_LENGTH = 2000


class BatchConfig:
    """Batch processing and pagination defaults."""
    DEFAULT_BATCH_SIZE = 50
    DEFAULT_PAGE_SIZE = 100


class CommonStrings:
    """Short string literals shared across connectors (delimiters, punctuation, whitespace, etc.)."""

    COMMA = ","


class IconPaths:
    """Icon path template for connectors."""

    @staticmethod
    def connector_icon(connector_name: str) -> str:
        """Generate icon path for a connector."""
        return f"/icons/connectors/{connector_name.lower().replace(' ', '')}.svg"


class OAuthRedirectPaths:
    """OAuth redirect path template for connector OAuth (relative to app base)."""

    CONNECTOR_CALLBACK = "connectors/oauth/callback/{connector_name}"


class ConnectorRegistryCategories:
    """Shared registry UI category labels for connectors (reuse across connector modules)."""

    IT_SERVICE_MANAGEMENT = "IT Service Management"
    KNOWLEDGE_MANAGEMENT = "Knowledge Management"


class ConnectorRequestKeys:
    """Keys used in connector API request/response bodies."""
    CONNECTOR_TYPE = "connectorType"
    INSTANCE_NAME = "instanceName"
    CONFIG = "config"
    OAUTH_CONFIG_ID = "oauthConfigId"
    AUTH_TYPE = "authType"
    BASE_URL = "baseUrl"
    SCOPE = "scope"  # Connector scope (team/personal)
    CONNECTOR_SCOPE = "connectorScope"


class ConnectorRegistryAuthMetadataKeys:
    """Keys in connector registry `config.auth` metadata (schemas, per-auth-type OAuth)."""

    SCHEMAS = "schemas"
    OAUTH_CONFIGS = "oauthConfigs"


class ConnectorErrorCodes:
    """Stable codes shared with Node and the web client."""

    DESKTOP_OFFLINE = "DESKTOP_OFFLINE"
    DESKTOP_UNCLAIMED = "DESKTOP_UNCLAIMED"
    DESKTOP_OWNED_BY_OTHER_DEVICE = "DESKTOP_OWNED_BY_OTHER_DEVICE"


class SyncRunOutcome(str, Enum):
    """How the last sync run ended, stored on the app doc as ``lastSyncOutcome``."""

    SUCCEEDED = "succeeded"
    # Ran to the end, but did not read all of the source, or a full sync could not remove what is gone there.
    PARTIAL = "partial"
    FAILED = "failed"
    STOPPED = "stopped"
    SKIPPED = "skipped"


class ConnectorStateKeys:
    """Keys for connector state/status fields (typically in connector documents)."""
    IS_CONFIGURED = "isConfigured"
    IS_AUTHENTICATED = "isAuthenticated"
    IS_ACTIVE = "isActive"
    # Counts sync toggles; each appEnabled/appDisabled event a toggle sends carries the count it took.
    TOGGLE_SEQ = "toggleSeq"
    # The toggleSeq of the last turn-on whose appEnabled was published, written once the publish returned. A turn-on
    # retried while that one's publish is still out sees it lower than toggleSeq, and leaves the off markers alone.
    HANDED_OFF_SEQ = "handedOffSeq"
    # When a switch-off for revoked credentials turned the connector off and its appDisabled event and owner notice are still
    # owed. Written with isActive false, removed once both are out; the refresh scan delivers one older than its lease.
    SWITCH_OFF_NOTICE_PENDING_AT = "switchOffNoticePendingAt"
    # True once a sync left out the records only apps posted (a bot-message filter off). While set, an answer on who
    # posted is not exact. Cleared, with the bound below, by a full sync with the filter on that read every conversation
    # from strictly before the bound (Slack's ``oldest`` is exclusive).
    APP_MESSAGES_SKIPPED = "appMessagesSkipped"
    # Epoch ms: the earliest conversation start (a thread's first message, else the message) of any app-only message a
    # sync left with no record. Only lowered while the mark is set; absent under a set mark, no such message was left out.
    APP_MESSAGES_SKIPPED_FROM = "appMessagesSkippedFrom"
    PENDING_FULL_SYNC = "pendingFullSync"
    # When a filter save narrowed what the connector syncs; the next full sync may delete more than usual.
    SCOPE_CHANGED_AT = "scopeChangedAt"
    # When a filter save changed what is indexed; records indexed before it may be de-indexed.
    INDEXING_FILTERS_CHANGED_AT = "indexingFiltersChangedAt"
    LAST_FULL_SYNC_DELETE_AT = "lastFullSyncDeleteAt"
    VECTOR_MEMBERSHIP_BACKFILLED = "vectorMembershipBackfilled"
    VECTOR_MEMBERSHIP_BACKFILL_AFTER_KEY = "vectorMembershipBackfillAfterKey"
    VECTOR_MEMBERSHIP_BACKFILL_FAILURES = "vectorMembershipBackfillFailures"
    VECTOR_MEMBERSHIP_BACKFILL_ATTEMPTS = "vectorMembershipBackfillAttempts"
    VECTOR_MEMBERSHIP_BACKFILL_VRIDS = "vectorMembershipBackfillVrids"
    VECTOR_MEMBERSHIP_BACKFILL_EXHAUSTED = "vectorMembershipBackfillExhausted"
    ROOT_MEMBERSHIP_REQUESTED = "rootMembershipRequested"
    # The version-time runner: how far its one-time scan for records from before version times got, that it finished,
    # and that the connector has owed no version time since (a record written later is still read).
    VERSION_TIME_MARK_AFTER_KEY = "versionTimeMarkAfterKey"
    VERSION_TIME_MARK_DONE = "versionTimeMarkDone"
    VERSION_TIME_BACKFILLED = "versionTimeBackfilled"
    PENDING_RESYNC = "pendingResync"
    LAST_SYNC_STARTED_AT = "lastSyncStartedAtTimestamp"
    LAST_SYNC_FINISHED_AT = "lastSyncFinishedAtTimestamp"
    USER_LINK_STARTED_AT = "userLinkStartedAtTimestamp"
    LAST_SYNC_OUTCOME = "lastSyncOutcome"
    LAST_SYNC_SUMMARY = "lastSyncSummary"
    # In the summary of a run that found a source nobody has sent anything to yet: its first sync is not over.
    NOTHING_SENT_YET = "nothingSentYet"
    # Failed runs in a row; a succeeded run sets 0, a stopped or skipped one leaves it.
    FAILED_SYNCS_IN_A_ROW = "failedSyncsInARow"
    ACTION_ITEMS = "actionItems"
    # What the last sync could not read or match of who may see the content (JSON text). Names people, so only
    # ``GET /connectors/{id}/permissions/status`` (admins) answers it; ``actionItems`` goes to every member.
    PERMISSION_WARNINGS = "permissionWarnings"
    ACCESS_LIMIT_KEPT = "accessLimitKept"
    ACCESS_LIMIT_HELD_BY = "accessLimitHeldBy"
    # app.connectors.core.sync.sync_progress: the running sync's live view, the
    # last runs, and why the last one failed. JSON text, so every graph store holds them.
    SYNC_PROGRESS = "syncProgress"
    SYNC_RUNS = "syncRuns"
    LAST_SYNC_ERROR = "lastSyncError"
    # Set when a connector's first sync starts and cleared once that content is
    # searchable (app.connectors.core.sync.first_sync_watch).
    AWAITING_FIRST_SYNC = "awaitingFirstSync"
    READY_AT = "readyAtTimestamp"
    UPDATED_AT_TIMESTAMP = "updatedAtTimestamp"
    UPDATED_BY = "updatedBy"
    CREATED_AT_TIMESTAMP = "createdAtTimestamp"
    CREATED_BY = "createdBy"
    OWNER_DEVICE_ID = "ownerDeviceId"
    OWNER_DEVICE_NAME = "ownerDeviceName"
    AUTHENTICATED_BY = "authenticatedBy"


CONNECTOR_EMAIL_IDENTITY_INFO = (
    "This connector identifies users by email. Each person should sign in to the platform "
    "with the same address they use in the connected app, so only their own data and access "
    "rules apply. Different emails can mean missing content."
)


# GitLab hides a member's email from most tokens, and a member it cannot match by email gets no
# access, so the GitLab connector says when it can see one.
CONNECTOR_GITLAB_EMAIL_IDENTITY_INFO = (
    CONNECTOR_EMAIL_IDENTITY_INFO + " GitLab shares a member's email address only when the "
    "token belongs to an instance administrator (self-managed GitLab), when the member is an "
    "enterprise user of your GitLab.com top-level group and the token has the Owner role on that "
    "group, or when the member has set a public email on their GitLab profile. Members whose "
    "address GitLab does not share are skipped and cannot see content from this connector."
)


# Shown on the connector type's page and during setup, where connectors of both access modes meet, so it
# has to be true for each. CONNECTOR_EMAIL_IDENTITY_INFO's promise cannot hold: Notion's API has no sharing.
CONNECTOR_NOTION_TEAM_ACCESS_INFO = (
    "Who can search what this connector syncs: only people who connect their own Notion account (the "
    "default for a new connector), or Notion workspace members in your organization (matched by email). "
    "Each person who connects finds only the pages they share from that account. You choose which when you "
    "configure the connector. To keep pages only you can search, use the Notion Personal connector."
)


# These sources have no per-user access rules PipesHub can apply, so a team
# connector's data is readable by the whole organization.
_PERSONAL_CONNECTOR_HINT = (
    "A team connector is for data the whole organization may read. To keep the data to "
    "yourself, set it up as a personal connector instead."
)
_OBJECT_STORE_TEAM_ACCESS_INFO = (
    "If you create a team connector, everyone in your organization can search every bucket it "
    "syncs. With Bucket Names empty, that is every bucket the key can list. "
    + _PERSONAL_CONNECTOR_HINT
)
CONNECTOR_AZURE_BLOB_TEAM_ACCESS_INFO = (
    "If you create a team connector, everyone in your organization can search every container "
    "it syncs. With Container Names empty, that is every container the credentials can list. "
    + _PERSONAL_CONNECTOR_HINT
)
CONNECTOR_AZURE_FILES_TEAM_ACCESS_INFO = (
    "If you create a team connector, everyone in your organization can search every file share "
    "it syncs. With File Share Names empty, that is every share the credentials can list. "
    + _PERSONAL_CONNECTOR_HINT
)
CONNECTOR_GCS_INFO = (
    "If you create a team connector, everyone in your organization can search every bucket it "
    "syncs. With Bucket Names empty, that is every bucket the service account can list. "
    + _PERSONAL_CONNECTOR_HINT
)
CONNECTOR_POSTGRES_INFO = (
    "If you create a team connector, everyone in your organization can search every table it "
    "syncs; table and database permissions are not applied. With Schemas and Tables empty, that "
    "is every table the database user can read. "
    + _PERSONAL_CONNECTOR_HINT
)
CONNECTOR_MARIADB_INFO = (
    "If you create a team connector, everyone in your organization can search every table it "
    "syncs; table and database permissions are not applied. With Tables empty, that is every "
    "table the database user can read. "
    + _PERSONAL_CONNECTOR_HINT
)

# The permission lists must match what test_connection_and_access checks.
CONNECTOR_S3_INFO = (
    "This connector only lists and reads objects, so give it a read-only key. Its IAM policy "
    "needs s3:ListBucket, s3:GetBucketLocation and s3:GetObject on the buckets to sync. It needs "
    "s3:ListAllMyBuckets to discover the buckets and to load the Bucket Names options. For buckets "
    "encrypted with SSE-KMS, also allow kms:Decrypt on the KMS key."
    "\n\n" + _OBJECT_STORE_TEAM_ACCESS_INFO
)
CONNECTOR_MINIO_INFO = (
    "This connector only lists and reads objects, so give it a read-only key. Its MinIO policy "
    "needs s3:ListBucket and s3:GetObject on the buckets to sync. It needs s3:ListAllMyBuckets "
    "to discover the buckets and to load the Bucket Names options."
    "\n\n" + _OBJECT_STORE_TEAM_ACCESS_INFO
)
CONNECTOR_CLOUDFLARE_R2_INFO = (
    "This connector only lists and reads objects, so give it a read-only R2 API token that can list "
    "buckets and read objects. An Admin Read only token can do both, and it can read every bucket in "
    "the account. An Object Read only token limited to the buckets to sync is tighter, if it can list them."
    "\n\n" + _OBJECT_STORE_TEAM_ACCESS_INFO
)


INTERNAL_CONNECTOR_GROUP_NAME = "ConnectorGroup"

