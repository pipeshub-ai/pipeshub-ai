/**
 * Signed uploads. The internal routes take the organisation from the service token and nothing else; the local-disk
 * link takes it from its own signature. No storage key, link or token is ever logged.
 */
import { createHash, randomUUID } from 'crypto';
import { Request, Response } from 'express';
import {
  BadRequestError,
  ConflictError,
  LargePayloadError,
  NotImplementedError,
  ServiceUnavailableError,
  TooManyRequestsError,
  UnauthorizedError,
  UnsupportedMediaTypeError,
} from '../../../libs/errors/http.errors';
import { AuthenticatedServiceRequest } from '../../../libs/middlewares/types';
import { getDocumentRepository } from '../../../libs/repositories/document';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { parseKvObject } from '../../../libs/utils/kv-object.utils';
import {
  DefaultStorageConfig,
  resolveFrontendPublicUrl,
} from '../../tokens_manager/services/cm.service';
import { endpoint } from '../constants/constants';
import { getMimeType } from '../mimetypes/mimetypes';
import {
  copyFolder,
  copyKey,
  fitsType,
  LOCAL_UPLOAD_PATH,
  readUploadLink,
  signUploadLink,
  temporaryKey,
  UPLOAD_HEAD_BYTES,
  UPLOAD_LINK_TTL_SECONDS,
  UPLOAD_MIN_FREE_BYTES,
  UPLOAD_RETRY_AFTER_SECONDS,
  UPLOAD_TOKEN_HEADER,
  UploadLink,
  UploadRef,
  UploadSends,
} from '../services/ingest-uploads.service';
import {
  StorageVendor,
  UploadWriteOutcome,
} from '../types/storage.service.types';
import {
  claimUpload,
  createDocumentOnce,
  requestFingerprint,
  UPLOAD_LEASE_MS,
} from '../utils/idempotency';
import { storedServiceEndpoint } from '../utils/service-endpoint';
import {
  extractOrgId,
  getStorageVendor,
  requireId,
  storageUnavailable,
} from '../utils/utils';
import { StorageController } from './storage.controller';

/** A type no body parser of the app reads, so the bytes reach the route as a stream. */
const UPLOAD_CONTENT_TYPE = 'application/octet-stream';
const DOCUMENT_NAME = 'content';
const BAD_LINK = 'This upload link is not valid or has expired';
const CANNOT_KEEP = 'The storage in use cannot check and keep uploads';
const BEING_MADE = 'This copy is already being made; try again later';
const STORAGE_FAILED = "The upload couldn't be handled by storage; try again";

interface SignBody {
  connectorId: string;
  uploadId: string;
  extension: string;
  size: number;
  sha256: string;
  forServer?: boolean;
}

interface CompleteBody {
  connectorId: string;
  uploadId: string;
  copyId: string;
  extension: string;
  size: number;
  sha256: string;
}

interface DeleteBody {
  connectorId: string;
  uploadId: string;
  copyId?: string;
}

/** Plain text that can be indexed and has no type registered for its ending. */
const SOURCE_CODE_EXTENSIONS = new Set(
  'pyi pyx pxd mts cts scala groovy gradle lua'.split(' '),
);

export class IngestUploadsController {
  private readonly sends = new UploadSends();

  constructor(
    private readonly storage: () => StorageController,
    private readonly keyValueStore: KeyValueStoreService,
    private readonly defaults: () => DefaultStorageConfig,
    private readonly logger: Logger = Logger.getInstance({
      service: 'IngestUploads',
    }),
  ) {}

  /** One PUT link for one temporary key. */
  async sign(req: AuthenticatedServiceRequest, res: Response): Promise<void> {
    const orgId = requireId(extractOrgId(req), 'organization');
    const { connectorId, uploadId, extension, size, sha256, forServer } =
      req.body as SignBody;
    const mimeType = this.mimeTypeOf(extension);
    const storage = this.storage();
    if (size > (await storage.uploadSizeLimitBytes(req))) {
      throw new LargePayloadError(
        'The file is larger than this install accepts',
      );
    }
    const key = temporaryKey({ orgId, connectorId, uploadId });
    const expires = Math.floor(Date.now() / 1000) + UPLOAD_LINK_TTL_SECONDS;
    const linkUntil = new Date(expires * 1000).toISOString();
    res.setHeader('Cache-Control', 'no-store');

    if (
      (await storage.resolveStorageType(req)) ===
      (StorageVendor.Local as string)
    ) {
      const token = signUploadLink(storage.uploadLinkKey(), {
        orgId,
        connectorId,
        uploadId,
        size,
        sha256,
        expires,
      });
      res.status(200).json({
        url: `${await this.publicUrl()}${LOCAL_UPLOAD_PATH}`,
        method: 'PUT',
        headers: {
          'Content-Type': UPLOAD_CONTENT_TYPE,
          'Content-Length': String(size),
          [UPLOAD_TOKEN_HEADER]: token,
        },
        linkUntil,
      });
      return;
    }

    const adapter = await storage.initializeStorageAdapter(req);
    // Said before anything is sent: such a file could never be completed.
    if (!adapter.canKeepUploads()) throw new NotImplementedError(CANNOT_KEEP);
    const signed = await adapter
      .signObjectUrl(key, {
        method: 'PUT',
        contentType: mimeType,
        contentLength: size,
        sha256,
        uploadLink: true,
        ownUse: forServer === true,
        expiresInSeconds: UPLOAD_LINK_TTL_SECONDS,
      })
      .catch((error: unknown) => {
        throw storageUnavailable(
          "Storage can't sign an upload link with its current settings",
          error,
        );
      });
    res.status(200).json({
      url: signed.url,
      method: 'PUT',
      headers: signed.headers,
      linkUntil,
    });
  }

  /** Copies the uploaded object to a new key, checks the copy and records it as a document. */
  async complete(
    req: AuthenticatedServiceRequest,
    res: Response,
  ): Promise<void> {
    const orgId = requireId(extractOrgId(req), 'organization');
    const { connectorId, uploadId, copyId, extension, size, sha256 } =
      req.body as CompleteBody;
    const mimeType = this.mimeTypeOf(extension);
    const ref: UploadRef = { orgId, connectorId, uploadId };
    const storage = this.storage();
    const vendor = getStorageVendor(await storage.resolveStorageType(req));
    const adapter = await storage.initializeStorageAdapter(req);
    if (!adapter.canKeepUploads()) throw new NotImplementedError(CANNOT_KEEP);
    const repository = getDocumentRepository();

    // The row is claimed before the copy. An attempt that does not come back loses it once its lease has run out, and
    // may still wake up after that: so every attempt writes a file of its own, and ends only what it still holds.
    // Not renewed: the largest file (1 GB) outlasts the lease only below 1.8 MB/s, and its late attempt harms nothing.
    const lease = randomUUID();
    const { document, replayed } = await createDocumentOnce(
      {
        documentName: DOCUMENT_NAME,
        documentPath: copyFolder(ref, copyId),
        orgId,
        isVersionedFile: false,
        initiatorUserId: null,
        storageVendor: vendor,
        extension: `.${extension}`,
        mimeType,
      },
      {
        key: createHash('sha256')
          .update(`ingest\n${connectorId}\n${uploadId}\n${copyId}`)
          .digest('hex'),
        fingerprint: requestFingerprint({ extension, size, sha256 }),
      },
      {
        uploadLeaseToken: lease,
        uploadLeaseExpiresAt: Date.now() + UPLOAD_LEASE_MS,
      },
    );
    if (replayed) {
      if (document[vendor]?.url) {
        res
          .status(200)
          .json({ status: 'ready', documentId: document._id, size });
        return;
      }
      // A file on the storage used before is not an unfinished one.
      if (
        document.storageVendor !== vendor ||
        !(await claimUpload(document, vendor, lease))
      )
        throw new ConflictError(BEING_MADE);
    }

    const source = temporaryKey(ref);
    const destination = copyKey(ref, copyId, lease);
    /**
     * Removes the row if it is still this attempt's, then this attempt's file. Never the file alone while the row names
     * it: the finish can be stored although its answer was lost.
     */
    const undo = async (): Promise<'held' | 'taken' | 'gone'> => {
      if (await repository.removeUnstored(document._id, vendor, lease)) {
        await adapter.removeUpload(destination);
        return 'held';
      }
      const row = await repository.get(orgId, document._id);
      const stored = row?.[vendor];
      if (!(stored?.localPath ?? stored?.url)?.includes(lease))
        await adapter.removeUpload(destination);
      return row === null ? 'gone' : 'taken';
    };
    let refusal:
      'not_found' | 'size_mismatch' | 'hash_mismatch' | 'type_mismatch';
    let left: 'held' | 'taken' | 'gone';
    try {
      // What the attempt before this one left half made.
      if (replayed && document.uploadLeaseToken)
        await adapter.removeUpload(
          copyKey(ref, copyId, document.uploadLeaseToken),
        );
      // Asked first: nothing too large is copied.
      const uploaded = await adapter.statUpload(source);
      if (uploaded === null) refusal = 'not_found';
      else if (uploaded !== size) refusal = 'size_mismatch';
      else {
        const url = await adapter.promoteUpload(source, destination, mimeType);
        // Read from our copy, never from what storage says of the upload.
        const copy =
          url === null
            ? null
            : await adapter.inspectUpload(destination, UPLOAD_HEAD_BYTES, size);
        if (url === null) refusal = 'hash_mismatch';
        else if (copy === null) refusal = 'not_found';
        else if (copy.size !== size) refusal = 'size_mismatch';
        else if (copy.sha256 !== sha256) refusal = 'hash_mismatch';
        else if (!fitsType(extension, mimeType, copy.head))
          refusal = 'type_mismatch';
        else {
          const saved = await repository.update(
            orgId,
            document._id,
            {
              sizeInBytes: size,
              [vendor]:
                vendor === StorageVendor.Local
                  ? {
                      url: await this.localDownloadUrl(document._id),
                      localPath: url,
                    }
                  : { url },
            },
            { holdLease: lease },
          );
          if (saved !== null) {
            res
              .status(200)
              .json({ status: 'ready', documentId: document._id, size });
            return;
          }
          // Deleted or taken over while the copy was being made.
          refusal = 'not_found';
        }
      }
      left = await undo();
      if (left === 'held' && refusal !== 'not_found')
        await adapter.removeUpload(source);
    } catch (error) {
      // Best effort: whoever asked also deletes this copyId.
      await undo().catch(() => {
        this.logger.warn('Could not clean up a failed upload copy', {
          document_id: document._id,
        });
      });
      throw storageUnavailable(STORAGE_FAILED, error);
    }
    // The attempt that took over has the answer.
    if (left === 'taken') throw new ConflictError(BEING_MADE);
    res.status(200).json({ status: refusal });
  }

  /**
   * Removes the temporary object, or with `copyId` that copy and its document. Removing what is gone succeeds.
   * `deleted: false`: the file is, or can only be, on another storage than the one in use, where it stays; the
   * document's row stays too, since it says where.
   */
  async delete(req: AuthenticatedServiceRequest, res: Response): Promise<void> {
    const orgId = requireId(extractOrgId(req), 'organization');
    const { connectorId, uploadId, copyId } = req.body as DeleteBody;
    const ref: UploadRef = { orgId, connectorId, uploadId };
    const storage = this.storage();
    const vendor = getStorageVendor(await storage.resolveStorageType(req));
    const adapter = await storage.initializeStorageAdapter(req);
    let deleted = adapter.canRemoveUploads();
    const removeUpload = async (key: string): Promise<void> => {
      if (adapter.canRemoveUploads()) await adapter.removeUpload(key);
    };
    try {
      if (copyId === undefined) {
        await removeUpload(temporaryKey(ref));
        // No link was ever signed for such a storage: what a client sent went to the one used before it.
        deleted = deleted && adapter.canKeepUploads();
      } else {
        // The row first: a copy still being made then finds none and removes its own file.
        const repository = getDocumentRepository();
        for (const row of await repository.listByFolders(orgId, [
          copyFolder(ref, copyId),
        ])) {
          if (deleted && row.storageVendor === vendor)
            await repository.remove(row._id, orgId);
          else deleted = false;
        }
        // Every attempt's file, also of one that never came back.
        const folder = copyFolder(ref, copyId);
        if (adapter.canKeepUploads()) {
          // One by one first: `deleteTree` is refused where a file has a snapshot or a lease.
          let after: string | undefined;
          do {
            const page = await adapter.listObjects(`${folder}/`, {
              after,
              limit: 100,
            });
            for (const { key } of page.objects) await adapter.removeUpload(key);
            after = page.next;
          } while (after !== undefined);
        }
        if (adapter.canRemoveUploads()) await adapter.deleteTree(folder);
      }
    } catch (error) {
      throw storageUnavailable(STORAGE_FAILED, error);
    }
    res.status(200).json({ deleted });
  }

  /** The local-disk link: the only route that takes a file's bytes. */
  async receive(req: Request, res: Response): Promise<void> {
    // Whatever is refused below leaves bytes unread, so the connection is not reused.
    res.setHeader('Connection', 'close');
    const storage = this.storage();
    const token = req.headers[UPLOAD_TOKEN_HEADER];
    const link =
      typeof token === 'string'
        ? readUploadLink(storage.uploadLinkKey(), token)
        : null;
    if (link === null) throw new UnauthorizedError(BAD_LINK);
    const key = temporaryKey(link);
    // Before anything is looked up or read: a send that has to wait costs nothing.
    const release = this.sends.take(key, link.orgId, link.size);
    if (release === null) {
      res.setHeader('Retry-After', String(UPLOAD_RETRY_AFTER_SECONDS));
      throw new TooManyRequestsError(
        'This upload is already being sent, or too many are; try again',
      );
    }
    let outcome: UploadWriteOutcome;
    try {
      outcome = await this.store(req, link, key);
    } finally {
      release();
    }
    switch (outcome) {
      case 'stored':
        res.status(200).json({});
        return;
      case 'too_large':
        throw new LargePayloadError('The file is larger than the link allows');
      case 'size_mismatch':
        throw new BadRequestError(
          'The file is not the size the link was made for',
        );
      case 'hash_mismatch':
        throw new BadRequestError(
          'The file is not the one the link was made for',
        );
      case 'no_space':
        throw new ServiceUnavailableError(
          'There is not enough free space on the server',
        );
      case 'expired':
        throw new UnauthorizedError(BAD_LINK);
    }
  }

  private async store(
    req: Request,
    link: UploadLink,
    key: string,
  ): Promise<UploadWriteOutcome> {
    if (req.headers['content-type'] !== UPLOAD_CONTENT_TYPE) {
      throw new UnsupportedMediaTypeError(
        `Send the file as ${UPLOAD_CONTENT_TYPE}`,
      );
    }
    const declared = req.headers['content-length'];
    if (declared !== undefined && Number(declared) > link.size) {
      throw new LargePayloadError('The file is larger than the link allows');
    }
    const storage = this.storage();
    const serviceRequest = storage.serviceRequestFor(link.orgId);
    if (
      (await storage.resolveStorageType(serviceRequest)) !==
      (StorageVendor.Local as string)
    ) {
      throw new UnauthorizedError(BAD_LINK);
    }
    // What the other open sends may still write is not free space.
    const minFreeBytes =
      UPLOAD_MIN_FREE_BYTES + this.sends.openBytes() - link.size;
    const adapter = await storage.initializeStorageAdapter(serviceRequest);
    return adapter
      .writeUpload(key, req, {
        size: link.size,
        sha256: link.sha256,
        minFreeBytes,
        notAfter: link.expires * 1000,
      })
      .catch((error: unknown) => {
        throw storageUnavailable(STORAGE_FAILED, error);
      });
  }

  private mimeTypeOf(extension: string): string {
    const mimeType =
      getMimeType(extension) ||
      (SOURCE_CODE_EXTENSIONS.has(extension) ? 'text/plain' : '');
    if (!mimeType)
      throw new UnsupportedMediaTypeError('This file type is not accepted');
    return mimeType;
  }

  private async localDownloadUrl(documentId: string): Promise<string> {
    const base = await storedServiceEndpoint(
      this.keyValueStore,
      'storage',
      this.defaults().endpoint,
    );
    return `${base}/api/v1/document/${documentId}/download`;
  }

  /** The address clients reach PipesHub at. Never taken from the request, whose Host header anyone can set. */
  private async publicUrl(): Promise<string> {
    const stored = await this.keyValueStore.get<string>(endpoint);
    const parsed = stored
      ? (parseKvObject(stored) as { frontend?: { publicEndpoint?: unknown } })
      : {};
    const url = parsed.frontend?.publicEndpoint;
    return resolveFrontendPublicUrl(typeof url === 'string' ? url : '');
  }
}
