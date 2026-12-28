import type { FileHandle } from 'fs/promises';
import type { Readable } from 'stream';
import { StorageServiceInterface } from '../services/storage.service';
import type { ObjectStat } from '../utils/storage-fingerprint';
import {
  Document,
  FilePayload,
  ObjectPage,
  ConditionalCapabilities,
  ConditionalDeleteResult,
  SignObjectUrlOptions,
  SignedObjectUrl,
  StorageServiceResponse,
  UploadContent,
  UploadWriteLimits,
  UploadWriteOutcome,
} from '../types/storage.service.types';

/**
 * A class to wrap and delegate calls to a specific storage adapter implementing the StorageServiceInterface.
 *
 * This class acts as a centralized handler for file operations by leveraging a specified adapter.
 * It delegates calls to the adapter to execute storage service operations such as uploading, updating,
 * retrieving, and generating URLs for files.
 */
export class StorageServiceAdapter {
  private adapter: StorageServiceInterface;

  constructor(adapter: StorageServiceInterface) {
    this.adapter = adapter;
  }

  /**
   * Uploads a document to the storage service.
   * @param documentInPayload - The document details and content to upload.
   * @returns A promise resolving to the upload response.
   */
  uploadDocumentToStorageService(
    documentInPayload: FilePayload,
  ): Promise<StorageServiceResponse<string>> {
    return this.adapter.uploadDocumentToStorageService(documentInPayload);
  }

  /**
   * Updates the content of an existing document.
   * @param bufferDataInPayLoad - The new content for the document.
   * @param document - Metadata of the document to update.
   * @returns A promise resolving to the update response.
   */
  updateBuffer(
    bufferDataInPayLoad: Buffer,
    document: Document,
  ): Promise<StorageServiceResponse<string>> {
    return this.adapter.updateBuffer(bufferDataInPayLoad, document);
  }

  /**
   * Retrieves the buffer content of a document.
   * @param document - Metadata of the document to retrieve.
   * @param version - (Optional) The version of the document to retrieve.
   * @returns A promise resolving to the buffer content.
   */
  getBufferFromStorageService(
    document: Document,
    version?: number,
  ): Promise<StorageServiceResponse<Buffer>> {
    return this.adapter.getBufferFromStorageService(document, version);
  }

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
  ): Promise<StorageServiceResponse<string>> {
    return this.adapter.getSignedUrl(
      document,
      version,
      fileName,
      expirationTimeInSeconds,
    );
  }

  /**
   * Initializes a multipart upload session.
   * @param documentPath - The storage path for the document.
   * @param mimeType - The MIME type of the document.
   * @returns A promise resolving to the upload session ID.
   */
  getMultipartUploadId(
    documentPath: string,
    mimeType: string,
  ): Promise<StorageServiceResponse<{ uploadId: string }>> {
    return this.adapter.getMultipartUploadId
      ? this.adapter.getMultipartUploadId(documentPath, mimeType)
      : Promise.reject(new Error('Method not implemented'));
  }

  /**
   * Generates a presigned URL for uploading a part in a multipart session.
   * @param documentPath - The storage path for the document.
   * @param partNumber - The part number being uploaded.
   * @param uploadId - The multipart upload session ID.
   * @returns A promise resolving to the presigned URL.
   */
  generatePresignedUrlForPart(
    documentPath: string,
    partNumber: number,
    uploadId: string,
  ): Promise<StorageServiceResponse<{ url: string; partNumber: number }>> {
    return this.adapter.generatePresignedUrlForPart
      ? this.adapter.generatePresignedUrlForPart(
          documentPath,
          partNumber,
          uploadId,
        )
      : Promise.reject(new Error('Method not implemented'));
  }

  /**
   * Completes a multipart upload by combining all uploaded parts.
   * @param documentPath - The storage path for the document.
   * @param uploadId - The multipart upload session ID.
   * @param parts - List of parts with their ETags and part numbers.
   * @returns A promise resolving to the final document URL.
   */
  completeMultipartUpload(
    documentPath: string,
    uploadId: string,
    parts: Array<{ ETag: string; PartNumber: number }>,
  ): Promise<StorageServiceResponse<{ url: string }>> {
    return this.adapter.completeMultipartUpload
      ? this.adapter.completeMultipartUpload(documentPath, uploadId, parts)
      : Promise.reject(new Error('Method not implemented'));
  }

  /**
   * Generates a presigned URL for directly uploading a document.
   * @param documentPath - The storage path for the document.
   * @returns A promise resolving to the presigned URL.
   */
  generatePresignedUrlForDirectUpload(
    documentPath: string,
  ): Promise<StorageServiceResponse<{ url: string }>> {
    return this.adapter.generatePresignedUrlForDirectUpload
      ? this.adapter.generatePresignedUrlForDirectUpload(documentPath)
      : Promise.reject(new Error('Method not implemented'));
  }

  /**
   * Whether the document's current file is in storage.
   * @param document - Metadata of the document.
   * @returns A promise resolving to false only when storage confirms the file is absent.
   */
  objectExists(document: Document): Promise<boolean> {
    return this.adapter.objectExists
      ? this.adapter.objectExists(document)
      : Promise.reject(new Error('Method not implemented'));
  }

  /**
   * Size and ETag of the document's current file as the store reports them now.
   * @param document - Metadata of the document.
   * @returns A promise resolving to null only when storage confirms the file is absent.
   */
  statObject(document: Document): Promise<ObjectStat | null> {
    return this.adapter.statObject
      ? this.adapter.statObject(document)
      : Promise.reject(new Error('Method not implemented'));
  }

  /**
   * Whether a file is stored at this path.
   * @param documentPath - The storage path to check.
   * @returns A promise resolving to false only when storage confirms the path is empty.
   */
  objectExistsAtPath(documentPath: string): Promise<boolean> {
    return this.adapter.objectExistsAtPath
      ? this.adapter.objectExistsAtPath(documentPath)
      : Promise.reject(new Error('Method not implemented'));
  }

  /**
   * Removes the document's current file from storage.
   * @param document - Metadata of the document.
   */
  deleteObject(document: Document): Promise<void> {
    return this.adapter.deleteObject
      ? this.adapter.deleteObject(document)
      : Promise.reject(new Error('Method not implemented'));
  }

  deleteTree(storagePath: string): Promise<StorageServiceResponse<void>> {
    return this.adapter.deleteTree
      ? this.adapter.deleteTree(storagePath)
      : Promise.reject(new Error('deleteTree not implemented for this storage provider'));
  }

  copyObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    return this.adapter.copyObject
      ? this.adapter.copyObject(sourcePath, destinationPath)
      : Promise.reject(new Error('copyObject not implemented for this storage provider'));
  }

  copyTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    return this.adapter.copyTree
      ? this.adapter.copyTree(sourcePrefix, destinationPrefix)
      : Promise.reject(new Error('copyTree not implemented for this storage provider'));
  }

  renameTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    return this.adapter.renameTree
      ? this.adapter.renameTree(sourcePrefix, destinationPrefix)
      : Promise.reject(new Error('renameTree not implemented for this storage provider'));
  }

  renameObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    return this.adapter.renameObject
      ? this.adapter.renameObject(sourcePath, destinationPath)
      : Promise.reject(new Error('renameObject not implemented for this storage provider'));
  }

  locateDocuments(
    prefix: string,
    documentIds: string[],
  ): Promise<Map<string, string>> {
    return this.adapter.locateDocuments
      ? this.adapter.locateDocuments(prefix, documentIds)
      : Promise.reject(
          new Error(
            'locateDocuments not implemented for this storage provider',
          ),
        );
  }

  getObjectUrl(storageKey: string): string {
    if (!this.adapter.getObjectUrl) {
      throw new Error('getObjectUrl not implemented for this storage provider');
    }
    return this.adapter.getObjectUrl(storageKey);
  }

  signObjectUrl(
    storageKey: string,
    options: SignObjectUrlOptions,
  ): Promise<SignedObjectUrl> {
    return this.adapter.signObjectUrl
      ? this.adapter.signObjectUrl(storageKey, options)
      : Promise.reject(
          new Error('signObjectUrl not implemented for this storage provider'),
        );
  }

  writeObject(storageKey: string, data: Buffer): Promise<void> {
    return this.adapter.writeObject
      ? this.adapter.writeObject(storageKey, data)
      : Promise.reject(
          new Error('writeObject not implemented for this storage provider'),
        );
  }

  writeObjectIfAbsent(storageKey: string, data: Buffer): Promise<boolean> {
    return this.adapter.writeObjectIfAbsent
      ? this.adapter.writeObjectIfAbsent(storageKey, data)
      : Promise.reject(
          new Error(
            'writeObjectIfAbsent not implemented for this storage provider',
          ),
        );
  }

  listObjects(
    prefix: string,
    options: { after?: string; limit: number },
  ): Promise<ObjectPage> {
    return this.adapter.listObjects
      ? this.adapter.listObjects(prefix, options)
      : Promise.reject(
          new Error('listObjects not implemented for this storage provider'),
        );
  }

  deleteObjects(storageKeys: string[]): Promise<void> {
    return this.adapter.deleteObjects
      ? this.adapter.deleteObjects(storageKeys)
      : Promise.reject(
          new Error('deleteObjects not implemented for this storage provider'),
        );
  }

  deleteObjectsIfMatch(
    items: { key: string; etag: string }[],
  ): Promise<ConditionalDeleteResult> {
    return this.adapter.deleteObjectsIfMatch
      ? this.adapter.deleteObjectsIfMatch(items)
      : Promise.reject(
          new Error(
            'deleteObjectsIfMatch not implemented for this storage provider',
          ),
        );
  }

  /** What the store honours. A provider without the method honours nothing conditional. */
  conditionalCapabilities(): Promise<ConditionalCapabilities> {
    return this.adapter.conditionalCapabilities
      ? this.adapter.conditionalCapabilities()
      : Promise.resolve({ conditionalDelete: false, bump: false });
  }

  writeObjectIfMatch(
    storageKey: string,
    data: Buffer,
    etag: string,
  ): Promise<'written' | 'gone' | 'changed'> {
    return this.adapter.writeObjectIfMatch
      ? this.adapter.writeObjectIfMatch(storageKey, data, etag)
      : Promise.reject(
          new Error(
            'writeObjectIfMatch not implemented for this storage provider',
          ),
        );
  }

  openObject(
    storageKey: string,
  ): Promise<{ handle: FileHandle; size: number } | null> {
    return this.adapter.openObject
      ? this.adapter.openObject(storageKey)
      : Promise.reject(
          new Error('openObject not implemented for this storage provider'),
        );
  }

  /** Whether this storage can check, keep and remove what a client sent. */
  canKeepUploads(): boolean {
    return (
      typeof this.adapter.statUpload === 'function' &&
      typeof this.adapter.inspectUpload === 'function' &&
      typeof this.adapter.promoteUpload === 'function' &&
      typeof this.adapter.removeUpload === 'function'
    );
  }

  /** Whether `removeUpload` can remove anything from this storage. */
  canRemoveUploads(): boolean {
    return (
      typeof this.adapter.removeUpload === 'function' ||
      typeof this.adapter.deleteObjects === 'function'
    );
  }

  statUpload(storageKey: string): Promise<number | null> {
    return this.adapter.statUpload
      ? this.adapter.statUpload(storageKey)
      : Promise.reject(
          new Error('statUpload not implemented for this storage provider'),
        );
  }

  inspectUpload(
    storageKey: string,
    headBytes: number,
    maxBytes: number,
  ): Promise<UploadContent | null> {
    return this.adapter.inspectUpload
      ? this.adapter.inspectUpload(storageKey, headBytes, maxBytes)
      : Promise.reject(
          new Error('inspectUpload not implemented for this storage provider'),
        );
  }

  promoteUpload(
    sourceKey: string,
    destinationKey: string,
    contentType: string,
  ): Promise<string | null> {
    return this.adapter.promoteUpload
      ? this.adapter.promoteUpload(sourceKey, destinationKey, contentType)
      : Promise.reject(
          new Error('promoteUpload not implemented for this storage provider'),
        );
  }

  writeUpload(
    storageKey: string,
    source: Readable,
    limits: UploadWriteLimits,
  ): Promise<UploadWriteOutcome> {
    return this.adapter.writeUpload
      ? this.adapter.writeUpload(storageKey, source, limits)
      : Promise.reject(
          new Error('writeUpload not implemented for this storage provider'),
        );
  }

  removeUpload(storageKey: string): Promise<void> {
    if (this.adapter.removeUpload) return this.adapter.removeUpload(storageKey);
    return this.adapter.deleteObjects
      ? this.adapter.deleteObjects([storageKey])
      : Promise.reject(
          new Error('removeUpload not implemented for this storage provider'),
        );
  }
}
