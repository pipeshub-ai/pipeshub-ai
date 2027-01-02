import os
from collections.abc import Mapping

from app.config.constants.arangodb import (
    AccessLimit,
    AccessRule,
    Connectors,
    ConnectorScopes,
    DeleteSource,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
)
from app.models.chat_pins import (
    CHANNEL_PIN_MAX_LENGTH,
    CHANNEL_PINS_PROPERTY,
    CHANNEL_PINS_READ_AT_PROPERTY,
    CHANNEL_PINS_STORED_MAX,
)
from app.models.entities import RecordGroupType, RecordType
from app.models.mail_state import (
    MAIL_ATTACHMENT_NAME_MAX_LENGTH,
    MAIL_ATTACHMENT_NAMES_STORED_MAX,
    MAIL_FLAG_STATUSES,
    MAIL_IMPORTANCES,
    MAIL_LIST_ID_MAX_LENGTH,
)
from app.models.page_labels import (
    PAGE_LABEL_MAX_LENGTH,
    PAGE_LABELS_PROPERTY,
    PAGE_LABELS_READ_AT_PROPERTY,
    PAGE_LABELS_STORED_MAX,
)
from app.utils.mail_address import MAIL_RECIPIENTS_STORED_MAX


def arango_graph_store(env: Mapping[str, str] | None = None) -> bool:
    """Whether the graph store is ArangoDB (``DATA_STORE``, which defaults to it). A start of an older release there
    re-applies its strict schemas to every collection but records and apps (those are generation-guarded), and ArangoDB
    then refuses every later write to a document carrying a field the older schema lacks. So a field new to another
    collection is not written on ArangoDB until the release that allows it is the oldest one a deployment can roll
    back to."""
    return (os.environ if env is None else env).get("DATA_STORE", "arangodb").strip().lower() == "arangodb"


# One list for every status field: the three used to drift apart, and a status
# a writer can produce but a schema rejects fails the write at runtime.
PROGRESS_STATUS_VALUES = [status.value for status in ProgressStatus]

# User schema for ArangoDB
orgs_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},  # orgId
            "accountType": {"type": "string", "enum": ["individual", "enterprise"]},
            "name": {"type": "string"},
            "isActive": {"type": "boolean", "default": False},
            "website": {"type": ["string", "null"]},
            "industry": {"type": ["string", "null"]},
            "ownershipType": {"type": ["string", "null"]},
            "phone": {"type": ["string", "null"]},
            "dunsId": {"type": ["string", "null"]},
            "isExternal": {"type": "boolean", "default": False},
            # The org an external organisation (a CRM account) belongs to.
            "parentOrgId": {"type": ["string", "null"]},
            # organization_key of the name (app.modules.entity_resolution.organizations):
            # how an extracted name finds an external organisation.
            "normalizedName": {"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            "sourceCreatedAtTimestamp": {"type": ["number", "null"]},
            "sourceLastModifiedTimestamp": {"type": ["number", "null"]},
            # app.modules.indexing.entity_index_rebuild
            "entityIndexState": {"type": ["string", "null"]},
            "entityIndexPhase": {"type": ["string", "null"]},
            "entityIndexAfterKey": {"type": ["string", "null"]},
            "entityIndexAttempts": {"type": ["integer", "null"]},
            "entityIndexFailures": {"type": ["integer", "null"]},
            "entityIndexExhausted": {"type": ["boolean", "null"]},
            "entityIndexTarget": {"type": ["string", "null"]},
            "entityIndexErrors": {"type": ["integer", "null"]},
            "entityIndexSweptAt": {"type": ["number", "null"]},
            "entityIndexSweepOffset": {"type": ["string", "null"]},
            "entityIndexSweepFailures": {"type": ["integer", "null"]},
        },
        "required": ["accountType", "isActive"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the organization schema.",
}

user_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},  # uuid
            "userId": {"type": "string"},
            "orgId": {"type": "string"},
            "firstName": {"type": "string"},
            "middleName": {"type": "string"},
            "lastName": {"type": "string"},
            "fullName": {"type": "string"},
            "email": {"type": "string"},
            "designation": {"type": "string"},
            "profileId": {"type": ["string", "null"]},
            "businessPhones": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 0,
            },
            "isActive": {"type": "boolean", "default": False},
            # What sort of principal this is. Absent on nodes written before
            # this field existed and on anything an older producer sends, so
            # readers treat absence as "human" rather than as unknown.
            #
            # Always carried on the event, never worked out here. The user
            # management service decides what is a service account, and a
            # second rule in this process — reading the address, say — would
            # be a copy of that one, free to drift. Nodes that predate the
            # field are stamped by ServiceAccountKindMigrationService from a
            # list that service stages, which writes this field and nothing
            # else; replaying the creation event for them would do far more.
            "kind": {"type": "string", "enum": ["human", "service"]},
            # Whether an administrator has switched this service account off.
            # Separate from `isActive`, which soft-delete owns and which a
            # rename sets back to true — a disable stored there would not
            # survive one. Absent means not disabled, so a node that predates
            # this field, or a person, reads as usable.
            "isDisabled": {"type": "boolean"},
            # Written only by a connector's user upsert, cleared when a person's account takes the node: the orphan sweep removes
            # an inactive node with this mark once nothing but its org links it.
            "connectorStub": {"type": "boolean"},
            # The user's default knowledge base. Claimed here, in one conditional write, before the knowledge base is
            # written, so two writers of one user's default agree on its key and a key is never used twice.
            "defaultKnowledgeBaseId": {"type": "string"},
            # The door of custom sources (services/graph_db/common/push_door.py): their grants count for this node only while
            # ``pushOpenFor`` equals ``userId``. ``pushCheck`` names one attempt to open it; the owner fields, whose grants it carries.
            "pushOpenFor": {"type": ["string", "null"]},
            "pushCheck": {"type": ["string", "null"]},
            "pushOwnerAccount": {"type": ["string", "null"]},
            "pushOwnerLife": {"type": ["string", "null"]},
            # Arango collection entry
            "createdAtTimestamp": {"type": "number"},
            # Arango collection entry
            "updatedAtTimestamp": {"type": "number"},
            # Every address the node was given a grant of a custom source for.
            "pushAddresses": {"type": ["array", "null"], "items": {"type": "string"}},
        },
        "required": ["email"],  # Required fields
        "additionalProperties": False,  # disallow extra fields
    },
    "level": "strict",  # Strict validation (reject invalid documents)
    "message": "Document does not match the user schema.",
}

# Raised by one with every change to ``user_schema``'s rule; applied as ``APP_SCHEMA_GENERATION`` is. The rule is strict, so
# one an older start put back refuses every write of a person that carries a newer field, closing its door included.
# tests/unit/schema/test_record_schema_generation.py pins its hash.
USER_SCHEMA_GENERATION = 1
user_schema["rule"]["$comment"] = f"pipeshub-user-schema gen={USER_SCHEMA_GENERATION}"

user_group_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string"},
            # should be a uuid
            "externalGroupId": {"type": "string", "minLength": 1},
            "connectorName": {
                "type": "string",
                "enum": [connector.value for connector in Connectors],
            },
            "connectorId": {"type": "string"},
            "mail": {"type": ["string", "null"]},
            "mailEnabled": {"type": "boolean", "default": False},
            # Arango collection entry
            "createdAtTimestamp": {"type": "number"},
            # Arango collection entry
            "updatedAtTimestamp": {"type": "number"},
            "lastSyncTimestamp": {"type": "number"},  # Arango collection entry
            "isDeletedAtSource": {"type": "boolean", "default": False},
            "deletedAtSourceTimestamp": {"type": "number"},
            "sourceCreatedAtTimestamp": {"type": "number"},
            "sourceLastModifiedTimestamp": {"type": "number"},
        },
        "required": [
            "groupName",
            "externalGroupId",
            "connectorName",
            "createdAtTimestamp",
        ],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the record group schema.",
}

app_role_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string"},
            # should be a uuid
            "externalRoleId": {"type": "string", "minLength": 1},
            "parentRoleId": {"type": ["string", "null"]},
            "connectorName": {
                "type": "string",
                "enum": [connector.value for connector in Connectors],
            },
            "connectorId": {"type": "string"},
            # Arango collection entry
            "createdAtTimestamp": {"type": "number"},
            # Arango collection entry
            "updatedAtTimestamp": {"type": ["number", "null"], "default": None},
            "lastSyncTimestamp": {"type": "number"},  # Arango collection entry
            "isDeletedAtSource": {"type": "boolean", "default": False},
            "deletedAtSourceTimestamp": {"type": ["number", "null"], "default": None},
            "sourceCreatedAtTimestamp": {"type": ["number", "null"], "default": None},
            "sourceLastModifiedTimestamp": {"type": ["number", "null"], "default": None},
        },
        "required": [
            "name",
            "externalRoleId",
            "connectorName",
            "connectorId",
            "createdAtTimestamp",
        ],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the app role schema.",
}

app_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "name": {"type": "string"},
            "type": {"type": "string"},
            "appGroup": {"type": "string"},
            "authType": {"type": "string"},
            "scope": {"type": "string", "enum": [scope.value for scope in ConnectorScopes]},
            "isActive": {"type": "boolean", "default": True},
            "isAgentActive": {"type": "boolean", "default": False},
            "isConfigured": {"type": "boolean", "default": False},
            "isAuthenticated": {"type": "boolean", "default": False},
            "pendingFullSync": {"type": "boolean", "default": False},
            "pendingResync": {"type": ["boolean", "null"]},
            # When a filter save narrowed the sync scope, changed the indexing filters, and when a full sync last deleted
            # what it no longer saw (app.connectors.core.sync.full_sync_delete).
            "scopeChangedAt": {"type": ["number", "null"]},
            "indexingFiltersChangedAt": {"type": ["number", "null"]},
            "lastFullSyncDeleteAt": {"type": ["number", "null"]},
            # app.connectors.core.sync.sync_runner: when the last run started and ended, and how.
            "lastSyncStartedAtTimestamp": {"type": ["number", "null"]},
            "lastSyncFinishedAtTimestamp": {"type": ["number", "null"]},
            # app.services.messaging.kafka.handlers.entity: rewritten while a user-link pass runs, left to go stale after it.
            "userLinkStartedAtTimestamp": {"type": ["number", "null"]},
            "lastSyncOutcome": {"type": ["string", "null"]},
            # The boot resume licence whose start event began the last run: a second delivery of the same event finds its own token
            # here (app.connectors.core.sync.resume_claim.begin_licence) and is dropped.
            "bootResumeToken": {"type": ["string", "null"]},
            # Which clock lastSyncStartedAtTimestamp is on ("pod": written before the process knew the claim store's clock; "store"), and the
            # same start on the store's clock once known, and the start it was made for (app.connectors.core.sync.resume_claim).
            "syncStartClock": {"type": ["string", "null"]},
            "syncStartedAtStore": {"type": ["number", "null"]},
            "syncStartedAtStoreFor": {"type": ["number", "null"]},
            # Which clock the running row's heartbeat (updatedAtTimestamp) is on, and a reader's note of a pod-clock heartbeat and the store's time then
            # (app.connectors.core.sync.resume_claim).
            "syncHeartbeatClock": {"type": ["string", "null"]},
            "syncHeartbeatSeen": {"type": ["number", "null"]},
            "syncHeartbeatSeenAt": {"type": ["number", "null"]},
            # The pod (host name) whose connectors process started the run a running row shows (app.connectors.core.sync.sync_coordinator).
            "syncRunPod": {"type": ["string", "null"]},
            # The start time of the run a person asked to stop that could not be stopped there and then; its repair owes no resync (sync_runner.SYNC_STOP_REQUESTED_FOR).
            "syncStopRequestedFor": {"type": ["number", "null"]},
            "lastSyncSummary": {"type": ["string", "null"]},
            "failedSyncsInARow": {"type": ["number", "null"]},
            # What the connector's admin has to do (JSON text, see ActionItem); null when nothing.
            "actionItems": {"type": ["string", "null"]},
            # What the last sync could not read or match of who may see the content (JSON text, see access_status.WARNINGS_KEY).
            "permissionWarnings": {"type": ["string", "null"]},
            # A full sync with a licence ended and could not lift the accessLimit (sync_runner); null once it is lifted.
            "accessLimitKept": {"type": ["boolean", "null"]},
            # How many nodes of each collection kept access that sync could not confirm (JSON text), when that was why.
            "accessLimitHeldBy": {"type": ["string", "null"]},
            # app.connectors.core.sync.sync_progress: the running sync's live view,
            # the last runs, and why the last run failed (JSON text).
            "syncProgress": {"type": ["string", "null"]},
            "syncRuns": {"type": ["string", "null"]},
            "lastSyncError": {"type": ["string", "null"]},
            # app.connectors.core.sync.first_sync_watch
            "awaitingFirstSync": {"type": ["boolean", "null"]},
            "readyAtTimestamp": {"type": ["number", "null"]},
            "queuedAtTimestamp": {"type": ["number", "null"]},
            # Set when sync is turned on; see toggle_connector_instance.
            "enabledAtTimestamp": {"type": ["number", "null"]},
            # Moves with every sync toggle, whose events carry the value (_handle_app_disabled). Incremented in AQL, which computes in doubles.
            "toggleSeq": {"type": ["number", "null"]},
            # The toggleSeq of the last turn-on whose appEnabled was published (toggle_connector_instance).
            "handedOffSeq": {"type": ["number", "null"]},
            # app.services.graph_db.common.app_visibility: what an off connector's records do ("keep" served, "hide" not; absent:
            # made before the setting, kept), when an admin turned it off, when its credentials were found revoked, and when it
            # was turned off for a configuration save.
            "recordsWhenOff": {"type": ["string", "null"]},
            "adminOffAt": {"type": ["number", "null"]},
            "credentialsRevokedAt": {"type": ["number", "null"]},
            "configSaveOffAt": {"type": ["number", "null"]},
            # ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT: a revoked-sign-in switch-off whose event and notice are still owed.
            "switchOffNoticePendingAt": {"type": ["number", "null"]},
            # app.connectors.core.base.data_processor.link_catchup: the start of the last run known to have written link
            # keys and its key version, and the time from which a run without link writes left records owed a catch-up.
            "linkKeysRunFor": {"type": ["number", "null"]},
            "linkKeysRunVersion": {"type": ["number", "null"]},
            "linkCatchUpFrom": {"type": ["number", "null"]},
            "vectorMembershipBackfilled": {"type": "boolean", "default": False},
            # app.modules.retrieval.record_query.role_carriers: "RECORD_TYPE:EDGE_TYPE" pairs the
            # connector's records carry. They are exact for the person-role edge types and writer protocol
            # that roleCarriersVersion names (role_carriers_version), and for nothing else.
            "roleCarriers": {"type": ["array", "null"], "items": {"type": "string"}},
            "roleCarriersVersion": {"type": ["string", "null"]},
            # Written by earlier builds in place of roleCarriersVersion; no longer read.
            "roleCarriersComplete": {"type": ["boolean", "null"]},
            # The last record id the backfill has read, and the roleCarriersVersion it was reading for, so a stopped
            # backfill resumes there and one for another version starts again.
            "roleCarriersAfter": {"type": ["string", "null"]},
            "roleCarriersScan": {"type": ["string", "null"]},
            # The process paging the connector and when its hold runs out (store clock, ms), so one process pages it.
            "roleCarriersClaim": {"type": ["string", "null"]},
            "roleCarriersClaimUntil": {"type": ["number", "null"]},
            # The chat-author backfill (backfill_chat_authors): the last record key it copied, the process paging it and when that hold
            # runs out (store clock, ms), and the version stamped once every older chat record has been read.
            "chatAuthorsCursor": {"type": ["string", "null"]},
            "chatAuthorsClaim": {"type": ["string", "null"]},
            "chatAuthorsClaimUntil": {"type": ["number", "null"]},
            "chatAuthorsVersion": {"type": ["number", "null"]},
            # app.connectors.core.interfaces.connector.declaration: what the connector declares about the records it writes (JSON text).
            "connectorDeclaration": {"type": ["string", "null"]},
            "vectorMembershipBackfillAfterKey": {"type": ["string", "null"]},
            # The version-time runner's scan cursor, its end, and the connector drained once.
            "versionTimeMarkAfterKey": {"type": ["string", "null"]},
            "versionTimeMarkDone": {"type": "boolean"},
            "versionTimeBackfilled": {"type": "boolean"},
            "vectorMembershipBackfillFailures": {"type": ["integer", "null"]},
            "vectorMembershipBackfillAttempts": {"type": ["integer", "null"]},
            "vectorMembershipBackfillVrids": {"type": ["integer", "null"]},
            "vectorMembershipBackfillExhausted": {"type": ["boolean", "null"]},
            # app.services.permissions.structure_generation: moves with every structural write of the connector
            "scopeProjectionGeneration": {"type": ["number", "null"]},  # incremented in AQL, which computes in doubles
            "scopeProjectionUnsafe": {"type": ["boolean", "number", "null"]},  # a mark: true (older code) or a time
            "scopeProjectionPendingRoots": {"type": ["string", "null"]},  # {root: generation} awaiting a rewrite (see permissions.pending)
            "scopeProjectionOpened": {"type": ["number", "null"]},  # writes started that could not be undone, and finished (see unclosed_writes)
            "scopeProjectionClosed": {"type": ["number", "null"]},
            "scopeProjectionOpenWrites": {"type": ["string", "null"]},  # {token: {deadline, roots}} of the writes counted as opened (see open_write)
            "scopeSweepState": {"type": ["string", "null"]},  # {failures, error, retry time} of the sweep of this connector (see scope_sweep)
            "scopeCurrentAt": {"type": ["number", "null"]},  # when a sweep last found the connector current (see scope_sweep.CURRENT_KEY)
            "scopeRewriteLease": {"type": ["string", "null"]},  # {holder, deadline} of the rewriter that holds the connector (see permissions.rewrite_lease)
            "aclFilterMode": {"type": ["string", "null"]},  # the admin's permission filter mode for this connector (see permissions.currency.MODE_KEY)
            # app.services.vector_db.scope_backfill: the checkpoint of the permission scope-field back-fill
            "scopeBackfillState": {"type": ["string", "null"]},
            "scopeBackfillAfter": {"type": ["string", "null"]},
            "scopeBackfillVersion": {"type": ["integer", "null"]},
            "scopeBackfillGeneration": {"type": ["integer", "null"]},
            "scopeBackfillStructureGeneration": {"type": ["number", "null"]},  # what the pass read first
            "scopeBackfillUnsafe": {"type": ["boolean", "number", "null"]},
            "scopeBackfillRecords": {"type": ["integer", "null"]},
            "scopeBackfillStale": {"type": ["integer", "null"]},
            "scopeBackfillError": {"type": ["string", "null"]},
            "scopeBackfillLegacy": {"type": ["integer", "null"]},
            "scopeBackfillExact": {"type": ["boolean", "null"]},  # the pass ended with no stale or legacy point (see currency.app_is_exact)
            # app.modules.indexing.entity_index_rebuild
            "entityIndexState": {"type": ["string", "null"]},
            "entityIndexPhase": {"type": ["string", "null"]},
            "entityIndexAfterKey": {"type": ["string", "null"]},
            "entityIndexAttempts": {"type": ["integer", "null"]},
            "entityIndexFailures": {"type": ["integer", "null"]},
            "entityIndexExhausted": {"type": ["boolean", "null"]},
            "entityIndexTarget": {"type": ["string", "null"]},
            "entityIndexErrors": {"type": ["integer", "null"]},
            # app.modules.indexing.entity_facets: the payload-only facet backfill
            "entityFacetsState": {"type": ["string", "null"]},
            "entityFacetsPhase": {"type": ["string", "null"]},
            "entityFacetsAfterKey": {"type": ["string", "null"]},
            "entityFacetsErrors": {"type": ["integer", "null"]},
            "entityFacetsExhausted": {"type": ["boolean", "null"]},
            # app.modules.indexing.record_label_repair
            "recordLabelRepairState": {"type": ["string", "null"]},
            "recordLabelRepairAfterKey": {"type": ["string", "null"]},
            "recordLabelRepairRepaired": {"type": ["integer", "null"]},
            "recordLabelRepairSkipped": {"type": ["integer", "null"]},
            "recordLabelRepairMissing": {"type": ["integer", "null"]},
            "recordLabelRepairFailures": {"type": ["integer", "null"]},
            "recordLabelRepairAttempts": {"type": ["integer", "null"]},
            "recordLabelRepairExhausted": {"type": ["boolean", "null"]},
            # app.connectors.services.stored_content_heal
            "storedContentHealState": {"type": ["string", "null"]},
            "storedContentHealAfterKey": {"type": ["string", "null"]},
            "storedContentHealChecked": {"type": ["integer", "null"]},
            "storedContentHealMissing": {"type": ["integer", "null"]},
            "storedContentHealHealed": {"type": ["integer", "null"]},
            "storedContentHealOrphaned": {"type": ["integer", "null"]},
            "storedContentHealFailures": {"type": ["integer", "null"]},
            "storedContentHealAttempts": {"type": ["integer", "null"]},
            "storedContentHealExhausted": {"type": ["boolean", "null"]},
            "propSweepEpoch": {"type": ["integer", "null"]},
            "propSweep": {"type": ["string", "null"]},
            "rootMembershipRequested": {"type": ["boolean", "null"]},
            "createdBy": {"type": ["string", "null"]},
            "updatedBy": {"type": ["string", "null"]},
            "authenticatedBy": {"type": ["string", "null"]},
            "lastSyncedBy": {"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            "status": {"type": ["string", "null"]},
            "isLocked": {"type": ["boolean", "null"]},
            "ownerDeviceId": {"type": ["string", "null"]},
            "ownerDeviceName": {"type": ["string", "null"]},
            "permissionModel": {
                "type": ["string", "null"],
                "enum": [
                    PermissionModel.APP_LEVEL.value,
                    PermissionModel.RECORD_LEVEL.value,
                    None,
                ],
            },
            # Who reaches the connector while it is limited (see AccessLimit); absent or null: no limit.
            "accessLimit": {
                "type": ["string", "null"],
                "enum": [limit.value for limit in AccessLimit] + [None],
            },
            # The row of a custom source. ``ingestSeq`` is raised by every write to it, so writers take turns on the row.
            "ingestSeq": {"type": ["number", "null"]},
            "ingestMode": {"type": ["string", "null"], "enum": ["push", None]},
            "orgGrantsAllowed": {"type": ["boolean", "null"]},
            "ingestCredentials": {"type": ["array", "null"], "items": {"type": "string"}},
            "ingestItemLimit": {"type": ["number", "null"]},
            "ingestTotals": {"type": ["object", "null"], "additionalProperties": {"type": "number"}},
            "removingLists": {"type": ["number", "null"]},
            "removalsLeft": {"type": ["number", "null"]},
            "ingestRound": {"type": ["number", "null"]},
            "restoreId": {"type": ["string", "null"]},
            # ``accessLimit`` NONE only until a start-up check that failed succeeds; absent: NONE is for good.
            "accessCheckPending": {"type": ["boolean", "null"]},
            "resyncRequired": {"type": ["boolean", "null"]},
            # Why a source waits for everything to be sent again, and whether that closed it (and so may open it).
            "resyncReason": {"type": ["string", "null"]},
            "closedForResync": {"type": ["boolean", "null"]},
            # KB-specific optional fields
            "orgId": {"type": ["string", "null"]},
            "description": {"type": ["string", "null"]},
            "hideConnector": {"type": ["boolean", "null"]},
            # Excludes this KB from list/browse/unscoped-search surfaces even
            # though it is a normal KB app; explicit filters.kb still resolves it.
            "isHidden": {"type": ["boolean", "null"]},
            # JWT user who POSTed a hidden create. The project owner is
            # createdBy; this is who may delete an empty unused copy after a
            # lost link race (they are WRITER, not OWNER).
            "initiatedBy": {"type": ["string", "null"]},
            # The commenter backfill's version once it has passed every record of the connector
            # (data_processor/commenters.py, COMMENTERS_BACKFILL_VERSION).
            "commentersBackfilled": {"type": ["integer", "null"], "minimum": 1},
            # True once a sync ran with app messages left out (Slack's bot-message filter off): records posted only by
            # apps are then missing, so an answer on who posted is not exact. A later sync with the filter on clears it
            # only when it reads every message from before appMessagesSkippedFrom.
            "appMessagesSkipped": {"type": ["boolean", "null"]},
            # Epoch ms: the earliest conversation start (the thread's first message, else the message itself) of an
            # app-only message a sync left with no record. Cleared together with appMessagesSkipped.
            "appMessagesSkippedFrom": {"type": ["integer", "null"], "minimum": 1},
        },
        "required": [
            "name",
            "type",
            "appGroup",
            "scope",
            "isActive",
            "createdAtTimestamp"
        ],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the app schema.",
}

# Raised by one with every change to ``app_schema`` (8: bootResumeToken; 9: syncStartClock, syncStartedAtStore (an earlier build's rule); 10: + syncStartedAtStoreFor, syncHeartbeatClock, syncHeartbeatSeen, syncHeartbeatSeenAt; 11: + failedSyncsInARow; 12: + syncRunPod, syncStopRequestedFor; 13: + versionTimeMarkAfterKey, versionTimeMarkDone, versionTimeBackfilled; 14: + recordsWhenOff, adminOffAt, credentialsRevokedAt, configSaveOffAt, handedOffSeq; 15: + connectorDeclaration; 16: + syncProgress, syncRuns, lastSyncError, awaitingFirstSync, readyAtTimestamp; 17: + switchOffNoticePendingAt; 18: + linkKeysRunFor, linkKeysRunVersion, linkCatchUpFrom; 19: + accessLimitKept; 20: + accessLimitHeldBy; 21: + accessLimit NONE and the custom source's fields; 22: + commentersBackfilled; 23: + chatAuthorsCursor, chatAuthorsClaim, chatAuthorsClaimUntil, chatAuthorsVersion; 24: + permissionWarnings; 25: + scopeCurrentAt; 26: + appMessagesSkipped; 27: + appMessagesSkippedFrom); applied as ``RECORD_SCHEMA_GENERATION`` is (see below).
# tests/unit/schema/test_record_schema_generation.py pins a hash of the rule to this number.
APP_SCHEMA_GENERATION = 27
app_schema["rule"]["$comment"] = f"pipeshub-app-schema gen={APP_SCHEMA_GENERATION}"

# Record schema for ArangoDB
record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "recordName": {"type": "string", "minLength": 1},
            # should be a uuid
            "externalRecordId": {"type": "string", "minLength": 1},
            "connectorId": {"type": ["string", "null"]},
            "externalGroupId": {"type": ["string", "null"]},
            "externalParentId": {"type": ["string", "null"]},
            "externalRevisionId": {"type": ["string", "null"], "default": None},
            "externalRootGroupId": {"type": ["string", "null"]},
            "recordGroupId": {"type": ["string", "null"]},
            "rootRecordGroupId": {"type": ["string", "null"]},
            "recordType": {
                "type": "string",
                "enum": [record_type.value for record_type in RecordType],
            },
            "version": {"type": "number", "default": 0},
            "origin": {"type": "string", "enum": [origin.value for origin in OriginTypes]},
            "connectorName": {
                "type": "string",
                "enum": [connector.value for connector in Connectors],
            },
            "mimeType": {"type": ["string", "null"], "default": None},
            "webUrl": {"type": ["string", "null"]},
            # Arango collection entry
            "createdAtTimestamp": {"type": "number"},
            # Arango collection entry
            "updatedAtTimestamp": {"type": "number"},
            "lastSyncTimestamp": {"type": ["number", "null"]},
            "sourceCreatedAtTimestamp": {"type": ["number", "null"]},
            "sourceLastModifiedTimestamp": {"type": ["number", "null"]},
            # Knowledge-base uploads: what set the two above (SourceTimestampOrigin).
            # A pattern, so a new origin needs no schema release first.
            "sourceTimestampOrigin": {"type": "string", "pattern": "^[a-z_]{1,32}$"},
            # What the upload had set, kept while dates the content states replace it.
            "uploadSourceCreatedAtTimestamp": {"type": ["number", "null"]},
            "uploadSourceLastModifiedTimestamp": {"type": ["number", "null"]},
            "uploadSourceTimestampOrigin": {"type": "string", "pattern": "^[a-z_]{1,32}$"},
            # The source's time for the content version held, the externalRevisionId it was read for, and the marker of
            # a read still owed (app.models.source_dates). Null removes them.
            "sourceVersionTimestamp": {"type": ["number", "null"]},
            "sourceVersionRevisionId": {"type": ["string", "null"]},
            "sourceVersionPendingAt": {"type": ["number", "null"]},
            # Knowledge-base uploads: a day the uploader stated (epoch ms at 00:00 UTC of the day, so a multiple of a day),
            # who stated it, and through a person or an app.
            "statedDocumentTimestamp": {"type": ["number", "null"], "multipleOf": 86400000},
            "statedDocumentDateBy": {"type": ["string", "null"]},
            "statedDocumentDateVia": {"enum": ["user", "app", None]},
            "isDeleted": {"type": "boolean", "default": False},
            "isArchived": {"type": "boolean", "default": False},
            "isVLMOcrProcessed": {"type": ["boolean", "null"], "default": False},
            "deletedByUserId": {"type": ["string", "null"]},
            # Soft delete: when the record entered the trash, who put it there,
            # the batch a restore brings back together, and the purge's retries.
            "deletedAtTimestamp": {"type": ["number", "null"]},
            "deleteSource": {
                "type": ["string", "null"],
                "enum": [source.value for source in DeleteSource] + [None],
            },
            "deleteBatchId": {"type": ["string", "null"]},
            "purgeAttempts": {"type": ["number", "null"]},
            "purgeLastError": {"type": ["string", "null"]},
            # When the last purge failed (ms); a stuck record gets its attempts back some days after it.
            "purgeLastFailedAt": {"type": ["number", "null"]},
            # The source id a trashed record gave up when a live record moved onto it.
            "trashedExternalRecordId": {"type": ["string", "null"]},
            # Link keys (internal; never returned by the API): digests of where the record lives and what it refers
            # to, and the flag a key probe that could not finish inline sets on the record its referrers point at.
            "linkKeysDigest": {"type": ["string", "null"]},
            "linkRefsDigest": {"type": ["string", "null"]},
            "linksJoinPending": {"type": ["boolean", "null"]},
            # When a restore brought the record back; see RESTORED_AT_FIELD.
            "restoredAtTimestamp": {"type": ["number", "null"]},
            "processingStartedAt": {"type": ["number", "null"]},
            # Clocks the stranded-record sweep in indexing_main ages rows on,
            # and how many times it has re-sent the record since it was queued.
            "queuedAtTimestamp": {"type": ["number", "null"]},
            "lastRepublishedAt": {"type": ["number", "null"]},
            "republishCount": {"type": ["number", "null"]},
            # Record processing diagnostics (internal; never returned by the API):
            # when the record first went in line for the current run, when its
            # last run failed, how many attempts it has had, and the PDF page count.
            "firstQueuedAt": {"type": ["number", "null"]},
            # Internal: a vector-store reindex's claim on the record's QUEUED mark.
            "rebuildClaimToken": {"type": ["string", "null"]},
            "failedAt": {"type": ["number", "null"]},
            "indexingAttempts": {"type": ["integer", "null"], "minimum": 0},
            "pageCount": {"type": ["integer", "null"], "minimum": 1},
            # The hex md5 of the bytes that were last fully indexed (internal; never returned by the API). Written only
            # when an index completes from those bytes, so unlike md5Checksum a connector sync never overwrites it.
            "indexedMd5": {"type": ["string", "null"]},
            # A scanned PDF's layered copy kept for viewing (app/modules/ocr/viewing.py; internal; never returned by the API):
            # its storage document and the content revision it was made from. Written only where the OCR text layer runs.
            "ocrLayerDocumentId": {"type": ["string", "null"]},
            "ocrLayerRev": {"type": ["string", "null"]},
            # The taxonomy entities a record linked to, kept (internal; never returned by the API) only while taking its
            # index back is unfinished, so a retry can still clean up the entity points that nothing else reaches.
            "pendingTaxonomyRefs": {"type": ["array", "null"], "items": {"type": "object"}},
            # A record whose source rate-limited its content fetch: when it may
            # be sent again, and when this run of waits began (see
            # app/modules/indexing/rate_limit_deferral.py).
            "retryNotBefore": {"type": ["number", "null"]},
            # True while a rate-limit wait is pending (set with retryNotBefore, removed when it is acted on), and on an upload the sweep may re-send
            # (restored or pushed): the keys of the sweep's two seeks.
            "deferralPending": {"type": ["boolean", "null"]},
            # True while a record waits (QUEUED, NOT_STARTED), null once it has left: derived by the provider from the status on every write that
            # carries one; a field of the sweep's due index.
            "waitingMarker": {"type": ["boolean", "null"]},
            "strandRepublish": {"type": ["boolean", "null"]},
            "rateLimitedSince": {"type": ["number", "null"]},
            # A record handed back to the broker for a model provider's rate-limit wait: when its delayed message
            # fires. The recovery scans skip it until then (``processingStartedAt`` stays the real start).
            "deferredUntilMs": {"type": ["number", "null"]},
            # When (ms) a record was first handed back for a model provider's rate limit, set once and never moved:
            # ``RATE_LIMIT_MAX_WAIT_S`` of wall time since then ends the record. Cleared when the record ends.
            "rateLimitedSinceMs": {"type": ["number", "null"]},
            # A Force reindex requested for the record and not yet served by a refresh run: its id, and when it was made
            # (ms). Read by every record event and the intent sweep (app/modules/indexing/refresh_intent.py).
            "refreshIntentId": {"type": ["string", "null"]},
            "refreshIntentAtMs": {"type": ["number", "null"]},
            # The id of the newest Force reindex request whose refresh ran on the record, written in the statement that clears the request: every
            # replica sees that it was served (identity, never wall time: the hosts' clocks differ).
            "refreshDoneId": {"type": ["string", "null"]},
            "parsingStatus": {"type": "string", "enum": PROGRESS_STATUS_VALUES},
            "indexingStatus": {
                "type": "string",
                # CONNECTOR_DISABLED is deprecated (use AUTO_INDEX_OFF) but still on old records.
                "enum": [*PROGRESS_STATUS_VALUES, "CONNECTOR_DISABLED"],
            },
            "extractionStatus": {"type": "string", "enum": PROGRESS_STATUS_VALUES},
            "isLatestVersion": {"type": "boolean", "default": True},
            "isDirty": {"type": "boolean", "default": False},  # needs re indexing
            "reason": {"type": ["string", "null"]},  # fail reason, didn't index reason
            # How the record was indexed, e.g. that only part of a large text file is (not a failure).
            "indexingNote": {"type": ["string", "null"]},
            # Credentials redacted from the content before indexing (S-2).
            "secretsRedacted": {"type": ["integer", "null"], "minimum": 0},
            # Promoted duplicates of this record still need its taxonomy copied.
            "duplicateReconcilePending": {"type": "boolean"},
            # Classification waits for the record's first use (ENABLE_CLASSIFY_ON_FIRST_USE).
            "extractionDeferred": {"type": "boolean"},
            # app.modules.indexing.duplicate_reconcile
            "duplicateReconcileAttempts": {"type": ["integer", "null"]},
            "duplicateReconcileDueAt": {"type": ["number", "null"]},
            # Monotonic, bumped by every arm of the flag; a clear acts only on the token it read.
            "duplicateReconcileToken": {"type": ["integer", "null"]},
            # Enrichment a duplicate copy still owes (app.modules.pipeline.followers). Present-or-absent:
            # a settled copy has the field removed, so the due-time indexes hold owed rows only.
            "classifyOwed": {"type": ["boolean", "null"]},
            "entitiesOwed": {"type": ["boolean", "null"]},
            "classifyOwedDueAt": {"type": ["number", "null"]},
            "entitiesOwedDueAt": {"type": ["number", "null"]},
            "owedSince": {"type": ["number", "null"]},  # when the copy began to owe: its retry wait grows with it
            "uploadedBy": {"type": ["string", "null"]},  # uploader userId
            "lastIndexTimestamp": {"type": ["number", "null"]},
            "hasIndexedCopy": {"type": "boolean"},
            "lastExtractionTimestamp": {"type": ["number", "null"]},
            # A pattern, not an enum: widening an enum on this strict schema is a
            # release that must ship before any writer of the new value.
            "entityExtractionStatus": {"type": "string", "pattern": "^[A-Z_]{1,32}$"},
            "lastEntityExtractionTimestamp": {"type": ["number", "null"]},
            "entityExtractionStrategy": {"type": ["string", "null"]},
            "entityExtractorVersion": {"type": ["string", "null"]},
            "summaryDocumentId": {"type": ["string", "null"]},
            "virtualRecordId": {"type": ["string", "null"], "default": None},
            # Names the life of the vertex: minted at insert, changed only by a restore from the trash.
            "incarnationId": {"type": ["string", "null"]},
            "previewRenderable": {"type": ["boolean", "null"], "default": True},
            # Claims (app/modules/attributes/claims.py): JSON text, written only by the claim writers under attrRev.
            "sourceAttributes": {"type": ["string", "null"]},
            "extractedAttributes": {"type": ["string", "null"]},
            "valuesAsOf": {"type": ["string", "null"]},
            # The source's own version stamp (epoch ms), written by the connector with the core fields.
            "sourceVersion": {"type": ["number", "null"]},
            # Whether the content is live at its source (app/models/content_state.py). A pattern, not an enum, as above.
            "contentState": {"type": ["string", "null"], "pattern": "^[a-z_]{1,32}$"},
            # Set by the store on every write (computed values, app/services/graph_db/attr_rev.py).
            "attrRev": {"type": ["number", "null"]},
            "changedAt": {"type": ["number", "null"]},
            # Resolved values (attr_rev.RESOLVED_VALUE_PROPERTIES): Neo4j keeps them on the record node, so a record read
            # and written back carries them; ArangoDB and PostgreSQL keep them outside the record document.
            "rv_kw": {"type": ["array", "null"], "items": {"type": "string"}},
            "rv_nk": {"type": ["array", "null"], "items": {"type": "string"}},
            "rv_nv": {"type": ["array", "null"], "items": {"type": "number"}},
            "rv_dk": {"type": ["array", "null"], "items": {"type": "string"}},
            "rv_dv": {"type": ["array", "null"], "items": {"type": "number"}},
            "rv_unknown": {"type": ["array", "null"], "items": {"type": "string"}},
            "rv_draft": {"type": ["array", "null"], "items": {"type": "string"}},
            "rv_extracted": {"type": ["array", "null"], "items": {"type": "string"}},
            "rv_corrected": {"type": ["array", "null"], "items": {"type": "string"}},
            "rvFence": {"type": ["number", "null"]},
            "rvHash": {"type": ["string", "null"]},
            "isShared": {"type": ["boolean", "null"], "default": False},
            "isDependentNode": {"type": "boolean", "default": False},
            "parentNodeId": {"type": ["string", "null"], "default": None},
            "hideWeburl": {"type": "boolean", "default": False},
            "isInternal": {"type": "boolean", "default": False},
            "isPlaceholder": {"type": "boolean", "default": False},
            # Fields an edition read of the item at its source (Record.edition_fields), by its own keys; absent when
            # it read none.
            "editionFields": {"type": ["object", "null"]},
            # Set by an API push (see Record.push_origin); absent on every other record.
            "pushOrigin": {"type": "boolean"},
            # Permission traversal input, read per visited node. Per node and
            # mixable within a connector; RESTRICTED applies to the node it is
            # on and is never inherited by its children. Absent reads as OPEN,
            # so it stays out of "required".
            "accessRule": {
                "type": "string",
                "enum": [rule.value for rule in AccessRule],
                "default": AccessRule.OPEN.value,
            },
            "md5Checksum": {"type": ["string", "null"]},
            "sizeInBytes": {"type": ["number", "null"]},
            "storageDocumentId": {"type": ["string", "null"]},
            # Who uploaded a chat attachment (app.services.chat_attachments.uploads).
            "uploaderUserId": {"type": ["string", "null"]},
            "uploaderKind": {"type": ["string", "null"], "enum": ["person", "service_account", None]},
            "uploaderAgentKey": {"type": ["string", "null"]},
            # A chat attachment's conversation and whether a message has carried it yet (CLEANUP-G5).
            "uploadConversationId": {"type": ["string", "null"]},
            "awaitingSend": {"type": ["boolean", "null"]},
            # SQL record fields (tables/views)
            "definition": {"type": ["string", "null"]},
            "sourceTables": {"type": ["array", "null"], "items": {"type": "string"}},
            "rowCount": {"type": ["number", "null"]},
            # sha256(source bytes)[:16] of the revision being processed; stage status writes CAS on it.
            "contentRev": {"type": ["string", "null"]},
            # The parser that built the indexed copy ("inproc:txt@1"), the lastIndexTimestamp and virtualRecordId it was written
            # with (it describes the copy only while both still match) and where the label came from (parsed, adopted, twin).
            # Accepted by this release; written only with RECORD_PARSER_IDENTITY_WRITE, which is off by default.
            "indexedParser": {"type": ["string", "null"]},
            "indexedParserAt": {"type": ["number", "null"]},
            "indexedParserVrid": {"type": ["string", "null"]},
            "indexedParserSource": {"type": ["string", "null"]},
            # Typed property values projected for filtering (record properties); written by indexing.
            "recordProps": {"type": ["object", "null"]},
            # 16-hex hash of the property names projected, the schema generation that
            # defined them, the source stamp they were taken from, and an optimistic counter.
            "propsSet": {"type": ["string", "null"]},
            "propsGen": {"type": ["number", "null"]},
            "propsSrc": {"type": ["number", "null"]},
            "propsVer": {"type": ["number", "null"]},
            # The parse-now marker (app.modules.indexing.parse_now_marker). A pattern, not an
            # enum, for the same reason as entityExtractionStatus.
            "parseNowStatus": {"type": ["string", "null"], "pattern": "^[A-Z_]{1,32}$"},
            "parseNowRev": {"type": ["string", "null"]},
            "parseNowReason": {"type": ["string", "null"]},
            "parseNowAt": {"type": ["number", "null"]},
            # The in-flight embedding marker (see app/modules/indexing/embed_resume.py): flat scalars, so
            # a partial write leaves the others alone on every graph provider. Null once the record is indexed.
            # The virtual record the record is indexing a replacement copy into; it keeps serving `virtualRecordId` until the
            # copy commits, and the field is removed (never null) by the commit and by every other end of the run.
            "pendingVirtualRecordId": {"type": ["string", "null"]},
            # The externalRevisionId the indexed copy was built from, read before its download; an update at that revision is skipped.
            "indexedRevisionId": {"type": ["string", "null"]},
            "embedVrid": {"type": ["string", "null"]},
            "embedRev": {"type": ["string", "null"]},
            "embedKey": {"type": ["string", "null"]},
            "embedDigest": {"type": ["string", "null"]},
            "embedTotal": {"type": ["number", "null"]},
            "embedDeliveryId": {"type": ["string", "null"]},
            "embedStartedMs": {"type": ["number", "null"]},
            # Seconds of embedding spent by cut attempts of this chain, how many of those cuts were not
            # counted as failures, and how many points are done (display only; never read to decide).
            "embedSeconds": {"type": ["number", "null"]},
            "embedUncounted": {"type": ["number", "null"]},
            "embedDone": {"type": ["number", "null"]},
            # Only while an artifact's record is PENDING_RECONCILE: the run that wrote the version the marker carries ("" for
            # none), for the repair's bookkeeping entry; cleared with the marker.
            "pendingVersionRunId": {"type": ["string", "null"]},
            # How many people wrote a comment on the record that every reader of it can see, linked or not
            # (data_processor/commenters.py). Absent until the connector reads them; never written as null.
            "commenterCount": {"type": "integer", "minimum": 0},
            # True while the record may have a commenter every reader can see and no COMMENTED_BY edge names (past the
            # per-record cap, shown without a name, or not written); false once its commenters were written whole
            # (data_processor/commenters.py). Never written as null.
            "commentersPartial": {"type": "boolean"},
            # True while a chat record may have a human writer of this org with no AUTHORED_BY edge (past the per-record
            # limits, shown without an id or email, a person that could not be written, an edge the store refused);
            # false once every such writer was linked (data_processor/partial_marks.py). Never written as null.
            "authorsPartial": {"type": "boolean"},
        },
        "required": [
            "recordName",
            "externalRecordId",
            "recordType",
            "origin",
            "createdAtTimestamp",
            "connectorId"
        ],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the record schema.",
}

# Raised by one with every change to ``record_schema``. A process applies its own schema only while the live
# collection's generation is lower, so an older image cannot narrow a newer one without being re-widened.
# tests/unit/schema/test_record_schema_generation.py pins a hash of the rule to this number.
RECORD_SCHEMA_GENERATION = 29
record_schema["rule"]["$comment"] = f"pipeshub-record-schema gen={RECORD_SCHEMA_GENERATION}"


# Pipeline stage state: one document per (virtual record, content revision, stage).
# ``_key`` is ``{virtualRecordId}:{rev}:{stage}``; see app/modules/pipeline/models.py.
STAGE_TIERS = ["heavy", "light"]
STAGE_PRIORITIES = ["interactive", "bulk"]
#
# Forward-compatible (expand-then-contract): a later release may add a field, or a status, tier or
# priority value, and a pod still on this schema must accept the row. So unknown properties are
# allowed and ``status``, ``tier`` and ``priority`` are plain strings; ``StageState`` keeps the closed
# sets in code. Required fields and the types of the declared ones are still checked. Record nodes
# (``record_schema``) stay strict. Once a later release has written a new field or value, rolling back
# past the release that carries this schema is unsupported for the stage collections.
stage_state_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "virtualRecordId": {"type": "string"},
            "rev": {"type": "string"},
            "stage": {"type": "string"},
            "status": {"type": "string"},
            "stageVersion": {"type": "integer", "minimum": 1},
            "recordIds": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "connectorId": {"type": "string"},
            "tier": {"type": "string"},
            "priority": {"type": "string"},
            "trigger": {"type": "string"},
            "force": {"type": "boolean"},
            # The forced request of the last claim, and the latest ones a run has answered.
            "forceId": {"type": ["string", "null"]},
            "forceAnswered": {"type": "array", "items": {"type": "string"}},
            "mimeType": {"type": ["string", "null"]},
            "textDigest": {"type": "string"},
            "blocksDigest": {"type": "string"},
            "textChars": {"type": "integer", "minimum": 0},
            "hasTables": {"type": "boolean"},
            "hasImages": {"type": "boolean"},
            "fingerprint": {"type": ["string", "null"]},
            "attempt": {"type": "integer", "minimum": 0},
            "startedAtMs": {"type": ["number", "null"]},
            "finishedAtMs": {"type": ["number", "null"]},
            "publishedAtMs": {"type": ["number", "null"]},
            "updatedAtMs": {"type": "number"},
            "workerId": {"type": ["string", "null"]},
            "reason": {"type": ["string", "null"]},
            "output": {"type": ["string", "null"]},
            # What a paused run already had when the pause budget could not keep it, and the fingerprint it is valid for.
            "pausedOutput": {"type": ["string", "null"]},
            "pausedFingerprint": {"type": ["string", "null"]},
            # The stage ended STALE: its revision moved on, so followers redrive it.
            "superseded": {"type": ["boolean", "null"]},
            # Followers still owe the copies of this terminal state; progress of that chain.
            "followersDue": {"type": ["boolean", "null"]},
            "followersAfterKey": {"type": ["string", "null"]},
        },
        "required": [
            "orgId",
            "virtualRecordId",
            "rev",
            "stage",
            "status",
            "stageVersion",
            "recordIds",
            "connectorId",
            "tier",
            "priority",
            "trigger",
            "textDigest",
            "blocksDigest",
            "textChars",
            "hasTables",
            "hasImages",
            "updatedAtMs",
        ],
        "additionalProperties": True,
    },
    "level": "strict",
    "message": "Document does not match the stage state schema.",
}

# File Record schema for ArangoDB
file_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "isFile": {"type": "boolean"},
            "extension": {"type": ["string", "null"]},
            "etag": {"type": ["string", "null"]},
            "ctag": {"type": ["string", "null"]},
            "md5Checksum": {"type": ["string", "null"]},
            "quickXorHash": {"type": ["string", "null"]},
            "crc32Hash": {"type": ["string", "null"]},
            "sha1Hash": {"type": ["string", "null"]},
            "sha256Hash": {"type": ["string", "null"]},
            "path": {"type": ["string", "null"]},
            "localFsRelativePath": {"type": ["string", "null"]},
            "sizeInBytes": {"type": ["number", "null"]}, # deprecated
            "webUrl": {"type": ["string", "null"]}, # deprecated
            "mimeType": {"type": ["string", "null"]}, # deprecated
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the file record schema.",
}

artifact_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "extension": {"type": ["string", "null"]},
            "mimeType": {"type": ["string", "null"]},
            "sizeInBytes": {"type": ["number", "null"]},
            "description": {"type": ["string", "null"]},
            "lifecycleStatus": {"type": ["string", "null"]},
            "artifactType": {"type": ["string", "null"]},
            "sourceTool": {"type": ["string", "null"]},
            "conversationId": {"type": ["string", "null"]},
            "runId": {"type": ["string", "null"]},
            "serviceAgentRun": {"type": ["boolean", "null"]},
            "isTemporary": {"type": ["boolean", "null"]},
            "expiresAt": {"type": ["number", "null"]},
            "visibility": {"type": ["string", "null"]},
            "logicalName": {"type": ["string", "null"]},
            "contentHash": {"type": ["string", "null"]},
            "resultSchema": {"type": ["object", "null"]},
            # Written JSON-encoded (`serialize_artifact_versions`) because Neo4j
            # rejects list-of-map properties; "array" stays valid for documents
            # written before that.
            "versions": {"type": ["array", "string", "null"]},
            # Per-version provenance (P3.5), JSON-encoded for the same reason.
            "provenance": {"type": ["string", "null"]},
        },
        "required": ["name", "orgId"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the artifact record schema.",
}

drive_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "isFile": {"type": "boolean"},
        },
    },
}

mail_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "threadId": {"type": "string"},
            "isParent": {"type": "boolean", "default": False},
            "internalDate": {"type": "string"},
            "subject": {"type": "string"},
            "date": {"type": "string"},
            "from": {"type": "string"},
            "to": {
                "type": "array",
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "cc": {
                "type": "array",
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "bcc": {
                "type": "array",
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "messageIdHeader": {"type": ["string", "null"]},
            "historyId": {"type": "string"},
            "webUrl": {"type": "string"},
            "labelIds": {"type": "array", "items": {"type": "string"}},
            "conversationIndex": {"type": ["string", "null"]},
            # Shared mail fields, in the form of app.utils.mail_address. Absent means unknown, so none of them
            # takes null. A list at MAIL_RECIPIENTS_STORED_MAX entries is read as cut.
            "fromAddress": {"type": "string", "minLength": 1},
            "fromDomain": {"type": "string", "minLength": 1},
            "toAddresses": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": MAIL_RECIPIENTS_STORED_MAX,
            },
            "ccAddresses": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": MAIL_RECIPIENTS_STORED_MAX,
            },
            # Domains of To and Cc together, deduplicated.
            "recipientDomains": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": MAIL_RECIPIENTS_STORED_MAX,
            },
            "hasAttachments": {"type": "boolean"},
            "isDraft": {"type": "boolean"},
            "receivedAtTimestamp": {"type": "number"},
            # The source's immutable mailbox id, never an address; the thread key is composed from it at read.
            "mailboxId": {"type": "string", "minLength": 1},
            # The mail's own state (app.models.mail_state); none of them takes null, and NONE and [] are known answers.
            "isRead": {"type": "boolean"},
            "flagStatus": {"type": "string", "enum": list(MAIL_FLAG_STATUSES)},
            "importance": {"type": "string", "enum": list(MAIL_IMPORTANCES)},
            "attachmentNames": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": MAIL_ATTACHMENT_NAME_MAX_LENGTH},
                "maxItems": MAIL_ATTACHMENT_NAMES_STORED_MAX,
                "uniqueItems": True,
            },
            "listId": {"type": "string", "minLength": 1, "maxLength": MAIL_LIST_ID_MAX_LENGTH},
            # True when To or Cc named an entry that is not an address, false when both were read and every entry
            # parsed; absent when neither was read. Bcc never sets it. Readers take an absent mark beside a list as true.
            "recipientsPartial": {"type": "boolean"},
        },
        "required": ["threadId", "isParent"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the mail record schema.",
}

# Raised by one with every change to ``mail_record_schema``'s rule (``MAIL_RECIPIENTS_STORED_MAX`` is part of it); applied as
# ``RECORD_SCHEMA_GENERATION`` is (a row of ``TYPED_SCHEMA_GUARDS`` in the ArangoDB provider). The rule is strict and ArangoDB checks
# the whole document on an update, so a narrow rule an older start put back refuses every later write of a mail that holds a newer
# field. Generation 1 is the first rule with the address fields; 2 adds the mail's own state (app.models.mail_state, its bounds
# included) and the partly parsed recipients mark. tests/unit/schema/test_record_schema_generation.py pins each hash.
MAIL_SCHEMA_GENERATION = 2
mail_record_schema["rule"]["$comment"] = f"pipeshub-mail-schema gen={MAIL_SCHEMA_GENERATION}"

_PAGE_LABELS_TOGETHER = (PAGE_LABELS_PROPERTY, PAGE_LABELS_READ_AT_PROPERTY)

webpage_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "domain": {"type": ["string", "null"]},
            # Absent is unknown and [] is none, so never null (app.models.page_labels).
            PAGE_LABELS_PROPERTY: {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": PAGE_LABEL_MAX_LENGTH},
                "maxItems": PAGE_LABELS_STORED_MAX,
                "uniqueItems": True,
            },
            # When the request that read the labels was sent (epoch ms): how old the stored list is.
            PAGE_LABELS_READ_AT_PROPERTY: {"type": "integer", "minimum": 0},
        },
        # Written and removed together, so no stored list has an unknown age: both or neither. Said with ``anyOf``,
        # ``required`` and ``not``, which ArangoDB's draft-4 and the other stores' validator read alike
        # (``dependencies`` and ``dependentRequired`` each mean something to only one of them).
        "anyOf": [
            {"required": list(_PAGE_LABELS_TOGETHER)},
            {"not": {"anyOf": [{"required": [name]} for name in _PAGE_LABELS_TOGETHER]}},
        ],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the webpage record schema.",
}

# Raised by one with every change to ``webpage_record_schema``'s rule (the bounds of app.models.page_labels are part of
# it); applied as ``RECORD_SCHEMA_GENERATION`` is (a row of ``TYPED_SCHEMA_GUARDS`` in the ArangoDB provider). Before it,
# the rule had no generation and the last process to start put its own back. Generation 1 adds a page's labels and the
# time they were read.
# tests/unit/schema/test_record_schema_generation.py pins each hash.
WEBPAGE_SCHEMA_GENERATION = 1
webpage_record_schema["rule"]["$comment"] = f"pipeshub-webpage-schema gen={WEBPAGE_SCHEMA_GENERATION}"

comment_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "authorSourceId": {"type": "string"},
            "resolutionStatus": {"type": ["string", "null"]},
            "commentSelection": {"type": ["string", "null"]},
        },
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the comment record schema.",
}

link_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": ["string", "null"]},
            "isPublic": {
                "type": "string",
                "enum": ["true", "false", "unknown"]
            },
            "linkedRecordId": {"type": ["string", "null"]},
        },
        "required": ["orgId", "url", "isPublic"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the link record schema.",
}

ticket_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "status": {"type": ["string", "null"]},
            "sourceStatus": {"type": ["string", "null"]},
            "priority": {"type": ["string", "null"]},
            "type": {"type": ["string", "null"]},
            "deliveryStatus": {"type": ["string", "null"]},
            "assignee": {"type": ["string", "null"]},
            "reporterEmail": {"type": ["string", "null"]},
            "assigneeEmail": {"type": ["string", "null"]},
            "creatorEmail": {"type": ["string", "null"]},
            "creatorName": {"type": ["string", "null"]},
            "reporterName": {"type": ["string", "null"]},
            "dueDateTimestamp": {"type": ["number", "null"]},
            "resolvedAtTimestamp": {"type": ["number", "null"]},
            "assigneeSourceTimestamp": {"type": ["number", "null"]},
            "creatorSourceTimestamp": {"type": ["number", "null"]},
            "reporterSourceTimestamp": {"type": ["number", "null"]},
            "milestone": {"type": ["string", "null"]},
            "labels":{
                "type": ["array", "null"],
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "assignee_source_id":{
                "type": ["array", "null"],
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "reporter_source_id":{"type": ["string", "null"]},
            "is_email_hidden": {"type": "boolean", "default": False},
            # app.models.work_state.StateCategory values; null when no rule maps the status.
            "stateCategory": {"type": ["string", "null"]},
            "fixVersions": {"type": ["array", "null"], "items": {"type": "string"}, "default": []},
            "components": {"type": ["array", "null"], "items": {"type": "string"}, "default": []},
            "iterations": {"type": ["array", "null"], "items": {"type": "string"}, "default": []},
            # External record ids of the iterations' ITERATION records, in the order of iterations.
            "iterationIds": {"type": ["array", "null"], "items": {"type": "string"}, "default": []},
            "storyPoints": {"type": ["number", "null"]},
        },
    },
}

project_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "status": {"type": ["string", "null"]},
            "priority": {"type": ["string", "null"]},
            "leadId": {"type": ["string", "null"]},
            "leadName": {"type": ["string", "null"]},
            "leadEmail": {"type": ["string", "null"]},
            "health": {"type": ["string", "null"]},
            "progress": {"type": ["number", "null"]},
            "startDateTimestamp": {"type": ["number", "null"]},
            "targetDateTimestamp": {"type": ["number", "null"]},
            "completedAtTimestamp": {"type": ["number", "null"]},
            "stateCategory": {"type": ["string", "null"]},
        },
    },
}

meeting_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "hostEmail": {"type": ["string", "null"]},
            "hostId": {"type": ["string", "null"]},
            "meetingType": {"type": ["integer", "number", "null"]},
            "durationMinutes": {"type": ["integer", "number", "null"]},
            "startTime": {"type": ["string", "null"]},
            "endTime": {"type": ["string", "null"]},
            "timezone": {"type": ["string", "null"]},
            "recordingUrl": {"type": ["string", "null"]},
        },
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the meeting record schema.",
}

# The most apps one chat record names in appIds and appNames; a record with more stores neither (unknown).
MESSAGE_APPS_STORED_MAX = 20

message_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            # Generic fields (common across Slack, Teams, Discord, WhatsApp, etc.)
            "threadId": {"type": ["string", "null"]},
            "hasReplies": {"type": "boolean", "default": False},
            "isReply": {"type": "boolean", "default": False},
            "isEdited": {"type": "boolean", "default": False},
            # Whether any message of the record shares a file, holds a URL link, or was edited, and whether the record
            # is part of a thread. Written true or false on each save that read the messages; absent is unknown, never
            # false. isEdited is false on bursts; isReply defaults to false without having been read.
            "hasAttachments": {"type": "boolean"},
            "hasLinks": {"type": "boolean"},
            "hasEdits": {"type": "boolean"},
            "inThread": {"type": "boolean"},
            # Who posted the record's messages: people only, apps only, or both; absent is unknown. appIds holds each
            # posting app's key (its app id, else its bot id) and appNames its name at the same index ("" for none),
            # [] for a record people wrote. Absent or null is not known: a save that read the messages writes null where
            # it cannot tell (an app that names no key, more apps than the bound), so no earlier save's value stays.
            "writerKind": {"type": ["string", "null"], "enum": ["HUMAN", "APP", "MIXED", None]},
            "appIds": {
                "type": ["array", "null"], "items": {"type": "string", "minLength": 1},
                "maxItems": MESSAGE_APPS_STORED_MAX,
            },
            "appNames": {"type": ["array", "null"], "items": {"type": "string"}, "maxItems": MESSAGE_APPS_STORED_MAX},
            "authorId": {"type": ["string", "null"]},
            "authorEmail": {"type": ["string", "null"]},
            # Burst / thread range timestamps (Slack ts strings)
            "startTs": {"type": ["string", "null"]},
            "endTs": {"type": ["string", "null"]},
        },
        "required": ["orgId"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the message record schema.",
}

# Raised by one with every change to ``message_record_schema``'s rule (1: + hasAttachments, hasLinks, hasEdits,
# inThread; 2: + writerKind, appIds, appNames; 3: writerKind, appIds, appNames may be null); applied as
# ``RECORD_SCHEMA_GENERATION`` is.
# tests/unit/schema/test_record_schema_generation.py pins its hash.
MESSAGE_SCHEMA_GENERATION = 3
message_record_schema["rule"]["$comment"] = f"pipeshub-message-schema gen={MESSAGE_SCHEMA_GENERATION}"

pull_request_record_schema = {
    "rule": {
        "type": "object",
        "properties":{
            "orgId": {"type": "string"},
            "summary": {"type": ["string", "null"]},
            "description": {"type": ["string", "null"]},
            "status": {"type": ["string", "null"]},
            "assignee":{
                "type": ["array","null"],
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "assigneeEmail":{
                "type": ["array","null"],
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "creatorEmail": {"type": ["string", "null"]},
            "creatorName": {"type": ["string", "null"]},
            "reviewEmail":{
                "type": ["array","null"],
                "items": {"type": "string", "minLength": 0},
                "default": []
            },
            "reviewName":{
                "type": ["array","null"],
                "items": {"type": "string", "minLength": 0},
                "default": []
            },
            "mergeable":{"type": ["string", "null"]},
            "mergedBy": {"type": ["string", "null"]},
            "milestone": {"type": ["string", "null"]},
            "labels":{
                "type": ["array","null"],
                "items": {"type": "string", "minLength": 0},
                "default": [],
            },
            "lastCommitSha": {"type": ["string", "null"]},
            "mergedAtTimestamp": {"type": ["number", "null"]},
            "closedAtTimestamp": {"type": ["number", "null"]},
            # app.models.work_state.StateCategory values; null when nothing maps.
            "stateCategory": {"type": ["string", "null"]},
        },
    },
}

code_file_record_schema={
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "summary": {"type": ["string", "null"]},
            "description": {"type": ["string", "null"]},
            "filePath": {"type": ["string", "null"]},
            "fileHash": {"type": ["string", "null"]},
            "language": {"type": ["string", "null"]},
            # source | test | config | build | migration | script |
            # type_definition | generated -- see parsers/code_parser/file_role.py
            "fileRole": {"type": ["string", "null"]},
            "commitSha": {"type": ["string", "null"]},
            # Set by a connector that found the file over its download limit without reading it; every write replaces it.
            "sourceOverSizeLimit": {"type": ["boolean", "null"]},
            # The record's connector and record group, copied from it, so a path is looked up within one repo.
            "connectorId": {"type": ["string", "null"]},
            "recordGroupId": {"type": ["string", "null"]},
            # Symbol names referenced by this file (calls, imports, type refs).
            # Used by the edge builder to find files that need re-resolution
            # when a touched file adds or removes a symbol definition.
            "referencedNames": {"type": ["array", "null"], "items": {"type": "string"}},
            # Names the file stopped defining in recent projections, and when the
            # last was added; the next build re-resolves the files that use them.
            "changedNames": {"type": ["array", "null"], "items": {"type": "string"}},
            "changedNamesAt": {"type": ["number", "null"]},
        },
    },
}

# Deliberately loose: no additionalProperties:false. (ArangoDB's `level`
# already defaults to "strict"; it is the missing additionalProperties that
# lets unknown fields through.) update_collection_schema re-applies this on
# every boot, so a closed schema would hard-reject existing documents the
# moment a field is added.
block_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "recordId": {"type": "string"},
            "recordGroupId": {"type": ["string", "null"]},
            "connectorId": {"type": ["string", "null"]},
            "filePath": {"type": ["string", "null"]},
            "qualifiedName": {"type": ["string", "null"]},
            "name": {"type": ["string", "null"]},
            "nameFolded": {"type": ["string", "null"]},
            "parserVersion": {"type": ["string", "null"]},
            "kind": {"type": ["string", "null"]},
            "subType": {"type": ["string", "null"]},
            "modifiers": {"type": ["array", "null"], "items": {"type": "string"}},
            "typeParamCount": {"type": ["number", "null"]},
            "isBlockGroup": {"type": "boolean"},
            "isExternal": {"type": "boolean"},
            "isAccessor": {"type": ["boolean", "null"]},
            "index": {"type": ["number", "null"]},
            "startLine": {"type": ["number", "null"]},
            "endLine": {"type": ["number", "null"]},
            "language": {"type": ["string", "null"]},
            "contentHash": {"type": ["string", "null"]},
            "parentBlockId": {"type": ["string", "null"]},
            "pendingEdges": {"type": ["array", "null"], "items": {"type": "object"}},
            "typeTable": {"type": ["object", "null"]},
            # C/C++ function-like macro -> [line, names its body calls], on the file-summary block.
            "macroTable": {"type": ["object", "null"]},
            "referencedNames": {"type": ["array", "null"], "items": {"type": "string"}},
            # `specifier:name` of the library calls the block makes, rewritten by each edge build.
            "externalRefs": {"type": ["array", "null"], "items": {"type": "string"}},
            # the build generation that wrote externalRefs: a build writes the list only over an equal or older one
            "externalRefsGeneration": {"type": ["number", "null"]},
            "createdAtTimestamp": {"type": ["number", "null"]},
            "updatedAtTimestamp": {"type": ["number", "null"]},
        },
        "required": ["orgId", "recordId"],
    },
}
sql_table_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "databaseName": {"type": ["string", "null"]},
            "schemaName": {"type": ["string", "null"]},
            "fqn": {"type": ["string", "null"]},  # fully qualified name: database.schema.table
            "rowCount": {"type": ["number", "null"]},
            "dbRowCount": {"type": ["number", "null"]},
            "indexedRowCount": {"type": ["number", "null"]},
            "sizeInBytes": {"type": ["number", "null"]},
            "columnCount": {"type": ["number", "null"]},
            "ddl": {"type": ["string", "null"]},  # CREATE TABLE statement
            "primaryKeys": {
                "type": ["array", "null"],
                "items": {"type": "string"},
            },
            "foreignKeys": {
                "type": ["array", "null"],
                "items": {"type": "object"},
            },
            "comment": {"type": ["string", "null"]},
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the SQL table record schema.",
}

sql_column_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "fqn": {"type": "string", "minLength": 1},
            "tableFqn": {"type": "string", "minLength": 1},
            "dataType": {"type": ["string", "null"]},
            "nullable": {"type": "boolean", "default": False},
            "isPrimaryKey": {"type": "boolean", "default": False},
            "isUnique": {"type": "boolean", "default": False},
            "isPartOfCompositePrimaryKey": {"type": "boolean", "default": False},
            "isPartOfCompositeUnique": {"type": "boolean", "default": False},
            "default": {"type": ["string", "null"]},
            "ordinalPosition": {"type": ["number", "null"]},
            "distinctCount": {"type": ["number", "null"]},
            "nullCount": {"type": ["number", "null"]},
            "cardinalityRatio": {"type": ["number", "null"]},
            "confidenceScore": {"type": ["string", "null"]},
            "topValues": {
                "type": ["array", "null"],
                "items": {"type": "string"},
            },
            "topValueFrequencies": {
                "type": ["array", "null"],
                "items": {"type": "number"},
            },
            "minValue": {"type": ["string", "null"]},
            "maxValue": {"type": ["string", "null"]},
            "numericText": {"type": ["boolean", "null"]},
            "profiledAt": {"type": ["number", "null"]},
        },
        "required": ["name", "fqn", "tableFqn"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the SQL column record schema.",
}

sql_view_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "databaseName": {"type": ["string", "null"]},
            "schemaName": {"type": ["string", "null"]},
            "fqn": {"type": ["string", "null"]},  # fully qualified name: database.schema.view
            "definition": {"type": ["string", "null"]},  # CREATE VIEW statement
            "sourceTables": {
                "type": ["array", "null"],
                "items": {"type": "string"},
            },
            "isSecure": {"type": "boolean", "default": False},
            "comment": {"type": ["string", "null"]},
            "ddl": {"type": ["string", "null"]},  # CREATE VIEW statement, or synthetic column-based DDL
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the SQL view record schema.",
}

product_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "productCode": {"type": ["string", "null"]},
            "productFamily": {"type": ["string", "null"]},
            "isActive": {"type": ["boolean", "null"]},
            "sku": {"type": ["string", "null"]},
            "listPrice": {"type": ["number", "null"]},
        },
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the product record schema.",

}

deal_record_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "name": {"type": ["string", "null"]},
            "amount": {"type": ["number", "null"]},
            "expectedRevenue": {"type": ["number", "null"]},
            "expectedCloseDate": {"type": ["string", "null"]},
            "conversionProbability": {"type": ["number", "null"]},
            "type": {"type": ["string", "null"]},
            "ownerId": {"type": ["string", "null"]},
            "isWon": {"type": ["boolean", "null"]},
            "isClosed": {"type": ["boolean", "null"]},
            "createdDate": {"type": ["string", "null"]},
            "closeDate": {"type": ["string", "null"]},
        },
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the deal record schema.",
}

_CHANNEL_PINS_TOGETHER = (CHANNEL_PINS_PROPERTY, CHANNEL_PINS_READ_AT_PROPERTY)

record_group_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "groupName": {"type": "string", "minLength": 1},
            # entities.repo_key(groupName): how a repo name finds the group
            "repoKey": {"type": ["string", "null"]},
            "shortName": {"type": ["string", "null"]},
            "description": {"type": ["string", "null"]},
            # should be a uuid
            "externalGroupId": {"type": "string", "minLength": 1},
            "externalRevisionId": {"type": ["string", "null"], "default": None},
            "groupType": {
                "type": "string",
                "enum": [group_type.value for group_type in RecordGroupType],
            },
            "connectorName": {
                "type": "string",
                "enum": [connector.value for connector in Connectors],
            },
            "isInternal": {"type": ["boolean", "null"], "default": False},
            "hideChildren": {"type": ["boolean", "null"], "default": False},
            "accessOnly": {"type": ["boolean", "null"], "default": False},
            # Permission traversal input, as on records: per node, and
            # RESTRICTED never cascades to children.
            "accessRule": {
                "type": "string",
                "enum": [rule.value for rule in AccessRule],
                "default": AccessRule.OPEN.value,
            },
            # Whether container-filtered search may trust this group's grant
            # instead of checking each record. Null means "verify" — the safe
            # state, and the only one until a connector proves otherwise.
            # APP_LEVEL is excluded: it describes a connector, not a group.
            "permissionModel": {
                "type": ["string", "null"],
                "enum": [
                    PermissionModel.RECORD_GROUP_LEVEL.value,
                    PermissionModel.RECORD_LEVEL.value,
                    None,
                ],
            },
            "connectorId": {"type": ["string", "null"]},
            "parentExternalGroupId": {"type": ["string", "null"]},
            "webUrl": {"type": ["string", "null"]},
            # The group's webUrl is not to be shown (an object-store console link).
            "hideWeburl": {"type": ["boolean", "null"], "default": False},
            # A chat channel's kind (PUBLIC, PRIVATE, DM, GROUP_DM) and how it is shared (EXTERNAL, ORG, NONE), written at each
            # channel listing; absent is unknown. Plain strings, so a later value is not refused by an older schema.
            "channelType": {"type": "string"},
            "channelSharing": {"type": "string"},
            # A chat channel's pinned messages and when they were read (app.models.chat_pins). Absent is unknown and []
            # is none, so never null.
            CHANNEL_PINS_PROPERTY: {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": CHANNEL_PIN_MAX_LENGTH},
                "maxItems": CHANNEL_PINS_STORED_MAX,
                "uniqueItems": True,
            },
            CHANNEL_PINS_READ_AT_PROPERTY: {"type": "integer", "minimum": 0},
            "createdBy":{"type": ["string", "null"]},
            "deletedByUserId":{"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            "lastSyncTimestamp": {"type": "number"},
            "isDeletedAtSource": {"type": "boolean", "default": False},
            "deletedAtSourceTimestamp": {"type": ["number", "null"]},
            "sourceCreatedAtTimestamp": {"type": ["number", "null"]},
            "sourceLastModifiedTimestamp": {"type": ["number", "null"]},
            # Code repository groups: the commit the git connector last synced the repo to.
            "lastSyncedCommit": {"type": ["string", "null"]},
            # Claims of a group or connector subject: accepted, not yet written.
            "sourceAttributes": {"type": ["string", "null"]},
            "attrRev": {"type": ["number", "null"]},
            "changedAt": {"type": ["number", "null"]},
        },
        "required": [
            "groupName",
            # "externalGroupId",
            "groupType",
            "connectorName",
            "createdAtTimestamp"
        ],
        # Written and removed together, so no stored list has an unknown age: both or neither, said as the webpages
        # rule says its labels pair.
        "anyOf": [
            {"required": list(_CHANNEL_PINS_TOGETHER)},
            {"not": {"anyOf": [{"required": [name]} for name in _CHANNEL_PINS_TOGETHER]}},
        ],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the record group schema.",
}

# Raised by one with every change to ``record_group_schema``'s rule; applied as ``APP_SCHEMA_GENERATION`` is, so an older start cannot put a
# narrower schema back for good (the newer process's poll widens it again). tests/unit/schema/test_record_schema_generation.py pins its hash.
RECORD_GROUP_SCHEMA_GENERATION = 7
record_group_schema["rule"]["$comment"] = f"pipeshub-record-group-schema gen={RECORD_GROUP_SCHEMA_GENERATION}"

named_entity_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "kind": {"type": "string"},
            "category": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "name": {"type": "string"},
            "normKey": {"type": "string"},
            "aliases": {"type": "array", "items": {"type": "string"}},
            "normalizedAliases": {"type": "array", "items": {"type": "string"}},
            "schemaVersion": {"type": "integer"},
            # Reserved: a field added to this strict schema later would break rollback.
            "keyScheme": {"type": ["integer", "null"]},
            "mergedInto": {"type": ["string", "null"]},
            "orphanedAt": {"type": ["number", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            "startMs": {"type": ["number", "null"]},
            "endMs": {"type": ["number", "null"]},
            "granularity": {"type": ["string", "null"]},
            "timex": {"type": ["string", "null"]},
            "amount": {"type": ["string", "null"]},
            "amountFloat": {"type": ["number", "null"]},
            "amountHighFloat": {"type": ["number", "null"]},
            "currency": {"type": ["string", "null"]},
            "numericValue": {"type": ["number", "null"]},
            "unit": {"type": ["string", "null"]},
            "dimension": {"type": ["string", "null"]},
            "siValue": {"type": ["number", "null"]},
            "durationIso": {"type": ["string", "null"]},
            "durationSeconds": {"type": ["number", "null"]},
            "mergedAt": {"type": ["number", "null"]},
            "types": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["orgId", "kind", "name", "normKey"],
        # Open: a field a later release adds must not make this release's schema,
        # reapplied on rollback, reject updates to the documents that carry it.
        "additionalProperties": True,
    },
    "level": "strict",
    "message": "Document does not match the named entity schema.",
}

# One typed value (date, amount, quantity, percentage, duration, age) a record
# mentions. Keyed by record, never shared between records: a shared value node
# such as "2026" or "USD" becomes a hub every record write locks.
value_mention_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "recordId": {"type": "string"},
            "kind": {"type": "string"},
            "normKey": {"type": "string"},
            "name": {"type": "string"},
            "startMs": {"type": ["number", "null"]},
            "endMs": {"type": ["number", "null"]},
            "granularity": {"type": ["string", "null"]},
            "timex": {"type": ["string", "null"]},
            "amount": {"type": ["string", "null"]},
            "amountFloat": {"type": ["number", "null"]},
            "amountHighFloat": {"type": ["number", "null"]},
            "currency": {"type": ["string", "null"]},
            "numericValue": {"type": ["number", "null"]},
            "unit": {"type": ["string", "null"]},
            "dimension": {"type": ["string", "null"]},
            "siValue": {"type": ["number", "null"]},
            "durationIso": {"type": ["string", "null"]},
            "durationSeconds": {"type": ["number", "null"]},
            "mentionCount": {"type": "integer"},
            "maxEvidence": {"type": "number"},
            "extractors": {"type": "array", "items": {"type": "string"}},
            "extractedNames": {"type": "array", "items": {"type": "string"}},
            "blockIndexes": {"type": "array", "items": {"type": "integer"}},
            "blockIds": {"type": "array", "items": {"type": "string"}},
            "extractorVersion": {"type": "string"},
            "schemaVersion": {"type": "integer"},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
        },
        "required": ["orgId", "recordId", "kind", "normKey"],
        "additionalProperties": True,
    },
    "level": "strict",
    "message": "Document does not match the value mention schema.",
}

# A record whose named-entity graph write failed after its retries. Keyed by the
# record; the recovery pass writes the record's stored extraction again when due.
named_entity_persist_retry_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "orgId": {"type": "string"},
            "recordId": {"type": "string"},
            # AQL arithmetic yields a double, so a count it increments is a number.
            "attempts": {"type": "number"},
            "dueAt": {"type": "number"},
            "lastError": {"type": ["string", "null"]},
            # The job extracts again from the stored blocks instead of re-writing
            # the stored extraction (app.modules.indexing.named_entity_completion).
            "reextract": {"type": ["boolean", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
        },
        "required": ["orgId", "recordId", "attempts", "dueAt"],
        "additionalProperties": True,
    },
    "level": "strict",
    "message": "Document does not match the named entity persist retry schema.",
}

department_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "departmentName": {"type": "string", "minLength": 1},
            "orgId": {"type": ["string", "null"]},
        },
        "required": ["departmentName"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the department schema.",
}


agent_template_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string", "minLength": 1},
            "startMessage": {"type": "string", "minLength": 1},
            "systemPrompt": {"type": "string", "minLength": 1},
            "tools": {
                "type": "array",
                "items" :{
                    "type": "object",
                    "properties": {
                        #scoped name for tool wild card (google.* (all tools for google)) (e.g. app_name.tool_name, google.search)
                        "name": {"type": "string", "minLength": 1},
                        "description": {"type": "string", "minLength": 1},
                    },
                    "required": ["name"],
                    "additionalProperties": True,
                },
                "default": [],
            },
            "models": {
                "type": "array",
                "items" :{
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "role": {"type": "string", "minLength": 1},
                        "provider": {"type": "string", "minLength": 1},
                        "config": {"type": "object"},
                    },
                    "required": ["name", "role", "provider"],
                    "additionalProperties": True,
                },
                "default": [],
            },
            "memory": {
                "type": "object",
                "properties": {
                    "type": {"type": "array", "items": {"type": "string", "enum": ["CONVERSATIONS", "KNOWLEDGE_BASE", "APPS", "ACTIVITIES", "VECTOR_DB"]}},
                },
                "required": ["type"],
                "additionalProperties": True,
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "default": [],
            },
            "orgId": {"type": ["string", "null"]},
            "isActive": {"type": "boolean", "default": True},
            "createdBy": {"type": ["string", "null"]},
            "updatedByUserId": {"type": ["string", "null"]},
            "deletedByUserId": {"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": ["number", "null"]},
            "deletedAtTimestamp": {"type": ["number", "null"]},
            "isDeleted": {"type": "boolean", "default": False},
        },
        "required": ["name", "description", "startMessage", "systemPrompt"],
        "additionalProperties": True,
    },
    "level": "strict",
    "message": "Document does not match the agent template schema.",
}

agent_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string", "minLength": 1},
            "startMessage": {"type": "string", "minLength": 1},
            "systemPrompt": {"type": "string", "minLength": 1},
            "instructions": {"type": ["string", "null"]},
            "models": {
                "type": "array",
                "items": {"type": "string"},  # Array of modelKey_modelName (e.g., ["uuid_gpt-4", "uuid_claude-3"])
                "default": [],
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "default": [],
            },
            "webSearch": {"type": ["string", "null"]},
            # Falls back to this when a chat request omits its own reasoningEffort.
            "defaultReasoningEffort": {
                "type": ["string", "null"],
                "enum": ["none", "low", "medium", "high", "max", None],
            },
            # An engine agent's narrowing as JSON text (AG1: Neo4j holds no maps, Arango's PATCH
            # merges objects); absent or null: the agent runs on the loop.
            "engineProfile": {"type": ["string", "null"], "maxLength": 16384},
            # The org cloud account (`cloud/<id>`) the agent's engine runs use; never a person's key.
            "modelAccountId": {"type": ["string", "null"], "maxLength": 300},
            # The team whose layer narrows the agent's runs and whose admins manage it (CPD-9).
            "ownerTeam": {"type": ["string", "null"], "maxLength": 128},
            # The model each sub-agent role runs on as JSON text (MA1; text for the reasons engineProfile is);
            # absent or null: every sub-agent runs on its parent's model.
            "roleModels": {"type": ["string", "null"], "maxLength": 65536},
            # The agent's own run gates as JSON text (WP-31 D); absent or null: none.
            "gates": {"type": ["string", "null"], "maxLength": 65536},
            # The agent's environment for its engine runs as JSON text (C20.18, WP-100); absent or null: none.
            "environment": {"type": ["string", "null"], "maxLength": 262144},
            # API toolset operations the agent may call: "<instanceId>:<toolName>".
            "apiToolsetTools": {
                "type": "array",
                "items": {"type": "string"},
                "default": [],
            },
            "isActive": {"type": "boolean", "default": True},
            "isServiceAccount": {"type": "boolean", "default": False},
            # The service account this agent searches knowledge as, by user
            # node key. Absent on agents made before binding existed, and on
            # any agent that is not a service agent; those still search as
            # their creator. See _enrich_user_info_for_service_account_agent_chat.
            "serviceAccountUserId": {"type": ["string", "null"]},
            "sendUserContext": {"type": "boolean", "default": True},
            "orgId": {"type": "string"},
            "createdBy": {"type": "string"},
            "updatedBy": {"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            "deletedAtTimestamp": {"type": "number"},
            "deletedByUserId": {"type": ["string", "null"]},
            "isDeleted": {"type": "boolean", "default": False},
            # Optional and unset by default; only written when passed in AgentService._create_once extra_fields.
            "handle": {"type": "string", "pattern": "^[a-z0-9-]{2,40}$"},
            "createdVia": {"type": "string", "enum": ["ui", "chat"]},
            "sourceConversationId": {"type": "string"},
            "sourceMessageId": {"type": "string"},
        },
        "required": ["name", "description", "startMessage", "systemPrompt", "models", "createdBy", "createdAtTimestamp"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the agent schema.",
}

# Agent Versions Node Schema (OWD-14): one immutable document per published
# version of an agent, created once (ensure_nodes) and never updated. The
# definition is canonical JSON text: Neo4j properties hold no nested maps.
agent_versions_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},  # "<agentKey>-v<version>"
            "orgId": {"type": "string", "minLength": 1},
            "agentKey": {"type": "string", "minLength": 1},
            "version": {"type": "integer", "minimum": 1},
            "definition": {"type": "string"},
            "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "source": {"type": "string", "enum": ["publish", "rollback", "migration"]},
            "rolledBackFrom": {"type": ["integer", "null"], "minimum": 1},
            "note": {"type": ["string", "null"], "maxLength": 500},
            "publishedBy": {"type": ["string", "null"]},
            "publishedAtTimestamp": {"type": "number"},
            # The publisher's nonce: of two publishers racing for one number, the one whose nonce was stored won.
            "publishId": {"type": "string", "minLength": 1},
        },
        "required": [
            "orgId", "agentKey", "version", "definition", "digest", "source", "publishedAtTimestamp", "publishId",
        ],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the agent versions schema.",
}

team_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "description": {"type": ["string", "null"]},
            "orgId": {"type": ["string", "null"]},
            "createdBy": {"type": ["string", "null"]},
            "updatedByUserId": {"type": ["string", "null"]},
            "deletedByUserId": {"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            "deletedAtTimestamp": {"type": "number"},
            "isDeleted": {"type": "boolean", "default": False},
        },
        "required": ["name"],
        "additionalProperties": True,
    },
    "level": "strict",
    "message": "Document does not match the team schema.",
}

# future schema

# agent_template_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             "name": {"type": "string", "minLength": 1},
#             "description": {"type": "string", "minLength": 1},
#             "startMessage": {"type": "string", "minLength": 1},
#             "systemPrompt": {"type": "string", "minLength": 1},
#             "tools": {
#                 "type": "array",
#                 "items" :{
#                     "type": "object",
#                     "properties": {
#                         #scoped name for tool wild card (google.* (all tools for google)) (e.g. app_name.tool_name, google.search)
#                         "name": {"type": "string", "minLength": 1},
#                         "description": {"type": "string", "minLength": 1},
#                         "config": {"type": "object"},
#                     },
#                     "required": ["name"],
#                     "additionalProperties": True,
#                 }
#             },
#             "models": {
#                 "type": "array",
#                 "items" :{
#                     "type": "object",
#                     "properties": {
#                         "name": {"type": "string", "minLength": 1},
#                         "role": {"type": "string", "minLength": 1},
#                         "provider": {"type": "string", "minLength": 1},
#                         "config": {"type": "object"},
#                     },
#                     "required": ["name", "role", "provider"],
#                     "additionalProperties": True,
#                 }
#             },
#             "actions": {
#                 "type": "array",
#                 # scoped action name (e.g. app_name.action_name, google.search)
#                 "items": {
#                     "type": "object",
#                     "properties": {
#                         "name": {"type": "string", "minLength": 1},
#                         # add self approval option and add user id in approvers
#                         "approvers": {"type": "array", "items":{
#                             "type": "object",
#                             "properties": {
#                                 "userId": {"type": "array", "items": {"type": "string"}},
#                                 "userGroupsIds": {"type": "array", "items": {"type": "string"}},
#                                 "order": {"type": "number"},
#                             },
#                             "required": ["userId", "order"],
#                             "additionalProperties": True,
#                         }},
#                         "reviewers": {"type": "array", "items":{
#                             "type": "object",
#                             "properties": {
#                                 "userId": {"type": "array", "items": {"type": "string"}},
#                                 "userGroupsIds": {"type": "array", "items": {"type": "string"}},
#                                 "order": {"type": "number"},
#                             },
#                             "required": ["userId", "order"],
#                             "additionalProperties": True,
#                         }},
#                     },
#                     "required": ["name", "approvers", "reviewers"],
#                     "additionalProperties": True,
#                 },
#                 "default": [],
#             },
#             "memory": {
#                 "type": "object",
#                 "properties": {
#                     "type": {"type": "array", "items": {"type": "string", "enum": ["CONVERSATIONS", "KNOWLEDGE_BASE", "APPS", "ACTIVITIES", "VECTOR_DB"]}},
#                 },
#                 "required": ["type"],
#                 "additionalProperties": True,
#             },
#             "tags": {
#                 "type": "array",
#                 "items": {"type": "string"},
#                 "default": [],
#             },
#             "orgId": {"type": ["string", "null"]},
#             "isActive": {"type": "boolean", "default": True},
#             "createdBy": {"type": ["string", "null"]},
#             "updatedByUserId": {"type": ["string", "null"]},
#             "deletedByUserId": {"type": ["string", "null"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#         "required": ["name", "description", "startMessage", "systemPrompt", "tools", "models", "apps", "knowledgeBases"],
#         "additionalProperties": True,
#     },
#     "level": "strict",
#     "message": "Document does not match the agent template schema.",
# }

# agent_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             "name": {"type": "string", "minLength": 1},
#             "description": {"type": "string", "minLength": 1},
#             "templateKey": {"type": "string", "minLength": 1},
#             "systemPrompt": {"type": "string", "minLength": 1},
#             "startingMessage": {"type": "string", "minLength": 1},
#             "tags": {
#                 "type": "array",
#                 "items": {"type": "string"},
#                 "default": [],
#             },
#             "isActive": {"type": "boolean", "default": True},
#             "createdBy": {"type": ["string", "null"]},
#             "updatedByUserId": {"type": ["string", "null"]},
#             "deletedByUserId": {"type": ["string", "null"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#         "required": ["name", "description", "templateKey", "tools", "models", "apps", "knowledgeBases"],
#         "additionalProperties": True,
#     },
#     "level": "strict",
#     "message": "Document does not match the agent schema.",
# }

# tool_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             # scoped name for tool (e.g. app_name.tool_name, google.search)
#             "name": {"type": "string", "minLength": 1},
#             "vendorName": {"type": "string", "minLength": 1},
#             "description": {"type": "string", "minLength": 1},
#             "isActive": {"type": "boolean", "default": True},
#             "createdByUserId": {"type": ["string", "null"]},
#             "updatedByUserId": {"type": ["string", "null"]},
#             "deletedByUserId": {"type": ["string", "null"]},
#             "orgId": {"type": ["string", "null"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#         "required": ["name", "description", "vendorName"],
#         "additionalProperties": True,
#     },
#     "level": "strict",
#     "message": "Document does not match the tool schema.",
# }

# # AI Models Schema
# ai_model_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             "name": {"type": "string", "minLength": 1},
#             "description": {"type": "string", "minLength": 1},
#             "provider": {
#                 "type": "string",
#                 "enum": [
#                     "OPENAI", "AZURE_OPENAI", "ANTHROPIC", "GOOGLE", "COHERE",
#                     "MISTRAL", "OLLAMA", "BEDROCK", "GEMINI", "GROQ", "TOGETHER",
#                     "FIREWORKS", "XAI", "VERTEX_AI", "CUSTOM"
#                 ]
#             },
#             "modelType": {
#                 "type": "string",
#                 "enum": ["LLM", "EMBEDDING", "OCR", "SLM", "REASONING", "MULTIMODAL"]
#             },
#             "orgId": {"type": ["string", "null"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#         "required": ["name", "description", "modelKey", "provider", "modelType"],
#         "additionalProperties": True,
#     },
#     "level": "strict",
#     "message": "Document does not match the AI model schema.",
# }

# # App Actions Schema
# app_action_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             # scoped name for action (e.g. app_name.action_name, drive.upload, gmail.send, etc. )
#             "name": {"type": "string", "minLength": 1},
#             "description": {"type": "string", "minLength": 1},
#             "orgId": {"type": ["string", "null"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#         "required": ["name", "description"],
#         "additionalProperties": True,
#     },
#     "level": "strict",
#     "message": "Document does not match the app action schema.",
# }

# # Conversation Schema
# conversation_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             "conversationDocId": {"type": "string", "minLength": 1},
#             "orgId": {"type": ["string", "null"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#         "required": ["conversationDocId"],
#     },
#     "level": "strict",
#     "message": "Document does not match the conversation schema.",
# }

# # task schema
# task_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             "orgId": {"type": ["string", "null"]},
#             "name": {"type": "string", "minLength": 1},
#             "description": {"type": "string", "minLength": 1},
#             "priority": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#     },
# }

# # workflow schema
# workflow_schema = {
#     "rule": {
#         "type": "object",
#         "properties": {
#             "orgId": {"type": ["string", "null"]},
#             "name": {"type": "string", "minLength": 1},
#             "description": {"type": "string", "minLength": 1},
#             "taskCounts": {"type": "number"},
#             "createdBy": {"type": ["string", "null"]},
#             "updatedByUserId": {"type": ["string", "null"]},
#             "deletedByUserId": {"type": ["string", "null"]},
#             "createdAtTimestamp": {"type": "number"},
#             "updatedAtTimestamp": {"type": "number"},
#             "deletedAtTimestamp": {"type": "number"},
#             "isDeleted": {"type": "boolean", "default": False},
#         },
#         "required": ["name", "description", "taskCounts"],
#         "additionalProperties": True,
#     },
#     "level": "strict",
#     "message": "Document does not match the workflow schema.",
# }

# people schema - for external email addresses (not organization members)
people_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},  # uuid4; (orgId, email), else (orgId, sourceKey), is the business key
            "email": {"type": ["string", "null"]},
            # "<connector id>:<source user id>" for a person a source names without an email
            "sourceKey": {"type": ["string", "null"]},
            # A pen (services/graph_db/push_rows.py): the address it holds grants for. It has no email.
            "pushAddress": {"type": ["string", "null"]},
            # Not in "required": pre-existing documents written before org-scoping
            # was added have no orgId and must stay schema-valid.
            "orgId": {"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            "fullName": {"type": ["string", "null"]},
            "firstName": {"type": ["string", "null"]},
            "lastName": {"type": ["string", "null"]},
            "phone": {"type": ["string", "null"]},
        },
        "required": ["createdAtTimestamp", "updatedAtTimestamp"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the people schema.",
}

# One account of a source directory (see CollectionNames.SOURCE_ACCOUNTS). The id is derived from (orgId, connectorId, sourceUserId).
source_account_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string", "minLength": 1},
            "connectorId": {"type": "string", "minLength": 1},
            "sourceUserId": {"type": "string", "minLength": 1},
            "email": {"type": ["string", "null"]},
            "previousEmails": {"type": "array", "items": {"type": "string"}},
            "fullName": {"type": ["string", "null"]},
            "isGuest": {"type": "boolean"},
            "state": {"type": "string", "enum": ["listed", "withdrawn", "unlisted"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
        },
        "required": ["orgId", "connectorId", "sourceUserId", "state", "createdAtTimestamp", "updatedAtTimestamp"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the source account schema.",
}

# Knowledge Node Schema
knowledge_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string"},
            "connectorId": {"type": "string"},
            "filters": {"type": "string"},  # Stringified JSON: '{"recordGroups":[],"records":[],...}'
            "createdBy": {"type": "string"},
            "updatedBy": {"type": ["string", "null"]},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"}
        },
        "required": ["connectorId", "filters", "createdBy", "createdAtTimestamp"],
        "additionalProperties": False
    },
    "level": "strict",
    "message": "Document does not match the knowledge schema.",
}


# Toolset Node Schema
toolset_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string"},
            "name": {"type": "string"},  # Normalized name (e.g., "slack")
            "displayName": {"type": "string"},
            "type": {"type": "string"},  # "app", "utility", etc
            "userId": {"type": "string"},  # Executing user (used for etcd auth path lookup)
            "instanceId": {"type": "string"},  # Admin-created instance UUID (new architecture)
            "instanceName": {"type": "string"},  # Human-readable instance name
            "createdBy": {"type": "string"},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"}
        },
        "required": ["name", "displayName", "type", "userId", "createdBy", "createdAtTimestamp"],
        "additionalProperties": False
    },
    "level": "strict",
    "message": "Document does not match the toolset schema.",
}


# Tool Node Schema - Created for each selected tool in a toolset
tool_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string"},
            "name": {"type": "string"},  # e.g., "send_message"
            "fullName": {"type": "string"},  # e.g., "slack.send_message" (for registry lookup)
            "toolsetName": {"type": "string"},  # e.g., "slack"
            "description": {"type": "string"},
            "createdBy": {"type": "string"},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"}
        },
        "required": ["name", "fullName", "toolsetName", "createdBy", "createdAtTimestamp"],
        "additionalProperties": False
    },
    "level": "strict",
    "message": "Document does not match the tool schema.",
}


# MCP Server Node Schema — per-agent attachment of an org-wide MCP instance
# (see app/agents/mcp/service.py). No secrets: credentials live in etcd,
# keyed by instanceId + owner id, never on this node. Mirrors toolset_schema.
mcp_server_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string"},
            "name": {"type": "string"},  # Instance display name, snapshotted at attach time
            "displayName": {"type": "string"},
            "typeId": {"type": ["string", "null"]},  # Catalog type id, null for custom servers
            "instanceId": {"type": "string"},  # /services/mcp/instances/{orgId}/{instanceId}
            "allTools": {"type": "boolean"},  # every tool the server offers at chat time, not just the saved list
            "userId": {"type": "string"},  # Executing user (used for etcd auth path lookup)
            "createdBy": {"type": "string"},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"}
        },
        "required": ["name", "displayName", "instanceId", "userId", "createdBy", "createdAtTimestamp"],
        "additionalProperties": False
    },
    "level": "strict",
    "message": "Document does not match the MCP server schema.",
}


# Agent Skills Node Schema — agent_loop_lib SkillManager's GraphSkillStore.
# `content`/`resources` carry the full SKILL.md so the store can serve
# `get_skill`/`get_resource` from one document; every other property is a
# denormalized frontmatter field kept in sync on every write so
# `list_skills`/filtering never has to parse `content`.
agent_skills_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string", "minLength": 1},
            "content": {"type": "string"},  # full SKILL.md (frontmatter + body)
            # Bundled resources as index-aligned parallel arrays (paths[i]'s
            # content is contents[i]) — NOT a nested {path: content} map,
            # because Neo4j node properties only allow primitives/arrays of
            # primitives and this schema is shared by both graph backends.
            "resourcePaths": {"type": "array", "items": {"type": "string"}, "default": []},
            # The files are blob documents (see `resource_blobs.py`); index-aligned with `resourcePaths`.
            "resourceDocIds": {"type": "array", "items": {"type": "string"}},
            "resourceSizes": {"type": "array", "items": {"type": "number"}},
            "resourceSha256": {"type": "array", "items": {"type": "string"}},
            "resourceContentTypes": {"type": "array", "items": {"type": "string"}},
            # A warning per file ("" for none), index-aligned with `resourcePaths`; absent on older documents.
            "resourceWarnings": {"type": "array", "items": {"type": "string"}},
            # Inline file contents of documents written before blob storage; emptied on their next write.
            "resourceContents": {"type": "array", "items": {"type": "string"}, "default": []},
            # Legacy nested {path: content} map from before the parallel-array
            # encoding — read-tolerated so pre-existing Arango docs still
            # validate on partial updates; never written anymore.
            "resources": {"type": "object"},
            "category": {"type": ["string", "null"]},
            "subcategory": {"type": ["string", "null"]},
            "tags": {"type": "array", "items": {"type": "string"}, "default": []},
            "concepts": {"type": "array", "items": {"type": "string"}, "default": []},
            "related": {"type": "array", "items": {"type": "string"}, "default": []},
            "requires": {"type": "array", "items": {"type": "string"}, "default": []},
            "status": {"type": "string", "enum": ["active", "draft", "candidate", "deprecated", "disabled"]},
            "source": {"type": "string"},
            "version": {"type": "string"},
            "deprecatedReason": {"type": ["string", "null"]},
            "replacedBy": {"type": ["string", "null"]},
            "packName": {"type": ["string", "null"]},
            "packVersion": {"type": ["string", "null"]},
            # A /command (SLASH1): flat, the arguments as JSON text (Neo4j holds no maps).
            "invocationUser": {"type": "boolean"},
            "invocationModel": {"type": "boolean"},
            "commandArguments": {"type": ["string", "null"]},
            # Sharing (SLASH1 S4): absent is personal; `teamId` names the team of a team skill. Written before shares
            # had roles; a skill with `shares` holds "personal" here.
            "scope": {"type": "string", "enum": ["personal", "team", "org"]},
            "teamId": {"type": ["string", "null"]},
            # Who it is shared with: `user:<user key>:<role>`, `team:<team key>:<role>` or `org::<role>`, role
            # `editor` or `viewer` (`graph_store.SkillShare`).
            "shares": {"type": "array", "items": {"type": "string"}},
            # The author was erased and the skill passed to the org (`createdBy` is then null).
            "authorFormer": {"type": "boolean"},
            # The conversations whose runs wrote its content (FOLLOWUPS1-1): erasing one erases the skill.
            "sourceSessionIds": {"type": "array", "items": {"type": "string"}},
            # UI-B4: the name people see (its `name` stays the id agents, commands and history use), and the note
            # its author gave the current version (a version's note moves to its snapshot's `summary`).
            "displayName": {"type": ["string", "null"]},
            "changeNote": {"type": ["string", "null"]},
            "createdBy": {"type": ["string", "null"]},
            "updatedBy": {"type": ["string", "null"]},
            # Who approved a learned skill's proposal and when (the store stamps them on that create).
            "approvedBy": {"type": "string"},
            "approvedAtTimestamp": {"type": "number"},
            # Random id drawn when the skill is created; its revisions carry it, so a
            # name created again never inherits the previous skill's history.
            "generation": {"type": "string"},
            "createdAtTimestamp": {"type": "number"},
            "updatedAtTimestamp": {"type": "number"},
            # Usage tracking (GraphUsageTracker / MUSE-Autoskill pattern) —
            # kept on the skill document itself rather than a separate
            # collection since it's a small, per-skill counter set read
            # and written together on every activation/outcome.
            "usageTotalActivations": {"type": "number", "default": 0},
            "usageSuccessfulOutcomes": {"type": "number", "default": 0},
            "usageFailedOutcomes": {"type": "number", "default": 0},
            "usageLastActivated": {"type": ["string", "null"]},
            "usageFailureModes": {"type": "array", "items": {"type": "string"}, "default": []},
            "usageImprovementNotes": {"type": "array", "items": {"type": "string"}, "default": []},
            # Governance audit trail (`AuditGovernor`) — capped, append-only
            # log of create/deprecate events as index-aligned parallel
            # arrays (entry i spans all four), primitive-only for Neo4j
            # compatibility; full content history for a revision lives in
            # `agentSkillVersions`, this is just the "who did what, when"
            # trail. `auditReasons` uses "" for "no reason" (Neo4j rejects
            # nulls inside arrays).
            "auditActions": {"type": "array", "items": {"type": "string"}, "default": []},
            "auditActorIds": {"type": "array", "items": {"type": "string"}, "default": []},
            "auditReasons": {"type": "array", "items": {"type": "string"}, "default": []},
            "auditTimestamps": {"type": "array", "items": {"type": "number"}, "default": []},
            # Legacy array-of-objects trail from before the parallel-array
            # encoding — read-tolerated, never written anymore.
            "auditLog": {"type": "array"},
        },
        "required": ["orgId", "name", "description", "content", "status", "createdBy", "createdAtTimestamp"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the agent skills schema.",
}

# Agent Skill Versions Node Schema — immutable prior-revision snapshots
# (append-only; never updated after insert). One document per revision,
# NOT per skill — a skill with N revisions has N of these.
agent_skill_versions_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string"},
            "skillKey": {"type": "string"},  # _key of the agentSkills document this revises
            "name": {"type": "string", "minLength": 1},
            "version": {"type": "string"},
            "content": {"type": "string"},
            # Same parallel-array encoding as agent_skills_schema (Neo4j
            # compatibility — no nested maps); legacy `resources` map
            # read-tolerated for pre-encoding snapshots.
            "resourcePaths": {"type": "array", "items": {"type": "string"}, "default": []},
            # The files are blob documents (see `resource_blobs.py`); index-aligned with `resourcePaths`.
            "resourceDocIds": {"type": "array", "items": {"type": "string"}},
            "resourceSizes": {"type": "array", "items": {"type": "number"}},
            "resourceSha256": {"type": "array", "items": {"type": "string"}},
            "resourceContentTypes": {"type": "array", "items": {"type": "string"}},
            # A warning per file ("" for none), index-aligned with `resourcePaths`; absent on older documents.
            "resourceWarnings": {"type": "array", "items": {"type": "string"}},
            # Inline file contents of documents written before blob storage; emptied on their next write.
            "resourceContents": {"type": "array", "items": {"type": "string"}, "default": []},
            "resources": {"type": "object"},
            "summary": {"type": "string", "default": ""},
            "updatedBy": {"type": ["string", "null"]},
            "generation": {"type": "string"},  # the generation of the skill this revises
            # The revised skill's author and scope as archived, so an erased author's revisions are found after a delete.
            "createdBy": {"type": ["string", "null"]},
            "scope": {"type": "string"},
            "shares": {"type": "array", "items": {"type": "string"}},
            # The archived state's own updatedAtTimestamp: a version superseded in more than one state (a resource
            # write keeps the version) has a row per state, and readers take the latest.
            "stateUpdatedAtTimestamp": {"type": "number"},
            "createdAtTimestamp": {"type": "number"},
            # The conversations the archived state came from: a deleted skill's history goes with them.
            "sourceSessionIds": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["orgId", "skillKey", "name", "version", "content", "createdAtTimestamp"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the agent skill versions schema.",
}

# Raised by one with every change to ``agent_skills_schema`` or ``agent_skill_versions_schema``; applied as
# ``RECORD_SCHEMA_GENERATION`` is, so an older start that put its schema back is repaired by a newer process's poll.
AGENT_SKILLS_SCHEMA_GENERATION = 4
agent_skills_schema["rule"]["$comment"] = f"pipeshub-agent-skills-schema gen={AGENT_SKILLS_SCHEMA_GENERATION}"
agent_skill_versions_schema["rule"]["$comment"] = (
    f"pipeshub-agent-skill-versions-schema gen={AGENT_SKILLS_SCHEMA_GENERATION}"
)

# Agent Skill Candidates Node Schema — learning-loop candidates pending
# governance review (`SkillCandidateStore`, `manager.py`). Rows are deleted
# once approved/rejected, so this collection only ever holds pending work.
agent_skill_candidates_schema = {
    "rule": {
        "type": "object",
        "properties": {
            "_key": {"type": "string"},
            "orgId": {"type": "string"},
            "candidateId": {"type": "string"},
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string"},
            "body": {"type": "string"},
            "category": {"type": ["string", "null"]},
            "subcategory": {"type": ["string", "null"]},
            "tags": {"type": "array", "items": {"type": "string"}, "default": []},
            "status": {"type": "string"},
            "sourceTrajectorySummary": {"type": ["string", "null"]},
            # The conversation the candidate was learned from, so its erasure takes the candidate (CLEANUP-G7).
            "sessionId": {"type": "string"},
            # The learning run's label (FOLLOWUPS1-1), as JSON text: approval carries it onto the skill.
            "label": {"type": "string"},
            # UI-B4: the agent whose run learned it (absent: the assistant), that run, and the person it ran for.
            "agentKey": {"type": "string"},
            "runId": {"type": "string"},
            "proposedBy": {"type": "string"},
            "createdAtTimestamp": {"type": "number"},
        },
        "required": ["orgId", "candidateId", "name", "description", "body", "createdAtTimestamp"],
        "additionalProperties": False,
    },
    "level": "strict",
    "message": "Document does not match the agent skill candidates schema.",
}
