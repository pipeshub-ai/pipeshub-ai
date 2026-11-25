import {
  CONFIG_CONFLICT,
  CONFIG_UNREADABLE,
  ConfigConflict,
  SecretUnavailable,
} from './encryption.errors';
import {
  BadGatewayError,
  BadRequestError,
  ConflictError,
  ForbiddenError,
  GatewayTimeoutError,
  HttpError,
  InternalServerError,
  NotFoundError,
  PaymentRequiredError,
  ServiceUnavailableError,
  TooManyRequestsError,
  UnauthorizedError,
  UnprocessableEntityError,
} from './http.errors';
import { BaseError, ErrorMetadata, withCause } from './base.error';

/** The connector service's refusal of a write to a knowledge base that is being deleted. */
export const KB_BEING_DELETED_MESSAGE =
  "This knowledge base is being deleted, so it can't be changed.";
import {
  isReaderWritten,
  markClientSafe,
  serverFailureMessage,
} from './reader-friendly';

/**
 * Shown when one PipesHub service cannot reach another. The fault is on the
 * server, so it never asks the reader to check their own connection, and it
 * never names the service that is down.
 */
export const SERVICE_UNAVAILABLE_MESSAGE =
  'PipesHub is having trouble reaching one of its services. Try again in a minute; if it continues, ask your admin to check the services page.';

/**
 * FastAPI validation errors (422) send `detail` as an array of
 * `{loc, msg, type}` objects rather than a string. Stringifying that array
 * directly (e.g. in a template literal) yields "[object Object]" since
 * Array.prototype.toString calls the default Object.toString on each entry.
 * This extracts a readable message instead.
 */
export const stringifyErrorDetail = (detail: unknown): string => {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((entry) =>
        entry && typeof entry === 'object' && 'msg' in entry
          ? String((entry as { msg: unknown }).msg)
          : JSON.stringify(entry),
      )
      .join('; ');
  }
  if (detail && typeof detail === 'object') {
    return JSON.stringify(detail);
  }
  return 'Unknown error';
};

// The error middleware relays this as the Retry-After header.
const retryAfterMetadata = (
  error: { headers?: Record<string, unknown> } | null | undefined,
): { retryAfter: string } | undefined => {
  const value: unknown = error?.headers?.['retry-after'];
  const text =
    typeof value === 'number' && Number.isFinite(value)
      ? String(value)
      : typeof value === 'string'
        ? value.trim()
        : '';
  return text ? { retryAfter: text } : undefined;
};

const MAX_RETRY_HINT_SECONDS = 120;

/**
 * Seconds to wait from a Retry-After value: whole seconds, or an HTTP date
 * still in the future. Undefined when invalid, past, or too far off to quote.
 */
export const retryAfterToSeconds = (
  value: string | undefined,
  now: number = Date.now(),
): number | undefined => {
  const text = value?.trim();
  if (!text) return undefined;
  let seconds: number;
  if (/^\d+$/.test(text)) {
    seconds = Number(text);
  } else {
    const at = Date.parse(text);
    if (Number.isNaN(at)) return undefined;
    seconds = Math.ceil((at - now) / 1000);
  }
  return seconds > 0 && seconds <= MAX_RETRY_HINT_SECONDS ? seconds : undefined;
};

// Shown when a busy or slow backend sends no message of its own.
const retryHint = (retry: { retryAfter: string } | undefined): string => {
  const seconds = retryAfterToSeconds(retry?.retryAfter);
  return seconds
    ? `Please try again in ${seconds} second${seconds === 1 ? '' : 's'}.`
    : 'Please try again in a few seconds.';
};

const TRANSIENT_FALLBACK: Record<429 | 503 | 504, string> = {
  429: 'PipesHub is handling a lot of requests right now.',
  503: 'This part of PipesHub is briefly unavailable.',
  504: 'This took longer than expected to respond.',
};

const transientError = (
  statusCode: 429 | 503 | 504,
  upstreamDetail: unknown,
  error: { headers?: Record<string, unknown> } | undefined,
  refusal: RelayedRefusal | undefined,
): HttpError => {
  const retry = retryAfterMetadata(error);
  const metadata =
    retry || refusal
      ? { ...retry, ...(refusal && { reasonCode: refusal.reasonCode }) }
      : undefined;
  const detail =
    refusal?.message ??
    (upstreamDetail ? stringifyErrorDetail(upstreamDetail) : '');
  // A 429 is about the caller, so the service's own words are worth repeating.
  // A 503 or 504 is about the service, so only a line we know a person wrote
  // survives; anything else would be our topology on someone's screen.
  const keepDetail =
    detail.length > 0 && (statusCode === 429 || isReaderWritten(detail));
  const message = keepDetail
    ? detail
    : `${TRANSIENT_FALLBACK[statusCode]} ${retryHint(retry)}`;
  // Marked as we build it: without that the middleware would treat these as
  // plumbing and replace the very wording chosen here.
  if (statusCode === 429)
    return markClientSafe(new TooManyRequestsError(message, metadata));
  if (statusCode === 503)
    return markClientSafe(new ServiceUnavailableError(message, metadata));
  return markClientSafe(new GatewayTimeoutError(message, metadata));
};

type Indexed = Record<string, unknown>;

/** A machine code a Python route refused with: the error middleware relays it as `error.reasonCode`. */
export const REASON_CODE_PATTERN = /^[a-z][a-z0-9_]{1,63}$/;

interface RelayedRefusal {
  reasonCode: string;
  message: string | undefined;
}

/**
 * A Python route's typed refusal: FastAPI's `detail` carrying `{reasonCode | code, message}`
 * (the MCP hub, the query service) or the same fields at the top of the body.
 */
const relayedRefusal = (
  data: Indexed | undefined,
): RelayedRefusal | undefined => {
  const detail = asRecord(data?.detail);
  const source = detail ?? data;
  const code = detail ? (detail.reasonCode ?? detail.code) : data?.reasonCode;
  if (!source || typeof code !== 'string' || !REASON_CODE_PATTERN.test(code)) {
    return undefined;
  }
  return { reasonCode: code, message: asText(source.message) };
};

const asRecord = (value: unknown): Indexed | undefined =>
  typeof value === 'object' && value !== null ? (value as Indexed) : undefined;

const asText = (value: unknown): string | undefined =>
  typeof value === 'string' && value ? value : undefined;

// Failures to reach a service at all. A TLS or request error is not one of
// them: it is a fault on one side that retrying will not fix.
const NETWORK_CAUSE_CODES = new Set([
  'ECONNREFUSED',
  'ECONNRESET',
  'ENOTFOUND',
  'EAI_AGAIN',
  'EHOSTUNREACH',
  'ENETUNREACH',
  'EPIPE',
  'ETIMEDOUT',
  'UND_ERR_CONNECT_TIMEOUT',
  'UND_ERR_SOCKET',
]);

// What axios reports for a request that never got an answer, besides the
// network codes above: its own timeout and its generic network failure.
const AXIOS_UNANSWERED_CODES = new Set(['ECONNABORTED', 'ERR_NETWORK']);

// axios's own request timeout: ECONNABORTED, or ETIMEDOUT when it is told to
// tell the two apart.
const AXIOS_TIMEOUT_CODES = new Set(['ECONNABORTED', 'ETIMEDOUT']);

const isUnansweredAxiosCode = (code: string | undefined): boolean =>
  code === undefined ||
  NETWORK_CAUSE_CODES.has(code) ||
  AXIOS_UNANSWERED_CODES.has(code);

const isConnectionRefused = (error: Indexed): boolean => {
  const causeCode = asText(asRecord(error.cause)?.code);
  if (causeCode) return NETWORK_CAUSE_CODES.has(causeCode);
  return (asText(error.message) ?? '').includes('fetch failed');
};

/**
 * Whether a call to another PipesHub service never got an answer: 'timeout'
 * when it timed out, 'unavailable' when the service could not be reached
 * (fetch's "fetch failed", or axios's request with no response). Null for
 * anything else, including a call the service did answer. The one definition
 * of "unreachable", shared by `unansweredCallError` and the log taxonomy
 * (`classifyError`).
 */
export const unansweredKind = (
  error: unknown,
): 'timeout' | 'unavailable' | null => {
  const source = asRecord(error);
  if (!source) return null;
  if (asText(source.name) === 'TimeoutError') return 'timeout';
  const response = asRecord(source.response);
  // An answer with a status reached us; words like "fetch failed" in its body
  // describe the service's own work, not our connection to it.
  if (
    typeof response?.status === 'number' ||
    typeof source.statusCode === 'number'
  ) {
    return null;
  }
  const noResponse =
    source.request !== undefined &&
    source.request !== null &&
    (source.detail === undefined || source.detail === null) &&
    isUnansweredAxiosCode(asText(source.code));
  if (noResponse && AXIOS_TIMEOUT_CODES.has(asText(source.code) ?? '')) {
    return 'timeout';
  }
  return isConnectionRefused(source) || noResponse ? 'unavailable' : null;
};

/**
 * The error for a call that never got an answer (see `unansweredKind`): 504
 * when it timed out, 503 when the service could not be reached, carrying the
 * original as its `cause`. Not logged here: whoever handles it logs it once.
 */
export const unansweredCallError = (error: unknown): HttpError | null => {
  const kind = unansweredKind(error);
  if (!kind) return null;
  const mapped =
    kind === 'timeout'
      ? transientError(504, undefined, undefined, undefined)
      : markClientSafe(
          new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE),
        );
  return withCause(mapped, error);
};

/**
 * Turn a failed call to another PipesHub service into the error a caller can
 * hand to the error middleware. Callers read every shape the service commands
 * return: `{ statusCode, data, message }`, axios's `{ response: { status, data } }`
 * and `{ statusCode, data, msg }`.
 *
 * A 4xx keeps the service's own words — those are written for the person who
 * made the request. A 5xx does not: the reader gets `operation` in plain words,
 * and the upstream's detail stays in the upstream's own log (same request id).
 *
 * Not logged here: the call's `upstream.call.end` line and the error
 * middleware's line report it. A mapped 5xx carries `{ status }` as its cause,
 * so those lines class an upstream 500 as `upstream_5xx`, not as ours.
 */
export const handleBackendError = (
  error: unknown,
  operation: string,
): Error => {
  // Already mapped (e.g. thrown by a pre-check and caught again); re-mapping
  // would turn any status outside the switch below into a 500.
  if (error instanceof BaseError) {
    return error;
  }

  const source = asRecord(error);
  if (!source) {
    return markClientSafe(
      new InternalServerError(serverFailureMessage(operation)),
    );
  }

  const unanswered = unansweredCallError(source);
  if (unanswered) return unanswered;

  // axios-style `{ response: { status, data } }`, or a service command's
  // `{ statusCode, data, message | msg }`.
  const response = asRecord(source.response);
  const rawStatus = response ? response.status : source.statusCode;
  const statusCode = typeof rawStatus === 'number' ? rawStatus : undefined;
  const data = asRecord(response ? response.data : source.data);

  // Only the body's own words. The error's own `message` is axios's wording
  // ("Request failed with status code 503"), which must never reach a reader.
  const bodyDetail =
    data?.detail ?? data?.reason ?? data?.message ?? source.msg;
  // A caught error's own message is a last resort, and only when it was not
  // written by the HTTP client.
  const ownMessage = asText(source.message);
  const fallbackDetail =
    ownMessage && !/status code/i.test(ownMessage) ? ownMessage : undefined;

  // Some services report a refused connection in the body instead of a status.
  if (bodyDetail === 'ECONNREFUSED') {
    return markClientSafe(
      new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE),
    );
  }

  // A service that cannot read a stored secret, or lost a race on one, answers with a code the UI acts on
  // ("check SECRET_KEY", "reload"). Passed on unchanged, never folded into a generic 5xx.
  const upstreamCode = asText(asRecord(bodyDetail)?.code);
  if (statusCode === 503 && upstreamCode === CONFIG_UNREADABLE) {
    return new SecretUnavailable('upstream');
  }
  if (statusCode === 409 && upstreamCode === CONFIG_CONFLICT) {
    return new ConfigConflict();
  }

  if (statusCode === undefined) {
    // A validation failure sent as a bare `{ detail }`, with no status.
    if (source.detail !== undefined && source.detail !== null) {
      return new BadRequestError(stringifyErrorDetail(source.detail));
    }
    const mapped = markClientSafe(
      new InternalServerError(serverFailureMessage(operation)),
    );
    const cause = safeCause(error);
    return cause ? withCause(mapped, cause) : mapped;
  }

  const refusal = relayedRefusal(data);
  const errorDetail =
    refusal?.message ??
    stringifyErrorDetail(bodyDetail ?? fallbackDetail ?? 'Unknown error');
  const coded: ErrorMetadata | undefined = refusal
    ? { reasonCode: refusal.reasonCode }
    : undefined;

  return errorForStatus(
    statusCode,
    errorDetail,
    bodyDetail,
    response ?? source,
    operation,
    refusal,
    coded,
  );
};

/**
 * What the error middleware may show as the cause of a failure with no status:
 * only an Error, never a payload object, and never JSON.parse's message, which
 * quotes the start of the body it could not read.
 */
export const safeCause = (error: unknown): Error | undefined => {
  if (error instanceof SyntaxError) {
    return new SyntaxError('response was not valid JSON');
  }
  return error instanceof Error ? error : undefined;
};

const errorForStatus = (
  statusCode: number,
  errorDetail: string,
  bodyDetail: unknown,
  source: { headers?: Record<string, unknown> },
  operation: string,
  refusal: RelayedRefusal | undefined,
  coded: ErrorMetadata | undefined,
): BaseError => {
  switch (statusCode) {
    case 400:
      return new BadRequestError(errorDetail, coded);
    case 401:
      return new UnauthorizedError(errorDetail, coded);
    case 402:
      return new PaymentRequiredError(
        asText(asRecord(bodyDetail)?.message) ?? errorDetail,
      );
    case 403:
      return new ForbiddenError(errorDetail, coded);
    case 404:
      return new NotFoundError(errorDetail, coded);
    case 409:
      // The connector service words this refusal the same way everywhere (kb_service.py); it is
      // the one 409 a client may want to tell apart, because retrying the write can never work.
      if (errorDetail === KB_BEING_DELETED_MESSAGE) {
        return new HttpError('KB_BEING_DELETED', KB_BEING_DELETED_MESSAGE, 409);
      }
      return new ConflictError(errorDetail, coded);
    case 422:
      return new UnprocessableEntityError(errorDetail, coded);
    // Transient: the caller should retry, so they must not read as a 500.
    case 429:
    case 503:
    case 504:
      return transientError(statusCode, bodyDetail, source, refusal);
    // A refusal from a service this one depends on (an MCP server it could
    // not list, a runner that would not start): the code tells the reader
    // which; the service's words name our internals, so they stay in the log.
    case 502:
      if (refusal) {
        return withCause(
          markClientSafe(
            new BadGatewayError(serverFailureMessage(operation), coded),
          ),
          { status: statusCode },
        );
      }
      return withCause(
        markClientSafe(
          new InternalServerError(serverFailureMessage(operation)),
        ),
        { status: statusCode },
      );
    default:
      // Every 5xx (502 included, as the upload pre-check documents), and
      // anything unrecognised: the service's own words describe its internals,
      // so the reader gets the plain sentence instead. The status as the cause
      // lets the log class an upstream 5xx as theirs (a 405 stays ours).
      return withCause(
        markClientSafe(
          new InternalServerError(serverFailureMessage(operation)),
        ),
        { status: statusCode },
      );
  }
};
