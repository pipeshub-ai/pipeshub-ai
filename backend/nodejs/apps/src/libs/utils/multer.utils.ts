import { randomUUID } from 'node:crypto';
import { createReadStream, mkdirSync, rmSync, type ReadStream } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve, sep } from 'node:path';
import type { NextFunction, Request, RequestHandler, Response } from 'express';
import multer from 'multer';

import {
  LargePayloadError,
  RequestTimeoutError,
  ServiceUnavailableError,
} from '../errors/http.errors';
import {
  processUploadGuard,
  UploadGuard,
  UploadMemoryBudget,
  UploadReservation,
} from './upload-budget';

/** multer's codes for an upload past one of its size or count limits; every other code is a malformed upload. */
const UPLOAD_LIMIT_CODES: ReadonlySet<string> = new Set([
  'LIMIT_FILE_SIZE',
  'LIMIT_FILE_COUNT',
  'LIMIT_PART_COUNT',
  'LIMIT_FIELD_KEY',
  'LIMIT_FIELD_VALUE',
  'LIMIT_FIELD_COUNT',
]);

/** The upload went past a size or count limit (413), rather than being sent wrong (400). */
export const isUploadLimit = (code: unknown): boolean =>
  typeof code === 'string' && UPLOAD_LIMIT_CODES.has(code);

// shortcut: busboy 1.6 gives its parse errors no code, so they are known by message; a pinned test fails if an upgrade renames one.
export const BUSBOY_PARSE_ERRORS: ReadonlySet<string> = new Set([
  'Unexpected end of form',
  'Unexpected end of file',
  'Malformed part header',
  'Multipart: Boundary not found',
  'Malformed urlencoded form',
  'Malformed content type',
  'Missing Content-Type',
]);

/** busboy could not read the multipart body. Its message can quote the Content-Type header, so it is never shown. */
export function isMultipartParseError(error: Error): boolean {
  // This runs inside the error middleware, and not every error has a message (an AxiosError built without one).
  const { message } = error as { message?: unknown };
  return (
    typeof message === 'string' &&
    (BUSBOY_PARSE_ERRORS.has(message) ||
      message.startsWith('Unsupported content type'))
  );
}

/**
 * Every multipart reader in the API is built here (SEC-C-08), so each one is metered the same way: the bytes of
 * a request are counted as they arrive, chunked or not, and the request is refused past its cap. The declared
 * `Content-Length` is only a fast path; a chunked request sends none.
 */
export interface MeteredMulterOptions extends multer.Options {
  /**
   * The most bytes one request may carry, files and fields together. When unset it is derived from
   * `limits.files` x `limits.fileSize` plus the fields' allowance; with neither set, no total is enforced.
   */
  maxRequestBytes?: number;
  /** The refusal past the cap; the default says how large a request may be. */
  tooLarge?: (maxBytes: number) => Error;
  /** The idle cutoff and memory budget; the process's own (`processUploadGuard`) when unset. */
  guard?: UploadGuard;
  /**
   * False for an upload that takes no share of the memory budget: a service's own storage write, whose caller retries
   * for about a second and would fail its work on a 503. The idle cutoff and byte cap still apply.
   */
  memoryBudget?: boolean;
}

/** What the non-file fields of a request may add to a derived cap. */
export const FIELDS_ALLOWANCE_BYTES = 16 * 1024 * 1024;

const defaultTooLarge = (maxBytes: number): Error =>
  new LargePayloadError(
    `The upload is larger than ${Math.ceil(maxBytes / (1024 * 1024)).toLocaleString('en-US')} MiB. Send fewer or smaller files.`,
  );

export function requestByteCap(
  options: MeteredMulterOptions,
): number | undefined {
  if (options.maxRequestBytes !== undefined) return options.maxRequestBytes;
  const files = options.limits?.files;
  const fileSize = options.limits?.fileSize;
  if (files === undefined || fileSize === undefined) return undefined;
  if (!Number.isFinite(files) || !Number.isFinite(fileSize)) return undefined;
  return files * fileSize + FIELDS_ALLOWANCE_BYTES;
}

/** How a metered request is bounded besides its byte cap. */
export interface RequestBounds {
  /** Cut the request when no byte arrives for this long; never when unset. */
  idleTimeoutMs?: number;
  /** Shared by uploads that buffer in memory; unset for one that streams to disk. */
  budget?: UploadMemoryBudget;
}

const RETRY_BUSY_AFTER_SECONDS = '30';

/**
 * What the request's one failure line (`http.request.error`) carries about a refusal, so a full budget can be told
 * from a leak: the sizes and the budget's state, no request data. Shown to the client only in development.
 */
const refusalDetails = (
  reason: 'upload_busy' | 'upload_idle',
  budget: UploadMemoryBudget | undefined,
  sizes: Record<string, number | undefined>,
): Record<string, unknown> => ({
  reason,
  ...sizes,
  budget_bytes_in_use: budget?.bytesInUse,
  budget_holders: budget?.holderCount,
  budget_limit_bytes: budget?.limitBytes,
});

const busyRefusal = (details: Record<string, unknown>): Error =>
  new ServiceUnavailableError(
    'PipesHub is receiving other large uploads right now. Try again in a minute.',
    { ...details, retryAfter: RETRY_BUSY_AFTER_SECONDS },
  );

const idleRefusal = (
  idleTimeoutMs: number,
  details: Record<string, unknown>,
): Error =>
  new RequestTimeoutError(
    `The upload stopped: nothing arrived for ${String(Math.round(idleTimeoutMs / 1000))} seconds. Check your connection and upload it again.`,
    details,
  );

/**
 * `upload` with the request's bytes counted as they arrive. Past `maxBytes` the request is refused at once, the
 * rest is never read, and the connection closes after the refusal, so a body of undeclared length cannot be
 * buffered or written past the cap.
 *
 * `bounds` adds two refusals of the same kind (F11). A request that sends nothing for `idleTimeoutMs` is cut, so a
 * connection that dropped without closing does not keep its partly received body until the server's request
 * timeout. With a `budget`, the request takes a share of it for its declared length before anything is read (or as
 * its bytes arrive, when none is declared) and is refused with a time to retry when the share does not fit; the share
 * is given back when the response closes, since the files' buffers live on the request until then.
 */
export function meterRequestBytes(
  upload: RequestHandler,
  maxBytes: number,
  tooLarge: (maxBytes: number) => Error = defaultTooLarge,
  bounds: RequestBounds = {},
): RequestHandler {
  return (req: Request, res: Response, next: NextFunction): void => {
    // The client left while auth or a limit lookup ran: 'close' has already fired and would never give a share back.
    // Not `req.destroyed`: Node sets it once a body parser has read the body, while the client still waits for an answer.
    if (res.destroyed) return;
    const declaredHeader = req.headers['content-length'];
    const declared = Number(declaredHeader);
    const isDeclared =
      declaredHeader !== undefined && Number.isFinite(declared);
    if (isDeclared && declared > maxBytes) {
      res.setHeader('Connection', 'close');
      next(tooLarge(maxBytes));
      return;
    }
    let share: UploadReservation | null = null;
    // multer passes over a body that is not multipart (one a JSON parser already read), so it holds no upload in memory.
    if (bounds.budget && isMultipart(req)) {
      share = bounds.budget.tryReserve(isDeclared ? declared : 0);
      if (share === null) {
        res.setHeader('Connection', 'close');
        next(
          busyRefusal(
            refusalDetails('upload_busy', bounds.budget, {
              declared_bytes: isDeclared ? declared : undefined,
            }),
          ),
        );
        return;
      }
      const taken = share;
      res.once('close', () => {
        taken.release();
      });
    }
    let seen = 0;
    let settled = false;
    let idle: NodeJS.Timeout | undefined;
    const settle = (error?: unknown): void => {
      if (settled) return;
      settled = true;
      clearTimeout(idle);
      req.off('data', count);
      req.off('resume', restartIdle);
      next(error);
    };
    const refuse = (error: Error): void => {
      req.unpipe();
      req.pause();
      res.setHeader('Connection', 'close');
      // The reader's own abort would drain the rest of the body first; an endless one never ends.
      res.once('finish', () => req.destroy());
      settle(error);
    };
    const count = (chunk: Buffer): void => {
      seen += chunk.length;
      idle?.refresh();
      if (seen > maxBytes) {
        refuse(tooLarge(maxBytes));
        return;
      }
      if (share && !isDeclared && !share.grow(chunk.length)) {
        refuse(
          busyRefusal(
            refusalDetails('upload_busy', bounds.budget, {
              received_bytes: seen,
            }),
          ),
        );
      }
    };
    // A reader resuming after it paused the request gives the client a full interval again, not the rest of the old one.
    const restartIdle = (): void => {
      idle?.refresh();
    };
    const { idleTimeoutMs } = bounds;
    if (idleTimeoutMs !== undefined) {
      idle = setTimeout(function onIdle() {
        if (settled) return;
        // Paused by the reader itself (a slow disk): the stall is ours, not the client's.
        if (req.isPaused()) {
          idle = setTimeout(onIdle, idleTimeoutMs);
          idle.unref();
          return;
        }
        refuse(
          idleRefusal(
            idleTimeoutMs,
            refusalDetails('upload_idle', bounds.budget, {
              received_bytes: seen,
              idle_timeout_ms: idleTimeoutMs,
            }),
          ),
        );
      }, idleTimeoutMs);
      idle.unref();
      req.on('resume', restartIdle);
      res.once('close', () => {
        clearTimeout(idle);
        req.off('resume', restartIdle);
      });
    }
    // Attached in the same tick as the reader pipes the request, so no chunk is seen by one and not the other.
    req.on('data', count);
    void upload(req, res, settle);
  };
}

const isMultipart = (req: Request): boolean =>
  /^multipart\//i.test(req.headers['content-type'] ?? '');

const meteredMulter = (
  inner: multer.Multer,
  maxBytes: number | undefined,
  tooLarge: ((n: number) => Error) | undefined,
  bounds: RequestBounds,
): multer.Multer => {
  const wrap =
    <A extends unknown[]>(make: (...args: A) => RequestHandler) =>
    (...args: A): RequestHandler =>
      meterRequestBytes(
        make(...args),
        maxBytes ?? Number.POSITIVE_INFINITY,
        tooLarge,
        bounds,
      );
  return {
    single: wrap(inner.single.bind(inner)),
    array: wrap(inner.array.bind(inner)),
    fields: wrap(inner.fields.bind(inner)),
    any: wrap(inner.any.bind(inner)),
    none: wrap(inner.none.bind(inner)),
  };
};

// multer decodes the multipart `filename` as Latin-1 unless told otherwise,
// turning "résumé.pdf" into "rÃ©sumÃ©.pdf". Browsers send it as raw UTF-8.
// @types/multer does not declare `defParamCharset`, hence the widened type.
export function createMulter(
  options: MeteredMulterOptions = {},
): multer.Multer {
  const {
    maxRequestBytes: _cap,
    tooLarge,
    guard,
    memoryBudget = true,
    ...rest
  } = options;
  const withUtf8Names: multer.Options & { defParamCharset: string } = {
    ...rest,
    defParamCharset: 'utf8',
  };
  const { idleTimeoutMs, budget } = guard ?? processUploadGuard();
  // multer's own precedence: an explicit storage engine wins over `dest`, and an empty `dest` means memory.
  const onDisk = rest.storage ? isOnDisk(rest.storage) : Boolean(rest.dest);
  return meteredMulter(
    multer(withUtf8Names),
    requestByteCap(options),
    tooLarge,
    {
      idleTimeoutMs,
      budget: onDisk || !memoryBudget ? undefined : budget,
    },
  );
}

// Marks the engines that stream files to disk: they hold one chunk at a time, so they take no share of the budget.
const ON_DISK: unique symbol = Symbol('pipeshub.upload.onDisk');

const isOnDisk = (storage: multer.StorageEngine | undefined): boolean =>
  (storage as { [ON_DISK]?: boolean } | undefined)?.[ON_DISK] === true;

/** The folder a request's uploaded files are streamed into, removed with everything in it once the response ends. */
const requestUploadDir = (req: Request, res: Response): string => {
  const holder = req as Request & { uploadDir?: string };
  if (holder.uploadDir === undefined) {
    const dir = join(tmpdir(), `${UPLOAD_DIR_PREFIX}${randomUUID()}`);
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    holder.uploadDir = dir;
    res.once('close', () => rmSync(dir, { recursive: true, force: true }));
  }
  return holder.uploadDir;
};

/**
 * Files streamed to a private temporary folder instead of held in memory (SEC-C-08): the process holds one
 * chunk of an upload at a time, however many files it carries. Read each with `readUploadedFile`.
 */
export function requestDiskStorage(): multer.StorageEngine {
  const engine = multer.diskStorage({
    destination: (req, _file, cb) => {
      try {
        cb(null, requestUploadDir(req, req.res as Response));
      } catch (error) {
        cb(error as Error, '');
      }
    },
    filename: (_req, _file, cb) => cb(null, randomUUID()),
  });
  return Object.assign(engine, { [ON_DISK]: true });
}

const UPLOAD_DIR_PREFIX = 'pipeshub-upload-';

/**
 * A stream of a file `requestDiskStorage` wrote. The path is multer's, never the client's; it is checked to be in one
 * of the request upload folders all the same, so nothing else on disk can be read through it.
 */
export function openUploadedFile(file: Express.Multer.File): ReadStream {
  const path = resolve(file.path);
  const tmp = resolve(tmpdir()) + sep;
  if (
    !path.startsWith(tmp) ||
    !path.slice(tmp.length).startsWith(UPLOAD_DIR_PREFIX)
  ) {
    throw new Error('An uploaded file is outside the upload folder');
  }
  return createReadStream(path);
}

/** One uploaded file's bytes: from disk when streamed there, else the buffer memory storage kept. */
export function readUploadedFile(file: Express.Multer.File): Promise<Buffer> {
  return file.path ? readFile(file.path) : Promise.resolve(file.buffer);
}
