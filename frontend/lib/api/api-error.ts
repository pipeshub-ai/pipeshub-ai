import { AxiosError, isAxiosError } from 'axios';
import { adminRefusals } from './admin-refusals';
import { translatedReasons } from './translated-reasons';
import { i18n } from '@/lib/i18n';
import { VENDOR_PATTERN_SOURCES } from '@/lib/contracts/harness/vectors/token-patterns';

export enum ErrorType {
  AUTHENTICATION_ERROR = 'AUTHENTICATION_ERROR',
  AUTHORIZATION_ERROR = 'AUTHORIZATION_ERROR',
  VALIDATION_ERROR = 'VALIDATION_ERROR',
  NOT_FOUND = 'NOT_FOUND',
  CONFLICT = 'CONFLICT',
  NETWORK_ERROR = 'NETWORK_ERROR',
  SERVER_ERROR = 'SERVER_ERROR',
  TIMEOUT_ERROR = 'TIMEOUT_ERROR',
  UNKNOWN_ERROR = 'UNKNOWN_ERROR',
  REQUEST_CANCELLED = 'REQUEST_CANCELLED',
}

export interface ProcessedError {
  type: ErrorType;
  message: string;
  statusCode?: number;
  /** Machine-readable code from a nested `error.code`; undefined for string `error` bodies. */
  code?: string;
  /** Finer machine reason under the status (`error.reasonCode`), e.g. an MCP server's `unreachable`. */
  reasonCode?: string;
  details?: Record<string, unknown>;
  /** Reference the server logged this failure under, shown so it can be quoted. */
  requestId?: string;
  /** Which request field each problem belongs to (first message per field), when the server says. */
  fieldErrors?: Record<string, string>;
  originalError?: Error;
}

interface NestedApiError {
  code?: string;
  reasonCode?: unknown;
  message?: string;
  /** Node error middleware: another service's reason in words, beside our own message. */
  reason?: string;
  details?: Record<string, unknown>;
  fieldErrors?: Array<{ field?: unknown; message?: unknown }>;
}

interface ApiErrorResponse {
  message?: string;
  error?: string | NestedApiError;
  errors?: Record<string, string[]>;
  details?: Record<string, unknown>;
  /** FastAPI / similar */
  detail?: string | Array<string | { msg?: string; loc?: unknown }> | { message?: unknown; reason?: unknown; error?: unknown; reasonCode?: unknown };
  /** Retrieval/search and other services: machine-readable outcome (e.g. `accessible_records_not_found`). */
  status?: string;
  /** Why a search found nothing: codes the client words (see AccessNotice). */
  accessNotices?: unknown;
  /** Python backend error responses (e.g., KB service permission errors). */
  reason?: string;
  /** Node error middleware: the reference to quote when asking for help. */
  requestId?: string;
}

function nestedError(body: unknown): NestedApiError | undefined {
  const error = (body as ApiErrorResponse | null | undefined)?.error;
  return error && typeof error === 'object' ? error : undefined;
}

/**
 * The per-field problems of a 4xx body (`error.fieldErrors`), as field to
 * message. The first message per field wins; entries without both are skipped.
 */
export function extractApiFieldErrors(body: unknown): Record<string, string> | undefined {
  const list = nestedError(body)?.fieldErrors;
  if (!Array.isArray(list)) return undefined;
  const out: Record<string, string> = {};
  for (const item of list) {
    const field = typeof item?.field === 'string' ? item.field : '';
    const message = typeof item?.message === 'string' ? item.message.trim() : '';
    if (field && message && !(field in out)) out[field] = message;
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

export function extractApiErrorCode(body: unknown): string | undefined {
  const code = nestedError(body)?.code;
  return typeof code === 'string' && code ? code : undefined;
}

/** Top-level `details` wins; the nested one is only a fallback. */
export function extractApiErrorDetails(body: unknown): Record<string, unknown> | undefined {
  if (body == null || typeof body !== 'object') return undefined;
  const top = (body as ApiErrorResponse).details;
  if (top !== undefined) return top;
  const nested = nestedError(body)?.details;
  return nested && typeof nested === 'object' ? nested : undefined;
}

/** The server's words when a call met a refusal only an admin can lift, for the caller to say as they are. */
export function refusalMessage(error: unknown): string | undefined {
  const { statusCode, code, message } = (error ?? {}) as Partial<ProcessedError>;
  return typeof message === 'string' && message && adminRefusals().isRefusedCall({ statusCode, code }) ? message : undefined;
}

function textOf(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

/**
 * One FastAPI validation entry (`{loc, msg}`) as a sentence that names its
 * field: "Field required" alone does not say which field.
 */
function validationEntryText(entry: unknown): string {
  if (typeof entry === 'string') return entry.trim();
  if (!entry || typeof entry !== 'object') return '';
  const msg = textOf((entry as { msg?: unknown }).msg);
  if (!msg) return '';
  const loc = (entry as { loc?: unknown }).loc;
  // The nearest named segment: a list item's location ends in its index
  // (['body', 'record_ids', 0]), and the field is the name before it.
  const field = Array.isArray(loc)
    ? [...loc].reverse().find((part): part is string => typeof part === 'string' && !!part && part !== 'body')
    : undefined;
  return field ? `${field}: ${msg}` : msg;
}

/**
 * Best-effort user-facing message from a parsed JSON API error body, whatever
 * its status: `{message}`, `{reason}`, `{error: "..."}`, the Node envelope
 * `{error: {message, reason}}`, `{errors: {field: [..]}}`, and FastAPI's
 * `{detail: "..."}`, `{detail: {message}}` and `{detail: [{loc, msg}]}`.
 * Null when the body carries no words.
 */
export function extractApiErrorMessage(data: unknown): string | null {
  if (data == null || typeof data !== 'object') return null;
  const d = data as ApiErrorResponse;

  const message = textOf(d.message);
  if (message) return message;
  const reason = textOf(d.reason);
  if (reason) return reason;

  if (typeof d.error === 'string') {
    if (d.error.trim()) return d.error.trim();
  } else if (d.error && typeof d.error === 'object') {
    // Our own sentence first; the reason another service gave only when there is none.
    const nested = textOf(d.error.message) || textOf(d.error.reason);
    if (nested) return nested;
  }

  if (d.errors && typeof d.errors === 'object') {
    for (const arr of Object.values(d.errors)) {
      if (Array.isArray(arr) && typeof arr[0] === 'string' && arr[0].trim()) {
        return arr[0].trim();
      }
    }
  }

  if (typeof d.detail === 'string' && d.detail.trim()) {
    return d.detail.trim();
  }
  // A Python refusal with a reason code: `{detail: {reasonCode, message}}` (e.g. `mcp_tool_unapproved`).
  if (d.detail && typeof d.detail === 'object' && !Array.isArray(d.detail)) {
    const detail = d.detail as { message?: unknown; reason?: unknown; error?: unknown };
    const text = textOf(detail.message) || textOf(detail.reason) || textOf(detail.error);
    if (text) return text;
  }
  if (Array.isArray(d.detail)) {
    for (const entry of d.detail) {
      const text = validationEntryText(entry);
      if (text) return text;
    }
  }

  return null;
}

const MAX_RETRY_HINT_SECONDS = 120;

/**
 * Seconds to wait from a Retry-After value: whole seconds, or an HTTP date
 * still in the future. Undefined when invalid, past, or above `max` (too far off
 * to quote in a message).
 */
export function parseRetryAfter(
  value: unknown,
  now: number = Date.now(),
  max: number = MAX_RETRY_HINT_SECONDS,
): number | undefined {
  const text = typeof value === 'number' ? String(value) : typeof value === 'string' ? value.trim() : '';
  if (!text) return undefined;
  let seconds: number;
  if (/^\d+$/.test(text)) {
    seconds = Number(text);
  } else {
    const at = Date.parse(text);
    if (Number.isNaN(at)) return undefined;
    seconds = Math.ceil((at - now) / 1000);
  }
  return seconds > 0 && seconds <= max ? seconds : undefined;
}

function retryAfterSeconds(error: AxiosError): number | undefined {
  return parseRetryAfter(error.response?.headers?.['retry-after']);
}

export function busyMessage(retryAfter?: number): string {
  return retryAfter ? i18n.t('apiError.busyIn', { count: retryAfter }) : i18n.t('apiError.busy');
}

function isAxiosRequestCancelled(error: AxiosError): boolean {
  return error.code === 'ERR_CANCELED' || error.message === 'canceled';
}

export function processError(error: AxiosError<ApiErrorResponse>): ProcessedError {
  // Network error - no response received
  if (!error.response) {
    if (isAxiosRequestCancelled(error)) {
      return {
        type: ErrorType.REQUEST_CANCELLED,
        message: i18n.t('apiError.cancelled'),
        originalError: error,
      };
    }
    if (error.code === 'ECONNABORTED' || error.message?.includes('timeout')) {
      return {
        type: ErrorType.TIMEOUT_ERROR,
        message: i18n.t('apiError.timedOut'),
        originalError: error,
      };
    }

    return {
      type: ErrorType.NETWORK_ERROR,
      message: i18n.t('apiError.network'),
      originalError: error,
    };
  }

  const { status, data } = error.response;
  const code = extractApiErrorCode(data);
  const bodyDetails = extractApiErrorDetails(data);
  // The Node error middleware sends this beside the message; a nested
  // `error.requestId` is the same value one level down.
  const nestedRequestId =
    data?.error && typeof data.error === 'object'
      ? (data.error as { requestId?: string }).requestId
      : undefined;
  const requestId =
    typeof data?.requestId === 'string' ? data.requestId : nestedRequestId;
  // Only the server's own words, never axios's ("Request failed with status
  // code 500"): each case below supplies a sentence a person can act on.
  const message = extractApiErrorMessage(data) ?? '';

  // Map HTTP status codes to error types
  const processed = ((): ProcessedError => {
    switch (status) {
      case 401:
        return {
          type: ErrorType.AUTHENTICATION_ERROR,
          message: message || i18n.t('apiError.sessionExpired'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      case 403:
        return {
          type: ErrorType.AUTHORIZATION_ERROR,
          message: message || i18n.t('apiError.forbidden'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      case 404: {
        const bodyStatus = typeof data?.status === 'string' ? data.status : undefined;
        const baseDetails =
          bodyDetails && typeof bodyDetails === 'object' ? { ...bodyDetails } : {};
        return {
          type: ErrorType.NOT_FOUND,
          message: message || i18n.t('apiError.notFound'),
          statusCode: status,
          details:
            bodyStatus || data?.accessNotices
              ? {
                  ...baseDetails,
                  ...(bodyStatus ? { apiStatus: bodyStatus } : {}),
                  ...(data?.accessNotices ? { accessNotices: data.accessNotices } : {}),
                }
              : bodyDetails,
          originalError: error,
        };
      }

      case 400:
      case 413:
      case 422:
        return {
          type: ErrorType.VALIDATION_ERROR,
          message:
            message || (status === 413 ? i18n.t('apiError.uploadTooLarge') : i18n.t('apiError.invalidRequest')),
          statusCode: status,
          details: data?.errors ? { errors: data.errors } : bodyDetails,
          originalError: error,
        };

      case 409:
        return {
          type: ErrorType.CONFLICT,
          message: message || i18n.t('apiError.conflict'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      // Busy or slow, not broken: the server's own words when it sent any
      // (never axios's "Request failed with status code 503"), else a retry hint.
      case 429:
      case 503:
      case 504: {
        return {
          type: ErrorType.SERVER_ERROR,
          message: message || busyMessage(retryAfterSeconds(error)),
          statusCode: status,
          details: data?.accessNotices ? { ...bodyDetails, accessNotices: data.accessNotices } : bodyDetails,
          originalError: error,
        };
      }

      // Statuses with no case of their own, each read as the nearest kind the
      // toast has a title for.
      case 402: // Payment Required: a plan or billing limit someone has to lift.
        return {
          type: ErrorType.CONFLICT,
          message: message || i18n.t('apiError.paymentRequired'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      case 410: // Gone: the thing existed and was removed for good.
        return {
          type: ErrorType.NOT_FOUND,
          message: message || i18n.t('apiError.gone'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      case 412: // Precondition Failed: it changed since the caller last read it.
        return {
          type: ErrorType.CONFLICT,
          message: message || i18n.t('apiError.preconditionFailed'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      case 415: // Unsupported Media Type: the file or content type is refused.
        return {
          type: ErrorType.VALIDATION_ERROR,
          message: message || i18n.t('apiError.unsupportedMediaType'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      case 501: // Not Implemented: the server cannot do this at all.
        return {
          type: ErrorType.SERVER_ERROR,
          message: message || i18n.t('apiError.notImplemented'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      case 500:
      case 502:
        return {
          type: ErrorType.SERVER_ERROR,
          message: message || i18n.t('apiError.serverError'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };

      default:
        return {
          type: ErrorType.UNKNOWN_ERROR,
          message: message || i18n.t('apiError.unexpected'),
          statusCode: status,
          details: bodyDetails,
          originalError: error,
        };
    }

  })();

  // The reference rides beside the message, never inside it: a client that
  // filters technical-looking text would otherwise drop the whole sentence.
  const reasonCode = nestedError(data)?.reasonCode;
  const key = typeof reasonCode === 'string' ? translatedReasons.get(reasonCode) : undefined;
  const said = key ? { ...processed, message: i18n.t(key) } : processed;
  const withCode = code ? { ...said, code } : said;
  const withReason = typeof reasonCode === 'string' && reasonCode ? { ...withCode, reasonCode } : withCode;
  const withRequestId = requestId ? { ...withReason, requestId } : withReason;
  const fieldErrors = extractApiFieldErrors(data);
  return fieldErrors ? { ...withRequestId, fieldErrors } : withRequestId;
}

/**
 * Text that describes our machinery rather than the reader's problem: Python
 * reprs, tracebacks, stack frames, SQL, JSON, axios's own wording, internal
 * service names. A message matching any of these is dropped in favour of the
 * caller's fallback. Ids are not here: `withoutIds` takes them out of an
 * otherwise readable sentence first.
 */
// Every vendor credential shape the gateways refuse and the approval card masks
// (contracts/harness/vectors/token-patterns.json): OpenAI, Anthropic, Slack,
// GitHub, GitLab, AWS, Google, PipesHub PATs, JWTs, private keys.
const VENDOR_CREDENTIAL: readonly RegExp[] = VENDOR_PATTERN_SOURCES.map(({ source }) => new RegExp(source));

export const INTERNAL_URL =
  /\bhttps?:\/\/(?:\[[0-9a-f:.]+\]|(?:(?:\d{1,3}\.){3}\d{1,3}|[a-z0-9-]+|[a-z0-9.-]+\.(?:svc|internal|local))(?![a-z0-9-]|\.[a-z0-9]))/i;

const TECHNICAL_MESSAGE_PATTERNS: RegExp[] = [
  // The HTTP client's own wording. Only this exact shape: "The status code
  // field is required." is a sentence a person can act on.
  /request failed with status code/i,
  /traceback/i,
  /\[object object\]/i,
  // A class name in front of its message ("TypeError: ...", "Error: ...",
  // "pydantic.ValidationError: ...", "HTTPException(...)"). A sentence that
  // starts with the word ("Error setting smtp config") is written for a reader.
  /^(?:[A-Za-z_]\w*\.)*[A-Za-z_]*(?:Error|Exception)\s*[:(]/,
  /\b(KeyError|TypeError|ValueError|AttributeError|NoneType|undefined is not)\b/,
  // A sentence that opens with the word "Exception" is a log line, not a reply.
  /^[A-Za-z_]*Exception\b/,
  // The ArangoDB driver's own error: "[HTTP 404][ERR 1202] document not found".
  /\[ERR \d+\]/,
  // Stack frames: Python's `File "x.py", line 3` and JavaScript's `at fn (x.js:1:2)`.
  /File "[^"]*", line \d+/,
  /^\s*at\s.*:\d+:\d+\)?\s*$/m,
  // SQL and the database driver's own complaints.
  /\b(?:SELECT\b[\s\S]*\bFROM|INSERT INTO|UPDATE\b[\s\S]*\bSET|DELETE FROM)\b/,
  /\b(?:violates (?:unique|foreign key|not-null|check) constraint|duplicate key value|syntax error at or near|psycopg|sqlalchemy)\b/i,
  // A JSON object or a list of objects stringified into the message. A list of
  // plain strings (`Allowed types: ["pdf", "docx"]`) is written for a reader.
  // Python's repr of a dict (`{'error': {...}}`) is the same thing.
  /\{\s*["']|\[\s*\{/,
  /\b(kafka|redis|mongodb|qdrant|arangodb|neo4j|etcd)\b/i,
  // Every message our Node API writes with one of these names is a 5xx about
  // its own plumbing ("Failed to get response from AI service"), where the
  // generic server sentence says more; its readable 4xx refusals never name them.
  /\b(connector service|indexing service|query service|ai service|backend service)\b/i,
  /ECONNREFUSED|ECONNRESET|ENOTFOUND|socket hang up/i,
  // Node's system error codes, with or without "connect " in front.
  /\b(?:ENOENT|ETIMEDOUT|EACCES|EPERM|EPIPE|EEXIST|EISDIR|ENOTDIR|EMFILE|EADDRINUSE|EHOSTUNREACH|ENETUNREACH|EAI_AGAIN)\b/,
  // JavaScript runtime failures.
  /Cannot read propert(?:y|ies)\b.*\bof (?:undefined|null)\b/i,
  /\bis not a function\b/,
  /Unexpected (?:token\b.*\bin JSON|end of JSON input)/i,
  // A path on the server: "/app/dist/x.js", "/usr/local/bin/x", "C:\\Program Files\\x".
  /(?:^|[\s'"(=:])\/(?:app|usr|var|home|opt|tmp|etc|srv|root|proc|mnt|data|node_modules|dist|src)\/\S/,
  /\b[A-Za-z]:\\[^\s\\]/,
  // A host and port: "10.0.0.5:8091", "localhost:8000".
  /\b(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}\b|\blocalhost:\d{2,5}\b/i,
  // A URL to an internal host: an IP, a single-label name ("http://connector-service:8088",
  // localhost) or a cluster or private suffix (.svc, .internal, .local). A public URL in a
  // sentence (a docs link) stays. Covers every URL `isReadableServerText` (stream-errors) drops.
  INTERNAL_URL,
  // A credential echoed back. The server should never send one; if it does, the
  // whole sentence goes: a PipesHub token, a JWT, an Authorization value, or a
  // long hex or base64 secret (mixed case and digits, so long words still show).
  /\bph(?:pat|svc)_[A-Za-z0-9_-]{8,}/,
  /\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}/,
  /\bBearer\s+[A-Za-z0-9._~+/=-]{12,}/i,
  /\b[0-9a-f]{32,}\b/i,
  /(?<![\w+/=-])(?=[\w+/=-]*\d)(?=[\w+/=-]*[a-z])(?=[\w+/=-]*[A-Z])[\w+/=-]{32,}/,
  ...VENDOR_CREDENTIAL,
];

// A provider key shown masked ("sk-proj-****abcd", "sk-****6789"), with the colon
// and quotes that set it off. Not a credential: `withoutMaskedKeys` takes it out
// and the sentence around it still shows.
const MASKED_KEY = /(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]*\*{2,}[A-Za-z0-9_*-]*/;
const MASKED_KEY_IN_TEXT = new RegExp(`(?:\\s*:)?\\s*([\`'"]?)${MASKED_KEY.source}\\1`, 'g');
// OpenAI echoes what it was given after "Incorrect API key provided:", masked
// when it is long and as typed when it is short: the value goes whatever its shape,
// through its end (the last punctuation or closing quote before a space or the end
// of the text), so a quote or dot inside a typed value does not leave its tail.
const ECHOED_KEY = /(\bIncorrect API key provided)\s*:\s*[`'"]?\S*?[`'"]?(?=[.,;!?`'")]*(?:\s|$))/gi;

/**
 * The sentence without the key fragment a provider echoed: "Incorrect API key
 * provided: sk-proj-****abcd. You can find your API key at ..." reads "Incorrect
 * API key provided. You can find your API key at ...". The fragment tells the
 * reader nothing and is still part of a secret; the refusal around it is what
 * they need to act on.
 */
function withoutMaskedKeys(message: string): string {
  const masked = message.replace(ECHOED_KEY, '$1').replace(MASKED_KEY_IN_TEXT, '');
  if (masked === message) return message;
  const text = masked
    .replace(/\s{2,}/g, ' ')
    .replace(/\s+([.,;:!?])/g, '$1')
    .trim();
  // One word left ("Invalid") is not a sentence; the caller's fallback says more.
  return text.split(/\s+/).length > 1 ? text : '';
}

function looksTechnical(message: string): boolean {
  return TECHNICAL_MESSAGE_PATTERNS.some((pattern) => pattern.test(message));
}

// A UUID or a Mongo ObjectId, with the quotes or brackets around it, an
// "id"/"with id" label in front of it, and the word it may be the object of
// ("to", "with", "and", ...), captured so the caller can tell whether the
// sentence still reads without it.
const ID_IN_TEXT =
  /(\s+(?:to|for|of|in|on|from|with|by|at|the|a|an|and|or)\b)?\s*[([]?(\b(?:with\s+)?id\b\s*[:=#]?\s*)?[`'"]?\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{24})\b[`'")\]]?/gi;

// Next to an id, these make it part of a path, a key or a file name
// ("/records/<id>/stream", "recordId=<id>", "<id>.json"), not a word of the sentence.
const GLUED_BEFORE = /[\w/\\=&?#@%+.-]/;
const GLUED_AFTER = /^(?:[\w/\\=&?#@%+-]|\.\w)/;

/**
 * The sentence without the ids in it: "Agent 3f2a…-… not found" reads
 * "Agent not found". An id means nothing to the reader, but the words around
 * it often do, so only the id goes. Empty when what is left would not read as
 * a sentence: an id inside a path or key, an id that was the object of a word
 * in the middle of a clause ("Moved to <id> yesterday"), or a single word.
 */
export function withoutIds(message: string): string {
  let unreadable = false;
  const masked = message.replace(
    ID_IN_TEXT,
    (match: string, word: string | undefined, label: string | undefined, offset: number, whole: string) => {
      const spaced = /^\s/.test(match);
      const before = offset > 0 && !spaced ? whole[offset - 1] : '';
      const rest = whole.slice(offset + match.length);
      if ((before && GLUED_BEFORE.test(before)) || GLUED_AFTER.test(rest)) unreadable = true;
      // A key and its value with spaces around the sign ("recordId = <id>").
      if (spaced && offset > 0 && whole[offset - 1] === '=') unreadable = true;
      // The id opened its sentence as the subject ("<id> was deleted"): the rest has nothing to be about.
      if (/(?:^|[.!?])\s*$/.test(whole.slice(0, offset)) && /^\s*[a-z]/.test(rest)) unreadable = true;
      // "with id <id>" is a label, not a word the id is the object of.
      const governed = word && !(label && /^\s*with$/i.test(word));
      // At the end of its clause the word goes with the id ("No access to <id>." -> "No access.");
      // in the middle of one, nothing is left for it to govern.
      if (governed && !/^\s*(?:[.,;:!?)]|$)/.test(rest)) unreadable = true;
      return '';
    },
  );
  if (masked === message) return message;
  if (unreadable) return '';
  const text = masked
    .replace(/\s{2,}/g, ' ')
    .replace(/\s+([.,;:!?])/g, '$1')
    // A colon or comma the id followed, now in front of a sentence end or the end.
    .replace(/[:,;]+(?=[.!?]?(?:\s|$))/g, '')
    .trim();
  return text.split(/\s+/).length > 1 ? text : '';
}

/**
 * The message to show a person for a failed request: the server's own words
 * when they were written for a reader, otherwise the caller's fallback. Never
 * axios's "Request failed with status code 500".
 */
function messageOf(error: unknown): string {
  // Axios first: an AxiosError is also an Error, so reading `.message` here
  // would give "Request failed with status code 403" and throw away the
  // server's own words in `response.data`.
  if (isAxiosError(error)) return processError(error).message;
  if (isProcessedError(error)) return error.message;
  const loose = (error as { message?: unknown })?.message;
  return typeof loose === 'string' ? loose : '';
}

/**
 * A request the app itself stopped (a newer one superseded it, the page closed,
 * the account changed): nothing the reader did, so never its own sentence.
 */
function wasCancelled(error: unknown): boolean {
  if (isAxiosError(error)) return processError(error).type === ErrorType.REQUEST_CANCELLED;
  if (isProcessedError(error)) return error.type === ErrorType.REQUEST_CANCELLED;
  const name = (error as { name?: unknown } | null)?.name;
  return name === 'AbortError' || name === 'CanceledError';
}

/**
 * Reason codes whose sentence the server writes for the reader, each with the one status it comes on. It can hold names
 * people chose ("Redis Fans"), which the filter below would take for machinery.
 */
const READER_REASON_CODES: ReadonlyMap<string, number> = new Map([
  ['sign_in_needs_mail', 400],
  ['sign_in_check_failed', 503],
]);

function isReaderRefusal(error: unknown): boolean {
  // Without a code, "no status listed" would equal "no status" and let any text through.
  if (!isProcessedError(error) || !error.reasonCode) return false;
  const status = READER_REASON_CODES.get(error.reasonCode);
  return status !== undefined && status === error.statusCode;
}

export function getUserFacingErrorMessage(error: unknown, fallback: string): string {
  // A caught value can be anything, including `{ message: null }`; this is the
  // worst place to throw, so nothing here assumes a string.
  // "Request was cancelled." is the client's bookkeeping, not news for the reader.
  if (wasCancelled(error)) return fallback;
  const raw = messageOf(error).trim();
  // The whole text first: masking an id can break the shape that marks it as
  // technical (`{"<id>":"..."}` would read `{:"..."}`).
  if (isReaderRefusal(error)) return withoutIds(withoutMaskedKeys(raw));
  if (looksTechnical(raw)) return fallback;
  const text = withoutIds(withoutMaskedKeys(raw));
  if (!text || looksTechnical(text) || MASKED_KEY.test(text)) return fallback;
  return text;
}

/**
 * `suppressErrorToast` for a form that marks the offending field itself: an
 * error the server pinned to a field skips the toast, any other failure keeps
 * the one global toast.
 */
export function hasFieldErrors(error: ProcessedError): boolean {
  return !!error.fieldErrors && Object.keys(error.fieldErrors).length > 0;
}

/** The field errors of a caught value; empty when it is not a field-pinned failure. */
export function fieldErrorsOf(error: unknown): Record<string, string> {
  return isProcessedError(error) ? (error.fieldErrors ?? {}) : {};
}

// Type guard to check if an error is a ProcessedError
export function isProcessedError(error: unknown): error is ProcessedError {
  return (
    typeof error === 'object' &&
    error !== null &&
    'type' in error &&
    // A string, not merely present: the type promises one, and callers read it
    // without checking.
    typeof (error as { message?: unknown }).message === 'string' &&
    Object.values(ErrorType).includes((error as ProcessedError).type)
  );
}

/** The thing asked for no longer exists or is no longer the caller's to see (403 or 404). */
export function isGoneError(error: unknown): boolean {
  return isProcessedError(error) && (error.statusCode === 403 || error.statusCode === 404);
}

/**
 * The same request may succeed shortly: no answer came, the server was busy or failed, or its answer could not be read.
 * An answer that refuses (a 4xx) stays a refusal, and a request the app cancelled is not asked again.
 */
export function isTransientError(error: unknown): boolean {
  if (isRequestCancelledError(error)) return false;
  if (error instanceof Error && (error.name === 'AbortError' || error.name === 'CanceledError')) return false;
  if (!isProcessedError(error) || error.statusCode === undefined) return true;
  return error.statusCode >= 500 || error.statusCode === 408 || error.statusCode === 429;
}

/**
 * Which failures of a chat's detail the caller shows by itself, as `suppressErrorToast` takes it: a chat that is gone
 * (`quietWhenGone`), and a failure after which it tries again (`quietWhenTransient`).
 */
export function detailToast({ quietWhenGone, quietWhenTransient }: { quietWhenGone?: boolean; quietWhenTransient?: boolean } = {}): {
  suppressErrorToast?: (error: unknown) => boolean;
} {
  if (!quietWhenTransient) return quietWhenGone ? { suppressErrorToast: isGoneError } : {};
  return { suppressErrorToast: (error) => isTransientError(error) || (quietWhenGone === true && isGoneError(error)) };
}

/** Retrieval `Status.ACCESSIBLE_RECORDS_NOT_FOUND` — search ran but no docs in scope. */
export const SEARCH_ACCESSIBLE_RECORDS_NOT_FOUND_STATUS = 'accessible_records_not_found';

/** Fallback if response body omits `status` (message copy may change). */
export const SEARCH_NO_ACCESSIBLE_DOCUMENTS_FRAGMENT = 'No accessible documents found';

export function isRequestCancelledError(error: unknown): boolean {
  return isProcessedError(error) && error.type === ErrorType.REQUEST_CANCELLED;
}

/** Empty search results (not a failure): API reports no docs for current scope. */
export function isSearchNoAccessibleDocumentsNotFound(error: unknown): boolean {
  if (!isProcessedError(error) || error.type !== ErrorType.NOT_FOUND) return false;
  const apiStatus = error.details?.apiStatus;
  if (apiStatus === SEARCH_ACCESSIBLE_RECORDS_NOT_FOUND_STATUS) return true;
  // The server says why nothing was found as notice codes, with no status of its own.
  if (Array.isArray(error.details?.accessNotices)) return true;
  return (error.message || '').includes(SEARCH_NO_ACCESSIBLE_DOCUMENTS_FRAGMENT);
}

