/**
 * Enum representing different storage vendors.
 */
export enum StorageVendor {
  S3 = 's3',
  AzureBlob = 'azureBlob',
  Gcs = 'gcs',
  Local = 'local',
}

/**
 * Generalized response structure for storage service operations.
 *
 * @template T - The type of data included in the response.
 */
export interface StorageServiceResponse<T> {
  /**
   * The HTTP status code of the operation.
   */
  statusCode: number;

  /**
   * The data resulting from the operation, if successful.
   */
  data?: T;

  /**
   * A message providing additional details about the operation result,
   * typically used for errors or informational purposes.
   */
  msg?: string;
}

/**
 * Represents metadata about a document managed in the storage service.
 */
export interface Document {
  /**
   * The row id. Absent on a document that has not been created yet.
   */
  _id: string;

  /**
   * Row revision, as stored.
   */
  __v?: number;

  /**
   * The name of the document.
   */
  documentName: string;

  /**
   * An alternative name for the document.
   */
  alternateDocumentName?: string;

  /**
   * The path where the document is stored.
   */
  documentPath?: string;

  /**
   * Indicates whether the document is versioned.
   */
  isVersionedFile: boolean;

  /**
   * Organization Id
   */
  orgId: string;
  /**
   * Mutation count
   */
  mutationCount?: number;
  /**
   * Client-supplied key that makes a create safe to retry; see utils/idempotency.ts.
   */
  idempotencyKey?: string;
  /**
   * Digest of the request the key was first used for.
   */
  idempotencyFingerprint?: string;
  /**
   * Set once a newer stored write replaced this document; in-place buffer writes are refused.
   */
  retiredAt?: number | null;
  /**
   * The keyed upload attempt that owns this unfinished document, and until when.
   */
  uploadLeaseToken?: string;
  uploadLeaseExpiresAt?: number;
  /**
   * A signed URL was issued for this new document's first file, which may not have arrived.
   */
  awaitingDirectUpload?: boolean;
  /**
   * Access permissions for the document.
   */
  permissions?: DocumentPermission;

  /**
   * The ID of the user who created or initiated the document.
   */
  initiatorUserId: string | null;

  /**
   * The size of the document in bytes.
   */
  sizeInBytes?: number;

  /**
   * MIME type of the document (e.g., `application/pdf`).
   */
  mimeType?: string;

  /**
   * The file extension of the document (e.g., `.pdf`, `.docx`).
   */
  extension: string;

  /**
   * Historical versions of the document.
   */
  versionHistory?: DocumentVersion[];

  /**
   * Custom metadata associated with the document.
   */
  customMetadata?: CustomMetadata[];

  /**
   * Number of times the document has been modified.
   */
  currentVersion: number;

  /**
   * Tags associated with the document for categorization.
   */
  tags?: string[];

  /**
   * Timestamp of when the document was created (in milliseconds since epoch).
   */
  createdAt?: number;

  /**
   * Timestamp of the last update to the document (in milliseconds since epoch).
   */
  updatedAt?: number;

  /**
   * ID of the user who deleted the document.
   */
  deletedByUserId?: string;

  /**
   * Indicates whether the document is deleted.
   */
  isDeleted: boolean;

  /**
   * Information about the document stored in Amazon S3.
   */
  s3?: StorageInfo;

  /**
   * Information about the document stored in Azure Blob Storage.
   */
  azureBlob?: StorageInfo;

  /**
   * Information about the document stored in Google Cloud Storage.
   */
  gcs?: StorageInfo;

  /**
   * Information about the document stored in Local Storage.
   */
  local?: StorageInfo;

  /**
   * Storage vendor
   */
  storageVendor: StorageVendor;

  /**
   * Set on a document that stands for one content revision of a virtual
   * record: a directory of files under `root`, not a single stored file.
   */
  artifactSet?: ArtifactSet;
}

/**
 * The write state kept beside a document: a counter that only grows and the writers that may be mid-write
 * (`t` a random token, `until` the server time in ms its claim lapses). Stored, never part of `Document`:
 * no read returns it, so it is read only by a method that asks for it by name.
 */
export interface FingerprintState {
  writeSeq: number;
  writers: { t: string; until: number }[];
}

export interface ArtifactSet {
  virtualRecordId: string;
  /**
   * The set's key, unique per virtual record: the revision for the revision's one shared set, or
   * `{rev}-{writeId}` for a stored write's own set. A rev is hex only, so a write's key never equals a
   * revision: code that looks a set up by revision alone never finds a write's set.
   */
  rev: string;
  /** A stored write's own set only: the content revision it holds (`rev` is then its key). */
  contentRev?: string;
  /** A stored write's own set only: the write it is of, so none can overwrite another's files. */
  writeId?: string;
  /** Storage key prefix holding the revision's files. */
  root: string;
  /** Epoch ms a delete claimed the revision; absent while it is writable. */
  retiringAt?: number;
}

/**
 * A URL a caller can use without storage credentials, and the headers it must
 * send with it (Azure refuses a PUT that does not name the blob type).
 */
export interface SignedObjectUrl {
  url: string;
  headers: Record<string, string>;
}

export interface SignObjectUrlOptions {
  method: 'GET' | 'PUT';
  contentType?: string;
  expiresInSeconds: number;
  /**
   * A PUT that must not replace an object already there (`If-None-Match: *`):
   * the uploader sends the header returned with the URL, and a lost race
   * answers 412 or 409 and keeps the first writer's object.
   */
  ifAbsent?: boolean;
  /**
   * A PUT that may replace only the object whose ETag is this (`If-Match`), signed into the URL like `ifAbsent`.
   * A missing key answers 404 or 412 (the store decides), a changed one 412, a concurrent write 409.
   */
  ifMatch?: string;
  /** A PUT of exactly this many bytes. Signed by S3; Azure cannot bind a length. */
  contentLength?: number;
  /** A PUT of exactly these bytes, as hex. Signed by S3; Azure cannot bind a hash. */
  sha256?: string;
  /** A link a client sends a file with: it names the address clients use. */
  uploadLink?: boolean;
  /** An upload link the server sends to itself: it names the address storage uses, not the clients' one. */
  ownUse?: boolean;
}

/** What reading an object through once says of it. */
export interface UploadContent {
  size: number;
  sha256: string;
  head: Buffer;
}

export type UploadWriteOutcome =
  | 'stored'
  | 'too_large'
  | 'size_mismatch'
  | 'hash_mismatch'
  | 'no_space'
  | 'expired';

export interface UploadWriteLimits {
  size: number;
  sha256: string;
  /** Free bytes the disk must still have once the object is written. */
  minFreeBytes: number;
  /** Epoch milliseconds after which nothing is stored. */
  notAfter: number;
}

/** One object in a prefix listing. `key` is the full storage key. */
export interface ListedObject {
  key: string;
  size: number;
  lastModifiedMs: number;
  /** The object's version (ETag, unquoted), when the store lists one. */
  etag?: string;
}

/** What a conditional paid-result operation can rely on, decided by the store itself (never assumed). */
export interface ConditionalCapabilities {
  /** Delete by `(key, etag)` that the store refuses when the object changed. */
  conditionalDelete: boolean;
  /** A PUT conditional on the current ETag, which changes the ETag when the bytes change. */
  bump: boolean;
  /** The probe was denied (a 403 on its prefix): kept for a while as "not supported", then asked again. Internal. */
  denied?: boolean;
}

/** The result of a conditional delete: keys left in place because the object changed since it was listed. */
export interface ConditionalDeleteResult {
  changed: string[];
}

/** One page of a prefix listing; `next` is an opaque cursor, absent on the last page. */
export interface ObjectPage {
  objects: ListedObject[];
  next?: string;
}

/**
 * Defines permissions for document access.
 */
export type DocumentPermission =
  | 'owner'
  | 'editor'
  | 'commentator'
  | 'readonly';

/**
 * Represents a historical version of a document.
 */
export interface DocumentVersion {
  version?: number;
  userAssignedVersionLabel?: string;
  s3?: StorageInfo;
  azureBlob?: StorageInfo;
  gcs?: StorageInfo;
  local?: StorageInfo;
  note?: string;
  extension?: string;
  currentVersion?: number;
  createdAt?: number;
  mutationCount?: number;
  initiatedByUserId?: string;
  size?: number;
  /** Set when the version limit removed this version's file; the entry stays so numbering does not change. */
  prunedAt?: number;
}

/**
 * Represents custom metadata key-value pairs.
 */
export interface CustomMetadata {
  key: string;
  value: unknown;
}

/**
 * Information about the storage location of a document.
 */
export interface StorageInfo {
  url: string;
  localPath?: string;
}

/**
 * Payload representing a file to be handled by the storage service.
 */
export interface FilePayload {
  /**
   * The path where the document will be stored in the storage service.
   */
  documentPath: string;

  /**
   * The file data to be stored, represented as a Buffer.
   */
  buffer: Buffer;

  /**
   * The MIME type of the file, e.g., 'application/pdf' or 'image/jpeg'.
   */
  mimeType: string;

  /**
   * Indicates whether the document is versioned.
   */
  isVersioned: boolean;
}
