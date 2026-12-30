import FormData from 'form-data';
import path from 'path';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { Logger } from '../../../libs/services/logger.service';
import { FileBufferInfo } from '../../../libs/middlewares/file_processor/fp.interface';
import axios from 'axios';
import { installUpstreamLogging } from '../../../libs/http/upstream-call';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  BUFFER_WRITE_MAX_BYTES,
  STORAGE_WRITE_FAILED_MESSAGE,
  AZURE_DIRECT_UPLOAD_HEADER_MESSAGE,
} from '../../storage/constants/constants';
import { storedServiceEndpoint } from '../../storage/utils/service-endpoint';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import {
  BadRequestError,
  LargePayloadError,
} from '../../../libs/errors/http.errors';
import { DefaultStorageConfig } from '../../tokens_manager/services/cm.service';
import { RecordRelationService } from '../services/kb.relation.service';
import { IRecordDocument } from '../types/record';
import { IFileRecordDocument } from '../types/file_record';
import {
  KbUploadGrantScope,
  signKbUploadGrant,
} from '../../../libs/utils/kbUploadGrant';
import { ConnectorServiceCommand } from '../../../libs/commands/connector_service/connector.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import {
  INDEXING_STATUS,
  ORIGIN_TYPE,
  RECORD_TYPE,
} from '../constants/record.constants';
import {
  getFileExtension,
  getFilenameWithoutExtension,
} from '../../../libs/utils/file-extension.util';
import { mapWithConcurrency } from '../../../libs/utils/concurrency.util';
import {
  UploadCleanup,
  abortDirectUpload,
  withinCleanupBudget,
} from './upload-cleanup';
import { handleBackendError } from '../../../libs/errors/backend-error';
import { withCause } from '../../../libs/errors/base.error';
import {
  classifyError,
  ErrorClass,
  levelFor,
} from '../../../libs/utils/error-class';

const logger = Logger.getInstance({
  service: 'knowledge_base.utils',
});

// Max storage uploads (and placeholder round-trips) in flight at once for a
// single batch. Bounds load on the storage service while ensuring one large
// file never serializes the whole batch behind it.
export const UPLOAD_STORAGE_CONCURRENCY = 5;

// Completes "PipesHub tried to ..." in the message a failed file carries.
const INDEX_OPERATION = 'add this file to the knowledge base';

const axiosInstance = axios.create({
  maxRedirects: 0,
});
// Created at import, possibly before index.ts instruments the default instance; a no-op if it inherited that.
installUpstreamLogging(axiosInstance);

export interface StorageResponseMetadata {
  documentId: string;
  documentName: string;
}

export interface PlaceholderResult extends StorageResponseMetadata {
  // Lazy upload starter for the signed-URL (S3/Azure) path. Returning a thunk
  // instead of an already-running promise lets the caller bound how many
  // uploads run at once — the PUT only begins when `upload()` is invoked.
  upload?: () => Promise<void>;
  redirectUrl?: string;
}

/**
 * File metadata structure used during upload processing
 */
export interface FileUploadMetadata {
  file: FileBufferInfo;
  filePath: string;
  fileName: string;
  extension: string | null;
  correctMimeType: string;
  key: string;
  webUrl: string;
  validLastModified: number;
  size: number;
}

/**
 * Combined placeholder result with metadata for background processing
 */
export interface PlaceholderResultWithMetadata {
  placeholderResult: PlaceholderResult;
  metadata: FileUploadMetadata;
}

/**
 * Processed file structure sent to Python service
 */
export interface ProcessedFile {
  record: IRecordDocument;
  fileRecord: IFileRecordDocument;
  filePath: string;
  lastModified: number;
}

/**
 * The name the user picked, extension included. recordName has the extension
 * stripped, and names that differ only by extension may live side by side, so a
 * message naming recordName alone is ambiguous.
 */
export const displayFileName = (pf: ProcessedFile): string => {
  const base = pf.filePath.split(/[\\/]/).pop();
  if (base) return base;
  const ext = pf.fileRecord.extension;
  return ext ? `${pf.record.recordName}.${ext}` : pf.record.recordName;
};

/**
 * Creates a placeholder document and returns metadata.
 * If a redirect URL is provided (for direct upload), returns an upload promise that must be awaited.
 * Event publishing is handled by Python service after all uploads complete.
 */
// A per-file failure reaches the uploader's screen: at most this many characters of it.
const MAX_UPLOAD_ERROR_LENGTH = 300;

/**
 * What a failed file's upload tells the uploader: the server's own message
 * (`response.data.error.message`, then `response.data.message`), else the
 * error's message, else `fallback`. Only a non-empty string is taken, its
 * whitespace collapsed and its length capped, so no object, stack or page body
 * reaches the client.
 */
export const uploadErrorMessage = (err: unknown, fallback: string): string => {
  const data: unknown = (
    err as { response?: { data?: unknown } } | null | undefined
  )?.response?.data;
  const body =
    typeof data === 'object' && data !== null
      ? (data as { error?: { message?: unknown }; message?: unknown })
      : undefined;
  const candidates = [
    body?.error?.message,
    body?.message,
    err instanceof Error ? err.message : undefined,
  ];
  for (const candidate of candidates) {
    if (typeof candidate !== 'string') continue;
    const text = candidate.replace(/\s+/g, ' ').trim();
    if (text !== '') {
      return text.length > MAX_UPLOAD_ERROR_LENGTH
        ? `${text.slice(0, MAX_UPLOAD_ERROR_LENGTH - 1)}…`
        : text;
    }
  }
  return fallback;
};

export const createPlaceholderDocument = async (
  req: AuthenticatedUserRequest,
  file: FileBufferInfo,
  documentName: string,
  isVersionedFile: boolean,
  keyValueStoreService: KeyValueStoreService,
  defaultConfig: DefaultStorageConfig,
  // Scoped STORAGE_TOKEN minted by the caller. We hit the INTERNAL storage route
  // (service-to-service) rather than the user-facing /upload route, so these
  // per-file byte transfers aren't gated by the user-facing API rate limiter and
  // the user route can stay locked down against abuse.
  storageToken: string,
  // Tags the document so the KB delete's storage release finds it even when no record was made for it.
  kbId?: string,
): Promise<PlaceholderResult> => {
  // Storage trims the name and fails on an empty one with a 500, which tells the user nothing.
  if (!getFilenameWithoutExtension(documentName).trim()) {
    throw new BadRequestError(
      'The file name is blank. Rename the file and upload it again.',
    );
  }
  // Read inside the try, so a failed endpoint read is logged like a failed upload.
  let storageUrl = '';
  let created: { _id?: string; documentName?: string } | undefined;
  try {
    storageUrl = await storedServiceEndpoint(
      keyValueStoreService,
      'storage',
      defaultConfig.endpoint,
    );
    const formData = new FormData();
    formData.append('file', file.buffer, {
      filename: file.originalname,
      contentType: file.mimetype,
    });
    formData.append(
      'documentPath',
      `PipesHub/KnowledgeBase/private/${req.user?.userId}`,
    );
    formData.append('isVersionedFile', isVersionedFile.toString());
    formData.append('documentName', getFilenameWithoutExtension(documentName));
    if (kbId) {
      formData.append('customMetadata[0][key]', 'connectorId');
      formData.append('customMetadata[0][value]', kbId);
    }

    const response = await axiosInstance.post(
      `${storageUrl}/api/v1/document/internal/upload`,
      formData,
      {
        headers: {
          ...formData.getHeaders(),
          Authorization: `Bearer ${storageToken}`,
        },
      },
    );

    // Direct upload successful, no redirect needed
    created = response.data as typeof created;
  } catch (error: unknown) {
    // Storage answers a large file with a redirect to a signed URL, which axios
    // raises as an error.
    const redirect = axios.isAxiosError(error) ? error.response : undefined;
    if (redirect?.status === HTTP_STATUS.PERMANENT_REDIRECT) {
      const headers = redirect.headers as Record<string, unknown>;
      const redirectUrl: unknown = headers.location;
      const documentId: unknown = headers['x-document-id'];
      // Without both of these there is nowhere to send the file and nothing to
      // clean up afterwards, so treat the answer as a failed upload.
      if (
        typeof redirectUrl !== 'string' ||
        redirectUrl.trim() === '' ||
        typeof documentId !== 'string' ||
        documentId.trim() === ''
      ) {
        logger.error(
          'Storage asked for a direct upload but did not say where',
          {
            hasLocation:
              typeof redirectUrl === 'string' && redirectUrl.trim() !== '',
            hasDocumentId:
              typeof documentId === 'string' && documentId.trim() !== '',
          },
        );
        if (typeof documentId === 'string' && documentId.trim() !== '') {
          await abortDirectUpload(storageUrl, storageToken, documentId, logger);
        }
        throw new Error(STORAGE_WRITE_FAILED_MESSAGE);
      }
      const docNameHeader = headers['x-document-name'];
      const rawDocName = typeof docNameHeader === 'string' ? docNameHeader : '';
      let documentName: string;
      try {
        documentName = decodeURIComponent(rawDocName);
      } catch {
        documentName = rawDocName;
      }

      // Return placeholder info with a LAZY upload starter. The caller invokes
      // `upload()` under a concurrency limit, so the byte transfer to the signed
      // URL only begins when a slot is free — not eagerly here (which would let
      // a whole batch's PUTs run unbounded).
      return {
        documentId,
        documentName,
        redirectUrl,
        upload: async () => {
          try {
            await uploadFileToSignedUrl(
              file.buffer,
              file.mimetype,
              redirectUrl,
              documentId,
            );
          } catch (uploadError: unknown) {
            // Storage removes the placeholder only if it confirms the file never arrived.
            await abortDirectUpload(
              storageUrl,
              storageToken,
              documentId,
              logger,
            );
            // uploadFileToSignedUrl logged the refusal's status.
            const azureHeaderMissing =
              (uploadError as { cause?: { vendorCode?: unknown } }).cause
                ?.vendorCode === 'MissingRequiredHeader';
            throw withCause(
              new Error(
                azureHeaderMissing
                  ? AZURE_DIRECT_UPLOAD_HEADER_MESSAGE
                  : STORAGE_WRITE_FAILED_MESSAGE,
              ),
              uploadError,
            );
          }
        },
      };
    } else {
      const errorClass = classifyError(error);
      logger[levelFor(errorClass)]('Error creating placeholder document', {
        status: axios.isAxiosError(error) ? error.response?.status : undefined,
        error_class: errorClass,
        // Our own failure (the endpoint read, a bug) needs its stack.
        ...(errorClass === 'internal' ? { error } : {}),
      });
      // Storage's own error body is written for the uploader; a refused
      // connection or a proxy's page would put our hosts on their screen.
      const storageMessage = axios.isAxiosError(error)
        ? (
            error.response?.data as
              | { error?: { message?: unknown } }
              | undefined
          )?.error?.message
        : undefined;
      if (typeof storageMessage === 'string' && storageMessage !== '') {
        throw error;
      }
      throw withCause(new Error(STORAGE_WRITE_FAILED_MESSAGE), error);
    }
  }
  if (!created?._id) {
    // Nothing to attach a record to, so the file is not saved as far as the
    // person uploading is concerned.
    logger.error('Storage saved the file but returned no document id');
    throw new Error(STORAGE_WRITE_FAILED_MESSAGE);
  }
  return {
    documentId: created._id,
    documentName: created.documentName ?? documentName,
  };
};

/**
 * Uploads file buffer to a signed URL (S3/Azure direct upload) in background.
 * This function does NOT publish events - event publishing is handled by Python service.
 * Returns a promise that resolves when upload completes.
 */
export const uploadFileToSignedUrl = async (
  buffer: Buffer,
  mimetype: string,
  redirectUrl: string,
  documentId: string,
): Promise<void> => {
  let status: number | undefined;
  try {
    const headers: Record<string, string> = {
      'Content-Length': buffer.length.toString(),
    };
    // Azure Put Blob rejects a request without the blob type. S3's direct-upload
    // URL is signed without ContentType, so only Azure gets that header too.
    const query = new URL(redirectUrl).searchParams;
    if (query.has('sv') && query.has('sig')) {
      headers['x-ms-blob-type'] = 'BlockBlob';
      headers['Content-Type'] =
        mimetype !== '' ? mimetype : 'application/octet-stream';
    }
    const response = await fetch(redirectUrl, {
      method: 'PUT',
      body: new Uint8Array(buffer),
      headers,
    });
    status = response.status;
    if (!response.ok) {
      // The vendor's body quotes the signed request (bucket path, file name): it is never read.
      const vendorCode = response.headers.get('x-ms-error-code');
      await response.body?.cancel();
      throw withCause(new Error('Upload to the signed URL was refused'), {
        status,
        // Azure's short error code, never its message.
        ...(vendorCode !== null && { vendorCode }),
      });
    }
    logger.debug('File uploaded to storage successfully', {
      documentId,
      status,
    });
  } catch (error: unknown) {
    logger.warn('File upload to signed URL failed', {
      status,
      error_class: classifyError(error),
    });
    throw error;
  }
};

/** Why a batch's indexing step failed: sets the batch line's level. */
export interface UploadBatchFailure {
  status?: number;
  error_class: ErrorClass;
  error?: unknown;
}

/**
 * Writes an upload batch's one `kb.upload.batch.end` line from the totals of
 * its `done` summary: INFO, or the indexing failure's level.
 */
export const logUploadBatchEnd = (
  logger: Logger,
  totals: { files: number; succeeded: number; failed: number },
  startedAt: number,
  failure?: UploadBatchFailure,
): void => {
  logger[failure ? levelFor(failure.error_class) : 'info'](
    'kb.upload.batch.end',
    {
      outcome:
        totals.failed === 0
          ? 'success'
          : totals.succeeded > 0
            ? 'partial'
            : 'failure',
      ...totals,
      duration_ms: Date.now() - startedAt,
      ...failure,
    },
  );
};

/** Writes a single per-file outcome to the upload SSE response stream. */
export type UploadStreamPublish = (
  event: 'file:succeeded' | 'file:failed',
  data: Record<string, unknown>,
) => void;

/**
 * Uploads the accepted files to storage, creates their records via the indexing
 * service, and STREAMS a terminal per-file event for each (success or failure)
 * through `publish`. Returns the batch's succeeded/failed counts, and why
 * indexing failed when it did, so the caller can emit a final `done` summary
 * and the batch line. Runs inline within the streaming upload
 * request (no longer fire-and-forget).
 */
export const processUploadsInBackground = async (
  placeholderResults: PlaceholderResultWithMetadata[],
  orgId: string,
  kbId: string,
  currentTime: number,
  pythonServiceUrl: string,
  headers: Record<string, string>,
  logger: Logger,
  publish: UploadStreamPublish,
  grantScope: KbUploadGrantScope,
  // Removes the storage documents of files that end up without a record.
  cleanup?: UploadCleanup,
): Promise<{
  succeeded: number;
  failed: number;
  failure?: UploadBatchFailure;
}> => {
  // Track successful and failed files separately
  const successfulResults: PlaceholderResultWithMetadata[] = [];
  const failedResults: Array<{
    result: PlaceholderResultWithMetadata;
    error: string;
  }> = [];

  // The file extension (lower-case, no dot) so the client can show the file
  // type / icon for a row even before the records list reloads.
  const extOf = (filePath: string, fileName: string): string | undefined =>
    getFileExtension(filePath) ?? getFileExtension(fileName) ?? undefined;

  const publishFailure = (
    meta: { key: string; fileName: string; filePath: string },
    message: string,
    stage: 'upload' | 'index',
    reason?: string,
  ): void => {
    publish('file:failed', {
      recordId: meta.key,
      fileName: meta.fileName,
      filePath: meta.filePath,
      extension: extOf(meta.filePath, meta.fileName),
      errors: [message],
      stage,
      ...(reason ? { reason } : {}),
    });
  };

  const publishSuccess = (meta: {
    key: string;
    fileName: string;
    filePath: string;
  }): void => {
    publish('file:succeeded', {
      recordId: meta.key,
      fileName: meta.fileName,
      filePath: meta.filePath,
      extension: extOf(meta.filePath, meta.fileName),
    });
  };

  // Batch outcome counts, returned to the caller for the final `done` summary.
  let batchSucceeded = 0;
  let batchFailed = 0;
  let failure: UploadBatchFailure | undefined;
  const unreferenced: string[] = [];
  const unknownOutcome: string[] = [];

  try {
    // STEP 1: Upload files to storage with BOUNDED CONCURRENCY. Previously this
    // ran strictly sequentially, so a single large file (e.g. 100 MB) stalled
    // every smaller file behind it. Now up to UPLOAD_STORAGE_CONCURRENCY uploads
    // run at once; the big file occupies one slot while the rest keep flowing.
    await mapWithConcurrency(
      placeholderResults,
      UPLOAD_STORAGE_CONCURRENCY,
      async (result) => {
        const { placeholderResult } = result;

        if (placeholderResult.upload) {
          try {
            await placeholderResult.upload();
            successfulResults.push(result);
            logger.debug('Background upload completed', {
              documentId: placeholderResult.documentId,
            });
          } catch (uploadError: any) {
            failedResults.push({
              result,
              error: uploadErrorMessage(uploadError, 'Upload failed'),
            });
            logger.debug('Background upload failed', {
              error_class: classifyError(uploadError),
            });
            // Continue with other files even if one fails.
          }
        } else {
          // File was already uploaded directly (no redirect).
          successfulResults.push(result);
        }
      },
    );

    // Per-file storage-upload failures → stream as `file:failed` (stage upload).
    for (const fr of failedResults) {
      publishFailure(fr.result.metadata, fr.error, 'upload');
    }

    // Nothing to index if every upload failed.
    if (successfulResults.length === 0) {
      batchFailed = failedResults.length;
      return { succeeded: batchSucceeded, failed: batchFailed };
    }

    // Build records with storage info using proper types - only for successful files
    const processedFiles: ProcessedFile[] = successfulResults.map((result) => {
      const { placeholderResult, metadata } = result;
      const { extension, correctMimeType, key, webUrl, validLastModified, size } = metadata;

      const record: IRecordDocument = {
        _key: key,
        orgId: orgId,
        recordName: placeholderResult.documentName,
        externalRecordId: placeholderResult.documentId,
        recordType: RECORD_TYPE.FILE,
        origin: ORIGIN_TYPE.UPLOAD,
        connectorId: kbId,
        createdAtTimestamp: currentTime,
        updatedAtTimestamp: currentTime,
        sourceCreatedAtTimestamp: validLastModified,
        sourceLastModifiedTimestamp: validLastModified,
        isDeleted: false,
        isArchived: false,
        indexingStatus: INDEXING_STATUS.QUEUED,
        version: 1,
        webUrl: webUrl,
        mimeType: correctMimeType,
        sizeInBytes: size,
      };

      const fileRecord: IFileRecordDocument = {
        _key: key,
        orgId: orgId,
        name: placeholderResult.documentName,
        isFile: true,
        extension: extension,
        mimeType: correctMimeType,
        sizeInBytes: size,
        webUrl: webUrl,
      };

      return {
        record,
        fileRecord,
        filePath: metadata.filePath,
        lastModified: validLastModified,
      };
    });

    // STEP 5: Call Python service with only successful files
    // The connector never accepts a storage document id from a request body.
    // It uses only the ids in this grant: the documents this request just
    // created, bound to the org, user, KB and folder.
    const grant = signKbUploadGrant({
      secret: grantScope.secret,
      orgId,
      userId: grantScope.userId,
      kbId,
      folderId: grantScope.folderId,
      documents: processedFiles.map((pf) => ({
        recordKey: pf.record._key,
        documentId: pf.record.externalRecordId,
        mimeType: pf.record.mimeType ?? '',
        extension: pf.fileRecord.extension ?? '',
      })),
    });

    const connectorCommandOptions = {
      uri: pythonServiceUrl,
      method: HttpMethod.POST,
      headers: {
        ...headers,
        'Content-Type': 'application/json',
      },
      body: {
        files: processedFiles,
        grant,
      },
    };

    const connectorCommand = new ConnectorServiceCommand(connectorCommandOptions);
    const response = await connectorCommand.execute();

    if (response.statusCode === 200 || response.statusCode === 201) {
      // Python may partially fail: a 200 can still name files it could not
      // create or skipped. Split the batch so we only report the records that
      // truly succeeded as processed, and report the rest as failed — instead
      // of claiming success for every file.
      type OutcomeLists = {
        failedFiles?: unknown;
        failedRecordKeys?: unknown;
        skippedFiles?: unknown;
      };
      const responseBody = (response.data ?? {}) as OutcomeLists & {
        data?: OutcomeLists;
      };
      const listOf = (field: keyof OutcomeLists): unknown[] | undefined => {
        const top = responseBody[field];
        if (Array.isArray(top)) return top as unknown[];
        const nested = responseBody.data?.[field];
        return Array.isArray(nested) ? (nested as unknown[]) : undefined;
      };
      const nonEmpty = (v: unknown): v is string =>
        typeof v === 'string' && v.length > 0;

      // One upload can hold two files with the same path (the same name twice),
      // so outcomes are matched by record key. A path names a file only when no
      // other file in the batch has it; an ambiguous path-only entry matches
      // nothing, which keeps both storage documents rather than purging the
      // one a created record points at.
      const pathCounts = new Map<string, number>();
      for (const pf of processedFiles) {
        pathCounts.set(pf.filePath, (pathCounts.get(pf.filePath) ?? 0) + 1);
      }
      const keyOfUniquePath = (path: unknown): string | undefined =>
        nonEmpty(path) && pathCounts.get(path) === 1
          ? processedFiles.find((pf) => pf.filePath === path)?.record._key
          : undefined;

      const failedKeyList = listOf('failedRecordKeys');
      const failedKeys = new Set<string>(
        failedKeyList
          ? failedKeyList.filter(nonEmpty)
          : (listOf('failedFiles') ?? []).map(keyOfUniquePath).filter(nonEmpty),
      );

      // Skipped: a record with the same name already exists in the target
      // location, or an earlier file in this batch took the name.
      const skippedKeys = new Set<string>(
        (listOf('skippedFiles') ?? [])
          .map((s: unknown) => {
            if (s === null || typeof s !== 'object') return keyOfUniquePath(s);
            const entry = s as { recordKey?: unknown; filePath?: unknown };
            return nonEmpty(entry.recordKey)
              ? entry.recordKey
              : keyOfUniquePath(entry.filePath);
          })
          .filter(nonEmpty),
      );

      const pythonFailedFiles = processedFiles.filter((pf) =>
        failedKeys.has(pf.record._key),
      );
      const pythonSkippedFiles = processedFiles.filter(
        (pf) =>
          !failedKeys.has(pf.record._key) && skippedKeys.has(pf.record._key),
      );
      const succeededFiles = processedFiles.filter(
        (pf) =>
          !failedKeys.has(pf.record._key) && !skippedKeys.has(pf.record._key),
      );

      // Stream a terminal per-file event for every file in this batch: success
      // for the records that were created, failure for the ones the server
      // could not create, and a duplicate-name failure for the skipped ones.
      for (const pf of succeededFiles) {
        publishSuccess({
          key: pf.record._key,
          fileName: pf.record.recordName,
          filePath: pf.filePath,
        });
      }
      for (const pf of pythonFailedFiles) {
        publishFailure(
          {
            key: pf.record._key,
            fileName: pf.record.recordName,
            filePath: pf.filePath,
          },
          'Server failed to create this record',
          'index',
        );
      }
      for (const pf of pythonSkippedFiles) {
        publishFailure(
          {
            key: pf.record._key,
            fileName: pf.record.recordName,
            filePath: pf.filePath,
          },
          `A file named "${displayFileName(pf)}" already exists in this location; it was skipped.`,
          'index',
          'DUPLICATE_NAME',
        );
      }

      for (const pf of [...pythonFailedFiles, ...pythonSkippedFiles]) {
        unreferenced.push(pf.record.externalRecordId);
      }
      batchSucceeded = succeededFiles.length;
      batchFailed =
        failedResults.length +
        pythonFailedFiles.length +
        pythonSkippedFiles.length;
    } else {
      failure = {
        status: response.statusCode,
        error_class: classifyError(response.statusCode),
      };

      // Whole indexing request failed → every uploaded record failed (index).
      const indexFailure = handleBackendError(
        response,
        INDEX_OPERATION,
      ).message;
      for (const pf of processedFiles) {
        publishFailure(
          {
            key: pf.record._key,
            fileName: pf.record.recordName,
            filePath: pf.filePath,
          },
          indexFailure,
          'index',
        );
      }
      // A 4xx means the service refused before writing any record; anything else may have written some.
      const refused =
        response.statusCode >= 400 &&
        response.statusCode < 500 &&
        response.statusCode !== 408 &&
        response.statusCode !== 429;
      for (const pf of processedFiles) {
        (refused ? unreferenced : unknownOutcome).push(
          pf.record.externalRecordId,
        );
      }
      batchSucceeded = 0;
      batchFailed = failedResults.length + processedFiles.length;
    }
  } catch (error: any) {
    failure = { error_class: classifyError(error), error };

    // Catastrophic failure after uploads succeeded → mark the uploaded-but-
    // unindexed files as failed (storage-upload failures were already streamed).
    const indexFailure = handleBackendError(error, INDEX_OPERATION).message;
    for (const result of successfulResults) {
      publishFailure(result.metadata, indexFailure, 'index');
      unknownOutcome.push(result.placeholderResult.documentId);
    }
    batchSucceeded = 0;
    batchFailed = failedResults.length + successfulResults.length;
    // Don't rethrow — every file's outcome has already been streamed.
  }

  if (cleanup && (unreferenced.length > 0 || unknownOutcome.length > 0)) {
    await withinCleanupBudget(
      Promise.all([
        cleanup.purgeUnreferenced(unreferenced),
        cleanup.abandon(unknownOutcome),
      ]).then(() => undefined),
      logger,
    );
  }

  return failure
    ? { succeeded: batchSucceeded, failed: batchFailed, failure }
    : { succeeded: batchSucceeded, failed: batchFailed };
};

// NOTE: getFilenameWithoutExtension now lives in libs/utils/file-extension.util.ts
// (canonical last-dot derivation, safe for names with no real extension).

/**
 * Legacy function for backward compatibility.
 * Creates placeholder and returns metadata.
 * For new code, use createPlaceholderDocument and handle uploads separately.
 */
export const saveFileToStorageAndGetDocumentId = async (
  req: AuthenticatedUserRequest,
  file: FileBufferInfo,
  documentName: string,
  isVersionedFile: boolean,
  _record: IRecordDocument,
  _fileRecord: IFileRecordDocument,
  keyValueStoreService: KeyValueStoreService,
  defaultConfig: DefaultStorageConfig,
  _recordRelationService: RecordRelationService,
  storageToken: string,
): Promise<StorageResponseMetadata> => {
  const result = await createPlaceholderDocument(
    req,
    file,
    documentName,
    isVersionedFile,
    keyValueStoreService,
    defaultConfig,
    storageToken,
  );

  // If a signed-URL upload is pending, start and await it (backward compat).
  if (result.upload) {
    await result.upload();
  }

  return {
    documentId: result.documentId,
    documentName: result.documentName,
  };
};

interface StoredDocumentInfo {
  _id?: string;
  documentName?: string;
  extension?: string;
  isVersionedFile?: boolean;
  sizeInBytes?: number;
  versionHistory?: unknown[];
}

export interface NextVersionResult extends StorageResponseMetadata {
  /**
   * Puts the bytes the new file replaced back, for a caller whose record
   * update then failed.
   */
  restorePrevious?: () => Promise<void>;
}

const IN_PLACE_RETRY_MS = 500;

const readStoredBuffer = async (
  storageUrl: string,
  documentId: string,
  storageToken: string,
): Promise<Buffer> => {
  const response = await axiosInstance.get<ArrayBuffer>(
    `${storageUrl}/api/v1/document/internal/${documentId}/buffer`,
    {
      headers: { Authorization: `Bearer ${storageToken}` },
      responseType: 'arraybuffer',
      maxContentLength: BUFFER_WRITE_MAX_BYTES,
    },
  );
  return Buffer.from(response.data);
};

// axios stops a read past `maxContentLength` with this error and no response.
const exceededReadCap = (error: unknown): boolean =>
  axios.isAxiosError(error) &&
  !error.response &&
  /maxContentLength/.test(error.message);

const bareExtension = (ext: string | undefined): string =>
  (ext ?? '').trim().replace(/^\./, '').toLowerCase();

const putStoredBuffer = async (
  storageUrl: string,
  documentId: string,
  storageToken: string,
  buffer: Buffer,
  filename: string,
  contentType: string,
): Promise<void> => {
  const put = async (): Promise<void> => {
    const formData = new FormData();
    formData.append('file', buffer, { filename, contentType });
    await axiosInstance.put(
      `${storageUrl}/api/v1/document/internal/${documentId}/buffer`,
      formData,
      {
        headers: {
          ...formData.getHeaders(),
          Authorization: `Bearer ${storageToken}`,
        },
      },
    );
  };
  try {
    await put();
  } catch (error) {
    // Storage answers 503 when the write meets another on the same path (a folder move, say). The write
    // replaces the whole file, so one more try is safe; a second 503 is the caller's to retry.
    const status = (error as { response?: { status?: number } }).response
      ?.status;
    if (status !== HTTP_STATUS.SERVICE_UNAVAILABLE) {
      throw error;
    }
    await new Promise((resolve) => setTimeout(resolve, IN_PLACE_RETRY_MS));
    await put();
  }
};

/**
 * Replaces the bytes of a document that keeps no versions, in place. The
 * stored document keeps its name and extension, so a file of another
 * extension is refused as storage refuses one for a new version.
 */
const replaceStoredFile = async (
  storageUrl: string,
  file: FileBufferInfo,
  document: StoredDocumentInfo,
  documentId: string,
  storageToken: string,
): Promise<NextVersionResult> => {
  const uploadedExtension = path.extname(file.originalname);
  if (bareExtension(uploadedExtension) !== bareExtension(document.extension)) {
    throw new BadRequestError(
      `Uploaded file extension ${uploadedExtension} does not match the original document extension ${document.extension ?? ''}`,
    );
  }
  // Both the new bytes and the old ones (put back if the record update fails) go through the buffer
  // route, which takes no more than this.
  const tooLarge = (): LargePayloadError =>
    new LargePayloadError(
      `This file keeps no versions, so it is replaced in place, which works only for files up to ${BUFFER_WRITE_MAX_BYTES / (1024 * 1024)} MB. Upload it as a new file instead.`,
    );
  if (
    Math.max(file.buffer.length, document.sizeInBytes ?? 0) >
    BUFFER_WRITE_MAX_BYTES
  ) {
    throw tooLarge();
  }
  // The record update comes after this write; read the old bytes first so a failed update can restore them.
  // `sizeInBytes` is the row's word, not the object's, so the read itself is capped: a backup the restore
  // could not write back is refused before anything is replaced.
  let previousBytes: Buffer;
  try {
    previousBytes = await readStoredBuffer(
      storageUrl,
      documentId,
      storageToken,
    );
  } catch (error) {
    if (exceededReadCap(error)) throw tooLarge();
    throw error;
  }
  await putStoredBuffer(
    storageUrl,
    documentId,
    storageToken,
    file.buffer,
    file.originalname,
    file.mimetype,
  );
  return {
    documentId: document._id ?? documentId,
    documentName: document.documentName ?? file.originalname,
    restorePrevious: async () => {
      // Another update may have replaced the file since: its bytes are left alone, not overwritten by ours.
      const current = await readStoredBuffer(
        storageUrl,
        documentId,
        storageToken,
      );
      if (!current.equals(file.buffer)) {
        logger.warn('Not restoring a file replaced again since', {
          documentId,
        });
        return;
      }
      await putStoredBuffer(
        storageUrl,
        documentId,
        storageToken,
        previousBytes,
        file.originalname,
        file.mimetype,
      );
    },
  };
};

/**
 * Makes the version before `added` the current file again. Storage keeps it:
 * it saves the replaced file as a version of its own before it adds one.
 */
const restoreVersionBefore = async (
  storageUrl: string,
  documentId: string,
  storageToken: string,
  added: number,
): Promise<void> => {
  const headers = { Authorization: `Bearer ${storageToken}` };
  const url = `${storageUrl}/api/v1/document/internal/${documentId}`;
  const current = await axiosInstance.get<StoredDocumentInfo>(url, { headers });
  if (current.data.versionHistory?.length !== added + 1) {
    // Another update may have replaced the file since: its version stays the current one.
    logger.warn('Not restoring a file replaced again since', { documentId });
    return;
  }
  await axiosInstance.post(
    `${url}/rollBack`,
    { version: added - 1, note: 'The record update was refused' },
    { headers },
  );
};

/**
 * Stores `file` as the document's next version. A document created without
 * versions (`isVersioned: false`) has none to add, so its file is replaced in
 * place instead.
 */
export const uploadNextVersionToStorage = async (
  _req: AuthenticatedUserRequest,
  file: FileBufferInfo,
  documentId: string,
  keyValueStoreService: KeyValueStoreService,
  defaultConfig: DefaultStorageConfig,
  // Scoped STORAGE_TOKEN — go through the INTERNAL storage route (see
  // createPlaceholderDocument) instead of forwarding the user's token.
  storageToken: string,
): Promise<NextVersionResult> => {
  const formData = new FormData();

  // Add the file with proper metadata
  formData.append('file', file.buffer, {
    filename: file.originalname,
    contentType: file.mimetype,
  });

  const storageUrl = await storedServiceEndpoint(
    keyValueStoreService,
    'storage',
    defaultConfig.endpoint,
  );

  // A failure propagates unlogged: its call line has the status, and the caller reports it once.
  try {
    const response = await axiosInstance.post(
      `${storageUrl}/api/v1/document/internal/${documentId}/uploadNextVersion`,
      formData,
      {
        headers: {
          ...formData.getHeaders(),
          Authorization: `Bearer ${storageToken}`,
        },
      },
    );

    const stored = response.data as StoredDocumentInfo | undefined;
    const added = (stored?.versionHistory?.length ?? 0) - 1;
    return {
      documentId: response.data?._id,
      documentName: response.data?.documentName,
      ...(added > 0 && {
        restorePrevious: () =>
          restoreVersionBefore(storageUrl, documentId, storageToken, added),
      }),
    };
  } catch (error) {
    const status = (error as { response?: { status?: number } }).response
      ?.status;
    if (status === HTTP_STATUS.BAD_REQUEST) {
      // Storage refuses a new version of an unversioned document with a 400 that shares its status with
      // other refusals, so the document itself says which this is.
      let document: StoredDocumentInfo | undefined;
      try {
        const info = await axiosInstance.get(
          `${storageUrl}/api/v1/document/internal/${documentId}`,
          { headers: { Authorization: `Bearer ${storageToken}` } },
        );
        document = info.data as StoredDocumentInfo | undefined;
      } catch (lookupError) {
        // A document storage answers for but won't describe leaves its own refusal standing; a storage that can't
        // answer (5xx, unreachable) is reported as such, never hidden behind that refusal.
        const lookupStatus = (lookupError as { response?: { status?: number } })
          .response?.status;
        // A 401 or 403 refuses our scoped token, so it is passed on to be answered as our failure.
        if (
          lookupStatus !== undefined &&
          lookupStatus < 500 &&
          lookupStatus !== 401 &&
          lookupStatus !== 403
        ) {
          throw error;
        }
        throw lookupError;
      }
      if (document && !document.isVersionedFile) {
        return replaceStoredFile(
          storageUrl,
          file,
          document,
          documentId,
          storageToken,
        );
      }
    }
    throw error;
  }
};
