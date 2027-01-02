/**
 * Reading a push body: within a size and a time, and only as the bytes that
 * came. It is not parsed here: the connectors service parses it once, and no
 * number is rounded on the way.
 */
import { Request } from 'express';
import { HTTP_STATUS } from '../../libs/enums/http-status.enum';
import {
  BadRequestError,
  HttpError,
  LargePayloadError,
  UnsupportedMediaTypeError,
} from '../../libs/errors/http.errors';
import { INGEST_LIMITS } from './limits';
import { PlaceKind, Places } from './places';

// `limit` is the name the source's state gives that limit, so a client can look it up.
const tooLarge = (limitBytes: number): LargePayloadError =>
  new LargePayloadError('The body is too large. Send less at once.', {
    reasonCode: 'body_too_large',
    relayedDetails: {
      limit:
        limitBytes === INGEST_LIMITS.requestBytes
          ? 'requestBytes'
          : 'urgentRequestBytes',
      max: limitBytes,
    },
  });

const isJson = (contentType: string): boolean => {
  const [type = '', ...parameters] = contentType.toLowerCase().split(';');
  return (
    type.trim() === 'application/json' &&
    parameters.every((parameter) => {
      const [name = '', value = ''] = parameter.split('=');
      return name.trim() !== 'charset' || /^"?utf-8"?$/.test(value.trim());
    })
  );
};

/** What the headers alone refuse, before a place is taken or a byte is read. */
export function checkBodyHeaders(
  req: Request,
  limitBytes: number,
  bodyOptional = false,
): void {
  // A generated client sends nothing to a route whose contract takes no body.
  if (
    bodyOptional &&
    req.headers['transfer-encoding'] === undefined &&
    Number(req.headers['content-length'] ?? 0) === 0
  ) {
    return;
  }
  const encoding = req.headers['content-encoding'];
  if (
    (encoding !== undefined && encoding.toLowerCase() !== 'identity') ||
    !isJson(req.headers['content-type'] ?? '')
  ) {
    throw new UnsupportedMediaTypeError('Send JSON, not compressed.', {
      reasonCode: 'unsupported_media_type',
    });
  }
  if (Number(req.headers['content-length'] ?? 0) > limitBytes) {
    throw tooLarge(limitBytes);
  }
}

const interrupted = (): BadRequestError =>
  new BadRequestError('The request ended before its body did.', {
    reasonCode: 'invalid_request',
  });

/** The whole body, or 413 as soon as it passes `limitBytes`, or 408 when it takes longer than `timeoutMs`. */
export function readBody(
  req: Request,
  limitBytes: number,
  timeoutMs: number,
): Promise<Buffer> {
  return new Promise((resolve, reject) => {
    if (req.destroyed && !req.complete) {
      reject(interrupted());
      return;
    }
    const chunks: Buffer[] = [];
    let size = 0;
    const settle = (error?: Error): void => {
      clearTimeout(timer);
      req.off('data', onData);
      req.off('end', onEnd);
      req.off('close', onClose);
      req.off('error', onClose);
      if (!error) {
        resolve(Buffer.concat(chunks, size));
        return;
      }
      chunks.length = 0;
      req.pause();
      reject(error);
    };
    const onData = (chunk: Buffer): void => {
      size += chunk.length;
      if (size > limitBytes) settle(tooLarge(limitBytes));
      else chunks.push(chunk);
    };
    const onEnd = (): void => {
      settle();
    };
    const onClose = (): void => {
      if (!req.complete) settle(interrupted());
    };
    const timer = setTimeout(() => {
      settle(
        new HttpError(
          'REQUEST_TIMEOUT',
          'The body did not arrive in time.',
          HTTP_STATUS.REQUEST_TIMEOUT,
          { reasonCode: 'body_timeout' },
        ),
      );
    }, timeoutMs);
    req.on('data', onData);
    req.on('end', onEnd);
    req.on('close', onClose);
    req.on('error', onClose);
  });
}

export interface Entry {
  /** Where the body is held while it comes in. */
  reading: Places;
  /** Where the work is done, for a route that waits for a second place. */
  working?: Places;
  orgId: string;
  client: string;
  kind: PlaceKind;
  limitBytes: number;
  timeoutMs: number;
  signal?: AbortSignal;
  /** The route takes no body: a request without one is let in. */
  bodyOptional?: boolean;
}

/**
 * The one way in for a body, under `/ingest` and `/ingest-admin`: the headers, a
 * place, then the bytes as they came, within a size and a time. Nothing is parsed.
 * `release` gives the place of the work back.
 */
export async function enterBody(
  req: Request,
  entry: Entry,
): Promise<{ body: Buffer; release: () => void }> {
  const { reading, working, orgId, client, kind, signal } = entry;
  checkBodyHeaders(req, entry.limitBytes, entry.bodyOptional);
  const doneReading = await reading.take(
    orgId,
    client,
    kind === 'urgent' ? 'urgent' : 'normal',
    signal,
  );
  if (!working) {
    try {
      const body = await readBody(req, entry.limitBytes, entry.timeoutMs);
      return { body, release: doneReading };
    } catch (error) {
      doneReading();
      throw error;
    }
  }
  // The reading place is kept until a working place is free, so the bodies in memory are counted too.
  try {
    const body = await readBody(req, entry.limitBytes, entry.timeoutMs);
    return { body, release: await working.take(orgId, client, kind, signal) };
  } finally {
    doneReading();
  }
}
