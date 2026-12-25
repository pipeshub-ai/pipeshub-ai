import { LIVE_RECORD_ID_PREFIX } from '../../agent-harness/projection/citation-source';
import { DATE_ONLY_FIELDS, dateOnlyApiName, isoDay } from './date-only-fields';

/**
 * Fields a stored record carries for the services' own use. The query service
 * leaves them out of the records it returns, and so does this API: a saved
 * search keeps copies of records, and the history routes return them.
 *
 * The names mirror `INTERNAL_RECORD_FIELDS` in
 * backend/python/app/services/graph_db/common/utils.py; a Python test compares
 * the two lists.
 */
export const INTERNAL_RECORD_FIELDS: ReadonlySet<string> = new Set([
  // Link keys: what the record lives at and refers to, and a probe still joining its referrers.
  'linkKeysDigest',
  'linkRefsDigest',
  'linksJoinPending',
  'deferralPending',
  'waitingMarker',
  'strandRepublish',
  'deletedAtTimestamp',
  'deleteSource',
  'deleteBatchId',
  'purgeAttempts',
  'purgeLastError',
  'purgeLastFailedAt',
  'trashedExternalRecordId',
  'rateLimitedSince',
  'deferredUntilMs',
  'rateLimitedSinceMs',
  'refreshIntentId',
  'refreshIntentAtMs',
  'refreshDoneId',
  'lastRepublishedAt',
  'republishCount',
  'firstQueuedAt',
  'failedAt',
  'indexingAttempts',
  'pageCount',
  'indexedMd5',
  'ocrLayerDocumentId',
  'ocrLayerRev',
  'pendingTaxonomyRefs',
  'duplicateReconcilePending',
  'duplicateReconcileAttempts',
  'extractionDeferred',
  'duplicateReconcileDueAt',
  'duplicateReconcileToken',
  'classifyOwed',
  'entitiesOwed',
  'classifyOwedDueAt',
  'entitiesOwedDueAt',
  'owedSince',
  'pushOrigin',
  'recordProps',
  'propsSet',
  'propsGen',
  'propsSrc',
  'propsVer',
  'pendingVirtualRecordId',
  'indexedRevisionId',
  'indexedParser',
  'indexedParserAt',
  'indexedParserVrid',
  'indexedParserSource',
  'incarnationId',
  'embedVrid',
  'embedRev',
  'embedKey',
  'embedDigest',
  'embedTotal',
  'embedDeliveryId',
  'embedStartedMs',
  'embedSeconds',
  'embedUncounted',
  'embedDone',
  'pendingVersionRunId',
  // The revision a version time was read for, and the marker of a read still owed.
  'sourceVersionRevisionId',
  'sourceVersionPendingAt',
  // Who stated a knowledge-base document date: never answered to readers.
  'statedDocumentDateBy',
  // A stored date-only value: answered as its day instead (date-only-fields.ts).
  'statedDocumentTimestamp',
  // Claim maps hold every field the source sent, some under field grants the reader may lack:
  // values reach a reader only through the record query planner, per visible key.
  'sourceAttributes',
  'extractedAttributes',
  'valuesAsOf',
  'sourceVersion',
  'attrRev',
  'changedAt',
  // Resolved values on a Neo4j record node: restricted values, by attribute key.
  'rv_kw',
  'rv_nk',
  'rv_nv',
  'rv_dk',
  'rv_dv',
  'rv_unknown',
  'rv_draft',
  'rv_extracted',
  'rv_corrected',
  'rvFence',
  'rvHash',
  // Link keys: digests of what the record lives at and refers to, and a probe still joining its referrers.
  'linkKeysDigest',
  'linkRefsDigest',
  'linksJoinPending',
]);

/** A projected property value on a Neo4j record node (`p_<name>`). */
const PROJECTED_PROPERTY_KEY = /^p_[a-zA-Z0-9_]{1,64}$/;

/** The record as the record endpoint returns it: without the internal fields. */
export function apiRecord<T>(record: T): T {
  if (record === null || typeof record !== 'object' || Array.isArray(record)) {
    return record;
  }
  const stored = record as Record<string, unknown>;
  const out = Object.fromEntries(
    Object.entries(stored).filter(
      ([key]) =>
        !INTERNAL_RECORD_FIELDS.has(key) && !PROJECTED_PROPERTY_KEY.test(key),
    ),
  );
  // A date-only value is answered as its day, formatted in UTC here, never as the stored epoch ms.
  for (const field of DATE_ONLY_FIELDS) {
    const day = isoDay(stored[field]);
    if (day !== undefined) out[dateOnlyApiName(field)] = day;
  }
  return out as T;
}

/**
 * A record's parents and its source path, which name the folders above it. A
 * saved search keeps the records as the person who ran it was told them, and
 * whoever reads the history later (the search can be shared) may not read
 * those folders, so a saved copy never answers them.
 */
const SAVED_PARENT_FIELDS: readonly string[] = [
  'parentNodeId',
  'externalParentId',
  'recordGroupId',
  'externalGroupId',
  'rootRecordGroupId',
];
const SOURCE_PATH_FIELDS: readonly string[] = [
  'path',
  'filePath',
  'localFsRelativePath',
];

/** The metadata keys provenance sets, worked out per reader when read; they are left out of anything stored. */
export const PROVENANCE_FIELDS = [
  'sourceCreatedAtTimestamp',
  'sourceLastModifiedTimestamp',
  'location',
  'author',
  'lastModifiedBy',
] as const;

/**
 * What a record's source says of it, and the header lines made from it. The service answers those the org's settings
 * show at the time, so a saved search neither keeps them nor returns ones saved before.
 */
export const SHOWN_WHEN_READ_FIELDS = [
  'editionFields',
  'headerDetails',
] as const;

/**
 * Sources whose stored path and link are answered as stored: their access is never finer than the container a
 * record sits in. The names mirror `SOURCE_PATH_AS_STORED` in backend/python/app/models/entities.py.
 */
export const SOURCE_PATH_AS_STORED: ReadonlySet<string> = new Set([
  'ATTACHMENTS',
  'AZURE BLOB',
  'AZURE FILES',
  'CLOUDFLARE R2',
  'CODING_SANDBOX',
  'DATABASE_SANDBOX',
  'DROPBOX PERSONAL',
  'GCS',
  'GITHUB',
  'GITHUB TEAMS',
  'GITLAB PERSONAL',
  'KB',
  'LOCAL REPOSITORY',
  'LOCAL_FS',
  'MARIADB',
  'MINIO',
  'NEXTCLOUD',
  'POSTGRESQL',
  'REDSHIFT',
  'RSS',
  'S3',
  'SNOWFLAKE',
  'WEB',
]);

/**
 * Sources whose stored link names only the item and containers every reader of it can read; the names and the
 * proof of each mirror `ITEM_ONLY_LINKS` in backend/python/app/models/entities.py. Every other source (and an
 * unknown one) is answered with the record's own page.
 */
export const ITEM_ONLY_LINKS: ReadonlySet<string> = new Set([
  'BOX',
  'CONFLUENCE',
  'CONFLUENCE DATA CENTER',
  'CONFLUENCE DATA CENTER PERSONAL',
  'DRIVE',
  'DRIVE WORKSPACE',
  'DRUPAL WIKI',
  'GMAIL',
  'GMAIL WORKSPACE',
  'JIRA',
  'JIRA CLOUD PERSONAL',
  'JIRA DATA CENTER',
  'JIRA DATA CENTER PERSONAL',
  'LINEAR',
  'NOTION',
  'NOTION PERSONAL',
  'OUTLOOK',
  'OUTLOOK PERSONAL',
  'SALESFORCE',
  'SERVICENOW',
  'SLACK',
  'SLACK WORKSPACE',
  'ZAMMAD',
  'ZENDESK',
  'ZOOM',
]);

/**
 * Whether a stored copy of a record keeps its stored link. The service decides a live record's link by its app, with
 * the name it holds as a check; a stored copy carries no app. The one name a write can have put over another is the
 * knowledge base's (a parser's default for a missing or unknown name), so a copy naming it gives the record's own page.
 */
export const keepsSourceLink = (connector: unknown): boolean =>
  typeof connector === 'string' &&
  connector !== 'KB' &&
  (SOURCE_PATH_AS_STORED.has(connector) || ITEM_ONLY_LINKS.has(connector));

/**
 * The link fields a stored copy of a record is answered with unless its source keeps its link: its own page. A file a
 * tool read straight from its connector (a `live:` id) was never saved, so it has no page: it keeps what it was given.
 */
export function ownPageLink(
  recordId: unknown,
  connector: unknown,
): { webUrl: string; hideWeburl: true } | null {
  if (keepsSourceLink(connector)) return null;
  if (
    typeof recordId !== 'string' ||
    recordId === '' ||
    recordId.startsWith(LIVE_RECORD_ID_PREFIX)
  )
    return null;
  return { webUrl: `/record/${recordId}`, hideWeburl: true };
}

function savedRecord(record: unknown): unknown {
  const kept = apiRecord(record);
  if (kept === null || typeof kept !== 'object' || Array.isArray(kept))
    return kept;
  const out: Record<string, unknown> = { ...(kept as Record<string, unknown>) };
  const link = ownPageLink(out._key ?? out.id, out.connectorName);
  if (link && 'webUrl' in out) Object.assign(out, link);
  for (const key of [...SAVED_PARENT_FIELDS, ...SOURCE_PATH_FIELDS]) {
    if (key in out) out[key] = null;
  }
  // The saver's trail and the other provenance are worked out per reader; a stored copy never carries them.
  for (const key of [...PROVENANCE_FIELDS, ...SHOWN_WHEN_READ_FIELDS])
    Reflect.deleteProperty(out, key);
  const file = out.fileRecord;
  if (file !== null && typeof file === 'object' && !Array.isArray(file)) {
    const ownFile: Record<string, unknown> = {
      ...(file as Record<string, unknown>),
    };
    for (const key of SOURCE_PATH_FIELDS) {
      if (key in ownFile) ownFile[key] = null;
    }
    if (link && typeof ownFile.webUrl === 'string' && ownFile.webUrl !== '')
      ownFile.webUrl = link.webUrl;
    out.fileRecord = ownFile;
  }
  return out;
}

/**
 * A saved search's `records` (a map or object of record id to the record as a
 * JSON string, or to the record itself) without the internal fields, and
 * without the parents and source path of each record.
 */
export function apiStoredRecords(records: unknown): unknown {
  if (records === null || typeof records !== 'object') return records;
  const entries: Array<[string, unknown]> =
    records instanceof Map
      ? Array.from(records as Map<string, unknown>)
      : Object.entries(records as Record<string, unknown>);
  return Object.fromEntries(
    entries.map(([key, value]) => {
      if (typeof value !== 'string') return [key, savedRecord(value)];
      try {
        return [key, JSON.stringify(savedRecord(JSON.parse(value)))];
      } catch {
        return [key, value];
      }
    }),
  );
}
