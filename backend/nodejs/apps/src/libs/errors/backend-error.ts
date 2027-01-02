import { STATUS_CODES } from 'http';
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
  GoneError,
  HttpError,
  InternalServerError,
  LargePayloadError,
  NotFoundError,
  NotImplementedError,
  PaymentRequiredError,
  PreconditionFailedError,
  ServiceUnavailableError,
  TooManyRequestsError,
  UnauthorizedError,
  UnprocessableEntityError,
  UnsupportedMediaTypeError,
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

// The parts of a request FastAPI names first in a validation error's `loc`.
const REQUEST_PARTS = new Set(['body', 'query', 'path', 'header', 'cookie']);

// `connectorId` or `connector_id` as "Connector id", the way the Python services word a field.
const fieldLabel = (name: string): string => {
  const words = name
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/[_-]+/g, ' ')
    .trim()
    .toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
};

// The field one FastAPI validation entry is about: `loc` without the request part, dot-separated.
const validationField = (loc: unknown): string | undefined => {
  if (!Array.isArray(loc)) return undefined;
  const parts = loc.filter(
    (part): part is string | number =>
      typeof part === 'string' || typeof part === 'number',
  );
  if (typeof parts[0] === 'string' && REQUEST_PARTS.has(parts[0])) {
    parts.shift();
  }
  return parts.some((part) => typeof part === 'string')
    ? parts.join('.')
    : undefined;
};

/**
 * One FastAPI validation entry in words. Pydantic's own `msg` ("Field required")
 * names no field, so the field's label goes in front unless the sentence
 * already says it ("Name is required").
 */
const validationEntryText = (entry: unknown): string | undefined => {
  if (typeof entry === 'string') return entry || undefined;
  const item = asRecord(entry);
  const msg = asText(item?.msg);
  if (!msg) return undefined;
  const name = validationField(item?.loc)
    ?.split('.')
    .reverse()
    .find((part) => !/^\d+$/.test(part));
  if (!name) return msg;
  const label = fieldLabel(name);
  return msg.toLowerCase().includes(label.toLowerCase())
    ? msg
    : `${label}: ${msg}`;
};

/**
 * The reader's words in a service's `detail`, or undefined when it has none.
 * A string is the message. A FastAPI validation array (422) is each entry's
 * `msg` with its field named, joined by "; ". An object without a code is a
 * refusal with extra fields (`{message, currentUpdatedAt}`,
 * `{error: 'not_switchable', blockers}`): its `message`, else its `error`.
 * Never JSON: the text goes in front of a person.
 */
const detailText = (detail: unknown): string | undefined => {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const parts = detail
      .map(validationEntryText)
      .filter((part): part is string => part !== undefined);
    return parts.length > 0 ? parts.join('; ') : undefined;
  }
  const record = asRecord(detail);
  if (record) return asText(record.message) ?? asText(record.error);
  return undefined;
};

/** The field-level problems of a FastAPI validation array, as the error body's `fieldErrors` takes them. */
const validationFieldErrors = (
  detail: unknown,
): { field: string; message: string }[] | undefined => {
  if (!Array.isArray(detail)) return undefined;
  const out: { field: string; message: string }[] = [];
  for (const entry of detail) {
    const item = asRecord(entry);
    const field = validationField(item?.loc);
    const message = asText(item?.msg);
    if (field && message) out.push({ field, message });
  }
  return out.length > 0 ? out : undefined;
};

// Already in the answer as `message` and `reasonCode`.
const RELAYED_ELSEWHERE = new Set(['message', 'reasonCode', 'code']);

/**
 * The other fields of a 4xx's object `detail` (`currentUpdatedAt`,
 * `usedByAgents`, `blockers`), so a client can still act on them: the error
 * middleware sends them as `error.details`.
 */
const relayedDetails = (detail: unknown): Indexed | undefined => {
  if (Array.isArray(detail)) return undefined;
  const record = asRecord(detail);
  if (!record) return undefined;
  const rest = Object.fromEntries(
    Object.entries(record).filter(([key]) => !RELAYED_ELSEWHERE.has(key)),
  );
  return Object.keys(rest).length > 0 ? rest : undefined;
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
    (upstreamDetail ? (detailText(upstreamDetail) ?? '') : '');
  // A 429 is about the caller, so the service's own words are worth repeating.
  // A 503 or 504 is about the service, so only a line we know a person wrote
  // survives; anything else would be our topology on someone's screen.
  const keepDetail =
    detail.length > 0 &&
    (statusCode === 429 || isReaderWritten(detail) || namesFailedSource(error));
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

/**
 * A machine code a Python route refused with: the error middleware relays it as `error.reasonCode`. Lower or upper
 * snake case (the AI mode's refusals are `AI_MODE_*`), never mixed: a word, never a sentence or an id.
 */
export const REASON_CODE_PATTERN =
  /^(?:[a-z][a-z0-9_]{1,63}|[A-Z][A-Z0-9_]{1,63})$/;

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

/**
 * Whether fetch failed because the connection closed before the answer's
 * proper end (a chunked body without its last chunk). undici reports it as an
 * `HTTPParserError` that may carry no code, so its name and reason tell it from
 * an answer that is not valid HTTP.
 */
export const isAnswerCutShort = (error: unknown): boolean => {
  const cause = asRecord(asRecord(error)?.cause);
  return (
    asText(cause?.name) === 'HTTPParserError' &&
    (asText(cause?.message) ?? '').includes('Invalid EOF state')
  );
};

const isConnectionRefused = (error: Indexed): boolean => {
  if (isAnswerCutShort(error)) return true;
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

/** How the failed call was made. */
export interface BackendCallOptions {
  /**
   * `'service'` when the call carried a credential Node minted (a scoped
   * service token), not the caller's own: a 401 or 403 then refuses Node, so it
   * is answered 502, never relayed.
   */
  credential?: 'service';
}

/**
 * Turn a failed call to another PipesHub service into the error a caller can
 * hand to the error middleware. Callers read every shape the service commands
 * return: `{ statusCode, data, message }`, axios's `{ response: { status, data } }`
 * and `{ statusCode, data, msg }`.
 *
 * A 4xx keeps its status and the service's own words — those are written for
 * the person who made the request (405/406 are our wiring, so our 500; a 408
 * is our call timing out, so a 504). A 5xx does not keep its words: the reader
 * gets `operation` in plain words, and the upstream's detail stays in the
 * upstream's own log (same request id). It is answered 502, the gateway's
 * status for a service behind it that failed; 501 stays 501, and 503/504 are
 * transient (Retry-After kept). A 401 or 403 to a call made with a credential
 * Node minted (`{ credential: 'service' }`) refuses Node, not the caller, so it
 * is that 502 too.
 *
 * Not logged here: the call's `upstream.call.end` line and the error
 * middleware's line report it. A mapped 5xx carries `{ status }` as its cause,
 * so those lines class an upstream 500 as `upstream_5xx`, not as ours.
 */
export const handleBackendError = (
  error: unknown,
  operation: string,
  { credential }: BackendCallOptions = {},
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

  // A validation array that came with its own summary (the query service's
  // `{message, detail}`): the summary is the sentence, the array names the fields.
  const listSummary =
    data && Array.isArray(data.detail) ? asText(data.message) : undefined;
  // Only the body's own words, else the status text (all a command keeps of a
  // body that was not JSON). The error's own `message` is axios's wording
  // ("Request failed with status code 503"), which must never reach a reader.
  const bodyDetail =
    listSummary ??
    data?.detail ??
    data?.reason ??
    data?.message ??
    // Another Node service's error body (error.middleware.ts).
    asText(asRecord(data?.error)?.message) ??
    asText(source.msg);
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
    const mapped = markClientSafe(
      new InternalServerError(serverFailureMessage(operation)),
    );
    const cause = safeCause(error);
    return cause ? withCause(mapped, cause) : mapped;
  }

  // Node signed this call's credential: the refusal is of Node, not of the caller's session or rights.
  if (credential === 'service' && (statusCode === 401 || statusCode === 403)) {
    return upstreamFailure(BadGatewayError, operation, statusCode);
  }

  const refusal = relayedRefusal(data);
  // An object detail with no words of its own falls back like an absent one.
  const errorDetail =
    refusal?.message ??
    detailText(bodyDetail) ??
    fallbackDetail ??
    STATUS_CODES[statusCode] ??
    'Unknown error';
  const coded: ErrorMetadata | undefined = refusal
    ? { reasonCode: refusal.reasonCode }
    : undefined;
  // What a 4xx answer carries besides its sentence: the fields a form marks,
  // and the refusal's other fields.
  const fieldErrors = validationFieldErrors(data?.detail);
  const details = relayedDetails(data?.detail);
  const refused: ErrorMetadata | undefined =
    coded || fieldErrors || details
      ? {
          ...coded,
          ...(fieldErrors && { fieldErrors }),
          ...(details && { relayedDetails: details }),
        }
      : undefined;

  return errorForStatus(
    statusCode,
    errorDetail,
    bodyDetail,
    response ?? source,
    operation,
    refusal,
    coded,
    refused,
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

// These describe our request to the service, or the hop to it (a proxy's 407), not the reader's: our 500.
const WIRING_STATUSES = new Set([405, 406, 407, 411, 414, 417, 421, 426, 431]);

// `HTTP_<reason phrase>`, as the named classes spell theirs (HTTP_GONE).
const statusName = (status: number): string =>
  (STATUS_CODES[status] ?? 'Client Error')
    .toUpperCase()
    .replace(/[^A-Z]+/g, '_');

// A service behind us failed: the plain sentence, and its status as the cause so the log can class why (upstream_5xx,
// or misconfigured for a 401/403).
const upstreamFailure = (
  Failure: typeof BadGatewayError | typeof NotImplementedError,
  operation: string,
  status: number,
  coded?: ErrorMetadata,
): BaseError =>
  withCause(
    markClientSafe(new Failure(serverFailureMessage(operation), coded)),
    { status },
  );

/**
 * The connector service marks a 502 or 504 whose words name the connected app
 * that failed (Confluence, Jira), written for the person who set it up. Without
 * the mark a 5xx body describes our own internals.
 */
const SOURCE_OUTAGE_HEADER = 'x-source-outage';
const namesFailedSource = (
  answer: { headers?: Record<string, unknown> } | undefined,
): boolean => answer?.headers?.[SOURCE_OUTAGE_HEADER] === '1';

const errorForStatus = (
  statusCode: number,
  errorDetail: string,
  bodyDetail: unknown,
  source: { headers?: Record<string, unknown> },
  operation: string,
  refusal: RelayedRefusal | undefined,
  coded: ErrorMetadata | undefined,
  // `coded` plus the field errors and details only a 4xx may carry.
  refused: ErrorMetadata | undefined,
): BaseError => {
  switch (statusCode) {
    case 400:
      return new BadRequestError(errorDetail, refused);
    case 401:
      return new UnauthorizedError(errorDetail, refused);
    case 402:
      return new PaymentRequiredError(
        asText(asRecord(bodyDetail)?.message) ?? errorDetail,
        refused,
      );
    case 403:
      return new ForbiddenError(errorDetail, refused);
    case 404:
      return new NotFoundError(errorDetail, refused);
    // Named so their codes stay put if Node renames a reason phrase (413 is "Content Too Large" in RFC 9110).
    case 410:
      return new GoneError(errorDetail, refused);
    case 412:
      return new PreconditionFailedError(errorDetail, refused);
    case 413:
      return new LargePayloadError(errorDetail, refused);
    case 415:
      return new UnsupportedMediaTypeError(errorDetail, refused);
    case 409:
      // The connector service words this refusal the same way everywhere (kb_service.py); it is
      // the one 409 a client may want to tell apart, because retrying the write can never work.
      if (errorDetail === KB_BEING_DELETED_MESSAGE) {
        return new HttpError('KB_BEING_DELETED', KB_BEING_DELETED_MESSAGE, 409);
      }
      return new ConflictError(errorDetail, refused);
    case 422:
      return new UnprocessableEntityError(errorDetail, refused);
    // Transient: the caller should retry, so they must not read as a 500.
    case 429:
    case 503:
    case 504:
      return transientError(statusCode, bodyDetail, source, refusal);
    // The service says our call to it timed out: for the reader, a slow gateway.
    case 408:
      return transientError(504, bodyDetail, source, refusal);
    default:
      break;
  }
  const integer = Number.isInteger(statusCode);
  if (
    statusCode === 502 &&
    namesFailedSource(source) &&
    detailText(bodyDetail)
  ) {
    // The connected app failed, not a service of ours: the connector's sentence says which app and what to do.
    return withCause(markClientSafe(new BadGatewayError(errorDetail, coded)), {
      status: statusCode,
    });
  }
  if (integer && statusCode >= 500 && statusCode <= 599) {
    // The service's own words describe its internals, so the reader gets the
    // plain sentence. A 502's code (an MCP server it could not list, a runner
    // that would not start) tells the reader which.
    return upstreamFailure(
      statusCode === 501 ? NotImplementedError : BadGatewayError,
      operation,
      statusCode,
      statusCode === 502 ? coded : undefined,
    );
  }
  if (
    integer &&
    statusCode >= 400 &&
    statusCode <= 499 &&
    !WIRING_STATUSES.has(statusCode)
  ) {
    return new HttpError(
      statusName(statusCode),
      errorDetail,
      statusCode,
      refused,
    );
  }
  // A status no service should send, or our own wiring (WIRING_STATUSES): our 500.
  return withCause(
    markClientSafe(new InternalServerError(serverFailureMessage(operation))),
    { status: statusCode },
  );
};
