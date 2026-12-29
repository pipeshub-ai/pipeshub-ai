import {
  BlobGenerateSasUrlOptions,
  BlobSASPermissions,
  BlobServiceClient,
  BlockBlobClient,
  ContainerClient,
  SASProtocol,
  StorageSharedKeyCredential,
  UserDelegationKey,
} from '@azure/storage-blob';
import {
  AZURE_IDENTITY_AUTH,
  AZURE_IDENTITY_ENDPOINT_MESSAGE,
  createIdentityBlobServiceClient,
  isAzureIdentityEndpoint,
} from '../utils/azure-identity.util';
import { injectable } from 'inversify';
import {
  PAID_RESULT_CALL_DEADLINE_MS,
  withDeadline,
} from '../utils/call-deadline';
import { Logger } from '../../../libs/services/logger.service';
import { StorageServiceInterface } from '../services/storage.service';
import {
  FilePayload,
  StorageServiceResponse,
  UploadContent,
  Document,
  ObjectPage,
  ConditionalCapabilities,
  ConditionalDeleteResult,
  SignObjectUrlOptions,
  SignedObjectUrl,
} from '../types/storage.service.types';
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
import { vendorFailure } from './vendor-failure';
import { readContent } from '../services/ingest-uploads.service';
import { AzureBlobStorageConfig } from '../config/storage.config';
import { encodeRFC5987 } from '../utils/utils';
import {
  normalizeEtag,
  quoteEtag,
  type ObjectStat,
} from '../utils/storage-fingerprint';
import { signedLinkLifetimeSeconds } from '../utils/signed-link-lifetime';

/**
 * Containers (by URL) that a check in this process has seen to exist, and until when. The verification expires, so a
 * container deleted after a successful check is created again by a later adapter instead of failing every upload
 * with ContainerNotFound until the process restarts.
 */
const verifiedContainers = new Map<string, number>();
const VERIFIED_CONTAINER_TTL_MS = 5 * 60 * 1000;

/** Containers (by URL) whose adapter creation this process has already logged. */
const announcedAdapters = new Set<string>();

/**
 * The key that signs links under a managed identity, per account URL, until it expires. Asking for one is a request,
 * and adapters are built per request.
 */
const delegationKeys = new Map<
  string,
  { expiresAt: number; key: Promise<UserDelegationKey> }
>();
/** How long a new delegation key outlives the link that asked for it, so later links can use it. */
const DELEGATION_KEY_SPARE_MS = 60 * 60 * 1000;
/** Azure's limit on a delegation key's life. */
const DELEGATION_KEY_MAX_MS = 7 * 24 * 60 * 60 * 1000;
/** Tolerated difference between this server's clock and Azure's. */
const CLOCK_SKEW_MS = 5 * 60 * 1000;

/** For tests: forget which containers were seen, so the next adapter checks again. */
export const forgetVerifiedContainers = (): void => {
  verifiedContainers.clear();
  announcedAdapters.clear();
  delegationKeys.clear();
};

@injectable()
class AzureBlobStorageAdapter implements StorageServiceInterface {
  private blobServiceClient: BlobServiceClient;
  private containerClient: ContainerClient;
  private readonly containerName!: string;
  private containerReady!: Promise<void>;
  /** The deadline of each storage call this adapter makes on the paid-result sweep path (tests shorten it). */
  callDeadlineMs?: number;
  private usesIdentity = false;
  private readonly logger = Logger.getInstance({
    service: 'AzureBlobStorageAdapter',
  });
  constructor(credentials: Partial<AzureBlobStorageConfig>) {
    try {
      const {
        azureBlobConnectionString,
        accountName,
        accountKey,
        containerName,
        endpointProtocol,
        endpointSuffix,
        authMethod,
      } = credentials;

      if (authMethod !== undefined && authMethod !== AZURE_IDENTITY_AUTH) {
        throw new StorageConfigurationError(
          'Unknown Azure authentication method',
        );
      }

      if (authMethod === AZURE_IDENTITY_AUTH) {
        if (azureBlobConnectionString || accountKey) {
          throw new StorageConfigurationError(
            'Azure settings for a managed identity must not hold a key',
          );
        }
        if (!containerName) {
          throw new StorageConfigurationError(
            'Missing required Azure credentials',
            { missingFields: { containerName: true } },
          );
        }
        if (
          !isAzureIdentityEndpoint({
            accountName,
            endpointProtocol,
            endpointSuffix,
          })
        ) {
          throw new StorageConfigurationError(AZURE_IDENTITY_ENDPOINT_MESSAGE);
        }
        this.usesIdentity = true;
        this.blobServiceClient = createIdentityBlobServiceClient(
          `https://${accountName}.blob.${endpointSuffix ?? 'core.windows.net'}`,
        );
      } else if (azureBlobConnectionString) {
        if (!containerName) {
          throw new StorageConfigurationError(
            'Missing required Azure credentials',
            {
              missingFields: {
                containerName: !containerName,
              },
            },
          );
        }
        this.blobServiceClient = BlobServiceClient.fromConnectionString(
          azureBlobConnectionString,
        );
      } else {
        if (!accountName || !accountKey || !containerName) {
          throw new StorageConfigurationError(
            'Missing required Azure credentials',
            {
              missingFields: {
                accountName: !accountName,
                accountKey: !accountKey,
                containerName: !containerName,
              },
            },
          );
        }
        // Create shared key credential
        const sharedKeyCredential = new StorageSharedKeyCredential(
          accountName,
          accountKey,
        );

        // Create blob service client
        this.blobServiceClient = new BlobServiceClient(
          `${endpointProtocol}://${accountName}.blob.${endpointSuffix}`,
          sharedKeyCredential,
        );
      }
      // Initialize container client
      this.containerName = containerName;
      this.containerClient =
        this.blobServiceClient.getContainerClient(containerName);

      this.containerReady = this.startContainerCheck();

      // The controller builds an adapter per request: say so once per container, not once per request.
      const announced: string = this.containerClient.url;
      if (!announcedAdapters.has(announced)) {
        announcedAdapters.add(announced);
        this.logger.info('Azure Blob Storage adapter initialized', {
          account: accountName,
          container: containerName,
        });
      }
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new StorageConfigurationError(
        'Failed to initialize Azure Blob Storage adapter',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * A link to one blob, signed with the account key or, under a managed identity, a user delegation key.
   * The only place an Azure link is signed: the expiry is set here, never by the caller.
   */
  private async sasUrl(
    blobClient: BlockBlobClient,
    lifetimeSeconds: number | undefined,
    options: Omit<BlobGenerateSasUrlOptions, 'expiresOn'>,
  ): Promise<string> {
    const requested = new Date(
      Date.now() + signedLinkLifetimeSeconds(lifetimeSeconds) * 1000,
    );
    if (!this.usesIdentity) {
      return blobClient.generateSasUrl({ ...options, expiresOn: requested });
    }
    const { key, expiresOn } = await this.delegationKey(requested);
    return blobClient.generateUserDelegationSasUrl(
      { ...options, expiresOn, protocol: SASProtocol.Https },
      key,
    );
  }

  private async delegationKey(
    requested: Date,
  ): Promise<{ key: UserDelegationKey; expiresOn: Date }> {
    const account = this.blobServiceClient.url;
    const now = Date.now();
    const startsOn = now - CLOCK_SKEW_MS;
    // A link cannot outlive its key, so the longest ones end a few minutes early.
    const wanted = Math.min(
      requested.getTime(),
      startsOn + DELEGATION_KEY_MAX_MS,
    );
    let held = delegationKeys.get(account);
    if (held === undefined || held.expiresAt < wanted) {
      const expiresAt = Math.min(
        wanted + DELEGATION_KEY_SPARE_MS,
        startsOn + DELEGATION_KEY_MAX_MS,
      );
      // Every later link waits on this one request, so it may not wait for ever: a failure or a
      // timeout drops the entry below, and the next link asks again.
      const deadlineMs = this.callDeadlineMs ?? PAID_RESULT_CALL_DEADLINE_MS;
      const key = withDeadline(
        this.blobServiceClient.getUserDelegationKey(
          new Date(startsOn),
          new Date(expiresAt),
          { abortSignal: AbortSignal.timeout(deadlineMs) },
        ),
        deadlineMs,
        'Azure user delegation key',
      );
      held = { expiresAt, key };
      delegationKeys.set(account, held);
      key.catch(() => {
        if (delegationKeys.get(account)?.key === key) {
          delegationKeys.delete(account);
        }
      });
    }
    return { key: await held.key, expiresOn: new Date(wanted) };
  }

  /**
   * Starts the container check without letting a failure become an unhandled
   * rejection; the failure surfaces from the next storage operation instead.
   */
  private startContainerCheck(): Promise<void> {
    const ready = this.containerClient.url;
    // A container seen to exist is not asked about again by the adapters built later in this process
    // (the controller builds one per request): a cache lookup is a request, and the check is a round trip.
    if ((verifiedContainers.get(ready) ?? 0) > Date.now()) {
      return Promise.resolve();
    }
    const check = this.ensureContainerExists().then(() => {
      verifiedContainers.set(ready, Date.now() + VERIFIED_CONTAINER_TTL_MS);
    });
    check.catch(() => undefined);
    return check;
  }

  /**
   * Waits for the container to exist before touching a blob, so the first
   * upload cannot race its creation. A failed check is retried once here, so
   * a brief outage at start-up does not break the adapter for good.
   */
  private async waitForContainer(): Promise<void> {
    try {
      await this.containerReady;
    } catch {
      this.containerReady = this.startContainerCheck();
      await this.containerReady;
    }
  }

  /**
   * Private method to ensure container exists
   * - Attempts to create container if it doesn't exist
   * - Logs success or existing container status
   * - Throws error if container operations fail
   */
  private async ensureContainerExists(): Promise<void> {
    try {
      const createContainerResponse =
        await this.containerClient.createIfNotExists();
      if (createContainerResponse.succeeded) {
        this.logger.info(
          `Container "${this.containerName}" created successfully`,
        );
      } else {
        this.logger.info(`Container "${this.containerName}" already exists`);
      }
    } catch (error) {
      throw new StorageConfigurationError('Failed to create/check container', {
        containerName: this.containerName,
        ...vendorFailure(error),
      });
    }
  }

  /**
   * Upload document to Azure Blob Storage
   * @param fileInPayload
   * @returns StatusCode 200 and blob URL on success
   * @throws Error on upload failure
   */
  async uploadDocumentToStorageService(
    documentInPayload: FilePayload,
  ): Promise<StorageServiceResponse<string>> {
    try {
      await this.waitForContainer();
      this.validateFilePayload(documentInPayload);

      const blobClient = this.containerClient.getBlockBlobClient(
        documentInPayload.documentPath,
      );

      const uploadOptions = {
        blobHTTPHeaders: {
          blobContentType: documentInPayload.mimeType,
        },
      };

      await blobClient.uploadData(documentInPayload.buffer, uploadOptions);
      if (process.env.NODE_ENV == 'development') {
        this.logger.debug('Azure Blob Storage upload successful', {
          path: documentInPayload.documentPath,
        });
      }

      return {
        statusCode: 200,
        data: blobClient.url,
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new StorageUploadError(
        'Failed to upload document to Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * Update existing document's content
   * @param bufferDataInPayLoad New content buffer
   * @param document Document metadata including path and extension
   * @returns StatusCode 200 and updated URL on success
   * @throws Error if document not found or update fails
   */
  async updateBuffer(
    bufferDataInPayLoad: Buffer,
    document: Document,
  ): Promise<StorageServiceResponse<string>> {
    try {
      await this.waitForContainer();
      if (!document.azureBlob?.url) {
        throw new StorageNotFoundError('Azure Blob Storage URL not found');
      }

      const blobPath = this.getBlobPath(document.azureBlob.url);
      const blobClient = this.containerClient.getBlockBlobClient(blobPath);

      const uploadOptions = {
        blobHTTPHeaders: {
          blobContentType: document.mimeType,
        },
      };

      await blobClient.uploadData(bufferDataInPayLoad, uploadOptions);
      if (process.env.NODE_ENV == 'development') {
        this.logger.debug('Azure Blob Storage update successful', {
          path: blobPath,
        });
      }

      return {
        statusCode: 200,
        data: blobClient.url,
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new StorageUploadError(
        'Failed to update document in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async objectExistsAtPath(documentPath: string): Promise<boolean> {
    await this.waitForContainer();
    return this.blobAt(documentPath).exists();
  }

  /** The client for one blob, typed, since the container client is not. */
  private blobAt(blobPath: string): BlockBlobClient {
    return this.containerClient.getBlockBlobClient(blobPath);
  }

  async deleteObject(document: Document): Promise<void> {
    if (!document.azureBlob?.url) {
      throw new StorageNotFoundError('Azure Blob Storage URL not found');
    }
    await this.waitForContainer();
    await this.blobAt(
      this.getBlobPath(document.azureBlob.url),
    ).deleteIfExists();
  }

  async objectExists(document: Document): Promise<boolean> {
    if (!document.azureBlob?.url) {
      // No stored URL means nothing can be checked, which is not the same as absent.
      throw new StorageNotFoundError('Azure Blob Storage URL not found');
    }
    await this.waitForContainer();
    return this.blobAt(this.getBlobPath(document.azureBlob.url)).exists();
  }

  /**
   * Size and ETag of the current blob (properties). Null when the blob or the stored URL is absent; any other failure rejects.
   */
  async statObject(document: Document): Promise<ObjectStat | null> {
    if (!document.azureBlob?.url) return null;
    const blobPath = this.getBlobPath(document.azureBlob.url);
    await this.waitForContainer();
    try {
      const props = await this.blobAt(blobPath).getProperties();
      const etag = normalizeEtag(props.etag);
      if (etag === '' || typeof props.contentLength !== 'number')
        throw new StorageDownloadError(
          'Storage returned no size or ETag for the object',
        );
      return {
        size: props.contentLength,
        etag,
        lastModified: props.lastModified
          ? props.lastModified.toISOString()
          : null,
      };
    } catch (error) {
      if ((error as { statusCode?: number }).statusCode === 404) return null;
      throw error;
    }
  }

  /**
   * Retrieve document content
   * @param document Document metadata
   * @param version Optional version number
   * @returns StatusCode 200 and document buffer on success
   * @throws Error if document not found or retrieval fails
   * Handles both current and versioned document retrieval
   */
  async getBufferFromStorageService(
    document: Document,
    version?: number,
  ): Promise<StorageServiceResponse<Buffer>> {
    try {
      await this.waitForContainer();
      const blobUrl =
        version === undefined
          ? document.azureBlob?.url
          : document.versionHistory?.[version]?.azureBlob?.url;

      if (!blobUrl) {
        throw new StorageNotFoundError(
          'Azure Blob Storage URL not found for requested version',
        );
      }

      const blobPath = this.getBlobPath(blobUrl);
      const blobClient = this.containerClient.getBlockBlobClient(blobPath);

      const downloadResponse = await blobClient.download(0);

      if (!downloadResponse.readableStreamBody) {
        throw new StorageDownloadError('Retrieved blob has no content');
      }

      const buffer = await this.streamToBuffer(
        downloadResponse.readableStreamBody,
      );
      if (process.env.NODE_ENV == 'development') {
        this.logger.debug('Azure Blob Storage fetch successful', {
          path: blobPath,
        });
      }
      return {
        statusCode: 200,
        data: buffer,
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new StorageDownloadError(
        'Failed to get document from Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async getSignedUrl(
    document: Document,
    version?: number,
    fileName?: string,
    expirationTimeInSeconds: number = 3600,
  ): Promise<StorageServiceResponse<string>> {
    try {
      await this.waitForContainer();
      const blobUrl =
        version === undefined
          ? document.azureBlob?.url
          : document.versionHistory?.[version]?.azureBlob?.url;

      if (!blobUrl) {
        throw new StorageNotFoundError(
          'Azure Blob Storage URL not found for requested version',
        );
      }

      const blobPath = this.getBlobPath(blobUrl);
      const blobClient = this.containerClient.getBlockBlobClient(blobPath);

      // Prepare safe content-disposition for non-ASCII filenames
      // A stored document may lack an extension, whatever the schema type says.
      const stored: { extension?: string } = document;
      const fullName = fileName
        ? `${fileName}${stored.extension ?? ''}`
        : undefined;
      const filenameStar = fullName ? encodeRFC5987(fullName) : undefined;

      // Generate SAS token
      const sasUrl = await this.sasUrl(blobClient, expirationTimeInSeconds, {
        // The SDK parses permissions from their string form, so a plain
        // object literal is rejected ("Invalid permission: [").
        permissions: BlobSASPermissions.from({ read: true }),
        ...(fullName && {
          contentDisposition: `attachment; filename*=UTF-8''${filenameStar}`,
        }),
      });

      return {
        statusCode: 200,
        data: sasUrl,
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new PresignedUrlError(
        'Failed to generate signed URL for Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * Generate Shared Access Signature (SAS) URL
   * @param document Document metadata
   * @param version Optional version number
   * @param fileName Optional download filename
   * @param expirationTimeInSeconds URL expiration time (default 3600)
   * @returns StatusCode 200 and signed URL on success
   * @throws Error if URL generation fails
   * Supports content disposition for downloads
   */
  async getMultipartUploadId(
    _documentPath: string,
    _mimeType: string,
  ): Promise<StorageServiceResponse<{ uploadId: string }>> {
    throw new MultipartUploadError(
      'Multipart upload not implemented for Azure Blob Storage',
      { suggestion: 'Use direct upload instead' },
    );
  }

  /**
   * Generate URL for multipart upload part
   * @param documentPath Target path
   * @param partNumber Part number
   * @param uploadId Upload session ID
   * @returns StatusCode 501 - Not Implemented
   * Azure Blob Storage uses different upload mechanisms
   */
  async generatePresignedUrlForPart(
    _documentPath: string,
    _partNumber: number,
    _uploadId: string,
  ): Promise<StorageServiceResponse<{ url: string; partNumber: number }>> {
    throw new MultipartUploadError(
      'Multipart upload not implemented for Azure Blob Storage',
      { suggestion: 'Use direct upload instead' },
    );
  }

  /**
   * Complete multipart upload
   * @param documentPath Target path
   * @param uploadId Upload session ID
   * @param parts Array of uploaded parts
   * @returns StatusCode 501 - Not Implemented
   * Azure Blob Storage uses different upload mechanisms
   */
  async completeMultipartUpload(
    _documentPath: string,
    _uploadId: string,
    _parts: Array<{ ETag: string; PartNumber: number }>,
  ): Promise<StorageServiceResponse<{ url: string }>> {
    throw new MultipartUploadError(
      'Multipart upload not implemented for Azure Blob Storage',
      { suggestion: 'Use direct upload instead' },
    );
  }

  /**
   * Generate URL for direct upload
   * @param documentPath Target path
   * @returns StatusCode 200 and SAS URL for upload
   * @throws Error if URL generation fails
   * Preferred upload method for Azure Blob Storage
   */
  async generatePresignedUrlForDirectUpload(
    documentPath: string,
  ): Promise<StorageServiceResponse<{ url: string }>> {
    try {
      await this.waitForContainer();
      const blobClient = this.containerClient.getBlockBlobClient(documentPath);

      const sasUrl = await this.sasUrl(blobClient, undefined, {
        permissions: BlobSASPermissions.from({ write: true }),
      });

      return {
        statusCode: 200,
        data: { url: sasUrl },
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new PresignedUrlError(
        'Failed to generate direct upload URL for Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async signObjectUrl(
    storageKey: string,
    options: SignObjectUrlOptions,
  ): Promise<SignedObjectUrl> {
    try {
      await this.waitForContainer();
      const blobClient = this.containerClient.getBlockBlobClient(storageKey);
      const url = await this.sasUrl(blobClient, options.expiresInSeconds, {
        permissions: BlobSASPermissions.from(
          options.method === 'PUT'
            ? { create: true, write: true }
            : { read: true },
        ),
        ...(options.uploadLink === true &&
          this.containerClient.url.startsWith('https:') && {
            protocol: SASProtocol.Https,
          }),
      });
      if (options.method === 'PUT') {
        return {
          url,
          // Put Blob refuses a request that does not name the blob type.
          headers: {
            'x-ms-blob-type': 'BlockBlob',
            'Content-Type': options.contentType ?? 'application/octet-stream',
            // Enforced by the service when the uploader sends it; a SAS with `create` alone is refused by Azurite
            // (403) even for a new blob, so the URL itself cannot be made once-only here.
            ...(options.ifAbsent === true && { 'If-None-Match': '*' }),
            // Not signed (Azure signs no conditional header): enforced because the uploader sends the headers verbatim.
            // A `bump` URL is, like a `refresh` one, an overwrite capability for the URL's lifetime.
            ...(options.ifMatch !== undefined && {
              'If-Match': quoteEtag(options.ifMatch),
            }),
          },
        };
      }
      return { url, headers: {} };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new PresignedUrlError(
        'Failed to generate signed URL for Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async listObjects(
    prefix: string,
    options: { after?: string; limit: number },
  ): Promise<ObjectPage> {
    try {
      await this.waitForContainer();
      const iterator = this.containerClient.listBlobsFlat({ prefix }).byPage({
        maxPageSize: options.limit,
        continuationToken: options.after,
      });
      const result = await withDeadline(
        iterator.next(),
        this.callDeadlineMs ?? PAID_RESULT_CALL_DEADLINE_MS,
        'listing',
      );
      if (result.done === true) {
        return { objects: [] };
      }
      const page = result.value;
      const next = page.continuationToken;
      return {
        objects: page.segment.blobItems.map((b) => ({
          key: b.name,
          size: b.properties.contentLength ?? 0,
          lastModifiedMs: b.properties.lastModified.getTime(),
          // Typed required by the SDK; a stub or an older emulator may omit it.
          ...((b.properties as { etag?: string }).etag !== undefined && {
            etag: normalizeEtag(b.properties.etag),
          }),
        })),
        ...(next !== undefined && next !== '' && { next }),
      };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      const status = (error as { statusCode?: number }).statusCode;
      if (options.after !== undefined && status === 400) {
        throw new StorageValidationError('The listing cursor is not valid');
      }
      throw new StorageDownloadError(
        'Failed to list blobs in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async deleteObjects(storageKeys: string[]): Promise<void> {
    try {
      await this.waitForContainer();
      const container = this.containerClient;
      for (let i = 0; i < storageKeys.length; i += 16) {
        await Promise.all(
          storageKeys
            .slice(i, i + 16)
            .map((key) => container.getBlockBlobClient(key).deleteIfExists()),
        );
      }
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to delete blobs in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /** Azure honours `If-Match` on Delete Blob and on Put Blob (Azurite too): no probe needed. */
  conditionalCapabilities(): Promise<ConditionalCapabilities> {
    return Promise.resolve({ conditionalDelete: true, bump: true });
  }

  /**
   * Deletes each blob only if its ETag is still the listed one (412 `ConditionNotMet`: changed, kept; 404: already
   * gone). `allSettled`: one refusal never rejects the others' deletes.
   */
  async deleteObjectsIfMatch(
    items: { key: string; etag: string }[],
  ): Promise<ConditionalDeleteResult> {
    const changed: string[] = [];
    try {
      await this.waitForContainer();
      const container = this.containerClient;
      const failures: string[] = [];
      for (let i = 0; i < items.length; i += 16) {
        const slice = items.slice(i, i + 16);
        const settled = await Promise.allSettled(
          slice.map(({ key, etag }) =>
            withDeadline(
              container.getBlockBlobClient(key).deleteIfExists({
                conditions: { ifMatch: quoteEtag(etag) },
              }),
              this.callDeadlineMs ?? PAID_RESULT_CALL_DEADLINE_MS,
              'delete by version',
            ),
          ),
        );
        // A refused condition (Azurite answers 412 for a blob that is gone, too) is told apart from a changed blob
        // by one existence check: a missing blob is a success, not a change.
        const refused: number[] = [];
        settled.forEach((outcome, idx) => {
          if (outcome.status === 'fulfilled') return;
          const failedKey = slice[idx]?.key ?? '';
          const reason = outcome.reason as {
            statusCode?: number;
            code?: string;
            details?: { errorCode?: string };
          };
          const status = reason.statusCode;
          const errorCode = reason.details?.errorCode ?? reason.code;
          // Only a refused condition is "changed". A snapshot that blocks the delete (409), a lease (412 with another
          // code) or anything else is a failure to retry, never a skip.
          if (
            status === 412 &&
            (errorCode === undefined || errorCode === 'ConditionNotMet')
          )
            refused.push(idx);
          else if (status !== 404) {
            failures.push(
              `${failedKey}: ${
                outcome.reason instanceof Error
                  ? outcome.reason.message
                  : 'error'
              }`,
            );
          }
        });
        for (const idx of refused) {
          const refusedKey = slice[idx]?.key ?? '';
          try {
            if (
              await withDeadline(
                container.getBlockBlobClient(refusedKey).exists(),
                this.callDeadlineMs ?? PAID_RESULT_CALL_DEADLINE_MS,
                'existence check',
              )
            ) {
              changed.push(refusedKey);
            }
          } catch (existsError) {
            // The check failed: reported after every slice has run, never abandoning the rest of the batch.
            failures.push(
              `${refusedKey}: ${
                existsError instanceof Error
                  ? existsError.message
                  : 'existence check failed'
              }`,
            );
          }
        }
      }
      if (failures.length > 0) {
        throw new StorageUploadError(
          'Failed to delete some blobs in Azure Blob Storage',
          { originalError: failures.slice(0, 10).join('; ') },
        );
      }
      return { changed };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to delete blobs in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async deleteTree(storagePath: string): Promise<StorageServiceResponse<void>> {
    try {
      await this.waitForContainer();
      // Delete all blobs with this prefix
      const prefix = storagePath.endsWith('/')
        ? storagePath
        : `${storagePath}/`;
      let names: string[] = [];
      for await (const blob of this.containerClient.listBlobsFlat({ prefix })) {
        names.push(blob.name);
        if (names.length === 1000) {
          await this.deleteObjects(names);
          names = [];
        }
      }
      await this.deleteObjects(names);
      // Also try to delete the exact path as a blob
      const exactClient = this.containerClient.getBlockBlobClient(storagePath);
      await exactClient.deleteIfExists();
      this.logger.debug('Azure delete successful', { path: storagePath });
      return { statusCode: 200, data: undefined };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to delete object from Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async copyObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    try {
      await this.waitForContainer();
      const srcClient = this.containerClient.getBlockBlobClient(sourcePath);
      const dstClient =
        this.containerClient.getBlockBlobClient(destinationPath);
      const copyPoller = await dstClient.beginCopyFromURL(srcClient.url);
      await copyPoller.pollUntilDone();
      this.logger.debug('Azure copy successful', {
        src: sourcePath,
        dst: destinationPath,
      });
      return { statusCode: 200, data: dstClient.url };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to copy object in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async statUpload(storageKey: string): Promise<number | null> {
    await this.waitForContainer();
    try {
      const { contentLength: size } =
        await this.blobAt(storageKey).getProperties();
      if (typeof size !== 'number') {
        throw new StorageDownloadError(
          'Storage returned no size for the object',
        );
      }
      return size;
    } catch (error) {
      return this.missingUpload(error);
    }
  }

  async inspectUpload(
    storageKey: string,
    headBytes: number,
    maxBytes: number,
  ): Promise<UploadContent | null> {
    await this.waitForContainer();
    try {
      const { readableStreamBody } = await this.blobAt(storageKey).download();
      if (readableStreamBody === undefined) {
        throw new StorageDownloadError(
          'Storage returned no content for the object',
        );
      }
      return await readContent(readableStreamBody, headBytes, maxBytes);
    } catch (error) {
      return this.missingUpload(error);
    }
  }

  private missingUpload(error: unknown): null {
    if ((error as { statusCode?: number }).statusCode === 404) return null;
    if (error instanceof StorageError) throw error;
    throw new StorageDownloadError(
      'Failed to read an uploaded object from Azure Blob Storage',
      {
        ...vendorFailure(error),
      },
    );
  }

  /** Removes the blob with its snapshots, and breaks a lease on it first if there is one. */
  async removeUpload(storageKey: string): Promise<void> {
    try {
      await this.waitForContainer();
      const blob = this.blobAt(storageKey);
      const remove = (): Promise<unknown> =>
        blob.deleteIfExists({ deleteSnapshots: 'include' });
      try {
        await remove();
      } catch (error) {
        const { details } = error as { details?: { errorCode?: string } };
        if (details?.errorCode !== 'LeaseIdMissing') throw error;
        await blob.getBlobLeaseClient().breakLease(0);
        await remove();
      }
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to delete an uploaded object in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async promoteUpload(
    sourceKey: string,
    destinationKey: string,
    contentType: string,
  ): Promise<string | null> {
    await this.waitForContainer();
    const source = this.blobAt(sourceKey);
    const destination = this.blobAt(destinationKey);
    try {
      // A blob still marked as a copy of another does not hold bytes that were sent to it, and is not taken.
      // The content itself is checked against its declared hash afterwards. The copy is bound to the version read here.
      const { etag, copyId } = await source.getProperties();
      if (copyId !== undefined) return null;
      const poller = await destination.beginCopyFromURL(source.url, {
        sourceConditions: { ifMatch: etag },
      });
      await poller.pollUntilDone();
      // Replaces every HTTP header the uploader's link let it set.
      await destination.setHTTPHeaders({ blobContentType: contentType });
      // Nor is the uploader's metadata kept.
      await destination.setMetadata({});
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to copy an uploaded object in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
    return destination.url;
  }

  /**
   * Recursively copies all blobs under sourcePrefix to destinationPrefix.
   * An empty source prefix (zero blobs) is a no-op success, not an error.
   * @param sourcePrefix - The source path / blob-name prefix.
   * @param destinationPrefix - The destination path / blob-name prefix.
   */
  async copyTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    try {
      await this.waitForContainer();
      const srcPrefix = sourcePrefix.endsWith('/')
        ? sourcePrefix
        : `${sourcePrefix}/`;
      const dstPrefix = destinationPrefix.endsWith('/')
        ? destinationPrefix
        : `${destinationPrefix}/`;

      for await (const blob of this.containerClient.listBlobsFlat({
        prefix: srcPrefix,
      })) {
        const relativePath = blob.name.substring(srcPrefix.length);
        const destName = `${dstPrefix}${relativePath}`;
        const srcClient = this.containerClient.getBlockBlobClient(blob.name);
        const dstClient = this.containerClient.getBlockBlobClient(destName);
        const copyPoller = await dstClient.beginCopyFromURL(srcClient.url);
        await copyPoller.pollUntilDone();
      }

      this.logger.debug('Azure tree copy successful', {
        src: sourcePrefix,
        dst: destinationPrefix,
      });
      return { statusCode: 200, data: undefined };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to copy tree in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async renameObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    try {
      await this.waitForContainer();
      const srcClient = this.containerClient.getBlockBlobClient(sourcePath);
      const dstClient =
        this.containerClient.getBlockBlobClient(destinationPath);
      const copyPoller = await dstClient.beginCopyFromURL(srcClient.url);
      await copyPoller.pollUntilDone();
      await srcClient.deleteIfExists();
      this.logger.debug('Azure rename successful', {
        src: sourcePath,
        dst: destinationPath,
      });
      return { statusCode: 200, data: dstClient.url };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to rename object in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  async renameTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    try {
      await this.waitForContainer();
      await this.copyTree(sourcePrefix, destinationPrefix);
      await this.deleteTree(sourcePrefix);
      this.logger.debug('Azure tree rename successful', {
        src: sourcePrefix,
        dst: destinationPrefix,
      });
      return { statusCode: 200, data: undefined };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to rename tree in Azure Blob Storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  private validateFilePayload(payload: FilePayload): void {
    if (!payload.buffer || !payload.documentPath || !payload.mimeType) {
      throw new StorageValidationError('Invalid file payload', {
        validation: {
          hasBuffer: !!payload.buffer,
          hasPath: !!payload.documentPath,
          hasMimeType: !!payload.mimeType,
        },
      });
    }
  }

  private async streamToBuffer(
    readableStream: NodeJS.ReadableStream,
  ): Promise<Buffer> {
    return new Promise((resolve, reject) => {
      const chunks: Buffer[] = [];
      readableStream.on('data', (data: Buffer) => {
        chunks.push(data instanceof Buffer ? data : Buffer.from(data));
      });
      readableStream.on('end', () => resolve(Buffer.concat(chunks)));
      readableStream.on('error', reject);
    });
  }

  getObjectUrl(storageKey: string): string {
    return this.containerClient.getBlockBlobClient(storageKey).url;
  }

  /**
   * The blob name inside a URL this adapter produced. The URL path is
   * percent-encoded and the SDK encodes blob names again, so the name is
   * decoded here: otherwise "Quarterly report.pdf" is looked up as
   * "Quarterly%20report.pdf" and never found. Handles both the
   * `https://<account>.blob.<suffix>/<container>/<name>` form and the
   * path-style `<endpoint>/<account>/<container>/<name>` form used by
   * emulators and custom endpoints.
   */
  private getBlobPath(url: string): string {
    try {
      const segments = new URL(url).pathname.split('/').slice(1);
      let start: number;
      if (segments[0] === this.containerName) {
        start = 1;
      } else if (segments[1] === this.containerName) {
        start = 2;
      } else {
        throw new Error(`URL is not in container '${this.containerName}'`);
      }
      const name = segments.slice(start).map(decodeURIComponent).join('/');
      if (!name) {
        throw new Error('URL has no blob name');
      }
      return name;
    } catch (error) {
      // A URL outside the configured container cannot be checked, which a verified read says as "unverifiable", not as an outage.
      throw new StorageUrlParseError('Invalid Azure Blob Storage URL format', {
        url,
        container: this.containerName,
        ...vendorFailure(error),
      });
    }
  }
}

export default AzureBlobStorageAdapter;
