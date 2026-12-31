import { constants as fsConstants, readFileSync, readlinkSync } from 'fs';
import fs, { FileHandle } from 'fs/promises';
import { readContent } from '../services/ingest-uploads.service';
import path from 'path';
import os from 'os';
import type { Readable } from 'stream';
import { createHash, randomUUID } from 'crypto';
import { injectable } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import { StorageServiceInterface } from '../services/storage.service';
import {
  FilePayload,
  StorageServiceResponse,
  Document,
  ObjectPage,
  ConditionalCapabilities,
  ConditionalDeleteResult,
  UploadContent,
  UploadWriteLimits,
  UploadWriteOutcome,
} from '../types/storage.service.types';
import {
  StorageError,
  StorageConfigurationError,
  StorageUploadError,
  StorageDownloadError,
  StorageNotFoundError,
  StorageValidationError,
  MultipartUploadError,
  PresignedUrlError,
} from '../../../libs/errors/storage.errors';
import { vendorFailure } from './vendor-failure';
import { LocalStorageConfig } from '../config/storage.config';
import { localEtagOf, type ObjectStat } from '../utils/storage-fingerprint';
import { withDeadline } from '../utils/call-deadline';
import { markClientSafe } from '../../../libs/errors/reader-friendly';
import {
  INVALID_LOCAL_MOUNT_NAME,
  isValidLocalMountName,
} from '../utils/local-mount-name';

/** A local read's fs failure as a StorageError: its text (an absolute path) becomes vendorText, never a log line. */
const readFailure = (message: string, error: unknown): StorageError =>
  error instanceof StorageError
    ? error
    : new StorageDownloadError(message, vendorFailure(error));

/**
 * A key's lock lease. A holder that stalls longer (event-loop stall, SIGSTOP) loses it to a taker, which is why the
 * holder checks its token just before the unlink or rename that ends its operation.
 */
const KEY_LOCK_LEASE_MS = 5 * 60 * 1000;
/** The file a lock holder stages its bytes in before the rename; a taker of an expired lock removes it (see writeFileAtomically). */
const stagedFileName = (token: string): string => `.${token}.tmp`;
const KEY_LOCK_WAIT_MS = 15_000;
const KEY_LOCK_POLL_MS = 10;

/**
 * Who a process is, for a lock on a mount other processes share: the boot and the PID namespace its pid belongs to. A
 * pid means something only inside one PID namespace of one boot, and two containers on a shared mount can have the same
 * hostname and unrelated pids, so a lock's owner is checked for liveness by pid only when it names the same boot and the
 * same PID namespace as this process; otherwise the lease alone decides. Unreadable (not Linux): no identity, no pid trust.
 */
function readProcessIdentity(): { boot?: string; pidNs?: string } {
  try {
    return {
      boot: readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim(),
      pidNs: readlinkSync('/proc/self/ns/pid'),
    };
  } catch {
    return {};
  }
}
const PROCESS_IDENTITY = readProcessIdentity();
/** A locked section (a conditional delete, a bump, a write of one key) that takes longer fails: it is a few file operations. */
const KEY_SECTION_DEADLINE_MS = 60_000;
/** A reclaim guard older than this was left by a contender that stopped. */
const KEY_LOCK_GUARD_STALE_MS = 10_000;

/**
 * File-system types (`statfs.type`) on which the lock file, the descriptor `fstat` and the rename-over are coherent
 * for every process that can reach the mount: ext4, xfs, btrfs, zfs, tmpfs, overlayfs. Anything else (NFS, CIFS,
 * FUSE, Ceph, Lustre, 9p, virtiofs...) reads as shared and honours no conditional operation.
 */
const LOCAL_CAPABILITY_MEMO = new Map<
  string,
  Promise<ConditionalCapabilities>
>();

const LOCAL_FS_TYPES = new Set<number>([
  0xef53, 0x58465342, 0x9123683e, 0x2fc12fc1, 0x01021994, 0x794c7630,
]);

// Local filesystems cap one name at 255 bytes; object stores do not, so their
// keys keep the full name. Names that fit are kept byte for byte.
const MAX_FILE_NAME_BYTES = 255;
const MAX_KEPT_EXTENSION_BYTES = 32;

function truncateUtf8(text: string, maxBytes: number): string {
  let out = '';
  let used = 0;
  for (const char of text) {
    const size = Buffer.byteLength(char);
    if (used + size > maxBytes) break;
    out += char;
    used += size;
  }
  return out;
}

/**
 * One path segment as a local filesystem can hold it: unchanged when it fits in
 * 255 bytes, else a cut of it plus `~<sha256[:16]>` of the full segment, keeping
 * a short extension so the stored file still has its type.
 */
export function fitPathSegment(full: string): string {
  if (Buffer.byteLength(full) <= MAX_FILE_NAME_BYTES) {
    return full;
  }
  const ext = path.extname(full);
  const documentName = full.slice(0, full.length - ext.length);
  const suffix = `~${createHash('sha256').update(full).digest('hex').slice(0, 16)}`;
  if (Buffer.byteLength(ext) <= MAX_KEPT_EXTENSION_BYTES) {
    const room = MAX_FILE_NAME_BYTES - Buffer.byteLength(suffix + ext);
    return `${truncateUtf8(documentName, room)}${suffix}${ext}`;
  }
  return `${truncateUtf8(full, MAX_FILE_NAME_BYTES - suffix.length)}${suffix}`;
}

/** The folder that holds local storage mounts, when set; the home directory is used otherwise. */
export const LOCAL_STORAGE_DIR_ENV = 'PIPESHUB_LOCAL_STORAGE_DIR';
/** The whitespace stripped from it: ASCII only. JavaScript's trim() also takes U+FEFF, Python's strip() U+0085 and U+001C-U+001F, so each would read another folder. */
const FOLDER_BLANKS = /^[ \t\n\r\v\f]+|[ \t\n\r\v\f]+$/g;

/**
 * The folder a local storage mount keeps its files in. With PIPESHUB_LOCAL_STORAGE_DIR set (the Helm chart sets it
 * to a folder on the data volume, because HOME there is an emptyDir and its files would go with the pod) it is
 * `<dir>/<mountName>`; unset or blank, it is under the home directory, by OS. A mount name that is not one folder
 * name (isValidLocalMountName) is refused. The query service's storage search
 * (`_resolve_mount_root` in storage_search.py) reads the same files and resolves the same path; both are pinned by
 * tests/modules/storage/providers/local-mount-path.cases.json. A relative folder is refused: the services that read
 * it run from different working directories.
 */
export function localMountPath(
  mountName: string,
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
  homeDir: () => string = () => os.homedir(),
): string {
  if (!isValidLocalMountName(mountName, platform)) {
    throw markClientSafe(
      new StorageConfigurationError(INVALID_LOCAL_MOUNT_NAME),
    );
  }
  const dir = (env[LOCAL_STORAGE_DIR_ENV] ?? '').replace(FOLDER_BLANKS, '');
  let base: string;
  if (dir !== '') {
    if (!path.isAbsolute(dir)) {
      throw new StorageConfigurationError(
        `${LOCAL_STORAGE_DIR_ENV} must be an absolute path`,
      );
    }
    base = dir;
  } else {
    switch (platform) {
      case 'darwin':
        base = path.join(homeDir(), 'Library');
        break;
      case 'win32':
        base = path.join(homeDir(), 'AppData');
        break;
      default: // Linux and others
        base = path.join(homeDir(), '.local');
    }
  }
  const mountPath = path.join(base, mountName);
  // Defense in depth: the mount is exactly the named folder inside the base folder, never anywhere else.
  if (path.relative(base, mountPath) !== mountName) {
    throw markClientSafe(
      new StorageConfigurationError(INVALID_LOCAL_MOUNT_NAME),
    );
  }
  return mountPath;
}

@injectable()
class LocalStorageAdapter implements StorageServiceInterface {
  /** The deadline of one locked section of a key (tests shorten it). */
  callDeadlineMs = KEY_SECTION_DEADLINE_MS;

  private readonly mountPath: string;
  private readonly baseUrl: string;
  private readonly mountName: string;
  private mountReady?: Promise<void>;
  private readonly logger = Logger.getInstance({
    service: 'LocalStorageAdapter',
  });

  constructor(credentials: LocalStorageConfig) {
    try {
      const { mountName, baseUrl } = credentials;

      // Validate required credentials
      if (!mountName || !baseUrl) {
        throw new StorageConfigurationError(
          'Missing required local storage configuration',
          {
            missingFields: {
              mountName: !mountName,
              baseUrl: !baseUrl,
            },
          },
        );
      }

      if (!isValidLocalMountName(mountName, process.platform)) {
        throw markClientSafe(
          new StorageConfigurationError(INVALID_LOCAL_MOUNT_NAME),
        );
      }

      this.mountName = mountName;
      this.baseUrl = baseUrl;

      this.mountPath = localMountPath(this.mountName);

      if (process.env.NODE_ENV == 'development') {
        this.logger.info('Local storage adapter initialized', {
          mountPath: this.mountPath,
          baseUrl: this.baseUrl,
          mountName: this.mountName,
        });
      }
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new StorageConfigurationError(
        'Failed to initialize local storage adapter',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * Resolves once the mount folder exists (made once, mode 0700, before any
   * operation touches it) and rejects with the reason when it cannot be made;
   * a later call tries again. Not started by the constructor: a background
   * mkdir there raced the first write and, on failure, was an unhandled rejection.
   */
  ensureReady(): Promise<void> {
    this.mountReady ??= this.ensureMountExists().catch((error: unknown) => {
      this.mountReady = undefined;
      throw error;
    });
    return this.mountReady;
  }

  /**
   * Ensures the mount directory exists with proper permissions
   */
  private async ensureMountExists(): Promise<void> {
    try {
      await fs.mkdir(this.mountPath, { recursive: true, mode: 0o700 });
      if (process.env.NODE_ENV == 'development') {
        this.logger.info(`Mount point "${this.mountPath}" initialized`);
      }
    } catch (error) {
      throw new StorageConfigurationError('Failed to initialize mount point', {
        mountPath: this.mountPath,
        ...vendorFailure(error),
      });
    }
  }

  /**
   * Writes beside the target and renames over it, so a write that fails part
   * way (disk full, storage gone) leaves the previous file whole instead of cut short.
   * With `ifAbsent`, the finished file is linked into place instead: a second
   * writer's link fails with EEXIST rather than replacing the first one's file,
   * and the call answers false.
   *
   * With `fence`, the writer holds a key lock whose token names the staged file
   * (`.<token>.tmp`). A taker of an expired lock removes that file, so a holder
   * that stalled after its last token check finds nothing to rename: its rename
   * fails with ENOENT and the call answers false, the newer write untouched. The
   * token check before the rename stays as the fast path.
   */
  private async writeFileAtomically(
    fullPath: string,
    data: Buffer,
    options: {
      ifAbsent?: boolean;
      fence?: { token: string; stillHeld: () => Promise<boolean> };
    } = {},
  ): Promise<boolean> {
    // Named independently of the target: a long but valid filename plus a suffix
    // can pass the filesystem's limit for one name component.
    const tempPath = path.join(
      path.dirname(fullPath),
      options.fence !== undefined
        ? stagedFileName(options.fence.token)
        : `.${randomUUID()}.tmp`,
    );
    try {
      await fs.writeFile(tempPath, data, { mode: 0o600 });
      if (options.fence !== undefined) {
        if (!(await options.fence.stillHeld())) {
          await fs.rm(tempPath, { force: true }).catch(() => undefined);
          return false;
        }
        try {
          await fs.rename(tempPath, fullPath);
        } catch (error) {
          // The taker of an expired lock removed the staged file: this holder lost the key and writes nothing.
          if (
            (error as { code?: string }).code === 'ENOENT' &&
            !(await fs.stat(tempPath).then(
              () => true,
              () => false,
            ))
          ) {
            return false;
          }
          throw error;
        }
        return true;
      }
      if (options.ifAbsent) {
        try {
          await fs.link(tempPath, fullPath);
        } catch (error) {
          if ((error as { code?: string }).code === 'EEXIST') {
            return false;
          }
          throw error;
        } finally {
          await fs.rm(tempPath, { force: true }).catch(() => undefined);
        }
        return true;
      }
      await fs.rename(tempPath, fullPath);
      return true;
    } catch (error) {
      await fs.rm(tempPath, { force: true }).catch(() => undefined);
      throw error;
    }
  }

  /**
   * Whether a file is stored at this path. Only a missing file answers false;
   * anything else (an unreadable folder, storage gone) rejects.
   */
  async objectExistsAtPath(documentPath: string): Promise<boolean> {
    const fullPath = this.assertInsideMount(
      path.join(this.mountPath, this.sanitizePath(documentPath)),
    );
    try {
      await fs.stat(fullPath);
      return true;
    } catch (error) {
      if ((error as { code?: string }).code === 'ENOENT') {
        return false;
      }
      throw error;
    }
  }

  /**
   * Size and synthetic ETag (`dev:ino:size:mtimeNs`) of the document's current file, through the same path guard as a read. Null
   * when the file or its recorded location is absent.
   */
  async statObject(document: Document): Promise<ObjectStat | null> {
    const relative = this.getLocalPathFromUrl(
      document.local?.localPath ?? document.local?.url,
    );
    if (relative === null || relative === '') return null;
    const located = await this.locateInsideRealMount(
      this.objectPathInMount(relative),
    );
    if (located === null) return null;
    try {
      const st = await fs.stat(located.target, { bigint: true });
      if (!st.isFile()) return null;
      return {
        size: Number(st.size),
        etag: localEtagOf(st),
        lastModified: new Date(Number(st.mtimeMs)).toISOString(),
      };
    } catch (error) {
      if ((error as { code?: string }).code === 'ENOENT') return null;
      throw error;
    }
  }

  /**
   * Removes the file a document (or one of its versions) points at. A file that
   * is already gone counts as removed, so a retried purge succeeds.
   */
  async deleteObject(document: Document): Promise<void> {
    const localPath = this.getLocalPathFromUrl(
      document.local?.localPath ?? document.local?.url,
    );
    if (localPath === null || localPath === '') {
      throw new StorageNotFoundError('Local file path not found');
    }
    const fullPath = this.assertInsideMount(
      path.join(this.mountPath, localPath),
    );
    const located = await this.locateInsideRealMount(fullPath);
    if (located === null) {
      return;
    }
    try {
      await fs.unlink(located.target);
    } catch (error) {
      if ((error as { code?: string }).code !== 'ENOENT') {
        throw error;
      }
    }
    await this.removeEmptyFoldersAbove(located.target, located.mountRoot);
  }

  /**
   * Where a file really is once symlinked folders are followed, which must still
   * be inside the mount (itself followed, since the mount may be reached through
   * a link). Null when its folder is already gone.
   */
  private async locateInsideRealMount(
    fullPath: string,
  ): Promise<{ target: string; mountRoot: string } | null> {
    await this.ensureReady();
    let folder: string;
    try {
      folder = await fs.realpath(path.dirname(fullPath));
    } catch (error) {
      if ((error as { code?: string }).code === 'ENOENT') {
        return null;
      }
      throw error;
    }
    const mountRoot = await fs.realpath(this.mountPath);
    const target = path.join(folder, path.basename(fullPath));
    if (!target.startsWith(mountRoot + path.sep)) {
      throw new StorageValidationError('Invalid document path');
    }
    return { target, mountRoot };
  }

  private async removeEmptyFoldersAbove(
    filePath: string,
    mountRoot: string,
  ): Promise<void> {
    let folder = path.dirname(filePath);
    while (folder.startsWith(mountRoot + path.sep)) {
      try {
        await fs.rmdir(folder);
      } catch {
        // Not empty, or already gone: nothing above it can be empty either.
        return;
      }
      folder = path.dirname(folder);
    }
  }

  /**
   * Uploads a document to local storage
   */
  async uploadDocumentToStorageService(
    documentInPayload: FilePayload,
  ): Promise<StorageServiceResponse<string>> {
    try {
      this.validateFilePayload(documentInPayload);
      const relativePath = this.sanitizePath(documentInPayload.documentPath);
      const fullPath = this.assertInsideMount(
        path.join(this.mountPath, relativePath),
      );
      const dirPath = path.dirname(fullPath);
      // Ensure directory exists
      await this.ensureReady();
      await fs.mkdir(dirPath, { recursive: true });

      await this.writeFileAtomically(fullPath, documentInPayload.buffer);

      const fileUrl = this.getFileUrl(relativePath);

      this.logger.debug('Local storage upload successful');

      return {
        statusCode: 200,
        data: fileUrl,
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new StorageUploadError(
        'Failed to upload document to local storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * Updates an existing document's content
   */
  async updateBuffer(
    bufferDataInPayLoad: Buffer,
    document: Document,
  ): Promise<StorageServiceResponse<string>> {
    try {
      const localPath = this.getLocalPathFromUrl(document.local?.localPath || document.local?.url);
      if (!localPath) {
        throw new StorageNotFoundError('Local file path not found');
      }

      const fullPath = this.assertInsideMount(
        path.join(this.mountPath, localPath),
      );

      await this.ensureReady();
      await this.writeFileAtomically(fullPath, bufferDataInPayLoad);

      const fileUrl = this.getFileUrl(localPath);
      if (process.env.NODE_ENV == 'development') {
        this.logger.debug('Local storage update successful', {
          path: localPath,
        });
      }

      return {
        statusCode: 200,
        data: fileUrl,
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new StorageUploadError(
        'Failed to update document in local storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * Retrieves document content
   */
  async getBufferFromStorageService(
    document: Document,
    version?: number,
  ): Promise<StorageServiceResponse<Buffer>> {
    try {
      // Try localPath first, then fall back to url (for backwards compatibility)
      let fileUrl =
        version === undefined
          ? (document.local?.localPath || document.local?.url)
          : (document.versionHistory?.[version]?.local?.localPath ||
             document.versionHistory?.[version]?.local?.url);
      if (!fileUrl) {
        throw new StorageNotFoundError(
          'File URL not found for requested version',
        );
      }

      const localPath = this.getLocalPathFromUrl(fileUrl);
      if (!localPath) {
        throw new StorageNotFoundError('Invalid file URL format');
      }

      const fullPath = this.assertInsideMount(
        path.join(this.mountPath, localPath),
      );

      // Read file content
      const buffer = await fs.readFile(fullPath);
      if (process.env.NODE_ENV == 'development') {
        this.logger.debug('Local storage fetch successful', {
          path: localPath,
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
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') {
        // Gone for good: a 404 is answered at once, where a 500 is tried again.
        throw new StorageNotFoundError('Stored file not found', {
          ...vendorFailure(error),
        });
      }
      throw new StorageDownloadError(
        'Failed to get document from local storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * Generates a URL for accessing the file
   */
  async getSignedUrl(
    document: Document,
    version?: number,
    _fileName?: string,
    _expirationTimeInSeconds: number = 3600,
  ): Promise<StorageServiceResponse<string>> {
    try {
      const fileUrl =
        version === undefined
          ? document.local?.url
          : document.versionHistory?.[version]?.local?.url;

      if (!fileUrl) {
        throw new StorageNotFoundError(
          'File URL not found for requested version',
        );
      }

      // For local storage, we just return the direct file path
      // In production, you might want to implement proper file serving
      return {
        statusCode: 200,
        data: fileUrl,
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new PresignedUrlError('Failed to generate URL for local storage', {
        ...vendorFailure(error),
      });
    }
  }

  // These methods are not implemented for local storage
  async getMultipartUploadId(): Promise<
    StorageServiceResponse<{ uploadId: string }>
  > {
    throw new MultipartUploadError(
      'Multipart upload not implemented for local storage',
      {
        suggestion: 'Use direct upload instead',
      },
    );
  }

  async generatePresignedUrlForPart(): Promise<
    StorageServiceResponse<{ url: string; partNumber: number }>
  > {
    throw new MultipartUploadError(
      'Multipart upload not implemented for local storage',
      {
        suggestion: 'Use direct upload instead',
      },
    );
  }

  async completeMultipartUpload(): Promise<
    StorageServiceResponse<{ url: string }>
  > {
    throw new MultipartUploadError(
      'Multipart upload not implemented for local storage',
      {
        suggestion: 'Use direct upload instead',
      },
    );
  }

  async generatePresignedUrlForDirectUpload(
    documentPath: string,
  ): Promise<StorageServiceResponse<{ url: string }>> {
    try {
      const relativePath = this.sanitizePath(documentPath);
      this.assertInsideMount(path.join(this.mountPath, relativePath));
      const fileUrl = this.getFileUrl(relativePath);
      return {
        statusCode: 200,
        data: { url: fileUrl },
      };
    } catch (error) {
      if (error instanceof StorageError) {
        throw error;
      }
      throw new PresignedUrlError(
        'Failed to generate direct upload URL for local storage',
        {
          ...vendorFailure(error),
        },
      );
    }
  }

  /**
   * The folder and name of an upload key, walked one segment at a time so no symlink below the mount is followed:
   * a link that stays inside the mount could still carry a write into another organisation's folder. Null when a
   * folder is missing and `create` is false.
   */
  private async uploadPath(
    storageKey: string,
    create: boolean,
  ): Promise<string | null> {
    const segments = storageKey.split('/');
    if (
      segments.some(
        (s) => s === '' || s === '.' || s === '..' || /[\\\0]/.test(s),
      )
    ) {
      throw new StorageValidationError('Invalid document path');
    }
    await this.ensureReady();
    let current = await fs.realpath(this.mountPath);
    for (const segment of segments.slice(0, -1)) {
      current = path.join(current, segment);
      if (create) {
        await fs.mkdir(current).catch((error: unknown) => {
          if ((error as { code?: string }).code !== 'EEXIST') throw error;
        });
      }
      const stats = await fs.lstat(current).catch((error: unknown) => {
        if ((error as { code?: string }).code === 'ENOENT') return null;
        throw error;
      });
      if (stats === null) return null;
      if (!stats.isDirectory()) {
        throw new StorageValidationError('Invalid document path');
      }
    }
    return path.join(current, segments[segments.length - 1] ?? '');
  }

  async writeUpload(
    storageKey: string,
    source: Readable,
    limits: UploadWriteLimits,
  ): Promise<UploadWriteOutcome> {
    let staged: string | undefined;
    const expired = new Error('Upload link expired');
    // The link can run out before the read below listens; the read still gets the error.
    source.on('error', () => undefined);
    const expiry = setTimeout(
      () => source.destroy(expired),
      Math.max(0, limits.notAfter - Date.now()),
    );
    try {
      const target = await this.uploadPath(storageKey, true);
      if (target === null)
        throw new StorageNotFoundError('Local folder not found');
      const disk = await fs.statfs(path.dirname(target));
      if (disk.bavail * disk.bsize - limits.size < limits.minFreeBytes)
        return 'no_space';
      staged = path.join(path.dirname(target), `.${randomUUID()}.tmp`);
      const hash = createHash('sha256');
      let written = 0;
      const handle = await fs.open(staged, 'wx', 0o600);
      try {
        // Kept open past an early stop, so the caller can still answer on the same connection.
        for await (const chunk of source.iterator({ destroyOnReturn: false })) {
          const bytes = chunk as Buffer;
          written += bytes.length;
          if (written > limits.size) return 'too_large';
          hash.update(bytes);
          await handle.writeFile(bytes);
        }
      } finally {
        await handle.close();
      }
      if (written !== limits.size) return 'size_mismatch';
      if (hash.digest('hex') !== limits.sha256) {
        return 'hash_mismatch';
      }
      if (Date.now() >= limits.notAfter) return 'expired';
      await fs.rename(staged, target);
      return 'stored';
    } catch (error) {
      // The timer can fire up to a millisecond before Date.now() reaches its time.
      if (error === expired || Date.now() >= limits.notAfter) return 'expired';
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError(
        'Failed to write an upload to local storage',
        {
          ...vendorFailure(error),
        },
      );
    } finally {
      clearTimeout(expiry);
      if (staged !== undefined) await fs.rm(staged, { force: true });
    }
  }

  /** The file at a key, opened without following a symlink; null when there is none. */
  private async openUpload(
    storageKey: string,
  ): Promise<{ handle: FileHandle; size: number } | null> {
    const target = await this.uploadPath(storageKey, false);
    if (target === null) return null;
    let handle: FileHandle;
    try {
      handle = await fs.open(
        target,
        fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW,
      );
    } catch (error) {
      if ((error as { code?: string }).code === 'ENOENT') return null;
      throw readFailure('Failed to read an uploaded file', error);
    }
    let handedOver = false;
    try {
      const stats = await handle.stat();
      handedOver = stats.isFile();
      return handedOver ? { handle, size: stats.size } : null;
    } finally {
      if (!handedOver) await handle.close();
    }
  }

  async statUpload(storageKey: string): Promise<number | null> {
    const file = await this.openUpload(storageKey);
    await file?.handle.close();
    return file?.size ?? null;
  }

  async inspectUpload(
    storageKey: string,
    headBytes: number,
    maxBytes: number,
  ): Promise<UploadContent | null> {
    const file = await this.openUpload(storageKey);
    if (file === null) return null;
    try {
      return await readContent(
        file.handle.createReadStream({ autoClose: false }),
        headBytes,
        maxBytes,
      );
    } finally {
      await file.handle.close();
    }
  }

  async promoteUpload(
    sourceKey: string,
    destinationKey: string,
    _contentType: string,
  ): Promise<string> {
    try {
      const from = await this.uploadPath(sourceKey, false);
      const to = await this.uploadPath(destinationKey, true);
      if (from === null || to === null || !(await fs.lstat(from)).isFile()) {
        throw new StorageNotFoundError('Stored file not found');
      }
      // Fails on a file or link already there: a copy is never written over.
      await fs.copyFile(from, to, fsConstants.COPYFILE_EXCL);
      await fs.chmod(to, 0o600);
      return this.getFileUrl(destinationKey);
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to copy an uploaded file', {
        ...vendorFailure(error),
      });
    }
  }

  async removeUpload(storageKey: string): Promise<void> {
    const target = await this.uploadPath(storageKey, false);
    if (target === null) return;
    await fs.rm(target, { force: true });
    const folder = path.dirname(target);
    const names = await fs.readdir(folder).catch((error: unknown) => {
      // Another removal of the same upload has taken the folder already.
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return [];
      throw error;
    });
    for (const name of names) {
      // Staged files a killed process left behind. A write still running then fails and is sent again.
      if (name.startsWith('.') && name.endsWith('.tmp')) {
        await fs.rm(path.join(folder, name), { force: true });
      }
    }
    await this.removeEmptyFoldersAbove(
      target,
      await fs.realpath(this.mountPath),
    );
  }

  async writeObject(storageKey: string, data: Buffer): Promise<void> {
    try {
      const fullPath = this.objectPathInMount(storageKey);
      await this.ensureReady();
      await fs.mkdir(path.dirname(fullPath), { recursive: true });
      // A symlinked folder on the way must not carry the write out of the mount.
      const located = await this.locateInsideRealMount(fullPath);
      if (located === null) {
        throw new StorageNotFoundError('Local folder not found');
      }
      const landed = await this.withKeyLock(
        located.target,
        (stillHeld, token) =>
          this.writeFileAtomically(located.target, data, {
            fence: { token, stillHeld },
          }),
      );
      if (!landed) {
        throw new StorageUploadError(
          'The object was taken over by another writer; try again',
        );
      }
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to write object to local storage', {
        ...vendorFailure(error),
      });
    }
  }

  /**
   * Writes only when no file is stored at the key. The bytes are written
   * beside the target and hard-linked into place, so the key is never seen
   * half written and a second writer's link fails instead of replacing the
   * first one's file.
   */
  async writeObjectIfAbsent(
    storageKey: string,
    data: Buffer,
  ): Promise<boolean> {
    try {
      const fullPath = this.objectPathInMount(storageKey);
      await this.ensureReady();
      await fs.mkdir(path.dirname(fullPath), { recursive: true });
      const located = await this.locateInsideRealMount(fullPath);
      if (located === null) {
        throw new StorageNotFoundError('Local folder not found');
      }
      return await this.withKeyLock(located.target, () =>
        this.writeFileAtomically(located.target, data, { ifAbsent: true }),
      );
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to write object to local storage', {
        ...vendorFailure(error),
      });
    }
  }

  /**
   * One page of the files under a key prefix, in key order; the cursor is the
   * last key of the previous page. Files still being written (dot-prefixed
   * temporaries) are not listed.
   */
  async listObjects(
    prefix: string,
    options: { after?: string; limit: number },
  ): Promise<ObjectPage> {
    const folder = this.objectPathInMount(prefix);
    const root = path.resolve(this.mountPath);
    let entries: string[];
    try {
      entries = await fs.readdir(folder, { recursive: true });
    } catch (error) {
      if ((error as { code?: string }).code === 'ENOENT') {
        return { objects: [] };
      }
      throw readFailure('Failed to list files in local storage', error);
    }
    // Keys first, sorted, so only the requested page (and one more, to know whether there is a next) is statted.
    const candidates: { key: string; full: string }[] = [];
    for (const entry of entries) {
      if (path.basename(entry).startsWith('.')) continue;
      const full = path.join(folder, entry);
      const key = path.relative(root, full).split(path.sep).join('/');
      if (options.after !== undefined && key <= options.after) continue;
      candidates.push({ key, full });
    }
    candidates.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
    const listed: {
      key: string;
      size: number;
      lastModifiedMs: number;
      etag: string;
    }[] = [];
    for (const { key, full } of candidates) {
      if (listed.length > options.limit) break;
      let stat;
      try {
        stat = await fs.lstat(full, { bigint: true });
      } catch (error) {
        // Gone since the directory was read: skip it. Any other failure stops the listing, so a sweep never
        // works from a reference set with a manifest silently missing.
        if ((error as NodeJS.ErrnoException).code === 'ENOENT') continue;
        throw readFailure('Failed to list files in local storage', error);
      }
      if (!stat.isFile()) continue;
      listed.push({
        key,
        size: Number(stat.size),
        lastModifiedMs: Number(stat.mtimeNs / BigInt(1_000_000)),
        etag: localEtagOf(stat),
      });
    }
    const objects = listed.slice(0, options.limit);
    const last = objects[objects.length - 1];
    return last !== undefined && listed.length > options.limit
      ? { objects, next: last.key }
      : { objects };
  }

  async deleteObjects(storageKeys: string[]): Promise<void> {
    for (const key of storageKeys) {
      const relative = this.sanitizePath(key);
      await fs.rm(this.assertInsideMount(path.join(this.mountPath, relative)), {
        force: true,
      });
      await this.pruneEmptyAncestors(relative);
    }
  }

  /**
   * Takes the key's lock, runs `body`, releases. The lock is a file `.<sha1>.lock` beside the key (a dot name: never
   * listed), created with `wx` so exactly one creator wins; a lock older than the lease is taken over by renaming
   * it to a unique name first (only one renamer succeeds), then creating anew. `body` receives `stillHeld()`, which
   * it calls just before the step that ends the operation: false when the lease was taken over meanwhile. A step that
   * replaces the file stages its bytes under the token's name (see writeFileAtomically), which fences it past that check.
   */
  private async withKeyLock<T>(
    fullPath: string,
    body: (stillHeld: () => Promise<boolean>, token: string) => Promise<T>,
  ): Promise<T> {
    const lockPath = path.join(
      path.dirname(fullPath),
      `.${createHash('sha1').update(path.basename(fullPath)).digest('hex')}.lock`,
    );
    const token = randomUUID();
    const owner = JSON.stringify({
      token,
      pid: process.pid,
      host: os.hostname(),
      ...PROCESS_IDENTITY,
    });
    const deadline = Date.now() + KEY_LOCK_WAIT_MS;
    for (;;) {
      try {
        // `wx`: exactly one creator wins. (Not `writeFile`: this provider writes bytes in one place only.)
        const lock = await fs.open(lockPath, 'wx', 0o600);
        try {
          await lock.write(owner);
        } finally {
          await lock.close();
        }
        break;
      } catch (error) {
        const code = (error as { code?: string }).code;
        if (code !== 'EEXIST') throw error;
        if (Date.now() > deadline) {
          throw new StorageUploadError(
            'The object is locked by another writer; try again',
          );
        }
        if (await this.reclaimAbandonedLock(lockPath)) continue;
        await new Promise((resolve) => setTimeout(resolve, KEY_LOCK_POLL_MS));
      }
    }
    const stillHeld = async (): Promise<boolean> => {
      try {
        const held = JSON.parse(await fs.readFile(lockPath, 'utf8')) as {
          token?: string;
        };
        return held.token === token;
      } catch {
        return false;
      }
    };
    const state = { timedOut: false };
    const release = async (): Promise<void> => {
      if (await stillHeld()) await fs.rm(lockPath, { force: true });
    };
    try {
      // The deadline covers the whole section. A section that does not finish in it fails the call, but its lock is kept
      // while the work it guards may still be running (a taker must not enter beside it) and is released when that work
      // settles, so a section that ends just after the deadline does not hold the key for the whole lease.
      const running = body(stillHeld, token);
      return await withDeadline(
        running,
        this.callDeadlineMs,
        'local key section',
      ).catch((error: unknown) => {
        if ((error as { name?: string }).name === 'TimeoutError') {
          void running.then(release, release).catch(() => undefined);
        }
        state.timedOut = (error as { name?: string }).name === 'TimeoutError';
        throw error;
      });
    } finally {
      if (!state.timedOut) await release();
    }
  }

  /**
   * Removes an abandoned lock, through a guard file only one contender can hold: it re-reads the lock under the guard,
   * so a contender that inspected a dead owner's lock cannot move a successor's fresh one. True when the lock was
   * removed (the caller tries to take it); false when it is held, or another contender is reclaiming it.
   */
  private async reclaimAbandonedLock(lockPath: string): Promise<boolean> {
    const guardPath = `${lockPath}.reclaim`;
    let guard: FileHandle;
    try {
      guard = await fs.open(guardPath, 'wx', 0o600);
    } catch (error) {
      const code = (error as { code?: string }).code;
      if (code === 'EEXIST') {
        // A guard left by a contender that stopped: older than a few seconds, it is removed.
        try {
          const st = await fs.stat(guardPath);
          if (Date.now() - st.mtimeMs > KEY_LOCK_GUARD_STALE_MS) {
            await fs.rm(guardPath, { force: true });
          }
        } catch {
          // gone already
        }
        return false;
      }
      if (code === 'ENOENT') return false;
      throw error;
    }
    try {
      await guard.close();
      if (!(await this.lockIsAbandoned(lockPath))) return false;
      const stale = `${lockPath}.stale-${randomUUID()}`;
      try {
        await fs.rename(lockPath, stale);
      } catch (error) {
        if ((error as { code?: string }).code === 'ENOENT') return true;
        throw error;
      }
      // The removed lock names its holder's staged file: removing it is what stops a holder that is only stalled from
      // renaming its older bytes over the next writer's. (Read from the file moved aside, so it is the owner removed.)
      try {
        const gone = JSON.parse(await fs.readFile(stale, 'utf8')) as {
          token?: unknown;
        };
        if (
          typeof gone.token === 'string' &&
          /^[0-9a-f-]{36}$/.test(gone.token)
        ) {
          await fs.rm(
            path.join(path.dirname(lockPath), stagedFileName(gone.token)),
            { force: true },
          );
        }
      } catch {
        // no readable owner: that holder never passed a token check, so it has nothing staged to protect
      }
      await fs.rm(stale, { force: true });
      return true;
    } finally {
      await fs.rm(guardPath, { force: true }).catch(() => undefined);
    }
  }

  /**
   * A lock is abandoned when its owner is gone: a process on this host that no longer exists (taken at once, so a
   * crash costs nothing), or, for any other owner (another host, or a file with no readable owner), when it is older
   * than the lease. A live owner on this host keeps its lock for as long as it runs; the token check before the
   * final step covers a holder that stalls.
   */
  private async lockIsAbandoned(lockPath: string): Promise<boolean> {
    try {
      const held = JSON.parse(await fs.readFile(lockPath, 'utf8')) as {
        pid?: unknown;
        host?: unknown;
        boot?: unknown;
        pidNs?: unknown;
      };
      if (
        typeof held.pid === 'number' &&
        held.host === os.hostname() &&
        held.pid !== process.pid &&
        // Only an owner that provably shares this PID namespace and boot can be judged by its pid.
        PROCESS_IDENTITY.boot !== undefined &&
        PROCESS_IDENTITY.pidNs !== undefined &&
        held.boot === PROCESS_IDENTITY.boot &&
        held.pidNs === PROCESS_IDENTITY.pidNs
      ) {
        try {
          process.kill(held.pid, 0);
        } catch (error) {
          if ((error as { code?: string }).code === 'ESRCH') return true;
        }
      }
    } catch (error) {
      if ((error as { code?: string }).code === 'ENOENT') return false;
      // unreadable or half-written: the lease decides
    }
    try {
      const st = await fs.stat(lockPath);
      return Date.now() - st.mtimeMs > KEY_LOCK_LEASE_MS;
    } catch (error) {
      // released between the read and the stat: nothing to reclaim
      if ((error as { code?: string }).code === 'ENOENT') return false;
      throw error;
    }
  }

  /** The synthetic ETag of the file at `fullPath` through a freshly opened descriptor, or null when absent. */
  private async etagAtPath(fullPath: string): Promise<string | null> {
    let handle: FileHandle;
    try {
      // O_NONBLOCK: a file replaced by a FIFO must not block the open (and the key's lock) before the type check below.
      handle = await fs.open(
        fullPath,
        fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW | fsConstants.O_NONBLOCK,
      );
    } catch (error) {
      const code = (error as { code?: string }).code;
      if (code === 'ENOENT') return null;
      if (code === 'ELOOP') return null;
      throw error;
    }
    try {
      const st = await handle.stat({ bigint: true });
      return st.isFile() ? localEtagOf(st) : null;
    } finally {
      await handle.close();
    }
  }

  /** Conditional operations are honoured only on a file system this provider can name as coherent (see above). */
  conditionalCapabilities(): Promise<ConditionalCapabilities> {
    // Per mount, per process: the service builds an adapter for each request, and the warning is meant once.
    const known = LOCAL_CAPABILITY_MEMO.get(this.mountPath);
    if (known !== undefined) return known;
    const asked = (async () => {
      try {
        await this.ensureReady();
        const info = await fs.statfs(this.mountPath);
        const local = LOCAL_FS_TYPES.has(info.type);
        if (!local) {
          this.logger.warn(
            'The storage mount is not a recognised local file system; conditional paid-result operations are off',
            { fsType: info.type },
          );
        }
        return { conditionalDelete: local, bump: local };
      } catch {
        // Not an answer about the file system: asked again on the next call.
        LOCAL_CAPABILITY_MEMO.delete(this.mountPath);
        return { conditionalDelete: false, bump: false };
      }
    })();
    LOCAL_CAPABILITY_MEMO.set(this.mountPath, asked);
    return asked;
  }

  /** Forgets what was learned about mounts (tests). */
  static clearCapabilityMemo(): void {
    LOCAL_CAPABILITY_MEMO.clear();
  }

  /**
   * Deletes each file only if its ETag (dev, inode, size, mtime) is still the listed one, under the key's lock so a
   * bump or a write cannot interleave; the live file never moves, so no reader sees a gap.
   */
  async deleteObjectsIfMatch(
    items: { key: string; etag: string }[],
  ): Promise<ConditionalDeleteResult> {
    const changed: string[] = [];
    for (const { key, etag } of items) {
      const relative = this.sanitizePath(key);
      const full = this.assertInsideMount(path.join(this.mountPath, relative));
      let removed: boolean;
      try {
        removed = await this.withKeyLock(full, async (stillHeld) => {
          const current = await this.etagAtPath(full);
          if (current === null) return false;
          if (current !== etag) {
            changed.push(key);
            return false;
          }
          // Residual: unlike a write, this step cannot be fenced by a staged file. A holder that stalls past the lease
          // after this check can still remove a newer file; the cost is one recomputation, never wrong bytes served.
          if (!(await stillHeld())) {
            changed.push(key);
            return false;
          }
          await fs.rm(full, { force: true });
          return true;
        });
      } catch (error) {
        if ((error as { code?: string }).code === 'ENOENT') continue;
        throw error;
      }
      if (removed) await this.pruneEmptyAncestors(relative);
    }
    return { changed };
  }

  /** Replaces the file only if its ETag is `etag` (a bump), through a temp file renamed over the key. */
  async writeObjectIfMatch(
    storageKey: string,
    data: Buffer,
    etag: string,
  ): Promise<'written' | 'gone' | 'changed'> {
    try {
      const fullPath = this.objectPathInMount(storageKey);
      await this.ensureReady();
      const located = await this.locateInsideRealMount(fullPath);
      if (located === null) return 'gone';
      return await this.withKeyLock(
        located.target,
        async (stillHeld, token) => {
          const current = await this.etagAtPath(located.target);
          if (current === null) return 'gone';
          if (current !== etag) return 'changed';
          const landed = await this.writeFileAtomically(located.target, data, {
            fence: { token, stillHeld },
          });
          return landed ? 'written' : 'changed';
        },
      );
    } catch (error) {
      if ((error as { code?: string }).code === 'ENOENT') return 'gone';
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to write object to local storage', {
        ...vendorFailure(error),
      });
    }
  }

  /**
   * Opens a storage key for reading, or null when it does not exist. The file
   * is served from this handle, never reopened by path: a final symlink is not
   * followed (O_NOFOLLOW), and the open file must be the one at the key's real
   * place inside the mount once open, so a path swapped between the check and
   * the read cannot reach a file outside it.
   */
  async openObject(
    storageKey: string,
  ): Promise<{ handle: FileHandle; size: number } | null> {
    const located = await this.locateInsideRealMount(
      this.objectPathInMount(storageKey),
    ).catch((error: unknown) => {
      throw readFailure('Failed to open file in local storage', error);
    });
    if (located === null) {
      return null;
    }
    let handle: FileHandle;
    try {
      handle = await fs.open(
        located.target,
        // Undefined on Windows, where it reads as 0 in the bitwise or.
        fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW,
      );
    } catch (error) {
      const code = (error as { code?: string }).code;
      if (code === 'ENOENT') {
        return null;
      }
      if (code === 'ELOOP') {
        throw new StorageValidationError('Invalid document path');
      }
      throw readFailure('Failed to open file in local storage', error);
    }
    try {
      const [opened, atPath, relocated] = await Promise.all([
        handle.stat(),
        fs.lstat(located.target),
        this.locateInsideRealMount(located.target),
      ]);
      if (
        !opened.isFile() ||
        relocated?.target !== located.target ||
        opened.ino !== atPath.ino ||
        opened.dev !== atPath.dev
      ) {
        throw new StorageValidationError('Invalid document path');
      }
      return { handle, size: opened.size };
    } catch (error) {
      await handle.close();
      throw readFailure('Failed to open file in local storage', error);
    }
  }

  private objectPathInMount(storageKey: string): string {
    return this.assertInsideMount(
      path.join(this.mountPath, this.sanitizePath(storageKey)),
    );
  }

  /**
   * A write that lands in a folder while it is being removed leaves it non-empty
   * (ENOTEMPTY): removing it again takes what arrived. A purge is idempotent, so
   * a few more passes are the same operation, not a failure.
   */
  private async removeTree(fullPath: string): Promise<void> {
    for (let pass = 1; ; pass++) {
      try {
        await fs.rm(fullPath, { recursive: true, force: true });
        return;
      } catch (error) {
        const code = (error as NodeJS.ErrnoException).code;
        if ((code !== 'ENOTEMPTY' && code !== 'EBUSY') || pass >= 5) {
          throw error;
        }
      }
    }
  }

  async deleteTree(storagePath: string): Promise<StorageServiceResponse<void>> {
    try {
      const relativePath = this.sanitizePath(storagePath);
      const fullPath = path.join(this.mountPath, relativePath);
      this.assertInsideMount(fullPath);
      await this.removeTree(fullPath);
      await this.pruneEmptyAncestors(relativePath);
      this.logger.debug('Local storage delete successful', { path: relativePath });
      return { statusCode: 200, data: undefined };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to delete object from local storage', {
        ...vendorFailure(error),
      });
    }
  }

  async copyObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    try {
      const srcRelative = this.sanitizePath(sourcePath);
      const dstRelative = this.sanitizePath(destinationPath);
      const srcFull = path.join(this.mountPath, srcRelative);
      const dstFull = path.join(this.mountPath, dstRelative);
      await this.ensureReady();
      await fs.mkdir(path.dirname(dstFull), { recursive: true });
      await fs.copyFile(srcFull, dstFull);
      const destUrl = this.getFileUrl(dstRelative);
      this.logger.debug('Local storage copy successful', { src: srcRelative, dst: dstRelative });
      return { statusCode: 200, data: destUrl };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to copy object in local storage', {
        ...vendorFailure(error),
      });
    }
  }

  async renameObject(
    sourcePath: string,
    destinationPath: string,
  ): Promise<StorageServiceResponse<string>> {
    try {
      const srcRelative = this.sanitizePath(sourcePath);
      const dstRelative = this.sanitizePath(destinationPath);
      const srcFull = path.join(this.mountPath, srcRelative);
      const dstFull = path.join(this.mountPath, dstRelative);
      await this.ensureReady();
      await fs.mkdir(path.dirname(dstFull), { recursive: true });
      try {
        await fs.rename(srcFull, dstFull);
      } catch (renameError: any) {
        const code = renameError?.code;
        if (code === 'EXDEV') {
          await fs.copyFile(srcFull, dstFull);
          await fs.rm(srcFull, { force: true });
        } else if (code === 'ENOTEMPTY' || code === 'EPERM' || code === 'EEXIST') {
          await fs.copyFile(srcFull, dstFull);
          await fs.rm(srcFull, { force: true });
        } else {
          throw renameError;
        }
      }
      await this.pruneEmptyAncestors(srcRelative);
      const destUrl = this.getFileUrl(dstRelative);
      this.logger.debug('Local storage rename successful', { src: srcRelative, dst: dstRelative });
      return { statusCode: 200, data: destUrl };
    } catch (error) {
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to rename object in local storage', {
        ...vendorFailure(error),
      });
    }
  }

  async copyTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    try {
      const srcRelative = this.sanitizePath(sourcePrefix);
      const dstRelative = this.sanitizePath(destinationPrefix);
      const srcFull = path.join(this.mountPath, srcRelative);
      const dstFull = path.join(this.mountPath, dstRelative);
      await this.ensureReady();
      await fs.mkdir(path.dirname(dstFull), { recursive: true });
      await fs.cp(srcFull, dstFull, { recursive: true });
      this.logger.debug('Local storage tree copy successful', { src: srcRelative, dst: dstRelative });
      return { statusCode: 200, data: undefined };
    } catch (error) {
      // A missing source tree means there was nothing to copy - treat as a no-op success.
      if ((error as NodeJS.ErrnoException)?.code === 'ENOENT') {
        this.logger.debug('Local storage tree copy skipped: source prefix does not exist', {
          src: sourcePrefix,
        });
        return { statusCode: 200, data: undefined };
      }
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to copy tree in local storage', {
        ...vendorFailure(error),
      });
    }
  }

  async renameTree(
    sourcePrefix: string,
    destinationPrefix: string,
  ): Promise<StorageServiceResponse<void>> {
    try {
      const srcRelative = this.sanitizePath(sourcePrefix);
      const dstRelative = this.sanitizePath(destinationPrefix);
      const srcFull = path.join(this.mountPath, srcRelative);
      const dstFull = path.join(this.mountPath, dstRelative);
      await this.ensureReady();
      await fs.mkdir(path.dirname(dstFull), { recursive: true });
      try {
        await fs.rename(srcFull, dstFull);
      } catch (renameError: any) {
        const code = renameError?.code;
        if (code === 'EXDEV' || code === 'ENOTEMPTY' || code === 'EPERM' || code === 'EEXIST') {
          // EXDEV: cross-device — can't rename, must copy.
          // ENOTEMPTY/EPERM/EEXIST: destination already exists (race
          // between indexer creating docs at the new path and a
          // concurrent connector move). Merge source into destination
          // and remove the source.
          await fs.cp(srcFull, dstFull, { recursive: true });
          await fs.rm(srcFull, { recursive: true, force: true });
        } else {
          throw renameError;
        }
      }
      await this.pruneEmptyAncestors(srcRelative);
      this.logger.debug('Local storage tree rename successful', { src: srcRelative, dst: dstRelative });
      return { statusCode: 200, data: undefined };
    } catch (error) {
      if ((error as NodeJS.ErrnoException)?.code === 'ENOENT') {
        // The caller decides whether a missing tree is fine; a silent success
        // here let rows be pointed at files that were never there.
        // No path in the error: its metadata reaches the error line, and paths hold record names.
        throw new StorageNotFoundError('Source prefix does not exist in local storage');
      }
      if (error instanceof StorageError) throw error;
      throw new StorageUploadError('Failed to rename tree in local storage', {
        ...vendorFailure(error),
      });
    }
  }

  /**
   * Where each listed document's folder (`<documentPath>/<documentId>`) now
   * sits under *prefix*, as documentId -> documentPath. Symlinks are not
   * followed and a document's own folder is not searched further.
   */
  async locateDocuments(
    prefix: string,
    documentIds: string[],
  ): Promise<Map<string, string>> {
    const wanted = new Set(documentIds);
    const found = new Map<string, string>();
    const walk = async (relative: string): Promise<void> => {
      let entries;
      try {
        entries = await fs.readdir(path.join(this.mountPath, relative), {
          withFileTypes: true,
        });
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
        throw error;
      }
      for (const entry of entries) {
        if (found.size === wanted.size) return;
        if (!entry.isDirectory()) continue;
        if (wanted.has(entry.name)) {
          found.set(entry.name, relative.split(path.sep).join('/'));
          continue;
        }
        await walk(path.join(relative, entry.name));
      }
    };
    await walk(this.sanitizePath(prefix));
    return found;
  }

  /**
   * Walk upward from the given relative path, removing each directory
   * that is empty, stopping at the first non-empty ancestor or at the
   * mount root. Safe to call on any path — non-empty or non-existent
   * directories are silently skipped.
   */
  private async pruneEmptyAncestors(relativePath: string): Promise<void> {
    let current = path.dirname(relativePath);
    while (current && current !== '.' && current !== '/') {
      try {
        // rmdir removes only an empty directory, so a non-empty one ends the walk without listing it: a knowledge
        // base's root can hold hundreds of thousands of entries, and listing it made every move take seconds.
        await fs.rmdir(path.join(this.mountPath, current));
      } catch {
        break;
      }
      current = path.dirname(current);
    }
  }

  /**
   * Utility methods
   */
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

  getObjectUrl(storageKey: string): string {
    return this.getFileUrl(this.sanitizePath(storageKey));
  }

  private getFileUrl(filePath: string): string {
    // Build the full local filesystem path
    // The URL's rules follow the platform it names, whatever host runs this.
    const join =
      process.platform === 'win32' ? path.win32.join : path.posix.join;
    const fullPath = join(this.mountPath, filePath);

    // Backslashes are path separators only on Windows. On POSIX a backslash is a
    // literal file-name character: keep it so it is percent-encoded (%5C) below.
    const urlPath =
      process.platform === 'win32' ? fullPath.replace(/\\/g, '/') : fullPath;

    // Encode each path component to handle #, ?, %, spaces, etc.
    // On Windows, don't encode the drive letter (first component)
    const encodedPath = urlPath
      .split('/')
      .map((component, index) =>
        process.platform === 'win32' && index === 0
          ? component
          : encodeURIComponent(component),
      )
      .join('/');

    if (process.platform === 'win32') {
      // Windows paths: file:///C:/encoded/path
      return `file:///${encodedPath}`;
    }

    // Unix-like systems: file:///encoded/path
    return `file://${encodedPath}`;
  }

  private getLocalPathFromUrl(url?: string): string | null {
    if (!url) return null;
    try {
      const urlObj = new URL(url);
      if (urlObj.protocol !== 'file:') {
        throw new Error('Not a file URL');
      }

      // Get the path portion and decode it
      let localPath = decodeURIComponent(urlObj.pathname);

      // Handle Windows paths
      if (process.platform === 'win32') {
        // Remove the leading / that file:// URLs have on Windows
        localPath = localPath.replace(/^\//, '');
      }

      // Get the relative path by removing the mount path, with the same
      // platform's path rules getFileUrl used to build the URL.
      const relative =
        process.platform === 'win32'
          ? path.win32.relative
          : path.posix.relative;
      const relativePath = relative(this.mountPath, localPath);

      return relativePath;
    } catch {
      return null;
    }
  }

  /**
   * Confirm a resolved path stays inside the mount. Does not follow
   * symlinks (no realpath); a symlink placed under the mount can still
   * escape — that is out of scope.
   */
  private assertInsideMount(fullPath: string): string {
    const mountRoot = path.resolve(this.mountPath);
    const resolved = path.resolve(fullPath);
    const prefix = mountRoot.endsWith(path.sep)
      ? mountRoot
      : `${mountRoot}${path.sep}`;
    if (resolved === mountRoot || !resolved.startsWith(prefix)) {
      throw new StorageValidationError('Invalid document path');
    }
    return resolved;
  }

  private sanitizePath(filePath: string): string {
    if (!filePath || filePath.includes('\0')) {
      throw new StorageValidationError('Invalid document path');
    }

    let unified = filePath.split('\\').join('/');
    while (unified.endsWith('/')) {
      unified = unified.slice(0, -1);
    }
    if (
      !unified ||
      unified === '.' ||
      unified === './' ||
      path.isAbsolute(unified) ||
      /^[a-zA-Z]:/.test(unified)
    ) {
      throw new StorageValidationError('Invalid document path');
    }

    if (unified.split('/').some((segment) => segment === '..' || segment === '.')) {
      throw new StorageValidationError('Invalid document path');
    }

    const normalized = path.normalize(
      unified.split('/').map(fitPathSegment).join('/'),
    );
    const resolved = this.assertInsideMount(
      path.join(this.mountPath, normalized),
    );
    return path.relative(path.resolve(this.mountPath), resolved);
  }
}

export default LocalStorageAdapter;