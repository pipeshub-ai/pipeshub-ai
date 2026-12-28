import { setUntrustedContentHeaders } from '../../../libs/utils/untrusted-content.utils';
import { getDocumentRepository } from '../../../libs/repositories/document';
import { isValidId } from '../../../libs/repositories/ids';
import { NextFunction, Response } from 'express';
import {
  BadRequestError,
  InternalServerError,
  NotFoundError,
  PreconditionFailedError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { StorageValidationError } from '../../../libs/errors/storage.errors';
import { localEtagOf, normalizeEtag } from './storage-fingerprint';
import { Logger } from '../../../libs/services/logger.service';
import { releaseOnClientClose } from '../../../libs/utils/release-on-close';
import { getMimeType } from '../mimetypes/mimetypes';
import {
  Document,
  FilePayload,
  StorageServiceResponse,
  StorageVendor,
} from '../types/storage.service.types';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import {
  ErrorMetadata,
  withCause,
  withLogMessage,
} from '../../../libs/errors/base.error';
import { classifyError, levelFor } from '../../../libs/utils/error-class';
import { storageCause } from '../providers/vendor-failure';
import { createReadStream } from 'fs';
import {
  STORAGE_WRITE_FAILED_MESSAGE,
  storageEtcdPaths,
} from '../constants/constants';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { parseKvObject } from '../../../libs/utils/kv-object.utils';
import fs from 'fs';
import { StorageServiceAdapter } from '../adapter/base-storage.adapter';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';

const logger = Logger.getInstance({
  service: 'storage',
});

/**
 * A 503 for storage that failed us, with the vendor's status and code as its cause: the error
 * middleware's line then says why, and the vendor's text (paths, buckets) never leaves.
 */
export const storageUnavailable = (
  message: string,
  failure: unknown,
): ServiceUnavailableError =>
  withCause(new ServiceUnavailableError(message), storageCause(failure));

/**
 * A document name as an HTTP header value: printable ASCII is sent as it is, anything else (and `%`) percent-encoded,
 * so that `decodeURIComponent` gives the name back. A header cannot carry most other characters at all.
 */
export const documentNameHeader = (name: string): string =>
  // Through UTF-8 first: `encodeURIComponent` throws on half a surrogate pair.
  Buffer.from(name, 'utf8')
    .toString('utf8')
    .replace(/[^\x20-\x24\x26-\x7e]+/g, (run) => encodeURIComponent(run));

/** Write a file to the storage vendor, or fail with a message the uploader can act on. */
export async function writeToStorage(
  adapter: StorageServiceAdapter,
  payload: FilePayload,
): Promise<StorageServiceResponse<string>> {
  let response: StorageServiceResponse<string>;
  try {
    response = await adapter.uploadDocumentToStorageService(payload);
  } catch (error) {
    // A path the store cannot hold is the caller's to change, not an outage.
    if (error instanceof StorageValidationError) throw error;
    throw storageUnavailable(STORAGE_WRITE_FAILED_MESSAGE, error);
  }
  if (response.statusCode !== HTTP_STATUS.OK || !response.data) {
    throw storageUnavailable(STORAGE_WRITE_FAILED_MESSAGE, {
      statusCode: response.statusCode,
    });
  }
  return response;
}

// Interface for document storage info response
// A plain row. Writes go through the document repository, never the row.
export interface DocumentInfoResponse {
  document: Document;
}

export function encodeRFC5987(str: string): string {
  return encodeURIComponent(str)
    .replace(/'/g, '%27')
    .replace(/\(/g, '%28')
    .replace(/\)/g, '%29')
    .replace(/\*/g, '%2A');
}

/** The longest name a download is saved under, extension included (UTF-16 units, as the validators count). */
export const DOWNLOAD_NAME_MAX_LENGTH = 255;

/** `name` without control characters (CR/LF), double quotes as `_` (what browsers saved them as on the stream download), trimmed. */
function strippedName(name: string): string {
  return (
    name
      // eslint-disable-next-line no-control-regex
      .replace(/[\u0000-\u001f\u007f]/g, '')
      .replace(/"/g, '_')
      .trim()
  );
}

/** `text` cut to `max` UTF-16 units, never between the halves of a surrogate pair (an emoji). */
function truncated(text: string, max: number): string {
  if (text.length <= max) return text;
  const end = /[\uD800-\uDBFF]/.test(text.charAt(max - 1)) ? max - 1 : max;
  return text.slice(0, end).trimEnd();
}

/**
 * A record name fit to send as a download's `fileName`: stripped as `downloadBaseName` strips it and at most
 * `DOWNLOAD_NAME_MAX_LENGTH` long. Undefined when nothing is left, so no empty name is ever sent.
 */
export function downloadNameToSend(name: string): string | undefined {
  const clean = truncated(strippedName(name), DOWNLOAD_NAME_MAX_LENGTH);
  return clean === '' ? undefined : clean;
}

/**
 * The name a browser saves a download under, without the stored extension: every provider appends
 * `document.extension` itself, so `report.pdf` stays `report.pdf`, not `report.pdf.pdf`. Control characters
 * (CR/LF) are dropped, double quotes become `_`, and the base is cut so that it and the extension fit `DOWNLOAD_NAME_MAX_LENGTH`.
 * Undefined when nothing is left.
 */
export function downloadBaseName(
  name: string,
  extension: string | undefined,
): string | undefined {
  const clean = strippedName(name);
  const suffix = extension ?? '';
  const base = truncated(
    suffix !== '' && clean.toLowerCase().endsWith(suffix.toLowerCase())
      ? clean.slice(0, -suffix.length)
      : clean,
    Math.max(1, DOWNLOAD_NAME_MAX_LENGTH - suffix.length),
  );
  return base === '' ? undefined : base;
}

async function getDocumentInfoFromDb(
  documentId: string,
  orgId: string,
  lean: boolean,
): Promise<DocumentInfoResponse | undefined> {
  try {
    // Validate documentId is a valid ObjectId
    if (!isValidId(documentId)) {
      throw new NotFoundError('Invalid document ID');
    }

    const document = await getDocumentRepository().getLive(
      orgId,
      documentId,
      lean,
    );

    if (!document) {
      // Callers probe for documents that may be gone (deduplicated content
      // removed with another connector); that is not a server fault.
      throw new NotFoundError('Document not found');
    }
    return { document };
  } catch (error) {
    if (
      error instanceof NotFoundError ||
      error instanceof InternalServerError
    ) {
      throw error;
    }

    throw withCause(
      new InternalServerError('Error fetching document information'),
      error,
    );
  }
}

/**
 * `lean` is for read-only callers: building the full model (schema defaults,
 * casting, change tracking) measured ~20% of gateway CPU under load, and the
 * download path reads a handful of fields and never writes. Callers that
 * compute a write from the row (counters, version lists) need the defaults.
 */
export async function getDocumentInfo(
  req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  next: NextFunction,
  lean = false,
): Promise<DocumentInfoResponse | undefined> {
  try {
    const orgId = requireId(extractOrgId(req), 'organization');
    const documentId = req.params.documentId;

    if (!documentId) {
      throw new NotFoundError('Document ID is required');
    }
    const documentInfo = await getDocumentInfoFromDb(documentId, orgId, lean);
    if (!documentInfo) {
      throw new NotFoundError('Document not found');
    }
    return documentInfo;
  } catch (error) {
    next(error);
    return Promise.reject(error);
  }
}

export function parseBoolean(
  value: string | boolean | undefined | null,
): boolean {
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string') {
    return value.toLowerCase() === 'true';
  }
  return false;
}

export function isValidStorageVendor(vendor: string): vendor is StorageVendor {
  const validStorageTypes = [
    StorageVendor.S3,
    StorageVendor.AzureBlob,
    StorageVendor.Gcs,
    StorageVendor.Local,
  ];
  return validStorageTypes.includes(vendor as StorageVendor);
}

export function getExtension(documentName: string): string {
  // Handle edge cases where documentName is undefined, null or empty
  if (!documentName) {
    return '';
  }

  // Split by dot and get the last element
  const parts = documentName.split('.');

  // If there's no extension (no dots or ends with a dot), return empty string
  if (parts.length <= 1) {
    return '';
  }

  // Return the last element which is the extension
  return parts[parts.length - 1] || '';
}

/**
 * Normalises a file extension so it always starts with a dot.
 * Examples:
 *   normalizeExtension('pdf')   -> '.pdf'
 *   normalizeExtension('.pdf')  -> '.pdf'
 *   normalizeExtension('')      -> ''
 */
export function normalizeExtension(ext: string): string {
  if (!ext) return '';
  return ext.startsWith('.') ? ext : `.${ext}`;
}

/**
 * Returns the org-scoped folder path (without documentId).
 * e.g. 'org1/PipesHub/Finance'  or  'org1/PipesHub'
 */
export function getFullDocumentPath(
  orgId: string,
  documentPath?: string,
): string {
  return documentPath
    ? `${orgId}/PipesHub/${documentPath}`
    : `${orgId}/PipesHub`;
}

/**
 * The folder holding a virtual record's content revisions.
 * e.g. 'org1/PipesHub/record-revisions/vr-1'
 *
 * Not under `records/`: older records are filed flat at `records/{id}`, and a
 * move of one of them into its folder path (move-tree) would carry or collide
 * with revisions stored beneath the same folder.
 */
export function getArtifactSetFolder(
  orgId: string,
  virtualRecordId: string,
): string {
  return getFullDocumentPath(orgId, `record-revisions/${virtualRecordId}`);
}

/**
 * Where one artifact set of a virtual record keeps its files, by the set's key
 * (`artifactSet.rev`): e.g. 'org1/PipesHub/record-revisions/vr-1/0123abcd' for a
 * revision's shared set, '.../vr-1/0123abcd-<writeId>' for a stored write's own.
 */
export function getArtifactSetRoot(
  orgId: string,
  virtualRecordId: string,
  rev: string,
): string {
  return `${getArtifactSetFolder(orgId, virtualRecordId)}/${rev}`;
}

/**
 * Returns the versioned snapshot path for a specific version number.
 * e.g. 'org1/PipesHub/Finance/doc1/versions/v3.pdf'
 */
export function getVersionFilePath(
  rootPath: string,
  version: number,
  extension: string,
): string {
  return `${rootPath}/versions/v${version}${normalizeExtension(extension)}`;
}

/**
 * Returns the "live" (current) file path.
 * versioned:     'org1/.../doc1/current/report.pdf'
 * non-versioned: 'org1/.../doc1/report.pdf'
 */
export function getCurrentFilePath(
  rootPath: string,
  documentName: string,
  extension: string,
  isVersioned: boolean,
): string {
  const ext = normalizeExtension(extension);
  return isVersioned
    ? `${rootPath}/current/${documentName}${ext}`
    : `${rootPath}/${documentName}${ext}`;
}

/**
 * Every file a document keeps in storage: the current one and one per version,
 * each as a document-shaped value a storage adapter can delete. Versions that
 * point at the same place as another copy are listed once.
 */
export function storedCopies(document: Document): Document[] {
  const base: Document =
    typeof (document as { toObject?: () => Document }).toObject === 'function'
      ? (document as unknown as { toObject: () => Document }).toObject()
      : document;
  const locations = [
    {
      s3: base.s3,
      azureBlob: base.azureBlob,
      gcs: base.gcs,
      local: base.local,
    },
    ...(base.versionHistory ?? []).map((version) => ({
      s3: version.s3,
      azureBlob: version.azureBlob,
      gcs: version.gcs,
      local: version.local,
    })),
  ];
  const seen = new Set<string>();
  const copies: Document[] = [];
  for (const location of locations) {
    const key =
      location.s3?.url ??
      location.azureBlob?.url ??
      location.gcs?.url ??
      location.local?.localPath ??
      location.local?.url;
    if (key === undefined || key === '' || seen.has(key)) {
      continue;
    }
    seen.add(key);
    copies.push({ ...base, ...location });
  }
  return copies;
}

/**
 * Returns the root folder path for a document (org + optional sub-path + documentId).
 * e.g. 'org1/PipesHub/Finance/doc1'
 */
export function getDocumentRootPath(
  orgId: string,
  documentId: string,
  documentPath?: string,
  fullDocumentPath?: string,
): string {
  if (fullDocumentPath) {
    return `${fullDocumentPath}/${documentId}`;
  }
  return `${getFullDocumentPath(orgId, documentPath)}/${documentId}`;
}

/**
 * Detects whether a document name still carries a file extension that would be
 * duplicated when `${documentName}${extension}` is reconstructed.
 *
 * The extension of a file is ALWAYS the segment after the LAST dot. A name may
 * legitimately contain earlier dots (e.g. a file literally named
 * `report.docx.png` is stored as documentName `report.docx` + extension `png`),
 * so we must NOT reject a name just because some interior dot-segment looks like
 * a known type. When the real `extension` is known, only flag the genuine
 * double-extension case — the name already ending in `.<extension>`.
 *
 * When `extension` is not provided we fall back to the historical heuristic
 * (last dot-segment maps to a known MIME type) for backward compatibility.
 */
export function hasExtension(
  documentName: string | undefined,
  extension?: string,
): boolean {
  if (!documentName) {
    return false;
  }

  if (extension) {
    const ext = (
      extension.startsWith('.') ? extension.slice(1) : extension
    ).toLowerCase();
    return ext !== '' && documentName.toLowerCase().endsWith(`.${ext}`);
  }

  const lastSegment = documentName.split('.').pop() || '';
  return getMimeType(lastSegment) !== '';
}

/**
 * Validates file extension, MIME type, and document name constraints
 * @param extension - File extension (without leading dot)
 * @param documentName - Document name to validate (should not contain extension or forward slash)
 * @param fileNameForError - File name to use in error messages
 * @throws BadRequestError if validation fails
 */
export function validateFileAndDocumentName(
  extension: string,
  documentName: string | undefined,
  fileNameForError: string,
): void {
  // Validate MIME type support FIRST - most important check
  const mimeType = getMimeType(extension);
  if (mimeType === '') {
    throw new BadRequestError(
      `File "${fileNameForError}" has an unsupported file extension "${extension}". Supported file types include: .pdf, .docx, .xlsx, .csv, .md, .txt, .pptx, .html, .tsv, and images (.png, .jpg, .svg, .webp).`,
    );
  }

  if (documentName?.includes('/')) {
    throw new BadRequestError(
      `File "${fileNameForError}": The document name cannot contain a forward slash.`,
    );
  }
}

export async function createPlaceholderDocument(
  req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  next: NextFunction,
  size: number,
  extension: string,
  originalname?: string,
  storageVendor?: StorageVendor,
): Promise<DocumentInfoResponse | undefined> {
  try {
    const {
      documentName,
      alternateDocumentName,
      documentPath,
      permissions,
      customMetadata,
      isVersionedFile,
    } = req.body as Partial<Document>;
    const orgId = extractOrgId(req);
    const userId = extractUserId(req);

    // Use originalname or documentName for error messages
    const fileNameForError = originalname || documentName || 'the file';

    // Validate file extension, MIME type, and document name constraints
    validateFileAndDocumentName(extension, documentName, fileNameForError);

    const fullDocumentPath = getFullDocumentPath(orgId, documentPath);
    const documentInfo: Partial<Document> = {
      documentName,
      documentPath: fullDocumentPath,
      alternateDocumentName,
      orgId: requireId(orgId, 'organization'),
      isVersionedFile: isVersionedFile,
      permissions: permissions,
      initiatorUserId: userId ? requireId(userId, 'user') : null,
      customMetadata,
      sizeInBytes: size,
      storageVendor: storageVendor ?? StorageVendor.S3,
      extension: normalizeExtension(extension),
    };

    const savedDocument = await getDocumentRepository().create(documentInfo);
    return { document: savedDocument };
  } catch (error) {
    next(error);
    return Promise.reject(error);
  }
}

export async function generatePresignedUrlForDirectUpload(
  adapter: StorageServiceAdapter,
  documentPath: string | undefined,
): Promise<string | undefined> {
  if (!documentPath) {
    throw new BadRequestError('Document path is required');
  }
  const presignedUrlResponse =
    await adapter.generatePresignedUrlForDirectUpload(documentPath);

  if (presignedUrlResponse.statusCode !== 200) {
    const errorMetadata: ErrorMetadata = {
      statusCode: presignedUrlResponse.statusCode,
      requestedUrl: presignedUrlResponse.data?.url,
      errorMessage: presignedUrlResponse.msg,
      timestamp: new Date().toISOString(),
    };
    throw new InternalServerError(
      'Error generating presigned URL:',
      errorMetadata,
    );
  }
  return presignedUrlResponse.data?.url;
}

export function getBaseUrl(url: string): string | undefined {
  const baseUrl = url.split('?')[0];
  return baseUrl;
}

/** The storage type saved at `/services/storage`, or undefined when none is (which means local). */
export async function savedStorageType(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<string | undefined> {
  const { storageType } = parseKvObject(
    (await keyValueStoreService.get<string>(storageEtcdPaths)) || '{}',
  ) as { storageType?: string };
  return storageType ?? undefined;
}

export function getStorageVendor(storageType: string): StorageVendor {
  switch (storageType) {
    case 's3':
      return StorageVendor.S3;
    case 'azureBlob':
      return StorageVendor.AzureBlob;
    case 'gcs':
      return StorageVendor.Gcs;
    case 'local':
      return StorageVendor.Local;
    default:
      throw new Error(`Invalid storage type: ${storageType}`);
  }
}

/**
 * Streams a local file. The file is opened once and its identity (the synthetic ETag, `dev:ino:size:mtimeNs`) is taken from the OPEN
 * descriptor, which is the same file the bytes come from: with `ifMatch` a download of any other identity answers 412 before a byte
 * is sent, and the response always carries `ETag`.
 */
export type ByteRange = { start: number; end: number };

/** What a file stream reads, and sends, at a time. */
const STREAM_CHUNK_BYTES = 64 * 1024;

/**
 * Reads one `Range: bytes=...` header against a file of `size` bytes (RFC 9110 section 14.1.2).
 * `null` means "serve the whole file": no header, a multi-range, or a header that is not a valid range.
 * `'unsatisfiable'` means the range starts at or after the end (416). An end past the last byte is clamped.
 */
export function parseByteRange(
  header: string | undefined,
  size: number,
): ByteRange | 'unsatisfiable' | null {
  if (header === undefined || header === '') return null;
  const match = /^bytes=(\d*)-(\d*)$/.exec(header.trim());
  if (!match || (match[1] === '' && match[2] === '')) return null;
  if (match[1] === '') {
    const suffix = Number(match[2]);
    if (!Number.isSafeInteger(suffix) || suffix === 0) return 'unsatisfiable';
    return size === 0
      ? 'unsatisfiable'
      : { start: Math.max(0, size - suffix), end: size - 1 };
  }
  const start = Number(match[1]);
  const end = match[2] === '' ? size - 1 : Number(match[2]);
  if (
    !Number.isSafeInteger(start) ||
    !Number.isSafeInteger(end) ||
    (match[2] !== '' && end < start)
  )
    return null;
  if (start >= size) return 'unsatisfiable';
  return { start, end: Math.min(end, size - 1) };
}

/**
 * Whether the folder a stored local file sits in is there. Only then does a file the open cannot find mean the file is
 * gone: a missing folder (an unmounted or unprovisioned storage root) is storage failing, not a missing document.
 */
function storedFolderPresent(stored: string): boolean {
  try {
    let file = stored.startsWith('file://')
      ? decodeURIComponent(stored.slice(7))
      : stored;
    if (file.startsWith('//')) file = file.slice(1);
    if (process.platform === 'win32' && /^\/[A-Za-z]:/.test(file)) {
      file = file.slice(1);
    }
    const folder = file.slice(
      0,
      Math.max(file.lastIndexOf('/'), file.lastIndexOf('\\')),
    );
    return fs.statSync(folder).isDirectory();
  } catch {
    return false; // unknown is not "gone"
  }
}

export function serveFileFromLocalStorage(
  document: Document,
  res: Response,
  version?: number,
  ifMatch?: string,
  rangeHeader?: string,
  ifRange?: string,
  fileName?: string,
) {
  const localFilePath =
    version !== undefined
      ? document.versionHistory?.[version]?.local?.localPath ||
        document.versionHistory?.[version]?.local?.url
      : document.local?.localPath;

  if (!localFilePath) {
    throw new NotFoundError('Local file path not found for requested version');
  }

  // DON'T use new URL() - it treats # as a fragment identifier!
  // Instead, manually parse the file:// URL

  let filePath: string;

  if (localFilePath.startsWith('file://')) {
    // Remove the file:// protocol
    let pathPart = localFilePath.substring(7); // Remove 'file://'

    if (process.platform === 'win32') {
      // Windows: file:///C:/path/to/file
      // Remove leading / if present (file:/// becomes /C:/...)
      if (pathPart.startsWith('/')) {
        pathPart = pathPart.substring(1);
      }
      // Decode URI components and convert forward slashes to backslashes
      filePath = decodeURIComponent(pathPart).replace(/\//g, '\\');
    } else {
      // Unix: file:///path/to/file or file://path/to/file
      // Remove leading / if we have // (file:// case)
      if (pathPart.startsWith('//')) {
        pathPart = pathPart.substring(1);
      }
      filePath = decodeURIComponent(pathPart);
    }
  } else {
    // If it's not a file:// URL, treat it as a direct path
    filePath = localFilePath;
  }

  // Open the file once: its identity and its bytes then come from the same descriptor.
  // Looked at before the open too: a folder that appears between the failed open and the check after it was not
  // there when the file was looked for, so that is no proof the file is gone.
  const folderBefore = storedFolderPresent(localFilePath);
  let fd: number;
  try {
    fd = fs.openSync(filePath, fs.constants.O_RDONLY);
  } catch (err) {
    // Only a path that is not there is a missing file. Any other failure (EACCES, EMFILE, EIO) is the disk
    // failing us, a 500 like any failed vendor read: a 404 would tell the reader the document is gone.
    const code = (err as NodeJS.ErrnoException).code;
    // ENOTDIR (a file where a folder should be) is no missing file: its folder is not there either.
    const missing = code === 'ENOENT';
    if (missing && !(folderBefore && storedFolderPresent(localFilePath))) {
      throw withLogMessage(
        withCause(
          new InternalServerError('The file could not be read from storage'),
          storageCause(err),
        ),
        'storage.local_folder_missing',
      );
    }
    throw withCause(
      missing
        ? new NotFoundError(
            `File not found: ${document.documentName}${document.extension}`,
          )
        : new InternalServerError('The file could not be read from storage'),
      storageCause(err),
    );
  }
  let etag: string;
  let size: number;
  try {
    const stat = fs.fstatSync(fd, { bigint: true });
    etag = localEtagOf(stat);
    size = Number(stat.size);
  } catch (err) {
    fs.closeSync(fd);
    throw err;
  }
  if (ifMatch !== undefined && normalizeEtag(ifMatch) !== etag) {
    fs.closeSync(fd);
    throw new PreconditionFailedError(
      'The file is not the one that was verified; read the document again',
    );
  }
  res.setHeader('ETag', `"${etag}"`);
  res.setHeader('Accept-Ranges', 'bytes');

  // One range of the same open file; the ETag above names exactly these bytes.
  // With If-Range, only while it names this file by its strong tag; else the whole file (RFC 9110 13.1.5).
  // A date never matches: no Last-Modified is sent.
  const range =
    ifRange === undefined || ifRange.trim() === `"${etag}"`
      ? parseByteRange(rangeHeader, size)
      : null;
  if (range === 'unsatisfiable') {
    fs.closeSync(fd);
    res.status(416);
    res.setHeader('Content-Range', `bytes */${String(size)}`);
    res.end();
    return;
  }

  // Get mime type from extension
  const mimeType = getMimeType(document.extension);

  // Encode filename for Content-Disposition header
  // A stored document may lack an extension, whatever the schema type says.
  const stored: { extension?: string } = document;
  const fullName = `${fileName ?? document.documentName}${stored.extension ?? ''}`;
  const filenameStar = encodeRFC5987(fullName);

  setUntrustedContentHeaders(
    (name, value) => res.setHeader(name, value),
    mimeType || 'application/octet-stream',
    `attachment; filename*=UTF-8''${filenameStar}`,
  );

  // Handle streaming errors
  const failed = (error: Error): void => {
    logger[levelFor(classifyError(error))]('Streaming a local file failed', {
      error,
    });
    if (!res.headersSent) {
      res
        .status(HTTP_STATUS.INTERNAL_SERVER)
        .json({ error: 'Error streaming file' });
    }
  };

  // Stream the file
  if (range) {
    res.status(206);
    res.setHeader(
      'Content-Range',
      `bytes ${String(range.start)}-${String(range.end)}/${String(size)}`,
    );
    res.setHeader('Content-Length', String(range.end - range.start + 1));
  }
  // The stream closes the file it is made for, so there is none where the file is closed here.
  const stream = (): void => {
    const fileStream = createReadStream(
      filePath,
      range ? { fd, start: range.start, end: range.end } : { fd },
    );
    fileStream.pipe(res);
    releaseOnClientClose(res, fileStream);
    fileStream.on('error', failed);
  };
  if (range || size >= STREAM_CHUNK_BYTES) {
    stream();
    return;
  }
  // The stream of a small file is one chunk: read and sent here in one go, the same bytes for less work. The byte more
  // that is asked for shows a file that has grown since it was opened; that one, or a read that fell short, is streamed.
  fs.read(
    fd,
    Buffer.allocUnsafe(size + 1),
    0,
    size + 1,
    0,
    (error, bytesRead, buffer) => {
      if (!error && bytesRead !== size) {
        stream();
        return;
      }
      if (error) {
        failed(error);
      } else if (!res.destroyed) {
        if (bytesRead > 0) res.write(buffer.subarray(0, bytesRead));
        res.end();
      }
      fs.close(fd, (closeError) => {
        if (closeError) failed(closeError);
      });
    },
  );
}

/**
 * The org and user ids come from the caller's token. A malformed one would
 * otherwise reach the store as a driver error and the client as a 500.
 * A bare number is refused too: the store's id parser turns it into a
 * made-up timestamp id that matches nothing.
 */
export const isHexId = (id: unknown): id is string =>
  typeof id === 'string' && /^[0-9a-fA-F]{24}$/.test(id);

export function requireId(id: unknown, kind: 'organization' | 'user'): string {
  if (!isHexId(id)) {
    throw new BadRequestError(
      `The ${kind} id in the storage token isn't valid. Issue the token with the 24-character id of an existing ${kind}, then try again.`,
    );
  }
  return id;
}

export function extractOrgId(
  req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
): string {
  // Check user request first
  if ('user' in req && req.user && 'orgId' in req.user) {
    return req.user.orgId;
  }

  // Check service request
  if (
    'tokenPayload' in req &&
    req.tokenPayload &&
    'orgId' in req.tokenPayload
  ) {
    return req.tokenPayload.orgId;
  }

  throw new BadRequestError('Organization ID not found in request');
}

export function extractUserId(
  req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
): string | null {
  // Check user request first
  if ('user' in req && req.user && 'userId' in req.user) {
    return req.user.userId;
  }

  // Service token that carries a userId (e.g. the storage service token minted
  // for internal KB uploads) — preserve initiator attribution.
  if (
    'tokenPayload' in req &&
    req.tokenPayload &&
    typeof req.tokenPayload.userId === 'string'
  ) {
    return req.tokenPayload.userId;
  }

  return null;
}
