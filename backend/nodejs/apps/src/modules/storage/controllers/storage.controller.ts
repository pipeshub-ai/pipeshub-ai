import { randomUUID } from 'node:crypto';
import { createIfAbsent } from '../../../libs/secrets/migrationFlag';
import { isActiveContentType } from '../../../libs/utils/untrusted-content.utils';
import { Mutex } from 'async-mutex';
import { inject, injectable } from 'inversify';
import { DefaultStorageConfig } from '../../tokens_manager/services/cm.service';
import {
  AuthenticatedUserRequest,
  AuthenticatedServiceRequest,
} from '../../../libs/middlewares/types';
import { Response, NextFunction } from 'express';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  storageEtcdPaths,
  STORAGE_WRITE_FAILED_MESSAGE,
  MAX_SIGNED_URL_TTL_SECONDS,
  CONNECTOR_VRID_PAGE_DEFAULT,
  CONNECTOR_DOCUMENT_PAGE_DEFAULT,
  ARTIFACT_URL_TTL_SECONDS,
  ARTIFACT_RETIRING_STALE_MS,
  ARTIFACT_RETIRING_HEARTBEAT_MS,
  PAID_RESULT_URL_TTL_SECONDS,
  PAID_RESULT_LIST_PAGE,
  PAID_RESULT_PURGE_BATCH_MAX,
} from '../constants/constants';
import {
  AzureBlobStorageConfig,
  LocalStorageConfig,
  S3StorageConfig,
} from '../config/storage.config';
import { aloneAmongProcesses } from '../../../libs/services/api-processes';
import { Logger } from '../../../libs/services/logger.service';
import { isClientSafeError } from '../../../libs/errors/reader-friendly';
import { mapWithConcurrency } from '../../../libs/utils/concurrency.util';
import { releaseOnClientClose } from '../../../libs/utils/release-on-close';
import { ConfigurationManagerServiceCommand } from '../../../libs/commands/configuration_manager/cm.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { StorageServiceAdapter } from '../adapter/base-storage.adapter';
import {
  BadRequestError,
  ConflictError,
  DocumentRetiredError,
  ForbiddenError,
  InternalServerError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import {
  Document,
  DocumentVersion,
  FilePayload,
  SignedObjectUrl,
  StorageServiceResponse,
  StorageVendor,
} from '../types/storage.service.types';
import { StorageService } from '../storage.service';
import {
  createDocumentOnce,
  getIdempotencyKey,
  requestFingerprint,
} from '../utils/idempotency';
import {
  getArtifactSetFolder,
  getArtifactSetRoot,
  getCurrentFilePath,
  DocumentInfoResponse,
  getDocumentRootPath,
  extractOrgId,
  extractUserId,
  requireId,
  isHexId,
  downloadBaseName,
  getBaseUrl,
  getDocumentInfo,
  getFullDocumentPath,
  getStorageVendor,
  getVersionFilePath,
  hasExtension,
  isValidStorageVendor,
  normalizeExtension,
  savedStorageType,
  serveFileFromLocalStorage,
  storageUnavailable,
  writeToStorage,
} from '../utils/utils';
import {
  paidResultsOrgRoot,
  RECORD_ID,
  isPaidResultManifestPath,
  isPaidResultMarkerPath,
  isPaidResultObjectPath,
  ETAG_VALUE,
  REFRESH_MARKER_FOLDER,
  REFRESH_MARKER_PATH,
  paidResultsRecordRoot,
} from '../utils/paid-results';
import { purgePaidResultsOlderThan } from '../utils/paid-results-purge';
import { UPLOADS_PAGE_SCAN_MAX } from '../validators/validators';
import {
  assertVersionStored,
  pruneAfterNewVersion,
} from '../utils/file-versions';
import { localEtagOf } from '../utils/storage-fingerprint';
import { UploadDocumentService } from './storage.upload.service';
import { withWriteWindow } from './storage.write-window';
import { readDocumentWithFingerprint } from './storage.fingerprint';
import {
  artifactSetRootOf,
  deleteConnectorDocuments,
  purgeStoredDocuments,
} from './storage.removal';
import { scopedStorageServiceJwtGenerator } from '../../../libs/utils/createJwt';
import { storedServiceEndpoint } from '../utils/service-endpoint';
import { getPlatformSettingsFromStore } from '../../configuration_manager/utils/util';
import { KB_UPLOAD_LIMITS } from '../../knowledge_base/constants/kb.constants';
import { FileBufferInfo } from '../../../libs/middlewares/file_processor/fp.interface';
import {
  ENVELOPE_PREFIXES,
  getDocumentRepository,
  type ConnectorScope,
  type DocumentPatch,
  type DocumentTreeRow,
} from '../../../libs/repositories/document';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { getMimeType } from '../mimetypes/mimetypes';
import path from 'path';
import type { FileHandle } from 'fs/promises';
import { ErrorMetadata, withCause } from '../../../libs/errors/base.error';
import { storageCause } from '../providers/vendor-failure';
import {
  StorageError,
  StorageNotFoundError,
} from '../../../libs/errors/storage.errors';
import { uploadLinkKey } from '../services/ingest-uploads.service';

const TREE_MOVE_WRITE_BATCH = 1000;
/** Documents one tree move relocates at once on an object store. */
const TREE_MOVE_CONCURRENCY = 8;

// Per-org locks for local storage within this process; withLocalStorageLock
// adds the container's other API processes. Replicas are not covered.
const treeMoveLocks = new Map<string, Mutex>();
function treeMoveLock(orgId: string): Mutex {
  let lock = treeMoveLocks.get(orgId);
  if (!lock) {
    lock = new Mutex();
    treeMoveLocks.set(orgId, lock);
  }
  return lock;
}

// documentPath is non-optional on a tree row because every row comes from a
// query filtered on documentPath.
type MatchedTreeDocument = DocumentTreeRow;

type CustomTags = { key: string; value?: unknown }[];

interface ScopedDocument {
  documentPath?: string;
  customMetadata?: CustomTags;
}

interface ConnectorStorageScope {
  prefixes: string[];
  scope: ConnectorScope;
  isInScope: (doc: ScopedDocument) => boolean;
}

interface RelocateMove {
  virtualRecordId: string;
  newPath: string;
  connectorId: string;
  recordGroupId?: string;
}

interface ArtifactFileRequest {
  path: string;
  contentType: string;
}

interface ArtifactFileUrl extends SignedObjectUrl {
  path: string;
  method: 'GET' | 'PUT';
}

// Same shape the relocate and purge routes accept.
const VIRTUAL_RECORD_ID = /^[A-Za-z0-9_-]{1,128}$/;

// The documents deleteByConnector removes: under the connector's prefixes, or
// tagged with its connectorId wherever they are filed.
function connectorStorageScope(
  orgId: string,
  connectorId: string,
): ConnectorStorageScope {
  const prefixes = [
    getFullDocumentPath(orgId, `records/${connectorId}`),
    getFullDocumentPath(orgId, `WebConnector/${connectorId}`),
    getFullDocumentPath(orgId, `local-fs/${orgId}/${connectorId}`),
  ];
  const isInScope = (doc: ScopedDocument): boolean =>
    tagOf(doc, 'connectorId') === connectorId ||
    prefixes.some(
      (p) =>
        doc.documentPath === p || (doc.documentPath ?? '').startsWith(`${p}/`),
    );
  return { prefixes, scope: { connectorId, prefixes }, isInScope };
}

function tagOf(doc: ScopedDocument, key: string): unknown {
  return doc.customMetadata?.find((m) => m.key === key)?.value;
}

// Older records filed their documents at the flat `records/{id}` path.
const flatRecordPath = (orgId: string, virtualRecordId: string): string =>
  getFullDocumentPath(orgId, `records/${virtualRecordId}`);

/** A set's key (`artifactSet.rev`): the revision, or `{rev}-{writeId}` for a stored write's own set. */
const artifactSetKey = (rev: string, writeId: string | undefined): string =>
  writeId === undefined ? rev : `${rev}-${writeId}`;

function virtualRecordIdOf(
  orgId: string,
  doc: { documentName?: string; documentPath?: string },
): string | null {
  const name = doc.documentName ?? '';
  const prefix = ENVELOPE_PREFIXES.find((p) => name.startsWith(p));
  const flatRoot = getFullDocumentPath(orgId, 'records/');
  const path = doc.documentPath ?? '';
  const candidate =
    prefix !== undefined
      ? name.slice(prefix.length)
      : path.startsWith(flatRoot)
        ? path.slice(flatRoot.length)
        : '';
  return VIRTUAL_RECORD_ID.test(candidate) ? candidate : null;
}

// TODO: Remove these globals
let storageConfig:
  AzureBlobStorageConfig | LocalStorageConfig | S3StorageConfig | null = null;

/**
 * How far past this service's clock a purge cutoff may lie before it is refused. The cutoff is the object store's clock,
 * which may differ from this host's, so the bound is one only a bug would exceed; a cutoff past the warning mark is
 * accepted and logged.
 */
const PURGE_CUTOFF_FUTURE_LIMIT_MS = 15 * 60_000;
const PURGE_CUTOFF_FUTURE_WARN_MS = 60_000;
/** The record folder's sentinel area: listings leave it out and the purge that follows it removes it with the folder. */
const PURGE_CUTOFF_FOLDER = 'purge-cutoff';
/** Folder deletes in flight at once within one batch purge. */
const PAID_RESULT_PURGE_BATCH_CONCURRENCY = 8;

@injectable()
export class StorageController {
  constructor(
    @inject('StorageConfig') protected config: DefaultStorageConfig,
    protected logger: Logger,
    @inject('KeyValueStoreService')
    protected keyValueStoreService: KeyValueStoreService,
    protected readonly scopedJwtSecret: string,
  ) {}

  /**
   * Test seam of the interleaving tests (tests/stores/storage-fingerprint.itest.ts): awaited at the named points of a verified
   * read. Never set in production.
   */
  fingerprintTestPoint?: (
    name: 'R:afterRow' | 'R:afterStat' | 'R:afterReread',
  ) => Promise<void>;

  async getStorageConfig(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    keyValueStoreService: KeyValueStoreService,
    defaultConfig: DefaultStorageConfig,
  ) {
    if (storageConfig != null) {
      return storageConfig;
    }

    const cmUrl = await storedServiceEndpoint(
      keyValueStoreService,
      'cm',
      defaultConfig.endpoint,
    );

    // The user-facing config route masks every credential (and renames the fields
    // for the settings form), and every caller shares what is cached here. A
    // user's request therefore reads the internal route too, with a storage token
    // for its org: never point this cache at the user-facing route.
    const token =
      'user' in req && req.user
        ? scopedStorageServiceJwtGenerator(
            extractOrgId(req),
            this.scopedJwtSecret,
          )
        : req.headers.authorization?.split(' ')[1];
    const configurationManagerServiceCommand =
      new ConfigurationManagerServiceCommand({
        uri: `${cmUrl}/api/v1/configurationManager/internal/storageConfig`,
        method: HttpMethod.GET,
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
      });
    const response = await configurationManagerServiceCommand.execute();
    if (response.statusCode !== HTTP_STATUS.OK) {
      throw new InternalServerError(
        `Could not read the storage configuration (status ${response.statusCode})`,
      );
    }
    storageConfig = response.data;
    return storageConfig;
  }
  async cloneDocument(
    document: Document,
    buffer: Buffer,
    newDocumentFilePath: string,
    _next: NextFunction,
    adapter: StorageServiceAdapter,
  ): Promise<StorageServiceResponse<string> | undefined> {
    const mimetype = getMimeType(document.extension);
    const cloneFilePayload: FilePayload = {
      buffer: buffer,
      mimeType: mimetype,
      documentPath: newDocumentFilePath,
      isVersioned: document.isVersionedFile,
    };
    // Throws rather than calling next: every caller is inside its own try, and
    // answering here as well would send a second response.
    return writeToStorage(adapter, cloneFilePayload);
  }

  /** Writes a change to a row this request read; the row may have been removed since. */
  private async saveDocument(
    document: Document,
    patch: DocumentPatch,
    pushVersions?: DocumentVersion[],
  ): Promise<Document> {
    const saved = await getDocumentRepository().update(
      document.orgId,
      document._id,
      patch,
      { pushVersions },
    );
    if (!saved) {
      throw new NotFoundError('Document does not exist');
    }
    return saved;
  }

  async compareDocuments(
    document: Document,
    version1: number | undefined,
    version2: number | undefined,
    adapter: StorageServiceAdapter,
  ): Promise<boolean> {
    if (!document) {
      return false;
    }
    // OPTIMIZATION: Parallelize both buffer reads
    const [response1, response2] = await Promise.all([
      adapter.getBufferFromStorageService(document, version1),
      adapter.getBufferFromStorageService(document, version2),
    ]);
    return (
      (response1.data as Buffer)?.equals(response2.data as Buffer) ?? false
    );
  }
  async getOrSetDefault(
    keyValueStoreService: KeyValueStoreService,
    key: string,
    defaultValue: string,
  ) {
    const value = await keyValueStoreService.get<string>(key);
    if (value) return value;
    // Created only if nobody stored a value since the read; otherwise the stored one is the answer.
    if (await createIfAbsent(keyValueStoreService, key, defaultValue)) {
      return defaultValue;
    }
    return (await keyValueStoreService.get<string>(key)) ?? defaultValue;
  }

  async watchStorageType(keyValueStoreService: KeyValueStoreService) {
    await keyValueStoreService.watchKey(storageEtcdPaths, () => {
      this.logger.debug('storage Config changed');
      storageConfig = null;
    });
  }

  async initializeStorageAdapter(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  ): Promise<StorageServiceAdapter> {
    const config = await this.getStorageConfig(
      req,
      this.keyValueStoreService,
      this.config,
    );
    if (!config) {
      throw new InternalServerError('Storage configuration not found');
    }
    const storageService = new StorageService(
      this.keyValueStoreService,
      config,
      this.config,
      await this.readConfiguredStorageType(req),
    );
    await storageService.initialize();
    const adapter = storageService.getAdapter();
    if (!adapter) {
      throw new InternalServerError('Storage service adapter not found');
    }
    return adapter;
  }

  /**
   * The adapter for a route that saves a file. Storage that cannot be opened
   * (a local mount that cannot be made, say) raises a StorageError, which the
   * error middleware turns into a generic "something went wrong" because its
   * message names our internals; for a save, the reader is told the file was
   * not saved and what to check instead.
   */
  private async initializeStorageAdapterForWrite(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  ): Promise<StorageServiceAdapter> {
    try {
      return await this.initializeStorageAdapter(req);
    } catch (error) {
      // A refusal written for the admin (an invalid mount name) is passed on, not hidden behind the generic line.
      if (!(error instanceof StorageError) || isClientSafeError(error)) {
        throw error;
      }
      throw storageUnavailable(STORAGE_WRITE_FAILED_MESSAGE, error);
    }
  }

  /**
   * The storage type configured for the request, or undefined when none is.
   * getStorageConfig's cached return shape (AzureBlobStorageConfig |
   * LocalStorageConfig | S3StorageConfig) doesn't carry `storageType`, so it is
   * read from the key-value store. Every storage-type read in this controller
   * goes through here, so a subclass that resolves it differently is honoured
   * everywhere.
   */
  protected async readConfiguredStorageType(
    _req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  ): Promise<string | undefined> {
    return savedStorageType(this.keyValueStoreService);
  }

  /** A missing or empty saved type is local, as in StorageService.initialize. */
  protected async getConfiguredStorageType(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  ): Promise<string> {
    return (await this.readConfiguredStorageType(req)) || 'local';
  }

  /** The storage vendor this request's files go to. */
  resolveStorageType(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  ): Promise<string> {
    return this.getConfiguredStorageType(req);
  }

  /** A storage request for one organisation, for a route whose proof of it is not a service token. */
  serviceRequestFor(orgId: string): AuthenticatedServiceRequest {
    const token = scopedStorageServiceJwtGenerator(orgId, this.scopedJwtSecret);
    return {
      headers: { authorization: `Bearer ${token}` },
      tokenPayload: { orgId },
    } as unknown as AuthenticatedServiceRequest;
  }

  /** The key local upload links are signed with. */
  uploadLinkKey(): Buffer {
    if (!this.scopedJwtSecret) {
      throw new InternalServerError('Scoped JWT secret is not configured');
    }
    return uploadLinkKey(this.scopedJwtSecret);
  }

  /** The per-file cap the internal upload route enforces, before its own ceiling. */
  async uploadSizeLimitBytes(
    _req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
  ): Promise<number> {
    try {
      const settings = await getPlatformSettingsFromStore(
        this.keyValueStoreService,
      );
      return settings.fileUploadMaxSizeBytes;
    } catch {
      return KB_UPLOAD_LIMITS.defaultMaxFileSizeBytes;
    }
  }

  async uploadDocument(
    req: AuthenticatedServiceRequest | AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const adapter = await this.initializeStorageAdapterForWrite(req);
      const storageType = await this.readConfiguredStorageType(req);
      if (!isValidStorageVendor(storageType ?? '')) {
        throw new BadRequestError(`Invalid storage type: ${storageType}`);
      }
      const uploadDocumentService = new UploadDocumentService(
        adapter,
        req.body.fileBuffer as FileBufferInfo,
        getStorageVendor(storageType ?? ''),
        this.keyValueStoreService,
        this.config,
      );
      await uploadDocumentService.uploadDocument(req, res, next);
      return;
    } catch (error) {
      next(error);
    }
  }

  async createPlaceholderDocument(
    req: AuthenticatedServiceRequest | AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const {
        documentName,
        alternateDocumentName,
        documentPath,
        permissions,
        customMetadata,
        isVersionedFile,
        extension,
      } = req.body as Partial<Document>;

      const orgId = extractOrgId(req);
      const userId = extractUserId(req);
      if (!orgId) {
        throw new BadRequestError('OrgId not found in AuthToken');
      }
      if (hasExtension(documentName, extension)) {
        throw new BadRequestError(
          'The name of the document cannot have extensions',
        );
      }

      if (documentName?.includes('/')) {
        throw new BadRequestError(
          'The name of the document cannot have forward slash',
        );
      }

      const fullDocumentPath = getFullDocumentPath(orgId, documentPath);
      const storageType = await this.readConfiguredStorageType(req);
      const storageVendor = getStorageVendor(storageType ?? '');
      const documentInfo: Partial<Document> = {
        documentName,
        documentPath: fullDocumentPath,
        alternateDocumentName,
        orgId: requireId(orgId, 'organization'),
        isVersionedFile: isVersionedFile,
        initiatorUserId: userId ? requireId(userId, 'user') : null,
        permissions: permissions,
        customMetadata,
        storageVendor: storageVendor,
        extension: `.${extension}`,
      };

      // A replayed key returns the placeholder the first attempt made; its
      // content is uploaded separately, so there is nothing left to finish.
      const idempotencyKey = getIdempotencyKey(req);
      const { document } = await createDocumentOnce(
        documentInfo,
        idempotencyKey === undefined
          ? undefined
          : {
              key: idempotencyKey,
              fingerprint: requestFingerprint({
                documentName,
                documentPath,
                isVersionedFile,
                extension,
                customMetadata,
              }),
            },
      );
      res.status(200).json(document);
    } catch (error) {
      next(error);
    }
  }

  async getDocumentById(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { documentId } = req.params;

      if (!documentId) {
        throw new BadRequestError(' document id is not passed ');
      }
      const orgId = requireId(extractOrgId(req), 'organization');
      const verify = req.query.verify === '1' || req.query.verify === 'true';
      // Always revalidated: the fingerprint is only worth anything fresh.
      res.setHeader('Cache-Control', 'no-store');
      const repo = getDocumentRepository();
      // The object store is asked only for a verified read; the adapter is built only then.
      const adapter = verify
        ? await this.initializeStorageAdapter(req)
        : undefined;
      const read = await readDocumentWithFingerprint(
        {
          repo,
          stat: (document) => {
            if (!adapter) return Promise.resolve(null);
            return adapter.statObject(document);
          },
          logger: this.logger,
          point: this.fingerprintTestPoint,
        },
        orgId,
        documentId,
        verify,
      );

      if (!read) {
        throw new NotFoundError('Document not found');
      }

      res.status(HTTP_STATUS.OK).json({
        ...read.document,
        storageFingerprint: read.storageFingerprint,
      });
    } catch (error) {
      next(error);
    }
  }

  async deleteDocumentById(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const userId = extractUserId(req);
      const { documentId } = req.params;
      const hard = req.query.hard === 'true';
      const repo = getDocumentRepository();
      const orgKey = requireId(orgId, 'organization');
      const document = await repo.get(orgKey, String(documentId));

      if (!document) {
        if (hard) {
          res.status(HTTP_STATUS.OK).json({ deleted: true });
          return;
        }
        throw new NotFoundError('Document does not exist');
      }

      if (hard) {
        const rootPath =
          artifactSetRootOf(document) ??
          getDocumentRootPath(
            orgId,
            document._id,
            undefined,
            document.documentPath,
          );

        try {
          const adapter = await this.initializeStorageAdapter(req);
          await adapter.deleteTree(rootPath);
          this.logger.debug('Hard-delete: blob cleanup done', {
            document_id: documentId,
          });
        } catch (blobErr) {
          this.logger.warn(
            'Hard-delete: blob cleanup failed; removing the record anyway',
            { document_id: documentId, ...storageCause(blobErr) },
          );
        }
        await repo.remove(document._id);
        res.status(HTTP_STATUS.OK).json({ deleted: true });
        return;
      }

      const deleted = await repo.update(orgKey, document._id, {
        isDeleted: true,
        deletedByUserId: userId ? requireId(userId, 'user') : undefined,
      });
      if (!deleted) {
        throw new NotFoundError('Document does not exist');
      }

      res.status(HTTP_STATUS.OK).json(deleted);
    } catch (error) {
      next(error);
    }
  }

  /**
   * Removes a document for good, once the record that owned it is deleted: every
   * stored copy of its file (current and each version), then its metadata. A
   * document that is already gone counts as removed, so a retried cleanup
   * succeeds.
   */
  async purgeDocumentById(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      // Read under the lock: a move running now would leave the row stale.
      const purged = await this.withLocalStorageLock(req, orgId, async () => {
        const document = await getDocumentRepository().get(
          orgId,
          String(req.params.documentId),
        );
        const documents = document ? [document] : [];
        await this.purgeDocuments(documents, orgId, req);
        return documents.length;
      });
      res.status(HTTP_STATUS.OK).json({ purged });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Removes a virtual record's stored documents, `record_{id}` and
   * `metadata_{id}`, wherever they are filed: under the record's folder path
   * now, or under the flat `records/{id}` path older records used. Several
   * records can share one virtual record; the caller purges only once none of
   * them is left.
   */
  async purgeVirtualRecordDocuments(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgIdText = extractOrgId(req);
      const virtualRecordId = String(req.params.virtualRecordId);
      // Read under the lock: a move running now would leave these rows stale.
      const documents = await this.withLocalStorageLock(
        req,
        orgIdText,
        async () => {
          const found = await getDocumentRepository().listByVirtualRecord(
            orgIdText,
            virtualRecordId,
            flatRecordPath(orgIdText, virtualRecordId),
          );
          await this.purgeDocuments(found, orgIdText, req);
          return found;
        },
      );
      res.status(HTTP_STATUS.OK).json({ purged: documents.length });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Removes every file the assistant stored for a conversation, when the
   * conversation is deleted: registered artifacts under `artifacts/{id}` and
   * older unregistered outputs under `conversations/{id}`. Only those exact
   * folders, never anything below or beside them.
   */
  async purgeConversationDocuments(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgIdText = extractOrgId(req);
      const conversationId = String(req.params.conversationId);
      const documents = await getDocumentRepository().listByFolders(
        orgIdText,
        ['artifacts', 'conversations'].map((folder) =>
          getFullDocumentPath(orgIdText, `${folder}/${conversationId}`),
        ),
      );
      await this.purgeDocuments(documents, orgIdText, req);
      res.status(HTTP_STATUS.OK).json({ purged: documents.length });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Lists a virtual record's live `record_{id}` / `metadata_{id}` documents,
   * newest first, so a writer whose mapping was never recorded (it died
   * between storing and mapping) can reuse what it stored instead of adding
   * a second copy.
   */
  async listVirtualRecordDocuments(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const documents = await getDocumentRepository().listEnvelopes(
        extractOrgId(req),
        String(req.params.virtualRecordId),
        { olderThanSeconds: Number(req.query.olderThanSeconds) },
      );
      res.status(HTTP_STATUS.OK).json({
        documents: documents.map((d) => ({
          _id: d._id,
          documentName: d.documentName,
          documentPath: d.documentPath,
          createdAt: d.createdAt,
          retiredAt: d.retiredAt ?? null,
        })),
      });
    } catch (error) {
      next(error);
    }
  }

  /**
   * One page of this org's documents still filed under the flat layout older
   * records used, `records/{virtualRecordId}`, oldest first, for the one-off
   * move into the hierarchical layout. Paged by `_id` (`after`).
   */
  async listFlatRecordDocuments(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgIdText = extractOrgId(req);
      const limit = Math.min(Math.max(Number(req.query.limit) || 500, 1), 1000);
      const after =
        typeof req.query.after === 'string' ? req.query.after : undefined;
      const documents = await getDocumentRepository().pageFlatEnvelopes(
        orgIdText,
        getFullDocumentPath(orgIdText, 'records/'),
        after,
        limit,
      );
      res.status(HTTP_STATUS.OK).json({
        documents: documents.map((d) => ({
          _id: d._id,
          documentName: d.documentName,
          documentPath: d.documentPath,
        })),
      });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Files first, metadata last: if a file cannot be removed its document is kept,
   * so the next attempt can still find the file.
   */
  private async purgeDocuments(
    documents: Document[],
    orgId: string,
    req: AuthenticatedServiceRequest,
    claims?: number[],
  ): Promise<void> {
    if (documents.length === 0) {
      return;
    }
    const adapter = await this.initializeStorageAdapter(req);
    await purgeStoredDocuments(adapter, documents, orgId, claims);
  }

  /**
   * Issues upload URLs for every file of one content revision in one call. The
   * revision is one document, created on first use and found again on every
   * later call, so a retried presign never makes a second one.
   */
  async presignArtifactSet(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      this.assertBodyOrgMatchesToken(req, orgId);
      const { virtualRecordId, rev, writeId, files } = req.body as {
        virtualRecordId: string;
        rev: string;
        writeId?: string;
        files: ArtifactFileRequest[];
      };
      const storageType = await this.getConfiguredStorageType(req);
      if (!isValidStorageVendor(storageType)) {
        throw new BadRequestError(`Invalid storage type: ${storageType}`);
      }
      // Reached before the document is made, so a store that cannot be
      // opened leaves nothing behind.
      const adapter = await this.remoteArtifactAdapter(req, storageType);
      const document = await this.findOrCreateArtifactSet(
        req,
        orgId,
        virtualRecordId,
        rev,
        writeId,
        getStorageVendor(storageType),
      );
      if (document.isDeleted) {
        throw new ConflictError(
          'This revision was deleted; purge it before writing it again',
        );
      }
      this.assertArtifactSetOnConfiguredStorage(document, storageType);
      const urls = await this.artifactFileUrls(
        req,
        adapter,
        document,
        files,
        'PUT',
      );
      res.status(HTTP_STATUS.OK).json({
        documentId: String(document._id),
        virtualRecordId,
        rev,
        ...(writeId !== undefined && { writeId }),
        root: artifactSetRootOf(document),
        expiresInSeconds: ARTIFACT_URL_TTL_SECONDS,
        files: urls,
      });
    } catch (error) {
      next(error);
    }
  }

  async getArtifactReadUrls(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      this.assertBodyOrgMatchesToken(req, orgId);
      const document = await this.findArtifactSet(req, orgId);
      const { paths } = req.body as { paths: string[] };
      const storageType = await this.getConfiguredStorageType(req);
      this.assertArtifactSetOnConfiguredStorage(document, storageType);
      const adapter = await this.remoteArtifactAdapter(req, storageType);
      const urls = await this.artifactFileUrls(
        req,
        adapter,
        document,
        paths.map((path) => ({ path })),
        'GET',
      );
      res.status(HTTP_STATUS.OK).json({
        documentId: String(document._id),
        expiresInSeconds: ARTIFACT_URL_TTL_SECONDS,
        files: urls,
      });
    } catch (error) {
      next(error);
    }
  }

  /** Local storage's stand-in for a signed PUT. */
  async putArtifactFile(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const document = await this.findArtifactSet(req, orgId);
      const body: unknown = req.body;
      if (!Buffer.isBuffer(body)) {
        throw new BadRequestError(
          'Send the file as the request body with Content-Type application/octet-stream',
        );
      }
      const adapter = await this.localArtifactAdapter(req);
      this.assertArtifactSetOnConfiguredStorage(document, StorageVendor.Local);
      const path = String(req.params[0]);
      try {
        await adapter.writeObject(
          `${this.artifactRoot(document)}/${path}`,
          body,
        );
      } catch (error) {
        throw storageUnavailable(STORAGE_WRITE_FAILED_MESSAGE, error);
      }
      res.status(HTTP_STATUS.OK).json({ path, size: Buffer.byteLength(body) });
    } catch (error) {
      next(error);
    }
  }

  /** Local storage's stand-in for a signed GET; honours Range. */
  async getArtifactFile(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const document = await this.findArtifactSet(req, orgId);
      const adapter = await this.localArtifactAdapter(req);
      this.assertArtifactSetOnConfiguredStorage(document, StorageVendor.Local);
      const filePath = String(req.params[0]);
      const opened = await adapter.openObject(
        `${this.artifactRoot(document)}/${filePath}`,
      );
      if (opened === null) {
        throw new NotFoundError('File not found');
      }
      this.sendOpenedFile(req, res, next, opened, filePath);
    } catch (error) {
      next(error);
    }
  }

  /**
   * Streams a file from its open handle, honouring a single byte range, so what
   * is sent is the file that was checked, not whatever its path names later.
   */
  private sendOpenedFile(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
    opened: { handle: FileHandle; size: number },
    filePath: string,
  ): void {
    const { handle, size } = opened;
    const ranges =
      req.headers.range === undefined ? undefined : req.range(size);
    if (ranges === -1) {
      void handle.close();
      res
        .status(HTTP_STATUS.RANGE_NOT_SATISFIABLE)
        .set('Content-Range', `bytes */${size}`)
        .end();
      return;
    }
    // A malformed header or several ranges get the whole file, as send does.
    const range =
      Array.isArray(ranges) && ranges.length === 1 ? ranges[0] : undefined;
    const start = range?.start ?? 0;
    const end = range?.end ?? size - 1;
    res.type(path.extname(filePath) || 'application/octet-stream');
    res.set('Accept-Ranges', 'bytes');
    res.set('Content-Length', String(size === 0 ? 0 : end - start + 1));
    if (range !== undefined) {
      res.status(HTTP_STATUS.PARTIAL_CONTENT);
      res.set('Content-Range', `bytes ${start}-${end}/${size}`);
    } else {
      res.status(HTTP_STATUS.OK);
    }
    if (size === 0) {
      void handle.close();
      res.end();
      return;
    }
    const stream = handle.createReadStream({ start, end, autoClose: true });
    stream.on('error', (error) => {
      if (res.headersSent) {
        res.destroy(error);
      } else {
        next(error);
      }
    });
    stream.pipe(res);
    releaseOnClientClose(res, stream);
  }

  /**
   * Removes a revision's whole tree, then its document. Safe to repeat.
   *
   * The document is claimed (`artifactSet.retiringAt`) before any file goes,
   * so a presign of the same revision from then on is refused rather than
   * handed URLs into a tree being deleted. With `ifUnchangedSince` the claim
   * also requires the write stamp to be no newer than it, so a revision
   * presigned again after the caller listed it is kept (409, reason
   * `changed`). A delete that dies after its claim leaves the revision
   * unwritable until the stale bound passes; then a later delete may claim it
   * again, or a presign may take it back.
   */
  async purgeArtifactSet(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const { ifUnchangedSince } = req.query as { ifUnchangedSince?: number };
      // Under the lock, as every purge: a local move running now must not
      // interleave with the tree delete.
      const outcome = await this.withLocalStorageLock(
        req,
        orgId,
        async (): Promise<number | 'changed' | 'lost'> => {
          const documentId = String(req.params.documentId);
          const repo = getDocumentRepository();
          const now = Date.now();
          const document = await repo.claimArtifactSetForDelete(
            orgId,
            documentId,
            { now, staleMs: ARTIFACT_RETIRING_STALE_MS, ifUnchangedSince },
          );
          if (document === 'changed') return 'changed';
          if (document === null) return 0;
          // The claim is renewed while the files go, so "stale" means a delete
          // that died and not one that is slow. Every value this delete has
          // written is its own, and the final document delete is fenced on
          // them: a writer that took the claim back (it unsets the field)
          // keeps its document.
          const claims = [now];
          let renewing: Promise<void> = Promise.resolve();
          const heartbeat = setInterval(() => {
            const next = Date.now();
            const known = [...claims];
            claims.push(next);
            renewing = renewing.then(async () => {
              try {
                await repo.renewArtifactSetClaim(
                  orgId,
                  documentId,
                  known,
                  next,
                );
              } catch (error) {
                this.logger.warn('Could not renew an artifact delete claim', {
                  documentId,
                  error: error instanceof Error ? error.message : String(error),
                });
              }
            });
          }, ARTIFACT_RETIRING_HEARTBEAT_MS);
          try {
            await this.purgeDocuments([document], orgId, req, claims);
          } finally {
            clearInterval(heartbeat);
            await renewing;
          }
          if ((await repo.get(orgId, documentId)) === null) {
            return 1;
          }
          // The claim was taken back while the files were going: they may be
          // gone although the document stays. Not "nothing was removed".
          return 'lost';
        },
      );
      if (outcome === 'lost') {
        res.status(HTTP_STATUS.CONFLICT).json({ purged: 0, reason: 'lost' });
        return;
      }
      if (outcome === 'changed') {
        res.status(HTTP_STATUS.CONFLICT).json({ purged: 0, reason: 'changed' });
        return;
      }
      res.status(HTTP_STATUS.OK).json({ purged: outcome });
    } catch (error) {
      next(error);
    }
  }

  async listArtifactSets(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = requireId(extractOrgId(req), 'organization');
      const virtualRecordId = req.query.virtualRecordId;
      if (typeof virtualRecordId !== 'string') {
        throw new BadRequestError('virtualRecordId must be a single value');
      }
      const documents = await getDocumentRepository().listArtifactSets(
        orgId,
        virtualRecordId,
      );
      res.status(HTTP_STATUS.OK).json({
        revisions: documents.map((d) => ({
          documentId: d._id,
          virtualRecordId,
          // The content revision, never a write's key: retention groups sets by it.
          rev: d.artifactSet?.contentRev ?? d.artifactSet?.rev,
          ...(d.artifactSet?.writeId !== undefined && {
            writeId: d.artifactSet.writeId,
          }),
          storageVendor: d.storageVendor,
          createdAt: d.createdAt,
          updatedAt: d.updatedAt,
          // Tells a client this server fences `ifUnchangedSince`; one that
          // does not send it must not delete with a stamp.
          deleteFence: true,
          ...(d.artifactSet?.retiringAt !== undefined && {
            retiringAt: d.artifactSet.retiringAt,
          }),
        })),
      });
    } catch (error) {
      next(error);
    }
  }

  // Paid-result cache. Every key is built from the storage token's org and a
  // validated record id; no request field names another org's folder.

  async presignPaidResults(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      this.assertBodyOrgMatchesToken(req, orgId);
      const { recordId, files } = req.body as {
        recordId: string;
        files: {
          path: string;
          mode: 'put' | 'get' | 'replace' | 'refresh' | 'bump';
          etag?: string;
        }[];
      };
      const root = paidResultsRecordRoot(orgId, recordId);
      const storageType = await this.getConfiguredStorageType(req);
      if (!isValidStorageVendor(storageType)) {
        throw new BadRequestError(`Invalid storage type: ${storageType}`);
      }
      const adapter = await this.remoteArtifactAdapter(req, storageType);
      const capabilities = await this.paidResultCapabilities(req, adapter);
      if (
        files.some((f) => f.mode === 'bump') &&
        !capabilities.list.includes('bump')
      ) {
        throw new BadRequestError(
          'This store does not support a conditional bump',
        );
      }
      const signed = await Promise.all(
        files.map(async ({ path: filePath, mode, etag }) => {
          const method = mode === 'get' ? 'GET' : 'PUT';
          if (adapter === null) {
            const storageEndpoint = await storedServiceEndpoint(
              this.keyValueStoreService,
              'storage',
              this.config.endpoint,
            );
            return {
              path: filePath,
              mode,
              method,
              url: `${storageEndpoint}/api/v1/document/internal/paid-results/${recordId}/files/${filePath}${mode === 'replace' ? '?replace=1' : mode === 'refresh' ? '?refresh=1' : mode === 'bump' ? `?bump=1&ifMatch=${encodeURIComponent(etag ?? '')}` : ''}`,
              headers: {
                Authorization:
                  req.verifiedToken !== undefined
                    ? `Bearer ${req.verifiedToken}`
                    : (req.headers.authorization ?? ''),
                ...(mode !== 'get' && {
                  'Content-Type': 'application/octet-stream',
                }),
              },
            };
          }
          return {
            path: filePath,
            mode,
            method,
            ...(await adapter.signObjectUrl(`${root}/${filePath}`, {
              method,
              contentType: mode === 'get' ? undefined : 'application/json',
              expiresInSeconds: PAID_RESULT_URL_TTL_SECONDS,
              ifAbsent: mode === 'put',
              ...(mode === 'bump' && etag !== undefined && { ifMatch: etag }),
            })),
          };
        }),
      );
      res.status(HTTP_STATUS.OK).json({
        recordId,
        expiresInSeconds: PAID_RESULT_URL_TTL_SECONDS,
        capabilities: capabilities.list,
        files: signed,
      });
    } catch (error) {
      next(error);
    }
  }

  /**
   * What the paid-result routes can rely on, named in replies so a client never infers support from a status code:
   * `conditionalDelete` (a delete by listed ETag), `bump` (a PUT conditional on the ETag).
   */
  private async paidResultCapabilities(
    req: AuthenticatedServiceRequest,
    remote?: StorageServiceAdapter | null,
  ): Promise<{ list: string[] }> {
    const adapter = remote ?? (await this.initializeStorageAdapter(req));
    const caps = await adapter.conditionalCapabilities();
    return {
      list: [
        ...(caps.conditionalDelete ? ['conditionalDelete'] : []),
        ...(caps.bump ? ['bump'] : []),
      ],
    };
  }

  /** Local storage's stand-in for a signed conditional PUT: the first writer wins. */
  async putPaidResultFile(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const body: unknown = req.body;
      if (!Buffer.isBuffer(body)) {
        throw new BadRequestError(
          'Send the file as the request body with Content-Type application/octet-stream',
        );
      }
      // One value each: a repeated or split parameter is an array, and never reaches a key or a response.
      const recordParam: unknown = req.params.recordId;
      if (typeof recordParam !== 'string' || recordParam === '') {
        throw new BadRequestError('recordId must be a single value');
      }
      const pathParam: unknown = req.params[0];
      if (typeof pathParam !== 'string' || pathParam === '') {
        throw new BadRequestError('path must be a single value');
      }
      const adapter = await this.localArtifactAdapter(req);
      const filePath = pathParam;
      const storageKey = `${paidResultsRecordRoot(orgId, recordParam)}/${filePath}`;
      let written = true;
      const replace = req.query.replace === '1';
      const refresh = req.query.refresh === '1';
      const bump = req.query.bump === '1';
      // The same rule the signed modes have: `replace` rewrites a manifest, `refresh` one result object, `bump` one
      // result object while its ETag is the one named. The marker is never written through a URL.
      if (
        isPaidResultMarkerPath(filePath) ||
        (bump && (replace || refresh || !isPaidResultObjectPath(filePath))) ||
        (replace && refresh) ||
        (replace && !isPaidResultManifestPath(filePath)) ||
        (refresh && !isPaidResultObjectPath(filePath))
      ) {
        throw new BadRequestError('This mode does not apply to this path');
      }
      if (bump && !(await adapter.conditionalCapabilities()).bump) {
        // The URL that brought the request was signed by a replica that honoured it: this store does not, and the key
        // lock alone does not make the compare-then-write safe here. Refused before anything is written.
        throw new BadRequestError(
          'This store does not support a conditional bump',
        );
      }
      try {
        if (bump) {
          const ifMatch: unknown = req.query.ifMatch;
          if (typeof ifMatch !== 'string' || !ETAG_VALUE.test(ifMatch)) {
            throw new BadRequestError('ifMatch must be one ETag');
          }
          const outcome = await adapter.writeObjectIfMatch(
            storageKey,
            body,
            ifMatch,
          );
          if (outcome === 'gone') {
            res.status(HTTP_STATUS.NOT_FOUND).json({ error: 'File not found' });
            return;
          }
          if (outcome === 'changed') {
            res.status(412).json({ error: 'The result changed' });
            return;
          }
        } else if (replace || refresh) {
          await adapter.writeObject(storageKey, body);
        } else {
          written = await adapter.writeObjectIfAbsent(storageKey, body);
        }
      } catch (error) {
        throw storageUnavailable(STORAGE_WRITE_FAILED_MESSAGE, error);
      }
      if (!written) {
        // Answered here, not thrown: losing the race is the normal outcome, not a request error to log.
        res.status(412).json({ error: 'A result is already stored here' });
        return;
      }
      res
        .status(HTTP_STATUS.OK)
        .json({ path: filePath, size: body.byteLength });
    } catch (error) {
      next(error);
    }
  }

  /** Local storage's stand-in for a signed GET. */
  async getPaidResultFile(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      // One value each: a repeated or split parameter is an array, and never reaches a key or a response.
      const recordParam: unknown = req.params.recordId;
      if (typeof recordParam !== 'string' || recordParam === '') {
        throw new BadRequestError('recordId must be a single value');
      }
      const pathParam: unknown = req.params[0];
      if (typeof pathParam !== 'string' || pathParam === '') {
        throw new BadRequestError('path must be a single value');
      }
      const adapter = await this.localArtifactAdapter(req);
      const filePath = pathParam;
      const opened = await adapter.openObject(
        `${paidResultsRecordRoot(orgId, recordParam)}/${filePath}`,
      );
      if (opened === null) {
        // A miss is the cache's normal path: answered here, not thrown, so it is not logged as a failed request.
        res.status(HTTP_STATUS.NOT_FOUND).json({ error: 'File not found' });
        return;
      }
      // The version and write time a client needs for a conditional bump, read from the descriptor being served.
      try {
        const st = await opened.handle.stat({ bigint: true });
        res.set('ETag', `"${localEtagOf(st)}"`);
        const mtimeMs = Number(st.mtimeNs / BigInt(1_000_000));
        res.set('Last-Modified', new Date(mtimeMs).toUTCString());
        // The exact stamp (a local file carries milliseconds, the header whole seconds): what the refresh fence compares.
        res.set('X-Last-Modified-Ms', String(mtimeMs));
      } catch (statError) {
        void opened.handle.close();
        throw statError;
      }
      this.sendOpenedFile(req, res, next, opened, filePath);
    } catch (error) {
      next(error);
    }
  }

  async listPaidResults(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const claimed = (req.query as { orgId?: unknown }).orgId;
      if (claimed !== undefined && claimed !== orgId) {
        throw new ForbiddenError(
          'The organization in the request does not match the storage token',
        );
      }
      // One value each: a repeated or split parameter is an array, and never reaches a key or a response.
      const recordParam: unknown = req.params.recordId;
      if (typeof recordParam !== 'string' || recordParam === '') {
        throw new BadRequestError('recordId must be a single value');
      }
      const prefixQuery: unknown = req.query.prefix;
      const afterQuery: unknown = req.query.after;
      if (
        (prefixQuery !== undefined && typeof prefixQuery !== 'string') ||
        (afterQuery !== undefined && typeof afterQuery !== 'string')
      ) {
        throw new BadRequestError('prefix and after must be single values');
      }
      const prefix = prefixQuery;
      const after = afterQuery;
      const root = paidResultsRecordRoot(orgId, recordParam);
      const adapter = await this.initializeStorageAdapter(req);
      const capabilities = await this.paidResultCapabilities(req, adapter);
      const page = await adapter.listObjects(`${root}/${prefix ?? ''}`, {
        after,
        limit: PAID_RESULT_LIST_PAGE,
      });
      res.status(HTTP_STATUS.OK).json({
        objects: page.objects
          // A purge-cutoff sentinel is the store's clock reading, never a result.
          .filter(
            (o) =>
              o.key.startsWith(`${root}/`) &&
              !o.key.startsWith(`${root}/${PURGE_CUTOFF_FOLDER}/`) &&
              !o.key.startsWith(`${root}/${REFRESH_MARKER_FOLDER}/`),
          )
          .map((o) => ({
            path: o.key.slice(root.length + 1),
            size: o.size,
            lastModifiedMs: o.lastModifiedMs,
            ...(o.etag !== undefined && { etag: o.etag }),
          })),
        capabilities: capabilities.list,
        ...(page.next !== undefined && { next: page.next }),
      });
    } catch (error) {
      next(error);
    }
  }

  async deletePaidResults(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      this.assertBodyOrgMatchesToken(req, orgId);
      // One value each: a repeated or split parameter is an array, and never reaches a key or a response.
      const recordParam: unknown = req.params.recordId;
      if (typeof recordParam !== 'string' || recordParam === '') {
        throw new BadRequestError('recordId must be a single value');
      }
      const { paths } = req.body as { paths: string[] };
      const root = paidResultsRecordRoot(orgId, recordParam);
      const adapter = await this.initializeStorageAdapter(req);
      await adapter.deleteObjects(paths.map((p) => `${root}/${p}`));
      res.status(HTTP_STATUS.OK).json({ deleted: paths.length });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Deletes each path only while it is still the version named (its listed ETag). The answer says which were kept
   * (`changed`). A store that confirmed it cannot delete by version answers 200 with `unsupported: true` and deletes
   * nothing (the caller then takes its own fallback); one whose probe was denied or could not tell reads as "not supported" for a while and answers the same (never 503).
   * A request
   * that names versions is never turned into a plain delete.
   */
  async deletePaidResultsIfMatch(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      this.assertBodyOrgMatchesToken(req, orgId);
      const recordParam: unknown = req.params.recordId;
      if (typeof recordParam !== 'string' || recordParam === '') {
        throw new BadRequestError('recordId must be a single value');
      }
      const { items } = req.body as {
        items: { path: string; etag: string }[];
      };
      const root = paidResultsRecordRoot(orgId, recordParam);
      const adapter = await this.initializeStorageAdapter(req);
      const caps = await adapter.conditionalCapabilities();
      if (!caps.conditionalDelete) {
        res
          .status(HTTP_STATUS.OK)
          .json({ unsupported: true, deleted: 0, changed: [] });
        return;
      }
      const result = await adapter.deleteObjectsIfMatch(
        items.map(({ path, etag }) => ({ key: `${root}/${path}`, etag })),
      );
      const changed = result.changed.map((k) => k.slice(root.length + 1));
      res
        .status(HTTP_STATUS.OK)
        .json({ deleted: items.length - changed.length, changed });
    } catch (error) {
      next(error);
    }
  }

  /** Removes everything the cache holds for the record. Safe to repeat: nothing there is a success. */
  async purgePaidResultsOfRecord(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      // One value each: a repeated or split parameter is an array, and never reaches a key or a response.
      const recordParam: unknown = req.params.recordId;
      if (typeof recordParam !== 'string' || recordParam === '') {
        throw new BadRequestError('recordId must be a single value');
      }
      // The validator has coerced it to a positive integer; anything else (an array, a non-number) is refused here too.
      const beforeQuery: unknown = req.query.before;
      if (
        beforeQuery !== undefined &&
        typeof beforeQuery !== 'string' &&
        typeof beforeQuery !== 'number'
      ) {
        throw new BadRequestError('before must be a single value');
      }
      const adapter = await this.initializeStorageAdapter(req);
      const root = paidResultsRecordRoot(orgId, recordParam);
      // The cutoff is an instant the store's own clock returned (`purge-cutoff`): one in the future is not one.
      if (beforeQuery !== undefined) {
        const aheadMs = Number(beforeQuery) - Date.now();
        if (aheadMs > PURGE_CUTOFF_FUTURE_LIMIT_MS) {
          throw new BadRequestError('before is in the future');
        }
        if (aheadMs > PURGE_CUTOFF_FUTURE_WARN_MS) {
          this.logger.warn(
            'Paid-result purge cutoff is ahead of this service clock',
            { aheadMs },
          );
        }
      }
      if (beforeQuery === undefined) {
        await adapter.deleteTree(root);
      } else {
        // A purge that started at this instant removes only what existed then: a late DELETE (its caller lost its
        // lease and a newer one has stored results since) leaves the newer objects alone.
        await this.deletePaidResultsOlderThan(
          adapter,
          root,
          Number(beforeQuery),
        );
      }
      res.status(HTTP_STATUS.OK).json({ purged: true });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Removes the folders of up to `PAID_RESULT_PURGE_BATCH_MAX` records in one request (the same removal as the
   * per-record DELETE without `before`, which is what a re-purge hop does). Each id gets its own result: one folder
   * that cannot be removed never hides the others, and the caller repeats just the failed ones. Safe to repeat.
   */
  async purgePaidResultsBatch(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const body = req.body as { recordIds?: unknown };
      const ids = body.recordIds;
      // The validator has run; this refuses anything it did not (fail closed, and the bound holds on its own).
      if (
        !Array.isArray(ids) ||
        ids.length === 0 ||
        ids.length > PAID_RESULT_PURGE_BATCH_MAX ||
        !ids.every(
          (id) => typeof id === 'string' && RECORD_ID.test(id) && id !== 'org',
        )
      ) {
        throw new BadRequestError('recordIds must be 1 to 100 record ids');
      }
      const recordIds = ids as string[];
      const adapter = await this.initializeStorageAdapter(req);
      const results: Array<{
        recordId: string;
        purged: boolean;
        error?: string;
      }> = [];
      let cursor = 0;
      const worker = async (): Promise<void> => {
        for (;;) {
          const i = cursor++;
          if (i >= recordIds.length) return;
          const recordId = recordIds[i] as string;
          try {
            await adapter.deleteTree(paidResultsRecordRoot(orgId, recordId));
            results[i] = { recordId, purged: true };
          } catch (error) {
            // The detail stays in the log: a store error can carry a path or a credential hint.
            this.logger.error('Could not purge a paid-result folder', {
              recordId,
              error: error instanceof Error ? error.message : String(error),
            });
            results[i] = { recordId, purged: false, error: 'purge failed' };
          }
        }
      };
      await Promise.all(
        Array.from(
          {
            length: Math.min(
              PAID_RESULT_PURGE_BATCH_CONCURRENCY,
              recordIds.length,
            ),
          },
          worker,
        ),
      );
      res.status(HTTP_STATUS.OK).json({ results });
    } catch (error) {
      next(error);
    }
  }

  private async deletePaidResultsOlderThan(
    adapter: StorageServiceAdapter,
    root: string,
    before: number,
  ): Promise<void> {
    await purgePaidResultsOlderThan(adapter, root, before);
  }

  /**
   * The store's current time, as a cutoff for a purge that follows: a sentinel object is written to the record's folder
   * and its last-modified stamp (the object store's own clock, the one every stored result carries) is read back, so no
   * clock of the caller or of this service decides which objects a purge may remove. The sentinel is deleted again.
   */
  async paidResultsPurgeCutoff(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const recordParam: unknown = req.params.recordId;
      if (typeof recordParam !== 'string' || recordParam === '') {
        throw new BadRequestError('recordId must be a single value');
      }
      const adapter = await this.initializeStorageAdapter(req);
      const root = paidResultsRecordRoot(orgId, recordParam);
      // The refresh marker first: its own store timestamp is when this refresh began, and it is older than the
      // cutoff taken below. A bump or re-store of an object that predates it must not carry that object past the purge.
      await adapter.uploadDocumentToStorageService({
        buffer: Buffer.from(JSON.stringify({ startedMs: Date.now() })),
        documentPath: `${root}/${REFRESH_MARKER_PATH}`,
        mimeType: 'application/json',
        isVersioned: false,
      });
      // A folder of its own, so the lookup never depends on how many other sentinels a crash left beside it.
      const folder = `${root}/${PURGE_CUTOFF_FOLDER}/${randomUUID()}/`;
      const key = `${folder}stamp.json`;
      await adapter.uploadDocumentToStorageService({
        buffer: Buffer.from('{}'),
        documentPath: key,
        mimeType: 'application/json',
        isVersioned: false,
      });
      let cutoff: number;
      try {
        const page = await adapter.listObjects(folder, {
          limit: PAID_RESULT_LIST_PAGE,
        });
        const written = page.objects.find((o) => o.key === key);
        // A stamp that is not a positive number (an S3 object listed without LastModified reads as 0) is no stamp.
        if (written === undefined || !(written.lastModifiedMs > 0)) {
          throw new ServiceUnavailableError(
            'The store did not stamp the cutoff',
          );
        }
        cutoff = written.lastModifiedMs;
      } finally {
        await adapter.deleteObjects([key]).catch(() => undefined);
      }
      // The marker is written again now that the cutoff is known: its time is then at or after the cutoff, so a result
      // written before the cutoff (which the purge removes) can never be taken for one written after the refresh began,
      // by a run that still holds it and would store it again.
      await adapter.uploadDocumentToStorageService({
        buffer: Buffer.from(
          JSON.stringify({ startedMs: Date.now(), cutoffMs: cutoff }),
        ),
        documentPath: `${root}/${REFRESH_MARKER_PATH}`,
        mimeType: 'application/json',
        isVersioned: false,
      });
      // `marker`: the refresh marker was written before this cutoff was taken (a client with paid-result writes on
      // requires it: a service of an earlier release answers without).
      res.status(HTTP_STATUS.OK).json({ cutoff, marker: true });
    } catch (error) {
      next(error);
    }
  }

  /** Removes everything the cache holds for the token's org. */
  async purgePaidResultsOfOrg(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const adapter = await this.initializeStorageAdapter(req);
      await adapter.deleteTree(paidResultsOrgRoot(orgId));
      res.status(HTTP_STATUS.OK).json({ purged: true });
    } catch (error) {
      next(error);
    }
  }

  // The org comes from the storage token alone. A body that names another org
  // is refused before anything is created, rather than quietly ignored.
  private assertBodyOrgMatchesToken(
    req: AuthenticatedServiceRequest,
    orgId: string,
  ): void {
    const claimed = (req.body as { orgId?: unknown } | undefined)?.orgId;
    if (claimed !== undefined && claimed !== orgId) {
      throw new ForbiddenError(
        'The organization in the request does not match the storage token',
      );
    }
  }

  private artifactRoot(document: Document): string {
    const root = artifactSetRootOf(document);
    if (root === null) {
      throw new NotFoundError('Artifact set not found');
    }
    return root;
  }

  /**
   * A revision's files live on the storage it was first written to. After a
   * storage change, writing or reading it on the new one would split it.
   */
  private assertArtifactSetOnConfiguredStorage(
    document: Document,
    storageType: string,
  ): void {
    if (document.storageVendor !== getStorageVendor(storageType)) {
      throw new ConflictError(
        `This revision is stored on ${document.storageVendor}, not on the configured ${storageType} storage`,
      );
    }
  }

  private async findArtifactSet(
    req: AuthenticatedServiceRequest,
    orgId: string,
  ): Promise<Document> {
    const document = await getDocumentRepository().get(
      requireId(orgId, 'organization'),
      String(req.params.documentId),
    );
    if (!document?.artifactSet || document.isDeleted) {
      throw new NotFoundError('Artifact set not found');
    }
    return document;
  }

  private async findOrCreateArtifactSet(
    req: AuthenticatedServiceRequest,
    orgId: string,
    virtualRecordId: string,
    rev: string,
    writeId: string | undefined,
    storageVendor: StorageVendor,
  ): Promise<Document> {
    const userId = extractUserId(req);
    // One set per stored write of the revision (`writeId`), so no write can overwrite another's
    // files; without one, the revision's one shared set. A write's set is keyed `{rev}-{writeId}` in
    // the existing unique index on (org, vrid, rev): a rev is hex only, so code that keys a set by
    // revision alone never matches a write's set, and the index needs no change. A sidecar written
    // later for the same write lands in the same set, and the write stamp the repository moves is
    // how a delete that listed the set earlier sees that write.
    const key = artifactSetKey(rev, writeId);
    return getDocumentRepository().createArtifactSetOnce(
      {
        documentName: `revision_${key}`,
        documentPath: getArtifactSetFolder(orgId, virtualRecordId),
        orgId: requireId(orgId, 'organization'),
        isVersionedFile: false,
        initiatorUserId: userId !== null ? requireId(userId, 'user') : null,
        storageVendor,
        extension: '',
        artifactSet: {
          virtualRecordId,
          rev: key,
          ...(writeId !== undefined && { contentRev: rev, writeId }),
          root: getArtifactSetRoot(orgId, virtualRecordId, key),
        },
      },
      { now: Date.now(), staleMs: ARTIFACT_RETIRING_STALE_MS },
    );
  }

  private async remoteArtifactAdapter(
    req: AuthenticatedServiceRequest,
    storageType: string,
  ): Promise<StorageServiceAdapter | null> {
    return storageType === (StorageVendor.Local as string)
      ? null
      : this.initializeStorageAdapter(req);
  }

  /** `adapter` is null on local storage, whose files are served by this API. */
  private async artifactFileUrls(
    req: AuthenticatedServiceRequest,
    adapter: StorageServiceAdapter | null,
    document: Document,
    files: { path: string; contentType?: string }[],
    method: 'GET' | 'PUT',
  ): Promise<ArtifactFileUrl[]> {
    const root = this.artifactRoot(document);
    if (adapter === null) {
      const storageEndpoint = await storedServiceEndpoint(
        this.keyValueStoreService,
        'storage',
        this.config.endpoint,
      );
      const base = `${storageEndpoint}/api/v1/document/internal/artifacts/${String(document._id)}/files`;
      const headers: Record<string, string> = {
        Authorization:
          req.verifiedToken !== undefined
            ? `Bearer ${req.verifiedToken}`
            : (req.headers.authorization ?? ''),
      };
      if (method === 'PUT') {
        // The API parses JSON bodies before any route sees them, so the file
        // goes up as opaque bytes whatever it holds.
        headers['Content-Type'] = 'application/octet-stream';
      }
      return files.map(({ path }) => ({
        path,
        method,
        url: `${base}/${path}`,
        headers: { ...headers },
      }));
    }
    return Promise.all(
      files.map(async ({ path, contentType }) => ({
        path,
        method,
        ...(await adapter.signObjectUrl(`${root}/${path}`, {
          method,
          contentType,
          expiresInSeconds: ARTIFACT_URL_TTL_SECONDS,
        })),
      })),
    );
  }

  private async localArtifactAdapter(
    req: AuthenticatedServiceRequest,
  ): Promise<StorageServiceAdapter> {
    const storageType = await this.getConfiguredStorageType(req);
    if (storageType !== (StorageVendor.Local as string)) {
      throw new BadRequestError(
        'Artifact files are served by the API only on local storage; use the signed URLs',
      );
    }
    return this.initializeStorageAdapter(req);
  }

  /**
   * Removes a new document whose direct upload never arrived. Refused unless a
   * signed URL was issued for it and storage confirms its file is absent, so a
   * stored file never loses its document.
   *
   * The caller aborts only after its upload has failed, so the file it was
   * sending is no longer on its way. Even so, the delete is guarded on the
   * document still being an unfinished direct upload, and anything that did
   * land at the document's path is removed afterwards, so the end state is
   * never a stored file that nothing describes.
   */
  async abortDirectUpload(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = requireId(extractOrgId(req), 'organization');
      const { documentId } = req.params;
      const repo = getDocumentRepository();
      const document = await repo.get(orgId, String(documentId));
      if (!document) {
        throw new NotFoundError('Document does not exist');
      }
      if (document.awaitingDirectUpload !== true) {
        throw new ConflictError(
          'This document is not an unfinished direct upload',
        );
      }

      const adapter = await this.initializeStorageAdapter(req);
      let exists: boolean;
      try {
        exists = await adapter.objectExists(document);
      } catch (error) {
        throw storageUnavailable(
          'Could not confirm the file is absent from storage; the document was kept',
          error,
        );
      }
      if (exists) {
        // The upload completed: record the size it really has (the same adoption a verified read does), then refuse the abort.
        let adopted = false;
        try {
          const stat = await adapter.statObject(document);
          if (stat) {
            await repo.adoptDirectUpload(orgId, document._id, stat.size);
            adopted = true;
          }
        } catch (error) {
          this.logger.warn('Could not stat an arrived direct upload', {
            documentId: document._id,
            error: error instanceof Error ? error.message : String(error),
          });
        }
        if (!adopted) {
          await repo.clearAwaitingDirectUpload(orgId, document._id);
          await repo.bumpSeq(orgId, document._id);
        }
        throw new ConflictError(
          'The file arrived in storage; the document was kept',
        );
      }

      // Only a document still waiting for its direct upload may go: anything
      // that finished it in the meantime keeps its document.
      const removed = await repo.removeAwaitingDirectUpload(
        orgId,
        document._id,
      );
      if (!removed) {
        throw new ConflictError(
          'The document changed while it was being aborted; it was kept',
        );
      }

      // The signed link stays valid until it expires, so a file could still
      // arrive at this path. Nothing describes it now, so remove it.
      try {
        await adapter.deleteObject(document);
      } catch (error) {
        this.logger.warn('Could not clear the path of an aborted upload', {
          documentId: document._id,
          error: error instanceof Error ? error.message : String(error),
        });
      }
      res.status(HTTP_STATUS.OK).json({ deleted: true });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Removes a placeholder whose file never reached storage, for a writer whose upload failed before or during its
   * PUT. Refused (and kept) for anything that holds content: versions, a retirement, an artifact set, a live writer,
   * an object at its path, or a write after the state was read.
   */
  async abandonUnstored(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = requireId(extractOrgId(req), 'organization');
      const repo = getDocumentRepository();
      const document = await repo.get(orgId, String(req.params.documentId));
      if (!document) {
        res.status(HTTP_STATUS.OK).json({ deleted: false });
        return;
      }
      if (
        document.versionHistory?.length ||
        document.retiredAt ||
        document.artifactSet
      ) {
        throw new ConflictError('This document holds content; it was kept');
      }
      const state = await repo.peekWriteState(orgId, document._id);
      if (!state) {
        res.status(HTTP_STATUS.OK).json({ deleted: false });
        return;
      }
      if (state.writers.length > 0) {
        throw new ConflictError('This document is being written; it was kept');
      }
      const adapter = await this.initializeStorageAdapter(req);
      let exists: boolean;
      try {
        exists = await adapter.objectExists(document);
      } catch (error) {
        throw storageUnavailable(
          'Could not confirm the file is absent from storage; the document was kept',
          error,
        );
      }
      if (exists) {
        throw new ConflictError(
          'The file is in storage; the document was kept',
        );
      }
      if (!(await repo.removeIfWriteSeq(orgId, document._id, state.writeSeq))) {
        throw new ConflictError(
          'The document changed while it was being removed; it was kept',
        );
      }
      try {
        await adapter.deleteObject(document);
      } catch (error) {
        this.logger.warn(
          'Could not clear the path of an abandoned placeholder',
          {
            documentId: document._id,
            error: error instanceof Error ? error.message : String(error),
          },
        );
      }
      res.status(HTTP_STATUS.OK).json({ deleted: true });
    } catch (error) {
      next(error);
    }
  }

  /** One page of the rows filed under a knowledge-base folder, for the abandoned-upload sweep. */
  async pageUploads(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = requireId(extractOrgId(req), 'organization');
      const q = req.query as Record<string, string | undefined>;
      const after =
        q.afterPath !== undefined && q.afterId !== undefined
          ? { documentPath: q.afterPath, _id: q.afterId }
          : undefined;
      const page = await getDocumentRepository().pageUnderPrefix(
        orgId,
        getFullDocumentPath(orgId, String(q.prefix)),
        after,
        Number(q.scan ?? UPLOADS_PAGE_SCAN_MAX),
        Number(q.createdAfter),
        Number(q.createdBefore),
      );
      res.status(HTTP_STATUS.OK).json({
        items: page.items.map((i) => {
          const connectorId = i.customMetadata?.find(
            (m) => m.key === 'connectorId' && typeof m.value === 'string',
          )?.value as string | undefined;
          return {
            _id: i._id,
            createdAt: i.createdAt,
            awaitingDirectUpload: i.awaitingDirectUpload === true,
            tags: connectorId ? { connectorId } : {},
          };
        }),
        next: page.next
          ? { afterPath: page.next.documentPath, afterId: page.next._id }
          : null,
      });
    } catch (error) {
      next(error);
    }
  }

  // Same condition as download (getDocumentInfoFromDb): absent, another org's, or deleted.
  async findMissingDocuments(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = requireId(extractOrgId(req), 'organization');
      const { documentIds } = req.body as { documentIds: string[] };
      const requested = [...new Set(documentIds)];
      const wellFormed = requested.filter(isHexId);
      const found = new Set<string>();
      if (wellFormed.length > 0) {
        for (const id of await getDocumentRepository().findExistingIds(
          orgId,
          wellFormed,
        )) {
          found.add(id);
        }
      }
      res
        .status(HTTP_STATUS.OK)
        .json({ missing: requested.filter((id) => !found.has(id)) });
    } catch (error) {
      next(error);
    }
  }

  async deleteByConnector(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = String(extractOrgId(req));
      const connectorId = String(req.params.connectorId);
      const { scope } = connectorStorageScope(orgId, connectorId);
      const adapter = await this.initializeStorageAdapter(req);
      const deleted = await deleteConnectorDocuments(
        adapter,
        orgId,
        scope,
        this.logger,
      );
      if (deleted === null) {
        res.status(HTTP_STATUS.ACCEPTED).json({ running: true });
        return;
      }
      res.status(HTTP_STATUS.OK).json({ deleted });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Pages the virtual record ids whose documents deleteByConnector would
   * remove for this connector, so a caller can hand shared ones over first.
   */
  async listConnectorVirtualRecords(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const connectorId = String(req.params.connectorId);
      const after =
        typeof req.query.after === 'string' ? req.query.after : undefined;
      const limit = Number(req.query.limit ?? CONNECTOR_VRID_PAGE_DEFAULT);
      const { scope } = connectorStorageScope(orgId, connectorId);
      const { rows, next: cursor } =
        await getDocumentRepository().pageByConnector(
          orgId,
          scope,
          after,
          limit,
        );
      const ids = new Set<string>();
      for (const doc of rows) {
        const vrid = virtualRecordIdOf(orgId, doc);
        if (vrid !== null) ids.add(vrid);
      }
      res
        .status(HTTP_STATUS.OK)
        .json({ virtualRecordIds: [...ids], next: cursor });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Pages a connector's live documents with their string tags and creation
   * time, optionally only those uploaded to one folder, so a caller can find
   * the ones no record refers to any more.
   */
  async listConnectorDocuments(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const connectorId = String(req.params.connectorId);
      const after =
        typeof req.query.after === 'string' ? req.query.after : undefined;
      const limit = Number(req.query.limit ?? CONNECTOR_DOCUMENT_PAGE_DEFAULT);
      const folder =
        typeof req.query.path === 'string'
          ? getFullDocumentPath(orgId, req.query.path)
          : undefined;
      const { scope } = connectorStorageScope(orgId, connectorId);
      const { rows, next: cursor } =
        await getDocumentRepository().pageConnectorDocuments(
          orgId,
          scope,
          after,
          limit,
          folder,
        );
      res.status(HTTP_STATUS.OK).json({
        documents: rows.map((doc) => ({
          documentId: doc._id,
          documentName: doc.documentName ?? null,
          documentPath: doc.documentPath ?? null,
          createdAt: typeof doc.createdAt === 'number' ? doc.createdAt : null,
          tags: Object.fromEntries(
            (doc.customMetadata ?? [])
              .filter((m) => typeof m.value === 'string')
              .map((m) => [m.key, m.value]),
          ),
        })),
        next: cursor,
      });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Hands a deleted connector's copies of shared virtual records over to a
   * surviving holder: each document moves to `newPath` and is re-tagged with
   * the holder's connector. The `_id` is kept, so the virtual record mapping
   * stays valid. Only documents `fromConnectorId` would delete are moved; a
   * document already at `newPath` with the new tag counts as moved, so a
   * retry is safe.
   */
  async relocateVirtualRecords(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgIdText = extractOrgId(req);
      const { fromConnectorId, moves } = req.body as {
        fromConnectorId: string;
        moves: RelocateMove[];
      };
      const { isInScope } = connectorStorageScope(orgIdText, fromConnectorId);
      const storageType = await this.getConfiguredStorageType(req);
      const adapter = await this.initializeStorageAdapter(req);

      const moved: string[] = [];
      const failed: string[] = [];
      const missing: string[] = [];
      await this.withLocalStorageLock(req, orgIdText, async () => {
        for (const move of moves) {
          const newFullPath = getFullDocumentPath(orgIdText, move.newPath);
          // A revision's files are keyed by virtual record, not by connector: the
          // repository leaves them out, they stay where they are when the
          // record changes connector.
          const docs = await getDocumentRepository().listForRelocate(
            orgIdText,
            move.virtualRecordId,
            flatRecordPath(orgIdText, move.virtualRecordId),
          );
          const handedOver = (d: MatchedTreeDocument): boolean =>
            d.documentPath === newFullPath &&
            tagOf(d, 'connectorId') === move.connectorId;
          const toMove = docs.filter((d) => !handedOver(d) && isInScope(d));
          if (toMove.length === 0) {
            (docs.some(handedOver) ? moved : missing).push(
              move.virtualRecordId,
            );
            continue;
          }
          let ok = true;
          for (const doc of toMove) {
            const tags = (doc.customMetadata ?? []).filter(
              (m) => m.key !== 'connectorId' && m.key !== 'recordGroupId',
            );
            tags.push({ key: 'connectorId', value: move.connectorId });
            if (move.recordGroupId !== undefined) {
              tags.push({ key: 'recordGroupId', value: move.recordGroupId });
            }
            if (
              !(await this.relocateDocument(
                adapter,
                storageType,
                doc,
                newFullPath,
                orgIdText,
                {
                  customMetadata: tags,
                },
              ))
            ) {
              ok = false;
            }
          }
          (ok ? moved : failed).push(move.virtualRecordId);
        }
      });

      this.logger.info('relocate: shared virtual records handed over', {
        fromConnectorId,
        moved: moved.length,
        failed: failed.length,
        missing: missing.length,
      });
      res.status(HTTP_STATUS.OK).json({ moved, failed, missing });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Runs `fn` alone among this org's moves, relocations and purges when storage
   * is local. A directory rename and the row rewrite after it must not
   * interleave with another of those, or rows end up pointing where the files
   * no longer are. Object stores move each document on its own, so they need no lock.
   */
  private async withLocalStorageLock<T>(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    orgId: string,
    fn: () => Promise<T>,
  ): Promise<T> {
    if ((await this.getConfiguredStorageType(req)) !== 'local') {
      return fn();
    }
    return treeMoveLock(orgId).runExclusive(() =>
      aloneAmongProcesses(orgId, fn),
    );
  }

  async moveTree(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      const { oldPath, newPath, virtualRecordId, virtualRecordIds } =
        req.body as {
          oldPath: string;
          newPath: string;
          virtualRecordId?: string;
          virtualRecordIds?: string[];
        };

      if (!oldPath) {
        throw new BadRequestError('oldPath is required');
      }
      if (!newPath) {
        throw new BadRequestError('newPath is required');
      }

      // Whole segments only: folder names such as "Q1..Q2" are legitimate.
      const hasParentSegment = (p: string) => p.split(/[\\/]/).includes('..');
      if (hasParentSegment(oldPath) || hasParentSegment(newPath)) {
        throw new BadRequestError(
          'oldPath/newPath must not contain ".." segments',
        );
      }

      const oldFullPath = getFullDocumentPath(orgId, oldPath);
      const newFullPath = getFullDocumentPath(orgId, newPath);

      // Moving a tree under itself (e.g. a/b -> a/b/c) would make the
      // post-move delete of the old root also wipe the freshly-written new
      // objects nested beneath it. Reject rather than corrupt.
      if (newFullPath.startsWith(`${oldFullPath}/`)) {
        throw new BadRequestError(
          'newPath must not be a descendant of oldPath',
        );
      }
      // Body strings arrive trimmed, so a path ending in a space can equal its trimmed twin.
      // Moving a tree onto itself moves nothing; trying would answer 404 when the folder on
      // disk keeps the space.
      if (newFullPath === oldFullPath) {
        res.status(HTTP_STATUS.OK).json({ moved: 0 });
        return;
      }

      await this.withLocalStorageLock(req, orgId, async () => {
        // Org isolation comes from the "${orgId}/PipesHub/" prefix baked into
        // oldFullPath, and the repository filters on the org independently of
        // the path string. Soft-deleted rows are kept in underPrefix: a local
        // renameTree moves their files too, so their paths must be rewritten
        // with the rest.
        const underPrefix = await getDocumentRepository().subtree(
          orgId,
          oldFullPath,
        );
        const matched = underPrefix.filter((d) => d.isDeleted !== true);

        if (matched.length === 0) {
          res.status(HTTP_STATUS.OK).json({ moved: 0 });
          return;
        }

        // When the caller names what it owns, anything else under oldPath
        // belongs to a twin whose name sanitizes to the same path (a Doc
        // "Reports" next to a folder "Reports", two emails "Invoice") and must
        // stay put. Soft-deleted rows count too: a directory rename would carry
        // their files away from the paths their rows record.
        let collision = false;
        let docsToMove = matched;

        if (virtualRecordId) {
          // Callers use this form only when they cannot list what the record
          // holds, so everything below oldPath moves; only another record's
          // documents at the exact path are known not to be its own.
          const vridSuffix = `_${virtualRecordId}`;
          const isMyDoc = (d: MatchedTreeDocument): boolean =>
            d.documentName.endsWith(vridSuffix);
          if (
            underPrefix.some(
              (d) => d.documentPath === oldFullPath && !isMyDoc(d),
            )
          ) {
            collision = true;
            docsToMove = matched.filter(
              (d) => d.documentPath !== oldFullPath || isMyDoc(d),
            );
          }
        } else if (virtualRecordIds) {
          const owned = new Set(virtualRecordIds);
          const isOwnedDoc = (d: MatchedTreeDocument): boolean => {
            const name = d.documentName;
            return owned.has(name.slice(name.indexOf('_') + 1));
          };
          if (underPrefix.some((d) => !isOwnedDoc(d))) {
            collision = true;
            docsToMove = matched.filter(isOwnedDoc);
          }
        }
        const reportsCollision =
          Boolean(virtualRecordId) || virtualRecordIds !== undefined;

        if (docsToMove.length === 0) {
          const resp: { moved: number; collision?: boolean } = { moved: 0 };
          if (reportsCollision) resp.collision = collision;
          res.status(HTTP_STATUS.OK).json(resp);
          return;
        }

        const storageType = await this.getConfiguredStorageType(req);
        const adapter = await this.initializeStorageAdapter(req);

        let failedIds: string[];
        if (collision) {
          // Per-document moves regardless of storage type — a directory
          // rename would catch the sibling's blobs too.
          ({ failedIds } = await this.moveTreeRemote(
            adapter,
            storageType,
            oldFullPath,
            newFullPath,
            docsToMove,
            orgId,
          ));
        } else if (storageType === 'local') {
          ({ failedIds } = await this.moveTreeLocal(
            adapter,
            oldFullPath,
            newFullPath,
            underPrefix,
            orgId,
          ));
        } else {
          ({ failedIds } = await this.moveTreeRemote(
            adapter,
            storageType,
            oldFullPath,
            newFullPath,
            docsToMove,
            orgId,
          ));
        }

        // `failed` is only present when at least one document's blob could not
        // be relocated -- those documents were left fully unmoved (see
        // moveTreeRemote) and the caller should surface/retry them explicitly
        // rather than assume the whole tree moved cleanly.
        const response: {
          moved: number;
          failed?: string[];
          collision?: boolean;
        } = {
          moved: docsToMove.length - failedIds.length,
        };
        if (failedIds.length > 0) {
          response.failed = failedIds;
        }
        if (reportsCollision) {
          response.collision = collision;
        }
        res.status(HTTP_STATUS.OK).json(response);
      });
    } catch (error) {
      next(error);
    }
  }

  private async moveTreeLocal(
    adapter: StorageServiceAdapter,
    oldFullPath: string,
    newFullPath: string,
    matched: MatchedTreeDocument[],
    orgId: string | undefined,
  ): Promise<{ failedIds: string[] }> {
    let renamed = true;
    try {
      await adapter.renameTree(oldFullPath, newFullPath);
    } catch (error) {
      if (!(error instanceof StorageNotFoundError)) throw error;
      // The store keeps documentPath trimmed, so a folder whose name ends in a
      // space is not at oldFullPath; the rows' own file URLs say where it is.
      const source = this.untrimmedSource(adapter, oldFullPath, matched);
      renamed = false;
      if (source !== null) {
        try {
          await adapter.renameTree(source, newFullPath);
          renamed = true;
        } catch (retry) {
          if (!(retry instanceof StorageNotFoundError)) throw retry;
        }
      }
      // Not renamed: a retry after a rename that went through while its row
      // updates did not; the files are already at newFullPath, so only the rows
      // need fixing.
    }

    // Rows written under oldFullPath after the snapshot moved with the directory.
    const seen = new Set(matched.map((m) => m._id));
    const late = orgId
      ? (await getDocumentRepository().subtree(orgId, oldFullPath)).filter(
          (d) => !seen.has(d._id),
        )
      : [];
    const rows = [...matched, ...late];

    // Each row is rewritten to where its folder actually is, not where this
    // move expected it, so a file another move or writer touched in between
    // is never pointed at a path it is not at.
    const located = await adapter.locateDocuments(
      newFullPath,
      rows.map((r) => r._id),
    );
    if (!renamed && located.size === 0) {
      throw new StorageNotFoundError(
        'Source prefix does not exist in local storage',
      );
    }

    const updates: { id: string; set: Record<string, unknown> }[] = [];
    for (const doc of rows) {
      const actualPath = located.get(doc._id);
      if (actualPath === undefined) continue;
      updates.push({
        id: doc._id,
        set: {
          documentPath: actualPath,
          ...this.buildStorageUrlSet(
            adapter,
            StorageVendor.Local,
            doc,
            actualPath,
            doc.documentName,
            orgId,
          ),
        },
      });
    }
    // Live rows of this move whose folder is not under the new path were not
    // moved; the caller is told, as for object stores, so it can repair them.
    const failedIds = matched
      .filter((d) => d.isDeleted !== true && !located.has(d._id))
      .map((d) => d._id);
    const missing = rows.length - updates.length;
    if (missing > 0) {
      this.logger.warn(
        'moveTree: documents not found under the new path were left as they were',
        { missing },
      );
    }
    // Bounded round trips for a large tree; each update names its own row, so
    // the batches are independent.
    for (let i = 0; i < updates.length; i += TREE_MOVE_WRITE_BATCH) {
      await getDocumentRepository().setFieldsMany(
        updates.slice(i, i + TREE_MOVE_WRITE_BATCH),
      );
    }
    return { failedIds };
  }

  /**
   * The folder on disk that oldFullPath names when the stored path was trimmed:
   * oldFullPath plus the trailing whitespace every row's own local file URL
   * shows. Null when no row shows any (nothing to fall back to). Refuses when
   * the rows disagree or one cannot say, so a guess never moves a folder.
   */
  private untrimmedSource(
    adapter: StorageServiceAdapter,
    oldFullPath: string,
    rows: MatchedTreeDocument[],
  ): string | null {
    const segments = (url: string): string[] =>
      new URL(url).pathname.split('/').map(decodeURIComponent);
    const base = segments(adapter.getObjectUrl(oldFullPath));
    const last = base.length - 1;
    const name = base[last] ?? '';
    // undefined: this row's URL does not name a folder for oldFullPath.
    const suffixes = new Set<string | undefined>();
    for (const row of rows) {
      let suffix: string | undefined;
      try {
        const own = row.local?.localPath
          ? segments(row.local.localPath)
          : undefined;
        const seg = own?.[last];
        if (
          own &&
          seg !== undefined &&
          base.slice(0, last).every((s, i) => s === own[i]) &&
          seg.startsWith(name) &&
          seg.slice(name.length).trim() === ''
        ) {
          suffix = seg.slice(name.length);
        }
      } catch {
        suffix = undefined; // not a file URL
      }
      suffixes.add(suffix);
    }
    const found = [...suffixes];
    if (!found.some((x) => x)) return null;
    if (found.length === 1) return `${oldFullPath}${found[0]}`;
    throw new ConflictError(
      'The documents under this path do not agree on where their folder is stored; nothing was moved',
    );
  }

  // For S3/Azure, renameObject is copy-then-delete-the-source: the old blob
  // is gone the instant it resolves. Each document's Mongo state (documentPath
  // + URL fields) is therefore committed IMMEDIATELY after that document's own
  // blob move succeeds -- never batched until after the loop -- so a failure
  // on document N can never leave an EARLIER document's blob moved while its
  // Mongo row still points at the (now-deleted) old location. A document that
  // fails is left fully unmoved (blob untouched, Mongo untouched) and its id
  // is collected so the caller can see which ones need a retry/manual look.
  // Every key a document touches is under its own `<path>/<_id>` root, so on an
  // object store several documents move at once, unless one lies in another's root;
  // local storage stays one by one.
  private async moveTreeRemote(
    adapter: StorageServiceAdapter,
    storageType: string,
    oldFullPath: string,
    newFullPath: string,
    matched: MatchedTreeDocument[],
    orgId: string | undefined,
  ): Promise<{ failedIds: string[] }> {
    // A path that runs through another moved document's folder: removing that folder takes this one's files too, so
    // whether its copy is made first must not depend on timing. Such a move keeps the listed order.
    const ids = new Set(matched.map((doc) => doc._id));
    const nested = matched.some((doc) =>
      doc.documentPath.split('/').some((part) => ids.has(part)),
    );
    const relocated = await mapWithConcurrency(
      matched,
      storageType === 'local' || nested ? 1 : TREE_MOVE_CONCURRENCY,
      (doc) =>
        this.relocateDocument(
          adapter,
          storageType,
          doc,
          `${newFullPath}${doc.documentPath.slice(oldFullPath.length)}`,
          orgId,
        ),
    );

    return {
      failedIds: matched.filter((_, i) => !relocated[i]).map((doc) => doc._id),
    };
  }

  /**
   * Moves one document's files to docNewFullPath and commits its Mongo row
   * (documentPath, URL fields, plus `extraSet`) in one write. Returns false,
   * leaving the document fully unmoved, when its blob could not be relocated.
   */
  private async relocateDocument(
    adapter: StorageServiceAdapter,
    storageType: string,
    doc: MatchedTreeDocument,
    docNewFullPath: string,
    orgId: string | undefined,
    extraSet: Record<string, unknown> = {},
  ): Promise<boolean> {
    const docId = doc._id;
    const oldRoot = getDocumentRootPath(
      String(orgId),
      docId,
      undefined,
      doc.documentPath,
    );
    const newRoot = getDocumentRootPath(
      String(orgId),
      docId,
      undefined,
      docNewFullPath,
    );

    // Same-path move: nothing to relocate (doc root and leaf filename are
    // both unchanged without a rename).
    if (oldRoot === newRoot) {
      if (Object.keys(extraSet).length === 0) {
        return true;
      }
      try {
        await getDocumentRepository().setFields(doc._id, extraSet);
        return true;
      } catch (error) {
        this.logger.warn('relocate: could not update a document', {
          document_id: docId,
          error: error instanceof Error ? error.message : String(error),
        });
        return false;
      }
    }

    const ext = normalizeExtension(doc.extension ?? '');
    const oldFilePath = getCurrentFilePath(
      oldRoot,
      doc.documentName,
      ext,
      !!doc.isVersionedFile,
    );
    const newFilePath = getCurrentFilePath(
      newRoot,
      doc.documentName,
      ext,
      !!doc.isVersionedFile,
    );

    try {
      if (doc.isVersionedFile) {
        await adapter.copyTree(`${oldRoot}/versions`, `${newRoot}/versions`);
      }
      await adapter.renameObject(oldFilePath, newFilePath);
    } catch (error) {
      // The wrapper's message ("Failed to rename object in S3") hides why;
      // the vendor's code (AccessDenied, NoSuchKey) says it.
      this.logger.warn(
        'moveTree: failed to relocate a blob; leaving it at its old path',
        { document_id: docId, ...storageCause(error) },
      );
      return false;
    }

    // For S3/Azure, renameObject is copy-then-delete-the-source, so the row
    // is committed the moment this document's own blob moved: a later
    // document failing can never leave this one pointing at a deleted object.
    const set: Record<string, unknown> = {
      documentPath: docNewFullPath,
      ...this.buildStorageUrlSet(
        adapter,
        storageType,
        doc,
        docNewFullPath,
        doc.documentName,
        orgId,
      ),
      ...extraSet,
    };
    try {
      await getDocumentRepository().setFields(doc._id, set);
    } catch (error) {
      // The blob already moved but Mongo didn't take the update -- this
      // document is now genuinely inconsistent and needs manual repair.
      this.logger.error(
        'moveTree: blob relocated but the record update failed; the document needs manual repair',
        { document_id: docId, error },
      );
      return false;
    }

    // Only delete the old blob once Mongo already points at the new path, so
    // a crash in between never orphans a row that references a gone object.
    try {
      await adapter.deleteTree(oldRoot);
    } catch {
      // best-effort cleanup; a stale blob at the old path is not fatal
    }
    return true;
  }

  private buildStorageUrlSet(
    adapter: StorageServiceAdapter,
    storageType: string,
    doc: MatchedTreeDocument,
    docNewFullPath: string,
    nameForThisDoc: string,
    orgId: string | undefined,
  ): Record<string, unknown> {
    const ext = normalizeExtension(doc.extension ?? '');
    const newRoot = getDocumentRootPath(
      String(orgId),
      doc._id,
      undefined,
      docNewFullPath,
    );
    const liveKey = getCurrentFilePath(
      newRoot,
      nameForThisDoc,
      ext,
      !!doc.isVersionedFile,
    );
    const liveUrl = adapter.getObjectUrl(liveKey);

    const set: Record<string, unknown> = {};
    // local.url is an _id-based download endpoint that never changes on move;
    // only local.localPath (the concrete file:// path) must be rewritten.
    if (storageType === StorageVendor.Local) {
      set['local.localPath'] = liveUrl;
    } else if (storageType === StorageVendor.AzureBlob) {
      set['azureBlob.url'] = liveUrl;
    } else if (storageType === (StorageVendor.Gcs as string)) {
      set['gcs.url'] = liveUrl;
    } else {
      set['s3.url'] = liveUrl;
    }

    if (doc.isVersionedFile && doc.versionHistory?.length) {
      set.versionHistory = doc.versionHistory.map((v) => {
        if (v.prunedAt !== undefined) return v;
        const vExt = normalizeExtension(v.extension ?? doc.extension ?? '');
        const versionUrl = adapter.getObjectUrl(
          getVersionFilePath(newRoot, v.version ?? 0, vExt),
        );
        if (storageType === StorageVendor.Local) {
          return {
            ...v,
            local: { url: v.local?.url ?? '', localPath: versionUrl },
          };
        }
        if (storageType === StorageVendor.AzureBlob) {
          return {
            ...v,
            azureBlob: { ...(v.azureBlob ?? {}), url: versionUrl },
          };
        }
        if (storageType === (StorageVendor.Gcs as string)) {
          return { ...v, gcs: { ...(v.gcs ?? {}), url: versionUrl } };
        }
        return { ...v, s3: { ...(v.s3 ?? {}), url: versionUrl } };
      });
    }
    return set;
  }

  async downloadDocument(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const adapter = await this.initializeStorageAdapter(req);
      const version = req.query.version;
      const expirationTimeInSeconds = req.query.expirationTimeInSeconds;

      // lean: this path only reads fields off the document and signs a URL, so
      // it does not need a hydrated model. Hydration is ~20% of gateway CPU and
      // this is the hottest route on it.
      const docResult: DocumentInfoResponse | undefined = await getDocumentInfo(
        req,
        next,
        true,
      ); // Use the middleware to get docInfo
      if (!docResult) {
        throw new NotFoundError('Document does not exist');
      }

      const document = docResult.document;
      const resolvedVersion =
        version !== undefined ? Number(version) : undefined;

      if (
        resolvedVersion !== undefined &&
        resolvedVersion >= (document.versionHistory?.length ?? 0)
      ) {
        throw new BadRequestError("This version doesn't exist");
      }

      if (!document.isVersionedFile && resolvedVersion !== undefined) {
        throw new BadRequestError('This is a non-versioned document');
      }
      assertVersionStored(document, resolvedVersion);

      const storageType = await this.readConfiguredStorageType(req);
      const storageVendorInETCD = storageType;

      // TODO: fix this usage
      if (document.storageVendor !== storageVendorInETCD) {
        throw new ConflictError(
          'Storage vendor mismatch, provided storage vendor is not the same as the one used to create the document',
        );
      }

      // A stored document may lack an extension, whatever the schema type says.
      const stored: { extension?: string } = document;
      // A named request is always an attachment: a name with nothing usable left falls back to the document's.
      const fileName =
        typeof req.query.fileName === 'string'
          ? (downloadBaseName(req.query.fileName, stored.extension) ??
            document.documentName)
          : undefined;
      if (
        fileName !== undefined &&
        document.storageVendor !== StorageVendor.Local
      ) {
        // A named link goes to a browser: a missing object is our 404, not the bucket's error page.
        await this.assertObjectPresent(adapter, document);
      }
      const signedUrlResult = await adapter.getSignedUrl(
        document,
        resolvedVersion,
        // An active type (HTML, SVG) through a signed URL is a download, never a page (SEC-FS-04).
        fileName ??
          (isActiveContentType(getMimeType(stored.extension ?? ''))
            ? document.documentName
            : undefined),
        Math.min(
          expirationTimeInSeconds ? Number(expirationTimeInSeconds) : 3600,
          MAX_SIGNED_URL_TTL_SECONDS,
        ),
      );

      if (document.storageVendor === StorageVendor.Local) {
        // Local files are bound to the identity the caller verified (`ifMatch`): S3 and Azure callers send `If-Match` themselves.
        const ifMatch =
          typeof req.query.ifMatch === 'string' ? req.query.ifMatch : undefined;
        const range = req.headers.range;
        const ifRange = req.headers['if-range'];
        serveFileFromLocalStorage(
          document,
          res,
          resolvedVersion,
          ifMatch,
          typeof range === 'string' ? range : undefined,
          typeof ifRange === 'string' ? ifRange : undefined,
          fileName,
        );
      } else {
        res.status(200).json({ signedUrl: signedUrlResult.data });
      }
    } catch (error) {
      next(error);
    }
  }

  private async assertObjectPresent(
    adapter: StorageServiceAdapter,
    document: Document,
  ): Promise<void> {
    let present: boolean;
    try {
      present = await adapter.objectExists(document);
    } catch (error) {
      throw storageUnavailable(
        'Could not check that the file is in storage; try the download again',
        error,
      );
    }
    if (!present) {
      throw new NotFoundError('The file is no longer in storage');
    }
  }

  async getDocumentBuffer(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { version } = req.query;
      const docResult: DocumentInfoResponse | undefined = await getDocumentInfo(
        req,
        next,
      );
      if (!docResult) {
        throw new NotFoundError('Document does not exist');
      }

      const document = docResult.document;
      const lengthOfVersionHistory = document.versionHistory
        ? document.versionHistory.length
        : 0;

      const resolvedVersion =
        version !== undefined ? Number(version) : undefined;

      if (
        resolvedVersion !== undefined &&
        resolvedVersion > lengthOfVersionHistory
      ) {
        throw new BadRequestError("This version doesn't exist");
      }
      assertVersionStored(document, resolvedVersion);

      const adapter = await this.initializeStorageAdapter(req);
      const bufferResult = await adapter.getBufferFromStorageService(
        document,
        resolvedVersion,
      );

      if (bufferResult.statusCode === HTTP_STATUS.OK) {
        // Raw bytes: res.json() spells every byte as a number, and past ~140 MB
        // that string outgrows V8's limit and kills the process.
        res
          .status(HTTP_STATUS.OK)
          .type('application/octet-stream')
          .send(bufferResult.data);
      } else {
        res.status(HTTP_STATUS.INTERNAL_SERVER).json('Failed to get buffer');
      }
    } catch (error) {
      next(error);
    }
  }
  async createDocumentBuffer(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { buffer, size } = req.body.fileBuffer;

      const docResult: DocumentInfoResponse | undefined = await getDocumentInfo(
        req,
        next,
      );
      if (!docResult) {
        throw new NotFoundError('Document does not exist');
      }

      const document = docResult.document;
      // A retired document may still be mapped by a lookup an older writer holds;
      // refusing here sends that writer to a replacement document of its own.
      if (document.retiredAt) {
        throw new DocumentRetiredError();
      }

      const adapter = await this.initializeStorageAdapterForWrite(req);
      // The bytes and the save of the row run in one writer window: a reader never trusts the fingerprint while they may change.
      const uploadData = await withWriteWindow(document, async () => {
        let uploadResult: StorageServiceResponse<string>;
        try {
          uploadResult = await adapter.updateBuffer(buffer, document);
        } catch (error) {
          throw storageUnavailable(STORAGE_WRITE_FAILED_MESSAGE, error);
        }

        if (uploadResult.statusCode !== 200) {
          throw storageUnavailable(STORAGE_WRITE_FAILED_MESSAGE, {
            statusCode: uploadResult.statusCode,
          });
        }
        await this.saveDocument(document, {
          mutationCount: (document.mutationCount ?? 0) + 1,
          sizeInBytes: size,
        });
        return uploadResult.data;
      });
      res.status(200).json(uploadData);
    } catch (error) {
      next(error);
    }
  }

  /**
   * Marks a document retired: later in-place buffer writes get 404
   * DOCUMENT_RETIRED. Idempotent; the first mark's time is kept. Reads are
   * unaffected.
   */
  async retireDocumentById(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const retired = await getDocumentRepository().retire(
        extractOrgId(req),
        String(req.params.documentId),
        Date.now(),
      );
      if (!retired) {
        throw new NotFoundError('Document not found', { logLevel: 'warn' });
      }
      res.status(HTTP_STATUS.OK).json({ retiredAt: retired.retiredAt });
    } catch (error) {
      next(error);
    }
  }

  async uploadNextVersionDocument(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { buffer, originalname, size, mimetype } = req.body.fileBuffer;
      const currentVersionNote = req.body.currentVersionNote;
      const nextVersionNote = req.body.nextVersionNote;
      const userId = extractUserId(req);
      // Converted before any storage write, so a malformed id can't leave new bytes behind a stale record.
      const initiatedByUserId = userId ? requireId(userId, 'user') : undefined;
      const orgId = extractOrgId(req);
      const docResult: DocumentInfoResponse | undefined = await getDocumentInfo(
        req,
        next,
      );

      if (!docResult) {
        throw new NotFoundError('Error fetching document from db');
      }

      const document = docResult.document;
      const storageType = document.storageVendor;
      // The row is updated in memory as the steps below run, and the new
      // versions are written to the store once, at the end.
      const addedVersions: DocumentVersion[] = [];
      const addVersion = (version: DocumentVersion): void => {
        document.versionHistory = document.versionHistory ?? [];
        document.versionHistory.push(version);
        addedVersions.push(version);
      };

      if (!document.isVersionedFile) {
        throw new BadRequestError('This document cannot be versioned');
      }

      const uploadedFileExtension = path.extname(originalname);

      const normalizedDocumentExtension = normalizeExtension(
        document.extension ?? '',
      )
        .trim()
        .toLowerCase();
      const normalizedUploadedExtension = normalizeExtension(
        uploadedFileExtension,
      )
        .trim()
        .toLowerCase();
      if (normalizedDocumentExtension !== normalizedUploadedExtension) {
        throw new BadRequestError(
          `Uploaded file extension ${uploadedFileExtension} does not match the original document extension ${document.extension}`,
        );
      }

      const adapter = await this.initializeStorageAdapterForWrite(req);
      const basePath = getDocumentRootPath(
        orgId,
        document._id,
        '',
        document.documentPath,
      );
      const ext = normalizeExtension(document.extension ?? '');

      // No versions yet (e.g. presigned upload): save current as v0 first so we don't overwrite it
      if (!document.versionHistory?.length) {
        const versionFilePath = getVersionFilePath(basePath, 0, ext);
        const bufferResponse = await adapter.getBufferFromStorageService(
          document,
          undefined,
        );

        if (bufferResponse.statusCode !== 200) {
          // `msg` is the storage service's own status text: it says what broke,
          // so it belongs in the log. `data` is the file itself and never goes
          // here. The person gets the sentence a failed first upload shows.
          this.logger.error(
            'Failed to read the current file before versioning',
            {
              documentId: document._id,
              statusCode: bufferResponse.statusCode,
              error: bufferResponse.msg,
            },
          );
          throw new InternalServerError(STORAGE_WRITE_FAILED_MESSAGE);
        }

        const response = await this.cloneDocument(
          document,
          bufferResponse.data as Buffer,
          versionFilePath,
          next,
          adapter,
        );

        if (!response || response.statusCode !== 200) {
          // `data` is the storage service's response body, which can carry the
          // file or customer content, so only its status and message are kept.
          this.logger.error('Failed to save the previous version', {
            documentId: document._id,
            statusCode: response?.statusCode,
            error: response?.msg,
          });
          throw new InternalServerError(STORAGE_WRITE_FAILED_MESSAGE);
        }

        const configStorageType = (await this.readConfiguredStorageType(
          req,
        )) as string;

        addVersion({
          version: 0,
          [configStorageType]: {
            url: response?.data,
          },
          mutationCount: document.mutationCount,
          size: document.sizeInBytes,
          extension: document.extension,
          note: currentVersionNote,
          initiatedByUserId,
          createdAt: Date.now(),
        });
      } else {
        // Check if document changed (current vs last version)
        const isDocumentChanged = !(await this.compareDocuments(
          document,
          undefined,
          document.versionHistory.length - 1,
          adapter,
        ));

        // If current document was modified since last version, save it as a new version first
        if (isDocumentChanged) {
          const versionToSave = document.versionHistory?.length ?? 0;
          const versionFilePath = getVersionFilePath(
            basePath,
            versionToSave,
            ext,
          );
          const bufferResponse = await adapter.getBufferFromStorageService(
            document,
            undefined,
          );

          if (bufferResponse.statusCode !== 200) {
            // `msg` is the storage service's own status text: it says what broke,
            // so it belongs in the log. `data` is the file itself and never goes
            // here. The person gets the sentence a failed first upload shows.
            this.logger.error(
              'Failed to read the current file before versioning',
              {
                documentId: document._id,
                statusCode: bufferResponse.statusCode,
                error: bufferResponse.msg,
              },
            );
            throw new InternalServerError(STORAGE_WRITE_FAILED_MESSAGE);
          }

          const response = await this.cloneDocument(
            document,
            bufferResponse.data as Buffer,
            versionFilePath,
            next,
            adapter,
          );

          if (!response || response.statusCode !== 200) {
            // `data` is the storage service's response body, which can carry the
            // file or customer content, so only its status and message are kept.
            this.logger.error('Failed to save the previous version', {
              documentId: document._id,
              statusCode: response?.statusCode,
              error: response?.msg,
            });
            throw new InternalServerError(STORAGE_WRITE_FAILED_MESSAGE);
          }

          addVersion({
            version: versionToSave,
            [document.storageVendor]: {
              url: response?.data,
            },
            mutationCount: document.mutationCount,
            size: document.sizeInBytes,
            extension: document.extension,
            note: currentVersionNote,
            initiatedByUserId,
            createdAt: Date.now(),
          });
        }
      }

      // Now upload the new file - parallelize version and current writes
      const nextVersion = document.versionHistory?.length ?? 0;
      const versionFilePath = getVersionFilePath(basePath, nextVersion, ext);
      const currentFilePath = getCurrentFilePath(
        basePath,
        document.documentName ?? '',
        ext,
        !!document.isVersionedFile,
      );

      const nextVersionPayload: FilePayload = {
        buffer: buffer,
        mimeType: mimetype,
        documentPath: versionFilePath,
        isVersioned: document.isVersionedFile,
      };

      const currentPayload: FilePayload = {
        buffer: buffer,
        mimeType: mimetype,
        documentPath: currentFilePath,
        isVersioned: document.isVersionedFile,
      };

      // The writes of the new bytes and the save of the row run in one writer window.
      const saved = await withWriteWindow(document, async () => {
        // The version file first, then the current file. Written together, a
        // failed version write could still replace the current file while the
        // document keeps describing the previous one.
        const versionResponse = await writeToStorage(
          adapter,
          nextVersionPayload,
        );
        const currentResponse = await writeToStorage(adapter, currentPayload);

        const fileExtension = path.extname(originalname);

        // Update document metadata
        document.mutationCount = (document.mutationCount ?? 0) + 1;
        document.sizeInBytes = size;

        addVersion({
          version: nextVersion,
          [document.storageVendor]: {
            url: versionResponse?.data,
          },
          size: size,
          mutationCount: document.mutationCount,
          extension: fileExtension,
          note: nextVersionNote,
          initiatedByUserId,
          createdAt: Date.now(),
        });
        const storageUrl: Pick<Document, 's3' | 'azureBlob' | 'gcs'> = {};
        if (storageType === StorageVendor.S3 && currentResponse?.data) {
          storageUrl.s3 = { url: currentResponse.data };
        } else if (
          storageType === StorageVendor.AzureBlob &&
          currentResponse?.data
        ) {
          storageUrl.azureBlob = { url: currentResponse.data };
        } else if (storageType === StorageVendor.Gcs && currentResponse.data) {
          storageUrl.gcs = { url: currentResponse.data };
        }

        // Single save at the end
        return await this.saveDocument(
          document,
          {
            mutationCount: document.mutationCount,
            sizeInBytes: document.sizeInBytes,
            ...storageUrl,
          },
          addedVersions,
        );
      });

      res.status(HTTP_STATUS.OK).json(saved);
      void this.pruneAfterNewVersion(req, saved);
    } catch (error) {
      next(error);
    }
  }

  private pruneAfterNewVersion(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    document: Document,
  ): Promise<void> {
    return pruneAfterNewVersion(
      () => this.initializeStorageAdapter(req),
      document,
      this.logger,
    );
  }

  async rollBackToPreviousVersion(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      // Version is validated by RollBackToPreviousVersionSchema and available as a number in query/body.
      const version =
        (req.query.version as number | undefined) ??
        (req.body as { version?: number })?.version;
      const { note } = req.body as { note: string };
      const userId = extractUserId(req);
      // Converted before any storage write, so a malformed id can't leave new bytes behind a stale record.
      const initiatedByUserId = userId ? requireId(userId, 'user') : undefined;
      const orgId = extractOrgId(req);
      const docResult: DocumentInfoResponse | undefined = await getDocumentInfo(
        req,
        next,
      );
      if (!docResult) {
        throw new NotFoundError('Document Id does not exist');
      }

      const document = docResult.document;

      if (!document.isVersionedFile) {
        throw new BadRequestError(
          'This is a non-versioned document, no previous exists',
        );
      }

      if (version === undefined || version === null) {
        throw new BadRequestError(
          'version is required for rollback (body: { "version": 0, "note": "..." })',
        );
      }

      const versionNum = version;
      const currentVersion = document.versionHistory?.length ?? 0;

      if (versionNum >= currentVersion - 1) {
        throw new BadRequestError(
          `Cannot rollback to version ${versionNum}: current latest is version ${currentVersion - 1}`,
        );
      }
      assertVersionStored(document, versionNum);
      const adapter = await this.initializeStorageAdapter(req);
      const basePath = getDocumentRootPath(
        orgId,
        document._id,
        '',
        document.documentPath,
      );
      const ext = normalizeExtension(document.extension ?? '');

      const bufferResult = await adapter.getBufferFromStorageService(
        document,
        versionNum,
      );

      if (bufferResult.statusCode !== HTTP_STATUS.OK) {
        this.logger.error('Failed to read the version being rolled back to', {
          documentId: document._id,
          version: versionNum,
          statusCode: bufferResult.statusCode,
          error: bufferResult.msg,
        });
        throw new InternalServerError(STORAGE_WRITE_FAILED_MESSAGE);
      }

      // Checked before any byte is written: a failure here must not leave changed bytes behind an unchanged row.
      if (!isValidStorageVendor(document.storageVendor)) {
        throw new BadRequestError(
          `Invalid storage type: ${document.storageVendor}`,
        );
      }

      // Cloning the version over the current file changes the document's bytes: the clones and the save run in one writer window.
      const saved = await withWriteWindow(document, async () => {
        const currentFileResponse = await this.cloneDocument(
          document,
          bufferResult.data as Buffer,
          getCurrentFilePath(basePath, document.documentName ?? '', ext, true),
          next,
          adapter,
        );

        if (!currentFileResponse) {
          throw new InternalServerError(
            'Some error occurred while cloning document',
          );
        }

        const nextVersion = document.versionHistory
          ? document.versionHistory.length
          : 0;
        const newDocumentFilePath = getVersionFilePath(
          basePath,
          nextVersion,
          ext,
        );
        const response = await this.cloneDocument(
          document,
          bufferResult.data as Buffer,
          newDocumentFilePath,
          next,
          adapter,
        );

        if (!response) {
          throw new InternalServerError(
            'Some error occurred while cloning document',
          );
        }

        const mutationCount = (document.mutationCount ?? 0) + 1;
        const restoredSize = document.versionHistory?.[versionNum]?.size;
        return await this.saveDocument(
          document,
          { mutationCount, sizeInBytes: restoredSize },
          [
            {
              version: nextVersion,
              [document.storageVendor]: {
                url: response?.data,
              },
              mutationCount,
              extension: document.extension,
              note: note,
              size: restoredSize,
              initiatedByUserId,
              createdAt: Date.now(),
            },
          ],
        );
      });

      res.status(HTTP_STATUS.OK).json(saved);
    } catch (error) {
      next(error);
    }
  }

  async uploadDirectDocument(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { documentId } = req.params;
      const orgId = extractOrgId(req);

      const document = await getDocumentRepository().get(
        requireId(orgId, 'organization'),
        String(documentId),
      );

      if (!document?.documentPath) {
        throw new NotFoundError('Document / Document Path does not exist');
      }
      const adapter = await this.initializeStorageAdapterForWrite(req);
      const basePath = document.documentPath.endsWith(String(documentId))
        ? document.documentPath
        : `${document.documentPath}/${documentId}`;
      const ext = normalizeExtension(document.extension ?? '');
      const pathForUpload = getCurrentFilePath(
        basePath,
        document.documentName ?? '',
        ext,
        !!document.isVersionedFile,
      );
      const presignedUrlResponse =
        await adapter.generatePresignedUrlForDirectUpload(pathForUpload);

      if (presignedUrlResponse.statusCode !== 200) {
        const errorMetadata: ErrorMetadata = {
          statusCode: presignedUrlResponse.statusCode,
          requestedUrl: presignedUrlResponse.data?.url,
          errorMessage: presignedUrlResponse.msg,
          timestamp: new Date().toISOString(),
        };
        throw new InternalServerError(
          'Error generating presigned URL for part:',
          errorMetadata,
        );
      }

      const url = presignedUrlResponse.data?.url;
      if (!url) {
        throw new InternalServerError('Failed to generate presigned URL');
      }

      const storageVendor = document.storageVendor;
      if (!isValidStorageVendor(storageVendor ?? '')) {
        throw new BadRequestError(`Invalid storage type: ${storageVendor}`);
      }

      const storageUrl: Pick<Document, 's3' | 'azureBlob' | 'gcs'> = {};
      if (storageVendor === StorageVendor.S3) {
        storageUrl.s3 = {
          url: getBaseUrl(url) as string,
        };
      } else if (storageVendor === StorageVendor.AzureBlob) {
        storageUrl.azureBlob = {
          url: getBaseUrl(url) as string,
        };
      } else if (storageVendor === StorageVendor.Gcs) {
        storageUrl.gcs = {
          url: getBaseUrl(url) as string,
        };
      }

      // The link can change this document's bytes at any time within its life, with no event the server sees: the sequence moves
      // at issue, before the link leaves (nothing is handed out if it cannot).
      let bumped: { writeSeq: number } | null;
      try {
        bumped = await getDocumentRepository().bumpSeq(
          requireId(orgId, 'organization'),
          document._id,
        );
      } catch (error) {
        throw withCause(
          new ServiceUnavailableError(STORAGE_WRITE_FAILED_MESSAGE),
          error,
        );
      }
      if (!bumped) {
        throw new NotFoundError('Document does not exist');
      }
      await this.saveDocument(document, storageUrl);
      res.status(HTTP_STATUS.OK).json({
        signedUrl: presignedUrlResponse.data?.url,
        documentId: document._id,
      });
    } catch (error) {
      next(error);
    }
  }

  async documentDiffChecker(
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = extractOrgId(req);
      if (!orgId) {
        throw new NotFoundError('Organization ID not found');
      }
      // Fetch document info
      const docResult: DocumentInfoResponse | undefined = await getDocumentInfo(
        req,
        next,
      );

      if (!docResult) {
        throw new NotFoundError('Document does not exist');
      }

      const document = docResult.document;

      // for not versioned files, mutationCount>1 means the file was changed
      if (!document.isVersionedFile || !document.versionHistory?.length) {
        res.status(HTTP_STATUS.OK).json((document.mutationCount ?? 1) > 1);
        return;
      }

      const adapter = await this.initializeStorageAdapter(req);
      const isDocumentChanged = !(await this.compareDocuments(
        document,
        undefined,
        document.versionHistory.length - 1,
        adapter,
      ));

      if (isDocumentChanged) {
        res.status(HTTP_STATUS.OK).json(true);
      } else if (!isDocumentChanged) {
        res.status(HTTP_STATUS.OK).json(false);
      } else {
        throw new InternalServerError(
          'Some error occurred while comparing documents',
        );
      }
    } catch (error) {
      next(error);
    }
  }
}
