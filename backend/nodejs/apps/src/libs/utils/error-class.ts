/**
 * Why a request or call failed, as one of a fixed set of class names, and the
 * one level policy that goes with them.
 * Pure: no logging here.
 */
import { BaseError } from '../errors/base.error';
import { unansweredKind } from '../errors/backend-error';
import { UnauthorizedError, WrongCredentialError } from '../errors/http.errors';

export const ERROR_CLASSES = [
  'auth_expired',
  'forbidden',
  'not_found',
  'rate_limited',
  'timeout',
  'upstream_5xx',
  'bad_request',
  'conflict',
  'unavailable',
  'cancelled',
  'misconfigured',
  'internal',
] as const;
export type ErrorClass = (typeof ERROR_CLASSES)[number];

const MAX_CAUSE_DEPTH = 8;

/** A failure of our own code: decisive unless it wraps a cause (fetch's `TypeError: fetch failed`). */
const BUG_TYPES = [TypeError, ReferenceError, RangeError, SyntaxError];

/** Classes a 500 of ours may take from its cause: the upstream, not our code, failed. */
const UPSTREAM_CLASSES: ReadonlySet<ErrorClass> = new Set<ErrorClass>([
  'upstream_5xx',
  'unavailable',
  'timeout',
  'cancelled',
]);

const WARN_CLASSES: ReadonlySet<ErrorClass> = new Set<ErrorClass>([
  'auth_expired',
  'forbidden',
  'not_found',
  'rate_limited',
  'timeout',
  'upstream_5xx',
  'bad_request',
  'conflict',
  'unavailable',
]);

type Indexed = Record<string, unknown>;

function classifyStatus(status: number): ErrorClass {
  if (!Number.isInteger(status) || status < 400) return 'internal';
  switch (status) {
    case 401:
      return 'auth_expired';
    case 403:
      return 'forbidden';
    case 404:
    case 410:
      return 'not_found';
    case 408:
    case 504:
      return 'timeout';
    case 409:
      return 'conflict';
    case 429:
      return 'rate_limited';
    case 503:
      return 'unavailable';
    default:
      return status < 500 ? 'bad_request' : 'upstream_5xx';
  }
}

function statusOf(link: Indexed): number | undefined {
  if (link instanceof BaseError) return link.statusCode;
  const responseStatus = (link.response as Indexed | undefined)?.status;
  for (const value of [responseStatus, link.status, link.statusCode]) {
    if (typeof value === 'number' && Number.isInteger(value)) return value;
  }
  return undefined;
}

/** jsonwebtoken's names for a token that does not verify (wrong signature, not a token). Its TokenExpiredError is about age. */
const NEVER_VERIFIED = new Set([
  'JsonWebTokenError',
  'NotBeforeError',
  'SyntaxError',
]);

/** The class one link of a cause chain decides, or undefined to look at its cause. */
function linkClass(link: Indexed): ErrorClass | undefined {
  if (
    link.name === 'AbortError' ||
    link.name === 'CanceledError' ||
    link.code === 'ERR_CANCELED'
  ) {
    return 'cancelled';
  }
  const unanswered = unansweredKind(link);
  if (unanswered !== null) return unanswered;
  if (BUG_TYPES.some((type) => link instanceof type)) {
    return link.cause === undefined ? 'internal' : undefined;
  }
  if (
    link instanceof WrongCredentialError ||
    (link instanceof UnauthorizedError &&
      link.cause instanceof Error &&
      NEVER_VERIFIED.has(link.cause.name))
  ) {
    return 'bad_request';
  }
  const status = statusOf(link);
  // Our own 500 says nothing about why; its cause may.
  if (status === undefined || (link instanceof BaseError && status === 500)) {
    return undefined;
  }
  // handleBackendError's 502 for a refused credential Node minted (cause `{ status: 401 | 403 }`): our configuration.
  // A wrapped Error cause (another module's 502 around an axios error) is not that mark.
  if (link instanceof BaseError && status === 502) {
    const { cause } = link;
    const refused =
      typeof cause === 'object' && cause !== null && !(cause instanceof Error)
        ? (cause as Indexed).status
        : undefined;
    if (refused === 401 || refused === 403) return 'misconfigured';
  }
  // A 4xx of ours that carries an upstream's 5xx (cause `{ status: 502 }`): the upstream failed, not the request.
  if (link instanceof BaseError && status < 500) {
    const { cause } = link;
    const failed =
      typeof cause === 'object' && cause !== null && !(cause instanceof Error)
        ? (cause as Indexed).status
        : undefined;
    if (typeof failed === 'number' && failed >= 500) {
      return classifyStatus(failed);
    }
  }
  return classifyStatus(status);
}

function classifyChain(error: unknown): ErrorClass {
  const seen = new Set<unknown>();
  let link = error;
  for (let depth = 0; depth < MAX_CAUSE_DEPTH; depth += 1) {
    if (link === null || typeof link !== 'object' || seen.has(link)) break;
    seen.add(link);
    const decided = linkClass(link as Indexed);
    if (decided !== undefined) return decided;
    link = (link as Indexed).cause;
  }
  return 'internal';
}

/**
 * The class of a status (401 auth_expired (a WrongCredentialError, or a token
 * that does not verify: bad_request), 403 forbidden, 404/410 not_found,
 * 408/504 timeout, 409 conflict, 429 rate_limited, other 4xx bad_request, 503
 * unavailable, other 5xx upstream_5xx (our 502 for a refused credential Node
 * minted: misconfigured; our 4xx for an upstream's 5xx: that 5xx's class);
 * anything below 400 internal) or of an error, walking
 * its `cause` chain (outermost first, cycle-safe). Never throws.
 */
export function classifyError(errorOrStatus: unknown): ErrorClass {
  try {
    return typeof errorOrStatus === 'number'
      ? classifyStatus(errorOrStatus)
      : classifyChain(errorOrStatus);
  } catch {
    return 'internal';
  }
}

/**
 * The class of a request that failed with `error` and was answered
 * `answeredStatus`. It always agrees with that status: a 500 (or a failure
 * after a 2xx was sent) is ours (`internal`) unless our own code wrapped an
 * upstream failure on purpose (a BaseError with that cause). A driver or
 * library error nobody handled stays `internal`, even when a refused
 * connection sits in its chain (our own database down): it needs a human.
 * Any other status decides by itself, unless the error that set it is more
 * specific (a wrong credential answered 401 is bad_request).
 */
export function classifyRequestError(
  error: unknown,
  answeredStatus: number,
): ErrorClass {
  const fromError = classifyError(error);
  if (answeredStatus === 500 || answeredStatus < 400) {
    return error instanceof BaseError && UPSTREAM_CLASSES.has(fromError)
      ? fromError
      : 'internal';
  }
  if (fromError === 'cancelled') return 'cancelled';
  // The error that set the status can say more than the status (a wrong code is answered 401).
  return error instanceof BaseError && error.statusCode === answeredStatus
    ? fromError
    : classifyStatus(answeredStatus);
}

/** The level policy: our fault ERROR, cancelled INFO, every other class WARN; unknown ERROR. */
export function levelFor(errorClass: ErrorClass): 'error' | 'warn' | 'info' {
  if (errorClass === 'cancelled') return 'info';
  return WARN_CLASSES.has(errorClass) ? 'warn' : 'error';
}
