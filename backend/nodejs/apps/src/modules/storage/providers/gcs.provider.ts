import type {
  Bucket,
  File,
  FileMetadata,
  Storage,
} from '@google-cloud/storage';
import { Readable } from 'stream';
import axios from 'axios';
import { injectable } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import {
  StorageError,
  StorageConfigurationError,
  StorageUploadError,
  StorageDownloadError,
  StorageNotFoundError,
  StorageValidationError,
  StorageUrlParseError,
  MultipartUploadError,
  PresignedUrlError,
} from '../../../libs/errors/storage.errors';
import { GcsStorageConfig } from '../config/storage.config';
import { StorageServiceInterface } from '../services/storage.service';
import {
  FilePayload,
  StorageServiceResponse,
  Document,
  ObjectPage,
  ConditionalCapabilities,
  ConditionalDeleteResult,
  SignObjectUrlOptions,
  SignedObjectUrl,
} from '../types/storage.service.types';
import {
  PAID_RESULT_CALL_DEADLINE_MS,
  withDeadline,
} from '../utils/call-deadline';
import { MAX_SIGNED_URL_TTL_SECONDS } from '../constants/constants';
import {
  gcsClient,
  GCS_APPLICATION_DEFAULT,
  gcsFailure,
  gcsStatusOf,
  isNoSuchObject,
  readGcsObject,
  writeGcsObject,
} from '../utils/gcs-client.util';
import { normalizeEtag, type ObjectStat } from '../utils/storage-fingerprint';
import { encodeRFC5987 } from '../utils/utils';

export const GCS_HOST = 'storage.googleapis.com';

/** With the server's identity Google signs the link itself, and only guarantees the key it used for 12 hours. */
const ADC_LINK_MAX_MS = 12 * 60 * 60 * 1000;

/**
 * Files up to this size go in one request, which shows no progress while it is sent: 1 MiB needs 23 KiB/s to make the
 * allowed 46 s. Larger ones use a resumable upload, watched as it goes.
 */
const RESUMABLE_ABOVE_BYTES = 1024 * 1024;
const DIRECT_UPLOAD_TTL_MS = 3600_000;
/** Requests in flight at once for a batch of deletes. */
const DELETE_CONCURRENCY = 16;
/** Never a live generation, so a write conditional on it is refused (412), whether or not the object exists. */
const NO_GENERATION = '1';

/**
 * The ETag a signed GET reports, when the metadata says what it is: the object's MD5 in hex. That holds only for
 * Google-managed keys and objects that are not composite (Google's "Hashes and ETags" and "Object metadata" pages);
 * null for the rest, whose ETag has to be asked for.
 */
const md5EtagOf = (metadata: FileMetadata): string | null =>
  metadata.md5Hash && !metadata.kmsKeyName
    ? Buffer.from(metadata.md5Hash, 'base64').toString('hex')
    : null;

/** The version a listing names: the ETag, and the generation that had it. Only this adapter reads it. */
const LISTED_VERSION = /^(.*):g=(\d+)$/;

const versionOf = (tag: string): { etag: string; generation?: string } => {
  const normalized = normalizeEtag(tag);
  const [, etag, generation] = LISTED_VERSION.exec(normalized) ?? [];
  return etag === undefined ? { etag: normalized } : { etag, generation };
};

/**
 * Google Cloud Storage. Objects are addressed by key; the stored URL is
 * `https://storage.googleapis.com/<bucket>/<encoded key>`.
 *
 * Conditional operations use the object's generation, which Google checks atomically. Callers hold ETags (what a signed
 * GET reports), so each one is turned into the generation that currently has that ETag. A listing's tag also names the
 * generation listed (`<etag>:g=<generation>`): the same bytes written again keep the ETag but not the generation.
 */
@injectable()
class GoogleCloudStorageAdapter implements StorageServiceInterface {
  private readonly bucketName: string;
  private readonly bucket: Bucket;
  private readonly maxLinkMs: number;
  /** How long one storage call may go unanswered, and a transfer may stand still (tests shorten it). */
  callDeadlineMs: number = PAID_RESULT_CALL_DEADLINE_MS;
  private readonly logger = Logger.getInstance({
    service: 'GoogleCloudStorageAdapter',
  });

  constructor(credentials: Partial<GcsStorageConfig>, client?: Storage) {
    const { bucketName, authMethod, serviceAccountKey } = credentials;
    if (!bucketName || !authMethod) {
      throw new StorageConfigurationError(
        'Missing required Google Cloud Storage configuration',
        {
          missingFields: {
            bucketName: !bucketName,
            authMethod: !authMethod,
          },
        },
      );
    }
    try {
      this.bucketName = bucketName;
      this.maxLinkMs =
        authMethod === GCS_APPLICATION_DEFAULT
          ? ADC_LINK_MAX_MS
          : MAX_SIGNED_URL_TTL_SECONDS * 1000 - 1000;
      this.bucket = (
        client ?? gcsClient({ authMethod, serviceAccountKey })
      ).bucket(bucketName);
    } catch (error) {
      throw new StorageConfigurationError(
        'Failed to initialize Google Cloud Storage adapter',
        { ...gcsFailure(error) },
      );
    }
  }

  private async run<T>(
    failure: new (message: string, metadata?: object) => StorageError,
    message: string,
    work: () => Promise<T>,
  ): Promise<T> {
    try {
      return await work();
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new failure(message, { ...gcsFailure(error) });
    }
  }

  private bounded<T>(call: Promise<T>, label: string): Promise<T> {
    return withDeadline(
      call,
      this.callDeadlineMs,
      `Google Cloud Storage ${label}`,
    );
  }

  private remove(file: File): Promise<unknown> {
    return this.bounded(file.delete({ ignoreNotFound: true }), 'delete');
  }

  private copy(source: File, destination: string): Promise<unknown> {
    this.assertLinkable(destination);
    // Within one bucket and storage class Google copies in one request, whatever the size.
    return this.bounded(source.copy(this.bucket.file(destination)), 'copy');
  }

  /**
   * The ETag of the object `metadata` describes, as a signed GET reports it; '' when it could not be had for that
   * generation. An object under a customer-managed key (or a composite one) is asked with a one-byte signed read.
   */
  private async etagOf(key: string, metadata: FileMetadata): Promise<string> {
    const md5 = md5EtagOf(metadata);
    if (md5 !== null) return md5;
    const url = await this.sign(key, { action: 'read', lifetimeMs: 60_000 });
    // axios, so that the call is logged like every other (never its URL, which carries the signature).
    const response = await axios.get<Readable>(url, {
      // A range of an empty object cannot be satisfied.
      headers: Number(metadata.size) > 0 ? { Range: 'bytes=0-0' } : {},
      signal: AbortSignal.timeout(this.callDeadlineMs),
      responseType: 'stream',
      validateStatus: () => true,
    });
    // Only the headers are wanted.
    response.data.destroy();
    if (response.status < 200 || response.status >= 300) {
      throw new StorageDownloadError(
        'Failed to read the ETag of an object in Google Cloud Storage',
        { statusCode: response.status },
      );
    }
    const headers = response.headers as Record<string, string | undefined>;
    return headers['x-goog-generation'] === String(metadata.generation)
      ? normalizeEtag(headers.etag ?? '')
      : '';
  }

  /**
   * Refuses a key with a `.` or `..` segment. Google stores it as written, but URL parsing removes such segments, so a
   * signed link for it, and the URL saved from that link, would name another object.
   */
  private assertLinkable(key: string): void {
    if (key.split('/').some((segment) => segment === '.' || segment === '..')) {
      throw new StorageValidationError('Invalid document path');
    }
  }

  private async write(
    key: string,
    data: Buffer,
    contentType: string | undefined,
  ): Promise<string> {
    this.assertLinkable(key);
    await writeGcsObject(
      this.bucket.file(key),
      data,
      {
        contentType: contentType ?? 'application/octet-stream',
        resumable: data.length > RESUMABLE_ABOVE_BYTES,
      },
      this.callDeadlineMs,
    );
    return this.getObjectUrl(key);
  }

  async uploadDocumentToStorageService(
    documentInPayload: FilePayload,
  ): Promise<StorageServiceResponse<string>> {
    const payload: Partial<FilePayload> = documentInPayload;
    const { buffer, documentPath, mimeType } = payload;
    if (!buffer || !documentPath || !mimeType) {
      throw new StorageValidationError('Invalid file payload', {
        validation: {
          hasBuffer: !!buffer,
          hasPath: !!documentPath,
          hasMimeType: !!mimeType,
        },
      });
    }
    return this.run(
      StorageUploadError,
      'Failed to upload document to Google Cloud Storage',
      async () => ({
        statusCode: 200,
        data: await this.write(documentPath, buffer, mimeType),
      }),
    );
  }

  async updateBuffer(
    bufferDataInPayLoad: Buffer,
    document: Document,
  ): Promise<StorageServiceResponse<string>> {
    return this.run(
      StorageUploadError,
      'Failed to update document in Google Cloud Storage',
      async () => ({
        statusCode: 200,
        data: await this.write(
          this.keyFromUrl(this.urlOf(document)),
          bufferDataInPayLoad,
          document.mimeType,
        ),
      }),
    );
  }

  private urlOf(document: Document, version?: number): string {
    const url =
      version === undefined
        ? document.gcs?.url
        : document.versionHistory?.[version]?.gcs?.url;
    if (!url) {
      throw new StorageNotFoundError('Google Cloud Storage URL not found');
    }
    return url;
  }

  async objectExistsAtPath(documentPath: string): Promise<boolean> {
    return (await this.metadataOf(documentPath)) !== null;
  }

  private async metadataOf(key: string): Promise<FileMetadata | null> {
    return this.run(
      StorageDownloadError,
      'Failed to read an object in Google Cloud Storage',
      async () => {
        try {
          const [metadata] = await this.bounded(
            this.bucket.file(key).getMetadata(),
            'metadata read',
          );
          return metadata;
        } catch (error) {
          if (isNoSuchObject(error)) return null;
          throw error;
        }
      },
    );
  }

  async deleteObject(document: Document): Promise<void> {
    await this.run(
      StorageUploadError,
      'Failed to delete object from Google Cloud Storage',
      () =>
        this.remove(this.bucket.file(this.keyFromUrl(this.urlOf(document)))),
    );
  }

  async objectExists(document: Document): Promise<boolean> {
    return this.objectExistsAtPath(this.keyFromUrl(this.urlOf(document)));
  }

  async statObject(document: Document): Promise<ObjectStat | null> {
    if (!document.gcs?.url) return null;
    const key = this.keyFromUrl(document.gcs.url);
    const metadata = await this.metadataOf(key);
    if (!metadata) return null;
    // A signed read can be what it takes: its failure is wrapped like any other.
    const etag = await this.run(
      StorageDownloadError,
      'Failed to read an object in Google Cloud Storage',
      () => this.etagOf(key, metadata),
    );
    const size = Number(metadata.size);
    if (etag === '' || !Number.isFinite(size)) {
      throw new StorageDownloadError(
        'Storage returned no size or ETag for the object',
      );
    }
    return {
      size,
      etag,
      lastModified: metadata.updated
        ? new Date(metadata.updated).toISOString()
        : null,
    };
  }

  async getBufferFromStorageService(
    document: Document,
    version?: number,
  ): Promise<StorageServiceResponse<Buffer>> {
    return this.run(
      StorageDownloadError,
      'Failed to get document from Google Cloud Storage',
      async () => {
        const data = await readGcsObject(
          this.bucket.file(this.keyFromUrl(this.urlOf(document, version))),
          this.callDeadlineMs,
        );
        return { statusCode: 200, data };
      },
    );
  }

  private async sign(
    key: string,
    config: {
      action: 'read' | 'write';
      lifetimeMs: number;
      contentType?: string;
      extensionHeaders?: Record<string, string>;
      responseDisposition?: string;
    },
  ): Promise<string> {
    const { lifetimeMs, ...rest } = config;
    this.assertLinkable(key);
    // With the server's identity, signing is a call to Google's IAM service, so it has a deadline like any other.
    const [url] = await withDeadline(
      this.bucket.file(key).getSignedUrl({
        version: 'v4',
        ...rest,
        // V4 links last at most seven days, counted from the signing time.
        expires: Date.now() + Math.min(lifetimeMs, this.maxLinkMs),
      }),
      this.callDeadlineMs,
      'Google Cloud Storage link signing',
    );
    return url;
  }

  async getSignedUrl(
    document: Document,
    version?: number,
    fileName?: string,
    expirationTimeInSeconds: number = 3600,
  ): Promise<StorageServiceResponse<string>> {
    return this.run(
      PresignedUrlError,
      'Failed to generate signed URL for Google Cloud Storage',
      async () => {
        const key = this.keyFromUrl(this.urlOf(document, version));
        const stored: { extension?: string } = document;
        const url = await this.sign(key, {
          action: 'read',
          lifetimeMs: expirationTimeInSeconds * 1000,
          ...(fileName && {
            responseDisposition: `attachment; filename*=UTF-8''${encodeRFC5987(
              `${fileName}${stored.extension ?? ''}`,
            )}`,
          }),
        });
        return { statusCode: 200, data: url };
      },
    );
  }

  private refuseMultipart(): Promise<never> {
    return Promise.reject(
      new MultipartUploadError(
        'Multipart upload not implemented for Google Cloud Storage',
        { suggestion: 'Use direct upload instead' },
      ),
    );
  }

  getMultipartUploadId(
    _documentPath: string,
    _mimeType: string,
  ): Promise<StorageServiceResponse<{ uploadId: string }>> {
    return this.refuseMultipart();
  }

  generatePresignedUrlForPart(
    _documentPath: string,
    _partNumber: number,
    _uploadId: string,
  ): Promise<StorageServiceResponse<{ url: string; partNumber: number }>> {
    return this.refuseMultipart();
  }

  completeMultipartUpload(
    _documentPath: string,
    _uploadId: string,
    _parts: Array<{ ETag: string; PartNumber: number }>,
  ): Promise<StorageServiceResponse<{ url: string }>> {
    return this.refuseMultipart();
  }

  async generatePresignedUrlForDirectUpload(
    documentPath: string,
  ): Promise<StorageServiceResponse<{ url: string }>> {
    return this.run(
      PresignedUrlError,
      'Failed to generate direct upload URL for Google Cloud Storage',
      async () => ({
        statusCode: 200,
        data: {
          url: await this.sign(documentPath, {
            action: 'write',
            lifetimeMs: DIRECT_UPLOAD_TTL_MS,
          }),
        },
      }),
    );
  }

  async signObjectUrl(
    storageKey: string,
    options: SignObjectUrlOptions,
  ): Promise<SignedObjectUrl> {
    return this.run(
      PresignedUrlError,
      'Failed to generate signed URL for Google Cloud Storage',
      async () => {
        const lifetimeMs = options.expiresInSeconds * 1000;
        if (options.method === 'GET') {
          return {
            url: await this.sign(storageKey, { action: 'read', lifetimeMs }),
            headers: {},
          };
        }
        const contentType = options.contentType ?? 'application/octet-stream';
        const condition = await this.generationCondition(storageKey, options);
        const extensionHeaders =
          condition === undefined
            ? undefined
            : { 'x-goog-if-generation-match': condition };
        return {
          url: await this.sign(storageKey, {
            action: 'write',
            lifetimeMs,
            contentType,
            extensionHeaders,
          }),
          headers: { 'Content-Type': contentType, ...extensionHeaders },
        };
      },
    );
  }

  private async generationCondition(
    key: string,
    options: SignObjectUrlOptions,
  ): Promise<string | undefined> {
    // 0 means "only if there is no object".
    if (options.ifAbsent === true) return '0';
    if (options.ifMatch === undefined) return undefined;
    const { etag, generation } = versionOf(options.ifMatch);
    if (generation !== undefined) return generation;
    const metadata = await this.metadataOf(key);
    return metadata && (await this.etagOf(key, metadata)) === etag
      ? String(metadata.generation)
      : NO_GENERATION;
  }

  async listObjects(
    prefix: string,
    options: { after?: string; limit: number },
  ): Promise<ObjectPage> {
    try {
      const [files, next] = await withDeadline(
        this.bucket.getFiles({
          prefix,
          maxResults: options.limit,
          pageToken: options.after,
          autoPaginate: false,
        }),
        this.callDeadlineMs,
        'listing',
      );
      const token = (next as { pageToken?: string } | null)?.pageToken;
      const objects: ObjectPage['objects'] = [];
      for (let i = 0; i < files.length; i += DELETE_CONCURRENCY) {
        const batch = files.slice(i, i + DELETE_CONCURRENCY);
        objects.push(
          ...(await Promise.all(
            batch.map(async (file) => {
              const etag = await this.etagOf(file.name, file.metadata);
              const { generation } = file.metadata;
              return {
                key: file.name,
                size: Number(file.metadata.size ?? 0),
                lastModifiedMs: file.metadata.updated
                  ? Date.parse(file.metadata.updated)
                  : 0,
                etag:
                  etag !== '' && generation !== undefined
                    ? `${etag}:g=${String(generation)}`
                    : etag,
              };
            }),
          )),
        );
      }
      return {
        objects,
        ...(token && { next: token }),
      };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      if (options.after !== undefined && gcsStatusOf(error) === 400) {
        throw new StorageValidationError('The listing cursor is not valid');
      }
      throw new StorageDownloadError(
        'Failed to list objects in Google Cloud Storage',
        { ...gcsFailure(error) },
      );
    }
  }

  private async inBatches<T>(
    items: T[],
    work: (item: T) => Promise<unknown>,
  ): Promise<void> {
    for (let i = 0; i < items.length; i += DELETE_CONCURRENCY) {
      const settled = await Promise.allSettled(
        items.slice(i, i + DELETE_CONCURRENCY).map(work),
      );
      const failed = settled.find((outcome) => outcome.status === 'rejected');
      if (failed) throw failed.reason;
    }
  }

  async deleteObjects(storageKeys: string[]): Promise<void> {
    await this.run(
      StorageUploadError,
      'Failed to delete objects from Google Cloud Storage',
      () =>
        this.inBatches(storageKeys, (key) =>
          this.remove(this.bucket.file(key)),
        ),
    );
  }

  conditionalCapabilities(): Promise<ConditionalCapabilities> {
    return Promise.resolve({ conditionalDelete: true, bump: true });
  }

  async deleteObjectsIfMatch(
    items: { key: string; etag: string }[],
  ): Promise<ConditionalDeleteResult> {
    const changed: string[] = [];
    await this.run(
      StorageUploadError,
      'Failed to delete objects from Google Cloud Storage',
      () =>
        this.inBatches(items, ({ key, etag }) => {
          const deadline = Date.now() + this.callDeadlineMs;
          return withDeadline(
            (async () => {
              const listed = versionOf(etag);
              let { generation } = listed;
              if (generation === undefined) {
                const metadata = await this.metadataOf(key);
                if (!metadata) return;
                if ((await this.etagOf(key, metadata)) !== listed.etag) {
                  changed.push(key);
                  return;
                }
                generation = String(metadata.generation);
              }
              // The caller has been told this failed: nothing is deleted after that.
              if (Date.now() >= deadline) {
                throw new StorageUploadError(
                  'Deleting by version ran out of time',
                );
              }
              try {
                await this.bucket
                  .file(key)
                  .delete({ ifGenerationMatch: Number(generation) });
              } catch (error) {
                if (gcsStatusOf(error) === 412) changed.push(key);
                else if (!isNoSuchObject(error)) throw error;
              }
            })(),
            this.callDeadlineMs,
            'delete by version',
          );
        }),
    );
    return { changed };
  }

  /** Every object under `prefix`, a page at a time so that each request has its own deadline. */
  private async filesUnder(prefix: string): Promise<File[]> {
    const files: File[] = [];
    let pageToken: string | undefined;
    do {
      const [page, next] = await this.bounded(
        this.bucket.getFiles({ prefix, pageToken, autoPaginate: false }),
        'listing',
      );
      files.push(...page);
      pageToken = (next as { pageToken?: string } | null)?.pageToken;
    } while (pageToken);
    return files;
  }

  private asFolder(path: string): string {
    return path.endsWith('/') ? path : `${path}/`;
  }

  private async removeTree(path: string): Promise<void> {
    const files = await this.filesUnder(this.asFolder(path));
    await this.inBatches(files, (file) => this.remove(file));
    await this.remove(this.bucket.file(path));
  }

  private async duplicateTree(from: string, to: string): Promise<void> {
    const source = this.asFolder(from);
    const target = this.asFolder(to);
    for (const file of await this.filesUnder(source)) {
      await this.copy(file, `${target}${file.name.substring(source.length)}`);
    }
  }

  async deleteTree(storagePath: string): Promise<StorageServiceResponse<void>> {
    return this.run(
      StorageUploadError,
      'Failed to delete object from Google Cloud Storage',
      async () => {
        await this.removeTree(storagePath);
        return { statusCode: 200, data: undefined };
      },
    );
  }

  async copyObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    return this.run(
      StorageUploadError,
      'Failed to copy object in Google Cloud Storage',
      async () => {
        await this.copy(this.bucket.file(sourcePath), destinationPath);
        return { statusCode: 200, data: this.getObjectUrl(destinationPath) };
      },
    );
  }

  async copyTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    return this.run(
      StorageUploadError,
      'Failed to copy tree in Google Cloud Storage',
      async () => {
        await this.duplicateTree(sourcePrefix, destinationPrefix);
        return { statusCode: 200, data: undefined };
      },
    );
  }

  async renameObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    return this.run(
      StorageUploadError,
      'Failed to rename object in Google Cloud Storage',
      async () => {
        const source = this.bucket.file(sourcePath);
        await this.copy(source, destinationPath);
        await this.remove(source);
        return { statusCode: 200, data: this.getObjectUrl(destinationPath) };
      },
    );
  }

  async renameTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    return this.run(
      StorageUploadError,
      'Failed to rename tree in Google Cloud Storage',
      async () => {
        await this.duplicateTree(sourcePrefix, destinationPrefix);
        await this.removeTree(sourcePrefix);
        this.logger.debug('Google Cloud Storage tree rename successful', {
          src: sourcePrefix,
          dst: destinationPrefix,
        });
        return { statusCode: 200, data: undefined };
      },
    );
  }

  getObjectUrl(storageKey: string): string {
    const path = storageKey.split('/').map(encodeURIComponent).join('/');
    return `https://${GCS_HOST}/${this.bucketName}/${path}`;
  }

  /** The key inside a URL of this bucket; any other URL is refused. */
  private keyFromUrl(url: string): string {
    try {
      // Not `new URL`: it removes `.` and `..` segments, which would name another object than the one stored.
      const match = /^https:\/\/([^/?#]*)\/([^/?#]*)\/([^?#]+)/.exec(url);
      const [, host, bucket, path] = match ?? [];
      const key = (path ?? '').split('/').map(decodeURIComponent).join('/');
      if (
        host !== GCS_HOST ||
        decodeURIComponent(bucket ?? '') !== this.bucketName ||
        !key
      ) {
        throw new Error('URL is not an object of the configured bucket');
      }
      return key;
    } catch (error) {
      throw new StorageUrlParseError(
        'Invalid Google Cloud Storage URL format',
        { ...gcsFailure(error) },
      );
    }
  }
}

export default GoogleCloudStorageAdapter;
