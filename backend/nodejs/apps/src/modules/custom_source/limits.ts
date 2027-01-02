/**
 * Limits and codes of the custom source push API, as `pipeshub-openapi.yaml`
 * publishes them in `x-ingest-limits` and `x-ingest-codes`. The Python service
 * holds the same in `connectors/sources/custom_source/contract.py`; a test in
 * each language compares its copy with the spec.
 *
 * The Node API counts the requests in flight and the reading places in each of
 * its own processes: with `NODEJS_WORKERS=n`, or n replicas, up to n times each
 * of those numbers run at once across the install.
 */
export const INGEST_LIMITS = {
  requestBytes: 8 * 1024 * 1024,
  urgentRequestBytes: 1024 * 1024,
  itemsPerRequest: 100,
  grantsPerRequest: 10_000,
  inlineBytes: 1024 * 1024,
  imgTagsPerText: 5_000,
  itemGrants: 1_000,
  inlineList: 1_000,
  changeEntries: 1_000,
  attributeBytes: 64 * 1024,
  factsBytes: 64 * 1024,
  peoplePerItem: 100,
  linksPerItem: 100,
  requestsInFlight: 4,
  requestsInFlightPerOrg: 8,
  requestsInFlightPerProcess: 16,
  uploadRequestsInFlight: 4,
  readingPlacesPerProcess: 32,
  readingPlacesPerOrg: 4,
  bodySeconds: 30,
  urgentBodySeconds: 5,
  serverSeconds: 38,
  gatewaySeconds: 45,
  clientSeconds: 60,
  unfinishedUploads: 10_000,
  unfinishedUploadBytesPerOrg: 50 * 1024 ** 3,
  uploadLinkSeconds: 900,
  uploadSeconds: 24 * 3600,
  uploadMaxSeconds: 72 * 3600,
  idChars: 1_200,
  idBytes: 2_400,
  titleChars: 1_024,
  urlChars: 2_048,
  fileNameChars: 255,
  containerLevels: 20,
  jsonLevels: 32,
  jsonContainers: 200_000,
  namesPerObject: 256,
  versionAheadMs: 5 * 60 * 1000,
  pageSize: 100,
} as const;

interface RequestCode {
  status: number;
  retryable: boolean;
}

/** Codes of a whole request that failed (`error.reasonCode`). */
export const INGEST_REQUEST_CODES = {
  invalid_request: { status: 400, retryable: false },
  not_authenticated: { status: 401, retryable: false },
  wrong_credential: { status: 403, retryable: false },
  not_offered: { status: 404, retryable: false },
  not_found: { status: 404, retryable: false },
  body_timeout: { status: 408, retryable: true },
  source_paused: { status: 409, retryable: false },
  source_deleting: { status: 409, retryable: false },
  session_open: { status: 409, retryable: true },
  session_closed: { status: 409, retryable: false },
  hold_changed: { status: 409, retryable: false },
  not_supported_yet: { status: 409, retryable: false },
  settings_changed: { status: 412, retryable: false },
  body_too_large: { status: 413, retryable: false },
  unsupported_media_type: { status: 415, retryable: false },
  if_match_required: { status: 428, retryable: false },
  too_many_requests: { status: 429, retryable: true },
  server_busy: { status: 503, retryable: true },
} as const satisfies Record<string, RequestCode>;

/** Codes of one entry (`results[].error.code`), by whether it may be sent again. */
const FINAL_ENTRY_CODES = [
  'invalid_entry',
  'duplicate_id',
  'version_out_of_range',
  'item_deleted',
  'stale_version',
  'stale_access_version',
  'version_conflict',
  'access_conflict',
  'base_version_mismatch',
  'kind_conflict',
  'has_children',
  'too_many_grants',
  'too_many_items',
  'groups_not_supported',
  'group_id_retired',
  'source_paused',
  'org_grants_not_supported',
  'access_required',
  'restore_incomplete',
  'nothing_to_remove',
  'attribute_invalid',
  'content_ref_invalid',
  'content_missing',
  'upload_not_found',
  'size_mismatch',
  'type_not_allowed',
  'file_too_large',
  'not_uploaded',
  'not_supported_yet',
  'text_too_large',
  'container_not_found',
  'parent_in_other_container',
  'parent_cycle',
  'too_deep',
] as const;

/** Waiting is enough for these. */
const RETRYABLE_ENTRY_CODES = [
  'not_processed',
  'access_applying',
  'entity_deleting',
  'too_many_uploads',
] as const;

export const INGEST_ENTRY_CODES: Readonly<
  Record<string, { retryable: boolean }>
> = Object.fromEntries(
  [
    { codes: FINAL_ENTRY_CODES, retryable: false },
    { codes: RETRYABLE_ENTRY_CODES, retryable: true },
  ].flatMap(({ codes, retryable }) =>
    codes.map((code): [string, { retryable: boolean }] => [
      code,
      { retryable },
    ]),
  ),
);

export const INGEST_WARNING_CODES = [
  'parent_not_defined',
  'group_not_defined',
  'email_pending',
  'not_in_sync',
] as const;

export type IngestRequestCode = keyof typeof INGEST_REQUEST_CODES;
export type IngestEntryCode =
  (typeof FINAL_ENTRY_CODES)[number] | (typeof RETRYABLE_ENTRY_CODES)[number];
