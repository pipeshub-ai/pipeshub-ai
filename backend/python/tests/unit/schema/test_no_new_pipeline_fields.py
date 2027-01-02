"""The stage-state schema relaxation is exactly the forward-compatible step, and adds no field.

Every stored-schema change in the indexing programme is expand-then-contract across two releases: this release
accepts what a later one writes, and writes nothing new itself. So the stage-state schema may differ from the
previous release only in what makes it accept unknown properties and values, and the record schema stays closed.
"""

import copy
import hashlib
import json

from app.config.constants.arangodb import CollectionNames
from app.schema.arango.documents import (
    PROGRESS_STATUS_VALUES,
    STAGE_PRIORITIES,
    STAGE_TIERS,
    record_schema,
    stage_state_schema,
)
from app.schema.node_schema_registry import NODE_SCHEMA_REGISTRY, adapt_schema

#: sha256 of the canonical JSON of the stage-state schema as the previous release defined it.
PREVIOUS_STAGE_STATE_SCHEMA_SHA256 = "7793ca15f896f735478c9d1d2b13b34d7c5cb14ef3b4d56a7a9d1b4677aafe8a"  # + followersDue, followersAfterKey, superseded, pausedOutput, pausedFingerprint, forceId, forceAnswered

STAGE_STATE_PROPERTIES = frozenset({
    "attempt", "blocksDigest", "connectorId", "fingerprint", "finishedAtMs", "force", "hasImages", "hasTables",
    "mimeType", "orgId", "output", "priority", "publishedAtMs", "reason", "recordIds", "rev", "stage",
    "stageVersion", "startedAtMs", "status", "textChars", "textDigest", "tier", "trigger", "updatedAtMs",
    "virtualRecordId", "workerId",
    # Duplicate-copy follow-up: the terminal outcome of a revision owes its owed copies (followersDue), how far the
    # follower chain got (followersAfterKey), and a STALE outcome's structured flag (superseded). Optional.
    "followersDue", "followersAfterKey", "superseded",
    # A paid output a pause could not keep in the pause budget (the KV store was down, so it cannot live there). Optional; a
    # release without them accepts the row (additionalProperties) and ignores them.
    "pausedOutput", "pausedFingerprint",
    # The forced request of the last claim (the sweep sends its job again from here), and the latest ones a run has answered, so
    # that a copy left over does not run again. Optional; a release without them accepts the row and ignores them, as above.
    "forceId", "forceAnswered",
})

#: The record schema's property names: the previous release's, and the ones this release only accepts.
RECORD_PROPERTIES = frozenset({
    "rebuildClaimToken",   # the vector-store reindex's claim on a parked record's QUEUED mark; removed by every other status write
    "deferralPending", "strandRepublish", "waitingMarker",   # the stranded sweep's seeks of waits that are pending and of uploads it may re-send (set with the wait or the restore/push)
    "incarnationId",      # names the life of the vertex; identity, not pipeline state. Minted at insert, changed only by a restore
    "linkKeysDigest", "linkRefsDigest",   # what a save last wrote of the record's link keys and references, so an unchanged save writes neither
    "linksJoinPending",   # set while links to the record are still being joined; readers say so instead of reading the record as unlinked
    "accessRule", "connectorId", "connectorName", "contentRev", "createdAtTimestamp", "definition",
    "deleteBatchId", "deleteSource", "deletedAtTimestamp", "deletedByUserId", "duplicateReconcileAttempts",
    "duplicateReconcileDueAt", "duplicateReconcilePending", "embedDeliveryId", "embedDigest", "embedDone",
    "embedKey", "embedRev", "embedSeconds", "embedStartedMs", "embedTotal", "embedUncounted", "embedVrid",
    "entityExtractionStatus", "entityExtractionStrategy", "entityExtractorVersion", "externalGroupId",
    "externalParentId", "externalRecordId", "externalRevisionId", "externalRootGroupId", "extractionDeferred",
    "extractionStatus", "hasIndexedCopy", "hideWeburl", "indexingNote", "indexingStatus", "isArchived", "isDeleted",
    "isDependentNode", "isDirty", "isInternal", "isLatestVersion", "isPlaceholder", "isShared",
    "isVLMOcrProcessed", "lastEntityExtractionTimestamp", "lastExtractionTimestamp", "lastIndexTimestamp",
    "lastRepublishedAt", "lastSyncTimestamp", "md5Checksum", "mimeType", "orgId", "origin", "parentNodeId",
    "parseNowAt", "parseNowReason", "parseNowRev", "parseNowStatus", "parsingStatus", "pendingVersionRunId", "previewRenderable",
    "processingStartedAt", "propsGen", "propsSet", "propsSrc", "propsVer", "purgeAttempts", "purgeLastError",
    "purgeLastFailedAt", "pushOrigin", "queuedAtTimestamp", "rateLimitedSince", "reason", "recordGroupId", "recordName",
    "recordProps", "recordType", "republishCount", "restoredAtTimestamp", "retryNotBefore",
    "rootRecordGroupId", "rowCount", "secretsRedacted", "sizeInBytes", "sourceCreatedAtTimestamp",
    "sourceLastModifiedTimestamp", "sourceTables", "sourceTimestampOrigin", "storageDocumentId",
    "summaryDocumentId", "trashedExternalRecordId", "updatedAtTimestamp", "uploadSourceCreatedAtTimestamp",
    "uploadSourceLastModifiedTimestamp", "uploadSourceTimestampOrigin", "uploadedBy", "version",
    "virtualRecordId", "webUrl",
    # A duplicate copy that is searchable but still owes its classification and entity mentions: present-or-absent
    # markers with their due times (epoch ms), and the monotonic token that fences the twin's reconcile flag.
    "classifyOwed", "classifyOwedDueAt", "entitiesOwed", "entitiesOwedDueAt", "duplicateReconcileToken", "owedSince",
    # The source's time for the content version held, the revision it was read for, the marker of a read still owed, and
    # a knowledge-base date an uploader stated with who stated it. Source facts about the content, not pipeline state.
    # Accepted only in this release: no connector writes them until a connector reads version times.
    "sourceVersionTimestamp", "sourceVersionRevisionId", "sourceVersionPendingAt",
    "statedDocumentTimestamp", "statedDocumentDateBy", "statedDocumentDateVia",
    # Record processing diagnostics: facts about how a record's processing went, not pipeline state. This release
    # only accepts them and writes none; the schema carries them first so a process on the older schema never
    # meets a key it rejects once a later release writes them.
    "failedAt", "firstQueuedAt", "indexingAttempts", "pageCount",
    # Internal, optional and nullable. This release only accepts them and writes neither; a later release writes them
    # (test_page_limit_review_round.py pins that nothing writes them yet).
    "indexedMd5", "pendingTaxonomyRefs",
    # A record handed back to the broker for a model provider's rate-limit wait: when its delayed message fires, so the
    # recovery scans do not republish it first. Optional, internal, and written only on that hand-back.
    "deferredUntilMs", "rateLimitedSinceMs",
    # A Force reindex requested and not yet served: its id and time (app/modules/indexing/refresh_intent.py). Internal, optional,
    # written only behind REFRESH_INTENT_WRITE.
    "refreshDoneId", "refreshIntentAtMs", "refreshIntentId",
    # The virtual record a record is writing a replacement copy into while it keeps serving the old one (keep_old_copy). This
    # release accepts it and its writes are off by default (INDEXING_KEEP_OLD_COPY); the next turns them on.
    "pendingVirtualRecordId",
    # The revision a record's indexed copy was built from (connector_off_events.revision_indexed). Optional; written by the
    # COMPLETED write. A process on the previous schema writes no such field, and validates only the fields it writes.
    "indexedRevisionId",
    # The parser that built a record's indexed copy, with the timestamp and virtual record it was written with and the source of
    # the label. This release accepts them and writes none unless RECORD_PARSER_IDENTITY_WRITE is on (off by default).
    "indexedParser", "indexedParserAt", "indexedParserVrid", "indexedParserSource",
}) | frozenset({
    # Accepted from this release, so the next can write them; written only by features that are off by default (a
    # chat upload's uploader and send state with the agent harness on, an edition's source metadata reader), so
    # with them off a record still validates against the previous release's schema.
    "awaitingSend", "editionFields", "uploadConversationId", "uploaderAgentKey", "uploaderKind", "uploaderUserId",
    # A source's own fields (custom fields) by attribute catalog key, as JSON text: record content, not pipeline state.
    # This release accepts it and writes none (entities.SOURCE_ATTRIBUTE_WRITERS is empty); the next one writes it.
    "sourceAttributes",
    # Claims and their write fence: accepted from this release; written only with attr_rev.ATTR_REV_WRITE on and the
    # connector on entities.SOURCE_ATTRIBUTE_WRITERS (off and empty), so a record still validates against the previous schema.
    "extractedAttributes", "valuesAsOf", "sourceVersion", "attrRev", "changedAt",
    # Resolved values Neo4j keeps on the record node: accepted from this release; nothing writes them until the record index
    # projection does, a later release.
    "rv_kw", "rv_nk", "rv_nv", "rv_dk", "rv_dv", "rv_unknown", "rv_draft", "rv_extracted", "rv_corrected", "rvFence", "rvHash",
    # A scanned PDF's layered copy for viewing: written only where the OCR text layer runs (the Private AI modes, behind
    # a release switch that is off by default), so with it off a record still validates against the previous schema.
    "ocrLayerDocumentId", "ocrLayerRev",
    # Whether the content is live at its source: accepted from this release, written only behind
    # content_state.CONTENT_STATE_WRITE, which is off, so a record still validates against the previous schema.
    "contentState",
    # How many people commented on a record: accepted from the release before the one whose connectors in
    # commenters.COMMENTER_WRITERS write it, so a record a writer wrote still validates against that release's schema.
    "commenterCount",
    # Whether a record's commenters are a lower bound: accepted and written in one release. A process of an older
    # release never narrows a live schema of a higher generation, keeps the property on an upsert and never reads it.
    "commentersPartial",
    # Whether a chat record's authors are a lower bound: accepted and written in one release, as commentersPartial.
    "authorsPartial",
})


def _digest(schema: object) -> str:
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()


def _previous_release_schema() -> dict:
    """The current stage-state schema with the relaxation undone, and nothing else."""
    schema = copy.deepcopy(stage_state_schema)
    rule = schema["rule"]
    rule["additionalProperties"] = False
    rule["properties"]["status"] = {"type": "string", "enum": PROGRESS_STATUS_VALUES}
    rule["properties"]["tier"] = {"type": "string", "enum": STAGE_TIERS}
    rule["properties"]["priority"] = {"type": "string", "enum": STAGE_PRIORITIES}
    return schema


def test_only_the_stage_relaxation() -> None:
    assert _digest(_previous_release_schema()) == PREVIOUS_STAGE_STATE_SCHEMA_SHA256
    rule = stage_state_schema["rule"]
    assert rule["additionalProperties"] is True
    assert stage_state_schema["level"] == "strict"
    for field in ("status", "tier", "priority"):
        assert rule["properties"][field] == {"type": "string"}
    # Required fields stay required and typed.
    assert "status" in rule["required"]
    assert rule["properties"]["attempt"] == {"type": "integer", "minimum": 0}


def test_record_and_stage_state_schemas_unchanged() -> None:
    # No new stage-state property (a counter or a lease belongs in the KV store, not here).
    assert set(stage_state_schema["rule"]["properties"]) == STAGE_STATE_PROPERTIES
    assert NODE_SCHEMA_REGISTRY[CollectionNames.STAGE_STATES.value]["additionalProperties"] is True
    assert NODE_SCHEMA_REGISTRY[CollectionNames.STAGE_STATES.value] == adapt_schema(stage_state_schema)


def test_record_schema_properties_pinned() -> None:
    """Record nodes stay closed and keep their property set: no pipeline field goes on the record."""
    rule = record_schema["rule"]
    assert rule["additionalProperties"] is False
    assert NODE_SCHEMA_REGISTRY[CollectionNames.RECORDS.value]["additionalProperties"] is False
    added, removed = set(rule["properties"]) - RECORD_PROPERTIES, RECORD_PROPERTIES - set(rule["properties"])
    assert not added and not removed, (
        f"record_schema changed: added {sorted(added)}, removed {sorted(removed)}. A stored-schema change is "
        "expand-then-contract across two releases: the release that adds a field only accepts it and "
        "writes nothing; the next one writes it. Pipeline state (counters, leases, delivery ids) never goes on "
        "the record node: it lives in the stage-state collection or the KV store. If this is a legitimate "
        "non-pipeline record field, add it to RECORD_PROPERTIES in this file in the same PR, so a reviewer "
        "sees the schema change."
    )
