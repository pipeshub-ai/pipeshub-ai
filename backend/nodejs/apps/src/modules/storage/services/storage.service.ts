import type { Readable } from 'stream';
import type {
  UploadContent,
  UploadWriteLimits,
  UploadWriteOutcome,
} from '../types/storage.service.types';
import type { FileHandle } from 'fs/promises';
import type { ObjectStat } from '../utils/storage-fingerprint';
import {
  Document,
  FilePayload,
  SignObjectUrlOptions,
  SignedObjectUrl,
  ObjectPage,
  ConditionalCapabilities,
  ConditionalDeleteResult,
  StorageServiceResponse,
} from '../types/storage.service.types';

/**
 * Interface for a storage service to handle file operations in different storage systems.
 */
export interface StorageServiceInterface {
  /**
   * Uploads a document to the storage service.
   * @param documentInPayload - The document details and content to upload.
   * @returns A promise resolving to the upload response.
   */
  uploadDocumentToStorageService(
    documentInPayload: FilePayload,
  ): Promise<StorageServiceResponse<string>>;

  /**
   * Updates the content of an existing document.
   * @param bufferDataInPayLoad - The new content for the document.
   * @param document - Metadata of the document to update.
   * @returns A promise resolving to the update response.
   */
  updateBuffer(
    bufferDataInPayLoad: Buffer,
    document: Document,
  ): Promise<StorageServiceResponse<string>>;

  /**
   * Retrieves the buffer content of a document.
   * @param document - Metadata of the document to retrieve.
   * @param version - (Optional) The version of the document to retrieve.
   * @returns A promise resolving to the buffer content.
   */
  getBufferFromStorageService(
    document: Document,
    version?: number,
  ): Promise<StorageServiceResponse<Buffer>>;

  /**
   * Generates a signed URL for accessing or downloading a document.
   * @param document - Metadata of the document.
   * @param version - (Optional) The version of the document.
   * @param fileName - (Optional) The filename for download.
   * @param expirationTimeInSeconds - (Optional) Expiration time for the URL.
   * @returns A promise resolving to the signed URL.
   */
  getSignedUrl(
    document: Document,
    version?: number,
    fileName?: string,
    expirationTimeInSeconds?: number,
  ): Promise<StorageServiceResponse<string>>;

  /**
   * Initializes a multipart upload session.
   * @param documentPath - The storage path for the document.
   * @param mimeType - The MIME type of the document.
   * @returns A promise resolving to the upload session ID.
   */
  getMultipartUploadId?(
    documentPath: string,
    mimeType: string,
  ): Promise<StorageServiceResponse<{ uploadId: string }>>;

  /**
   * Generates a presigned URL for uploading a part in a multipart session.
   * @param documentPath - The storage path for the document.
   * @param partNumber - The part number being uploaded.
   * @param uploadId - The multipart upload session ID.
   * @returns A promise resolving to the presigned URL.
   */
  generatePresignedUrlForPart?(
    documentPath: string,
    partNumber: number,
    uploadId: string,
  ): Promise<StorageServiceResponse<{ url: string; partNumber: number }>>;

  /**
   * Completes a multipart upload by combining all uploaded parts.
   * @param documentPath - The storage path for the document.
   * @param uploadId - The multipart upload session ID.
   * @param parts - List of parts with their ETags and part numbers.
   * @returns A promise resolving to the final document URL.
   */
  completeMultipartUpload?(
    documentPath: string,
    uploadId: string,
    parts: Array<{ ETag: string; PartNumber: number }>,
  ): Promise<StorageServiceResponse<{ url: string }>>;

  /**
   * Generates a presigned URL for directly uploading a document.
   * @param documentPath - The storage path for the document.
   * @returns A promise resolving to the presigned URL.
   */
  generatePresignedUrlForDirectUpload?(
    documentPath: string,
  ): Promise<StorageServiceResponse<{ url: string }>>;

  /**
   * Whether the document's current file is in storage. Resolves false only
   * when storage confirms the file is absent; any other failure rejects.
   */
  objectExists?(document: Document): Promise<boolean>;

  /**
   * Size and ETag of the document's current file as the store reports them now (HEAD on S3 and Azure, stat on local disk): the
   * ETag has no quotes. Null when storage confirms the file is absent or the document has no location for this store; any other
   * failure rejects. An S3 URL the provider cannot parse rejects with `StorageUrlParseError`.
   */
  statObject?(document: Document): Promise<ObjectStat | null>;

  /**
   * Whether a file is stored at this path. Resolves false only when storage
   * confirms the path is empty; any other failure rejects.
   */
  objectExistsAtPath?(documentPath: string): Promise<boolean>;

  /**
   * Removes the document's current file from storage; resolves when it is gone,
   * whether or not it was there to begin with.
   */
  deleteObject?(document: Document): Promise<void>;

  /**
   * Deletes a blob or folder (including all contents) at the given storage path.
   * For cloud providers this performs a prefix-based delete of all objects
   * under the path. For local storage the entire directory tree is removed.
   * @param storagePath - The root path / key prefix to remove.
   */
  deleteTree?(storagePath: string): Promise<StorageServiceResponse<void>>;

  /**
   * Copies a blob from sourcePath to destinationPath.
   * @param sourcePath - The source path / key.
   * @param destinationPath - The destination path / key.
   * @returns A promise resolving to the destination URL.
   */
  copyObject?(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>>;

  /**
   * Recursively copies all objects under sourcePrefix to destinationPrefix.
   * An empty source prefix (zero objects) is a no-op success, not an error.
   * @param sourcePrefix - The source path / key prefix.
   * @param destinationPrefix - The destination path / key prefix.
   */
  copyTree?(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>>;

  /**
   * Renames/moves a whole directory tree (prefix) from sourcePrefix to destinationPrefix.
   * Where the underlying provider has a native atomic rename (e.g., local filesystem),
   * implementations should use it. Otherwise, fall back to recursive copy+delete.
   * @param sourcePrefix - The source path / key prefix.
   * @param destinationPrefix - The destination path / key prefix.
   */
  renameTree?(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>>;

  /**
   * Moves a blob from sourcePath to destinationPath. Where the underlying
   * provider has no native move (S3, Azure Blob -- both immutable, object-
   * store APIs with no rename primitive), implementations may fall back to
   * copy+delete; local storage can implement this as a single atomic
   * filesystem rename instead of a copy followed by a separate delete.
   * @param sourcePath - The source path / key.
   * @param destinationPath - The destination path / key.
   * @returns A promise resolving to the destination URL.
   */
  renameObject?(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>>;

  /**
   * Builds the canonical stored URL for a given storage key/path, using the
   * exact same encoding the upload path uses. Used by move-tree to rewrite a
   * relocated document's stored URL fields (`s3.url` / `azureBlob.url` /
   * `local.localPath`) so downloads resolve to the new location -- reads
   * never consult `documentPath`, only these fields.
   * @param storageKey - The storage key / relative path of the object.
   */
  getObjectUrl?(storageKey: string): string;

  /**
   * Local storage only: where each document's folder now sits under a prefix,
   * as documentId -> documentPath. Lets a tree move record what the disk
   * actually holds instead of what it expected to move.
   */
  locateDocuments?(
    prefix: string,
    documentIds: string[],
  ): Promise<Map<string, string>>;

  /**
   * Signs a URL for reading or writing one object by its storage key. Only the
   * remote vendors implement it; local storage is served through the API.
   */
  signObjectUrl?(
    storageKey: string,
    options: SignObjectUrlOptions,
  ): Promise<SignedObjectUrl>;

  /**
   * Writes bytes at a storage key, replacing any file already there. Local only.
   */
  writeObject?(storageKey: string, data: Buffer): Promise<void>;

  /**
   * Writes bytes at a storage key only when nothing is stored there. Resolves
   * false, and leaves the stored object alone, when the key is taken. Local only.
   */
  writeObjectIfAbsent?(storageKey: string, data: Buffer): Promise<boolean>;

  /**
   * One page of the objects under a key prefix, in key order. `after` is the
   * cursor a previous page returned. An empty or missing prefix is an empty page.
   */
  listObjects?(
    prefix: string,
    options: { after?: string; limit: number },
  ): Promise<ObjectPage>;

  /**
   * Removes objects by key, at most 1000 per call. A key that is already gone
   * is not an error; any other failure rejects.
   */
  deleteObjects?(storageKeys: string[]): Promise<void>;

  /**
   * Removes each object only if its ETag is still the listed one. An object that changed stays and is returned in
   * `changed`; one already gone is a success. Present only when the store honours the condition.
   */
  deleteObjectsIfMatch?(
    items: { key: string; etag: string }[],
  ): Promise<ConditionalDeleteResult>;

  /** What the store honours, probed once (S3-compatibles) or known (Azure, local). Absent: nothing conditional. */
  conditionalCapabilities?(): Promise<ConditionalCapabilities>;

  /**
   * Local storage's stand-in for a signed conditional PUT: replaces the object only if its ETag is `etag`.
   * `gone` when there is no object, `changed` when its ETag differs.
   */
  writeObjectIfMatch?(
    storageKey: string,
    data: Buffer,
    etag: string,
  ): Promise<'written' | 'gone' | 'changed'>;

  /**
   * Opens a storage key for reading, checked to be a regular file inside the
   * mount; null when it does not exist. The caller closes the handle. Local only.
   */
  openObject?(
    storageKey: string,
  ): Promise<{ handle: FileHandle; size: number } | null>;

  /** The size of an uploaded object; null when there is none. */
  statUpload?(storageKey: string): Promise<number | null>;
  /** Reads the object through: its size, hash and first bytes; null when there is none. */
  inspectUpload?(
    storageKey: string,
    headBytes: number,
    maxBytes: number,
  ): Promise<UploadContent | null>;
  /**
   * Copies an uploaded object to a new key, with the given content type and nothing else the uploader set.
   * Returns the URL a document row saves, or null when the source holds no bytes that were sent to it.
   */
  promoteUpload?(
    sourceKey: string,
    destinationKey: string,
    contentType: string,
  ): Promise<string | null>;
  /** Local storage only: streams an upload into one key, never holding the file in memory. */
  writeUpload?(
    storageKey: string,
    source: Readable,
    limits: UploadWriteLimits,
  ): Promise<UploadWriteOutcome>;
  /** Removes one uploaded object, and whatever would keep it or a part of it stored. */
  removeUpload?(storageKey: string): Promise<void>;
}
