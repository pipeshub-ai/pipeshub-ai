export const storageEtcdPaths = '/services/storage';
export const endpoint = '/services/endpoints';
export const maxFileSizeForPipesHubService = 0 * 1024 * 1024;

// The longest any signed storage link works, download or upload, on every storage
// kind. There is no setting to raise it. A link that must live longer (in a mail,
// say) is an address of the app that checks access at the click.
export const MAX_SIGNED_URL_TTL_SECONDS = 60 * 60;
// The longest `expirationTimeInSeconds` a download request is still accepted with
// (7 days). Anything over the maximum above is cut to it rather than refused.
export const MAX_REQUESTED_SIGNED_URL_TTL_SECONDS = 7 * 24 * 60 * 60;

// Shown to the person uploading when the file could not be written to storage.
export const STORAGE_WRITE_FAILED_MESSAGE =
  "We couldn't save this file right now. Please try again in a moment; if it keeps failing, ask your admin to check the storage settings.";

// Azure takes a direct upload only with its blob type header; without it the storage settings are not at fault.
export const AZURE_DIRECT_UPLOAD_HEADER_MESSAGE =
  'Azure Blob Storage refused this upload because a header it requires for direct uploads was not sent. Your storage settings are not the cause: ask your admin to update PipesHub to a version that sends it.';

// The most one in-place write of a document's bytes (PUT /internal/:documentId/buffer) takes.
export const BUFFER_WRITE_MAX_BYTES = 100 * 1024 * 1024;

// Shared-content handover after a connector delete (relocate + list routes).
export const RELOCATE_MAX_MOVES = 100;
export const CONNECTOR_VRID_PAGE_DEFAULT = 500;
export const CONNECTOR_VRID_PAGE_MAX = 1000;
// A connector's documents with their tags (the push orphan sweep reads these).
export const CONNECTOR_DOCUMENT_PAGE_DEFAULT = 200;
export const CONNECTOR_DOCUMENT_PAGE_MAX = 1000;
// Upper bound on one missing-documents lookup, so one request is one bounded $in query.
export const MAX_MISSING_DOCUMENT_IDS = 500;

// Artifact sets: one document per content revision, many files under its root.
export const ARTIFACT_URL_TTL_SECONDS = 15 * 60;
export const ARTIFACT_MAX_FILES_PER_CALL = 1000;
export const ARTIFACT_FILE_MAX_BYTES = 100 * 1024 * 1024;
// A retiring claim older than this is taken to be from a delete that died
// before it finished, and a later delete may claim the revision again.
export const ARTIFACT_RETIRING_STALE_MS = 15 * 60 * 1000;
// A delete renews its claim this often while it removes files, so the stale
// bound only releases the claim of a delete that died. Node replicas' clocks
// must agree to within the stale bound minus this interval (12 minutes): the
// claim is stamped by the deleting replica and judged by the writing one.
export const ARTIFACT_RETIRING_HEARTBEAT_MS = 3 * 60 * 1000;

// Paid-result cache: durable model outputs filed per (org, record) in the blob store.
export const PAID_RESULT_URL_TTL_SECONDS = 15 * 60;
export const PAID_RESULT_MAX_FILES_PER_CALL = 1000;
/** The most record ids one batch purge may name (a bounded body and a bounded number of folder deletes per request). */
export const PAID_RESULT_PURGE_BATCH_MAX = 100;
export const PAID_RESULT_LIST_PAGE = 1000;
export const PAID_RESULT_FILE_MAX_BYTES = 16 * 1024 * 1024;
