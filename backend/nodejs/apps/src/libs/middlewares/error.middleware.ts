import { Request, Response, NextFunction } from 'express';
import multer from 'multer';
import { Logger } from '../services/logger.service';
import {
  BaseError,
  ErrorMetadata,
  logMessageOf,
  withCause,
  withLogMessage,
} from '../errors/base.error';
import {
  REASON_CODE_PATTERN,
  unansweredCallError,
} from '../errors/backend-error';
import {
  BadRequestError,
  CompareAndSetExhaustedError,
  ExpectedRefusalError,
  HttpError,
  LargePayloadError,
  ServiceUnavailableError,
  UnsupportedMediaTypeError,
} from '../errors/http.errors';
import { DomainHttpError } from '../errors/domain-http.error';
import { StoreRecordRefused } from '../config/store-record';
import { publicFieldErrors } from '../utils/field-errors';
import { isClientSafeError, isReaderWritten } from '../errors/reader-friendly';
import { jsonResponse } from '../utils/error.middleware.utils';
import { DROPPED_KEYS } from '../utils/dropped-keys';
import { classifyRequestError, levelFor } from '../utils/error-class';
import {
  markRequestError,
  routeParams,
  routeTemplate,
} from './access-log.middleware';
import { INVALID_PATH_SEGMENT_MESSAGE } from './safe-path-params.middleware';
import { refusalReason } from '../services/audit';
import { isMultipartParseError, isUploadLimit } from '../utils/multer.utils';
import { redactSecretsInText } from '../utils/log-redaction.utils';

/**
 * What a reader is told when the failure is in PipesHub's own plumbing (a
 * broker, cache or database). Those errors describe the machine, so they stay
 * in the log. The request id rides alongside as `requestId` rather than inside
 * this sentence: a client that quotes it can show it, and one that filters
 * technical-looking text can still trust the words.
 */
const INFRASTRUCTURE_FAILURE_MESSAGE =
  "Something went wrong on PipesHub's side. Please try again; if it keeps happening, ask your admin for help.";

// Nothing more can be answered: close the connection, as Express's own final
// handler does, so the client sees a cut transfer instead of waiting forever.
function closeStartedResponse(res: Response): void {
  if (!res.writableEnded) res.destroy();
}

/**
 * Maps a body-parser rejection to the 4xx it stands for. body-parser marks
 * these with `type` and `expose`; without this they reach the unknown-error
 * path and a malformed JSON body answers 500. Its own message quotes the body
 * ("Unexpected token } in JSON at position 12"), so a fixed sentence replaces it.
 */
function bodyParserError(error: Error): HttpError | null {
  const { type, expose } = error as Error & {
    type?: unknown;
    expose?: unknown;
  };
  if (expose !== true || typeof type !== 'string') {
    return null;
  }
  switch (type) {
    case 'entity.parse.failed':
      return new BadRequestError('The request body is not valid JSON.');
    case 'request.size.invalid':
      return new BadRequestError(
        'The request body does not match its Content-Length.',
      );
    case 'entity.too.large':
      return new LargePayloadError('The request body is too large.', {
        reasonCode: 'body_too_large',
      });
    case 'parameters.too.many':
      return new LargePayloadError('The form body has too many fields.');
    case 'encoding.unsupported':
      return new UnsupportedMediaTypeError(
        'The request body uses an unsupported content encoding.',
      );
    case 'charset.unsupported':
      return new UnsupportedMediaTypeError(
        'The request body uses an unsupported character set.',
      );
    default:
      return null;
  }
}

/**
 * Express's router answers a path segment that is not valid percent-encoding
 * (`%E0%A4%A`, `%ZZ`) with a URIError marked 400, before any route runs. Its
 * message quotes the segment as sent, so a fixed sentence replaces it. Our own
 * `decodeURIComponent` throws a URIError without `status`: that stays a 500.
 */
export const isMalformedPathError = (error: unknown): boolean =>
  error instanceof URIError &&
  (error as URIError & { status?: unknown }).status === 400;

function malformedPathError(error: Error): HttpError | null {
  return isMalformedPathError(error)
    ? new BadRequestError(INVALID_PATH_SEGMENT_MESSAGE)
    : null;
}

const UPLOAD_TOO_LARGE_MESSAGE =
  "The upload is too large: a file, or the number of files or fields, is over this route's limit.";
const UPLOAD_UNREADABLE_MESSAGE =
  'The upload could not be read. Send it as multipart/form-data with the expected file field.';

/**
 * Maps a multer or busboy refusal of a multipart body to 413 (past a size or
 * count limit) or 400 (sent wrong). Their messages can quote a field name or
 * the Content-Type header, so fixed sentences replace them.
 */
function multipartError(error: Error): HttpError | null {
  if (error instanceof multer.MulterError) {
    const refusal = isUploadLimit(error.code)
      ? new LargePayloadError(UPLOAD_TOO_LARGE_MESSAGE)
      : new BadRequestError(UPLOAD_UNREADABLE_MESSAGE);
    // multer's code (a fixed enum, never client text) tells the log which limit; the cause is not sent.
    return withCause(refusal, { code: error.code });
  }
  return isMultipartParseError(error)
    ? new BadRequestError(UPLOAD_UNREADABLE_MESSAGE)
    : null;
}

const SETTINGS_REFUSED_MESSAGE =
  "PipesHub cannot use this install's settings store right now. Please ask your admin for help: restarting PipesHub shows in its log what is wrong and what to do.";

/**
 * Maps a refusal of the settings store, reached while the app runs, to 503. Its message is written for whoever starts
 * the app (settings to set, codes), so the client gets a fixed sentence and the log the first line.
 */
function settingsRefusedError(error: Error): HttpError | null {
  if (!(error instanceof StoreRecordRefused)) return null;
  const refusal = new ServiceUnavailableError(SETTINGS_REFUSED_MESSAGE);
  return withLogMessage(
    withCause(refusal, error),
    error.message.split('\n', 1)[0] ?? '',
  );
}

const omitAccessNotices = (
  metadata: ErrorMetadata | undefined,
): ErrorMetadata | undefined => {
  if (!metadata || !('accessNotices' in metadata)) return metadata;
  const { accessNotices: _sent, ...rest } = metadata;
  return rest;
};

const MAX_RELAYED_REASON_CHARS = 300;
// About a sentence: what the Slack preview has room for after the fields before it.
const SHORT_MESSAGE_MAX = 160;

/**
 * The cookie that carries the one-time code of a browser SAML sign-in to its exchange route. Named here, not imported
 * from that route, because this folder does not depend on a module's routes; a test holds the two names together.
 */
export const SAML_HANDOFF_COOKIE_NAME = 'pipeshub_saml_handoff';

/** The request carries the sign-in handoff cookie: an exact match on the cookie's name, never a substring. */
const sentHandoffCookie = (cookieHeader: unknown): boolean =>
  typeof cookieHeader === 'string' &&
  cookieHeader
    .split(';')
    .some((part) => part.split('=')[0]?.trim() === SAML_HANDOFF_COOKIE_NAME);

/**
 * The request sent no bearer, no sign-in session token and no sign-in handoff cookie. Its 401 is the answer an
 * anonymous caller is meant to get (the probe every MCP client sends before it starts OAuth), not a credential that
 * was checked and refused.
 */
const sentNoCredential = (req: Request): boolean => {
  const headers = req.headers as Request['headers'] | undefined;
  return (
    !headers?.authorization &&
    !headers?.['x-session-token'] &&
    !sentHandoffCookie(headers?.cookie)
  );
};

export class ErrorMiddleware {
  private static logger = Logger.getInstance({ service: 'ErrorMiddleware' });

  private static sanitizeErrorResponse(errorResponse: any): any {
    if (!errorResponse || typeof errorResponse !== 'object') {
      return errorResponse;
    }

    const cloneAndSanitize = (obj: any, seen = new WeakSet()): any => {
      if (obj === null || typeof obj !== 'object') {
        return obj;
      }

      if (seen.has(obj)) {
        return '[Circular]';
      }
      seen.add(obj);

      if (Array.isArray(obj)) {
        return obj.map((item) => cloneAndSanitize(item, seen));
      }

      const newObj: { [key: string]: any } = {};
      for (const key in obj) {
        if (Object.prototype.hasOwnProperty.call(obj, key)) {
          if (
            key !== 'stack' &&
            key !== 'stackTrace' &&
            !DROPPED_KEYS.has(key)
          ) {
            newObj[key] = cloneAndSanitize(obj[key], seen);
          }
        }
      }
      return newObj;
    };

    return cloneAndSanitize(errorResponse);
  }

  static handleError() {
    return (error: Error, req: Request, res: Response, _next: NextFunction) => {
      try {
        if (this.isClientAbort(error, req)) {
          this.logger.info('Request aborted by the client', {
            method: req.method,
            path: req.path,
            requestId: req.context?.requestId,
          });
          return;
        }
        // A call to another PipesHub service that got no answer is a 503
        // (504 on a timeout) wherever it was thrown, not an unknown 500.
        // The parser's or router's own error is not kept as the cause: its
        // message quotes the body or the path.
        const mapped =
          error instanceof BaseError
            ? error
            : (bodyParserError(error) ??
              malformedPathError(error) ??
              multipartError(error) ??
              settingsRefusedError(error) ??
              unansweredCallError(error));
        // Logged even when the response has started (a stream that failed
        // midway): controllers no longer log what they pass on.
        this.logRequestError(mapped ?? error, req, res);
        if (res.headersSent) {
          closeStartedResponse(res);
          return;
        }
        if (mapped) {
          this.handleBaseError(mapped, req, res);
        } else {
          this.handleUnknownError(req, res);
        }
      } catch (middlewareError) {
        // If even the error middleware fails, send a basic error response
        console.error('Error in error middleware:', middlewareError);
        if (res.headersSent) {
          closeStartedResponse(res);
          return;
        }
        jsonResponse(res, 500, {
          error: {
            code: 'MIDDLEWARE_ERROR',
            message:
              'An unexpected error occurred while processing the request',
          },
        });
      }
    };
  }

  /**
   * The one line for a failed request: what (method, route, status), why
   * (error_class, the error with its cause; the stack only at ERROR) and,
   * from the request context, who.
   */
  private static logRequestError(
    error: Error,
    req: Request,
    res: Response,
  ): void {
    // A failure to log must never change what the client is answered.
    try {
      this.writeRequestError(error, req, res);
    } catch (logFailure) {
      console.error('Logging the request error failed:', logFailure);
    }
  }

  /**
   * Why, on the line itself: Slack's preview shows only the first characters, and the full error is further on. A
   * message written for the reader that names people (`withLogMessage`) gives its fixed log sentence instead.
   */
  private static shortMessage(error: Error): string | undefined {
    const message = logMessageOf(error) ?? error.message;
    if (typeof message !== 'string' || message === '') return undefined;
    const text = redactSecretsInText(message).replace(/\s+/g, ' ').trim();
    return text.length > SHORT_MESSAGE_MAX
      ? `${text.slice(0, SHORT_MESSAGE_MAX - 1)}…`
      : text;
  }

  private static writeRequestError(
    error: Error,
    req: Request,
    res: Response,
  ): void {
    const status = res.headersSent
      ? res.statusCode
      : error instanceof BaseError
        ? error.statusCode
        : 500;
    const errorClass = classifyRequestError(error, status);
    markRequestError(res, errorClass);
    // A refusal the route expects (a lost claim race, a role that may not write) is routine; a compare-and-set that
    // lost every attempt is answered 409 but more likely a stuck store, so it alerts. A 401 for a request that sent
    // no credential is routine too; a wrong submitted credential (`bad_request`), a refused token and a refusal an
    // audit event names (a sign-in step sent without its session) stay at warn.
    const level =
      error instanceof ExpectedRefusalError
        ? 'info'
        : error instanceof CompareAndSetExhaustedError
          ? 'error'
          : status === 401 &&
              errorClass === 'auth_expired' &&
              sentNoCredential(req) &&
              refusalReason(error) === undefined
            ? 'info'
            : levelFor(errorClass);
    this.logger[level]('http.request.error', {
      method: req.method,
      route: routeTemplate(req),
      status,
      error_class: errorClass,
      error_type: error.name,
      error_message: this.shortMessage(error),
      outcome: 'failure',
      event_name: 'http.request.error',
      error,
      params: routeParams(req),
    });
  }

  private static handleBaseError(
    error: BaseError,
    req: Request,
    res: Response,
  ) {
    // Never expose stack traces to clients - security best practice
    const isDevelopment =
      process.env.NODE_ENV === 'development' || process.env.NODE_ENV === 'dev';

    // Infrastructure errors (Kafka, Redis, Mongo, etcd, serialization) are
    // BaseErrors too, and their messages name internals. Anything that is not
    // an HttpError we deliberately raised, and failed on our side, is replaced.
    // A 5xx message written by this process is kept; one that describes our
    // plumbing is replaced. Infrastructure failures (Kafka, Redis, Mongo, etcd,
    // serialization) are BaseErrors but not HttpErrors, and their messages name
    // the machine, so they go.
    //
    // Upstream text is judged where it arrives, in libs/errors/backend-error:
    // that mapper never puts another service's words in a 5xx unless they are
    // on its allowlist, so an HttpError reaching here carries wording we chose.
    //
    // `isClientSafeError` is the explicit signal and the direction of travel;
    // `instanceof HttpError` is the provisional one, kept until every 5xx
    // constructor in the codebase is marked. Gating on the flag alone today
    // would flatten the messages other modules already write for readers.
    const isOurOwnWording =
      isClientSafeError(error) ||
      isReaderWritten(error.message) ||
      error instanceof HttpError;
    const isInternalPlumbing = error.statusCode >= 500 && !isOurOwnWording;
    const requestId = req.context?.requestId;
    // Another service's machine code for the refusal (backend-error), so a
    // client can say which one without parsing the sentence.
    const reasonCode: unknown = error.metadata?.reasonCode;
    const relayedCode =
      !isInternalPlumbing &&
      typeof reasonCode === 'string' &&
      REASON_CODE_PATTERN.test(reasonCode)
        ? reasonCode
        : undefined;
    const fieldErrors = isInternalPlumbing
      ? undefined
      : publicFieldErrors(error);

    // The reason another service gave in words (a model check's "budget exceeded: ..."): text written to be read, already
    // masked where it was made, capped here. Never for a failure whose details describe our internals.
    const reason: unknown = error.metadata?.reason;
    const relayedReason =
      !isInternalPlumbing && typeof reason === 'string' && reason.trim() !== ''
        ? reason.slice(0, MAX_RELAYED_REASON_CHARS)
        : undefined;

    // A relayed 4xx refusal's other fields (backend-error's `relayedDetails`), so a client can act on them. A domain
    // error's own `publicDetails` come first; a 5xx never carries a service's fields.
    const relayed: unknown = error.metadata?.relayedDetails;
    const details =
      error instanceof DomainHttpError && error.publicDetails
        ? error.publicDetails
        : error.statusCode >= 400 &&
            error.statusCode < 500 &&
            typeof relayed === 'object' &&
            relayed !== null &&
            !Array.isArray(relayed)
          ? relayed
          : undefined;

    const errorResponse = {
      error: {
        code: isInternalPlumbing ? 'INTERNAL_ERROR' : error.code,
        message: isInternalPlumbing
          ? INFRASTRUCTURE_FAILURE_MESSAGE
          : error.message,
        ...(relayedCode && { reasonCode: relayedCode }),
        ...(relayedReason && { reason: relayedReason }),
        ...(requestId && { requestId }),
        // Which input each problem belongs to, so a form can mark the field
        // instead of showing the sentence as a toast.
        ...(fieldErrors && { fieldErrors }),
        ...(details && !isInternalPlumbing && { details }),
        // Only include metadata in development, and never for a failure whose
        // details describe our internals.
        // The access notices are sent at the top level; left out here, the sanitizer would meet the same array twice and
        // answer "[Circular]" for the second copy.
        ...(isDevelopment &&
          !isInternalPlumbing && {
            metadata: omitAccessNotices(error.metadata),
          }),
        // Stack traces should NEVER be exposed to clients, even in development
        // They are logged server-side only for debugging
      },
      // Codes the client words ("a source is still syncing"): carried on the error by the route that has them, never text.
      ...(Array.isArray(error.metadata?.accessNotices) && {
        accessNotices: error.metadata.accessNotices,
      }),
    };

    const retryAfter = error.metadata?.retryAfter;
    if (typeof retryAfter === 'string' && this.isValidRetryAfter(retryAfter)) {
      res.setHeader('Retry-After', retryAfter);
    }

    // Ensure no stack traces are included (defense in depth)
    const sanitizedResponse = this.sanitizeErrorResponse(errorResponse);
    jsonResponse(res, error.statusCode, sanitizedResponse);
  }

  // delay-seconds or an HTTP-date (RFC 9110 §10.2.3); anything else is dropped
  // rather than echoed, since it originates upstream.
  private static isValidRetryAfter(value: string): boolean {
    if (/^\d{1,9}$/.test(value)) return true;
    return (
      /^[A-Za-z]{3}, \d{2} [A-Za-z]{3} \d{4} \d{2}:\d{2}:\d{2} GMT$/.test(
        value,
      ) && !Number.isNaN(Date.parse(value))
    );
  }

  private static handleUnknownError(req: Request, res: Response) {
    // The raw message is in the log line. It never goes to the client, not
    // even outside production: the integration and compose setups run with
    // NODE_ENV=development, so that branch is reachable in real deployments.
    const requestId = req.context?.requestId;
    const errorResponse = {
      error: {
        code: 'INTERNAL_ERROR',
        message: INFRASTRUCTURE_FAILURE_MESSAGE,
        ...(requestId && { requestId }),
      },
    };

    // Ensure no stack traces are included (defense in depth)
    const sanitizedResponse = this.sanitizeErrorResponse(errorResponse);
    jsonResponse(res, 500, sanitizedResponse);
  }

  /**
   * The client went away before its request was read (body-parser's
   * `request.aborted`, or a reset on the request stream): nothing failed on
   * our side and there is no one left to answer.
   */
  private static isClientAbort(error: Error, req: Request): boolean {
    const { type, code } = error as Error & { type?: unknown; code?: unknown };
    if (type === 'request.aborted') return true;
    // `req.destroyed` alone is not the client leaving: a request whose body was read is destroyed once read, so a
    // reset from a service this route called (an ECONNRESET of its own) would be taken for an abort and never answered.
    return (
      code === 'ECONNRESET' &&
      (req.readableAborted ||
        (req.socket as { destroyed?: boolean } | undefined)?.destroyed === true)
    );
  }
}
