import { createHash, createSecretKey, KeyObject } from 'node:crypto';
import { Request, Response, RequestHandler } from 'express';
import rateLimit, { Options, ipKeyGenerator } from 'express-rate-limit';
import jwt from 'jsonwebtoken';
import { TokenScopes } from '../enums/token-scopes.enum';
import {
  algorithmsFor,
  toVerificationKey,
} from '../services/authtoken.service';
import { stripTokenDisplayPrefix } from '../../modules/oauth_provider/constants/constants';
import { Logger } from '../services/logger.service';
import { TooManyRequestsError } from '../errors/http.errors';
import { isMcpRelay } from './mcp-relay';
import { pathForLog } from './access-log.middleware';
import { isInternalRoutePath } from './internal-route-guard.middleware';
import {
  LOCAL_UPLOAD_PATH,
  readUploadLink,
  UPLOAD_TOKEN_HEADER,
  uploadLinkKey,
} from '../../modules/storage/services/ingest-uploads.service';
import { AuthenticatedUserRequest, AuthenticatedServiceRequest } from './types';
import { SharedRateLimitStore } from './shared-rate-limit-store';

/**
 * Never read X-Forwarded-For / X-Real-IP directly: the client controls them.
 * req.ip honours the app's `trust proxy` setting (TRUST_PROXY).
 */
function getClientIp(req: Request): string {
  return req.ip ?? req.socket.remoteAddress ?? 'unknown';
}

function getClientIpKey(req: Request): string {
  // Anonymous requests are counted by IP. An IPv4 address is one per client
  // and is used as-is. An IPv6 client gets a whole block of addresses, so
  // those are folded into one key; switching address would reset the limit.
  return ipKeyGenerator(getClientIp(req));
}

export const CALLER_ROLE_LOOKUP_PATH = '/api/v1/users/me/role';
export const MCP_PATH = '/mcp';
export const SERVICE_AUTHORIZATION_HEADER = 'x-service-authorization';

/**
 * A Python service asking about one of its callers, proven by a service token
 * signed with the scoped secret and scoped to exactly this lookup. Every
 * user's lookup leaves from the same few service addresses, so counting them
 * per address would throttle every user at once. The route still checks the
 * user's own token; only the counting is skipped.
 */
function isVerifiedCallerRoleLookup(
  req: Request,
  key: KeyObject | null,
): boolean {
  if (!key || req.method !== 'GET' || req.path !== CALLER_ROLE_LOOKUP_PATH) {
    return false;
  }
  const header = req.headers[SERVICE_AUTHORIZATION_HEADER];
  if (typeof header !== 'string' || !header.startsWith('Bearer ')) {
    return false;
  }
  try {
    const claims = jwt.verify(header.slice('Bearer '.length), key, {
      algorithms: ['HS256'],
    });
    const scopes: unknown =
      typeof claims === 'object'
        ? (claims as { scopes?: unknown }).scopes
        : undefined;
    return Array.isArray(scopes) && scopes.includes(TokenScopes.CALLER_ROLE);
  } catch {
    return false;
  }
}

/**
 * SEC-C-16: a service-to-service call to an internal route, proven by a scoped token that verifies here. The
 * route's own `scopedTokenValidator` runs after this limiter, so the token is verified now rather than trusted
 * from the path: a public route whose id segment an attacker names `internal` is still counted.
 */
function isVerifiedServiceCall(
  req: Request,
  key: KeyObject | null,
  algorithms: jwt.Algorithm[],
): boolean {
  if (!key || !isInternalRoutePath(req.path)) return false;
  const header = req.headers.authorization;
  if (typeof header !== 'string' || !header.startsWith('Bearer ')) return false;
  try {
    const claims = jwt.verify(
      stripTokenDisplayPrefix(header.slice('Bearer '.length).trim()),
      key,
      { algorithms },
    );
    const scopes: unknown =
      typeof claims === 'object'
        ? (claims as { scopes?: unknown }).scopes
        : undefined;
    return Array.isArray(scopes) && scopes.length > 0;
  } catch {
    return false;
  }
}

/**
 * The upload a send to a local upload link is for, when its token verifies here. Such a send is counted for its upload:
 * a client uploading many files sends one or two for each, and must not use up its address's allowance with them.
 */
function verifiedUpload(req: Request, key: Buffer | null): string | undefined {
  if (!key || req.method !== 'PUT' || req.path !== LOCAL_UPLOAD_PATH) {
    return undefined;
  }
  const token = req.headers[UPLOAD_TOKEN_HEADER];
  const link = typeof token === 'string' ? readUploadLink(key, token) : null;
  return link === null
    ? undefined
    : `upload:${link.orgId}/${link.connectorId}/${link.uploadId}`;
}

let callerKeys: { key: KeyObject; algorithms: jwt.Algorithm[] }[] = [];

/** Set once at boot: the keys session tokens and access tokens are signed with (a shared secret or a public key). */
export function useCallerKeys(keys: readonly (string | undefined)[]): void {
  callerKeys = [...new Set(keys)]
    .filter((raw): raw is string => !!raw)
    .map((raw) => {
      const key = toVerificationKey(raw);
      return { key, algorithms: algorithmsFor(key) };
    });
}

/**
 * The account a genuine bearer token names, for counting before any route has signed the caller in. Only the
 * signature and the expiry are checked (no store is read), and a token that does not verify names nobody: counted by
 * what it claims, a caller could take a fresh allowance on every request.
 */
function verifiedCaller(req: Request): string | undefined {
  const header = req.headers.authorization;
  if (typeof header !== 'string' || !header.startsWith('Bearer ')) {
    return undefined;
  }
  const token = stripTokenDisplayPrefix(header.slice('Bearer '.length).trim());
  for (const { key, algorithms } of callerKeys) {
    try {
      const claims = jwt.verify(token, key, { algorithms });
      const userId: unknown =
        typeof claims === 'object'
          ? (claims as { userId?: unknown }).userId
          : undefined;
      return typeof userId === 'string' && userId !== '' ? userId : undefined;
    } catch {
      // Not signed with this key, or no longer valid.
    }
  }
  return undefined;
}

// What Node answers outside /api: the OpenAI-style /v1, MCP and the discovery documents. Every other GET is a page of
// the web app or one of its files.
const SERVED_OUTSIDE_PAGES =
  /^\/(?:api|v1|mcp|\.well-known|auth\.md)(?:\/|$)|^\/mcp-servers\/oauth\/client-metadata\.json$/i;

/** A page of the web app or one of its files: refused by the limiter, a reload would show the refusal's JSON as the page. */
export const isWebAppFile = (req: Request): boolean =>
  (req.method === 'GET' || req.method === 'HEAD') &&
  !SERVED_OUTSIDE_PAGES.test(req.path);

function globalRateLimitKey(req: Request): string {
  const authenticatedUserReq = req as AuthenticatedUserRequest;
  const authenticatedServiceReq = req as AuthenticatedServiceRequest;
  if (authenticatedUserReq.user?.userId) {
    return `user:${authenticatedUserReq.user.userId}`;
  }
  if (authenticatedServiceReq.tokenPayload?.orgId) {
    return `org:${authenticatedServiceReq.tokenPayload.orgId}`;
  }
  const caller = verifiedCaller(req);
  return caller === undefined ? `ip:${getClientIpKey(req)}` : `user:${caller}`;
}

// Single global rate limiter
export function createGlobalRateLimiter(
  logger: Logger,
  maxRequestsPerMinute: number,
  scopedJwtSecret?: string,
): RequestHandler {
  // Built once: given a raw string, jsonwebtoken re-parses the key on every call.
  const serviceKey =
    scopedJwtSecret !== undefined && scopedJwtSecret !== ''
      ? createSecretKey(Buffer.from(scopedJwtSecret))
      : null;
  const scopedKey =
    scopedJwtSecret !== undefined && scopedJwtSecret !== ''
      ? toVerificationKey(scopedJwtSecret)
      : null;
  const scopedAlgorithms = scopedKey ? algorithmsFor(scopedKey) : [];
  const uploadKey =
    scopedJwtSecret !== undefined && scopedJwtSecret !== ''
      ? uploadLinkKey(scopedJwtSecret)
      : null;
  const config: Partial<Options> = {
    windowMs: 60 * 1000,
    max: maxRequestsPerMinute,
    standardHeaders: true,
    legacyHeaders: false,

    keyGenerator: (req: Request): string =>
      verifiedUpload(req, uploadKey) ?? globalRateLimitKey(req),

    skip: (req: Request): boolean => {
      if (isWebAppFile(req)) {
        return true;
      }
      if (isVerifiedCallerRoleLookup(req, serviceKey)) {
        return true;
      }
      // /mcp counts its callers by account once they are authenticated
      // (modules/mcp/routes); counted here, every caller behind one address,
      // such as a hosted AI client's, would share one bucket.
      if (req.path === MCP_PATH || req.path === `${MCP_PATH}/`) {
        return true;
      }
      // An API call made for an /mcp tool call: that call was counted already.
      if (isMcpRelay(req, serviceKey)) {
        return true;
      }
      // Internal routes (/…/internal/…) are service-to-service calls whose
      // scopedTokenValidator runs after this limiter, so the token is checked
      // here; the path alone is the caller's to choose (SEC-C-16).
      if (isVerifiedServiceCall(req, scopedKey, scopedAlgorithms)) {
        return true;
      }
      const authenticatedServiceReq = req as AuthenticatedServiceRequest;
      if (authenticatedServiceReq.tokenPayload) {
        logger.debug('Skipping rate limit for service request', {
          orgId: authenticatedServiceReq.tokenPayload.orgId,
          userId: authenticatedServiceReq.tokenPayload.userId,
        });
        return true;
      }
      return false;
    },

    handler: (req: Request, res: Response): void => {
      const retryAfter = res.getHeader('Retry-After');
      const rateLimitKey =
        verifiedUpload(req, uploadKey) ?? globalRateLimitKey(req);

      logger.warn('Rate limit exceeded', {
        key: rateLimitKey,
        path: pathForLog(req),
        method: req.method,
        ip: getClientIp(req),
        retryAfter,
      });

      const error = new TooManyRequestsError(
        'Too many requests. Please try again later.',
      );
      res.status(429).json({
        error: {
          code: error.code,
          message: error.message,
          retryAfter: retryAfter ? parseInt(retryAfter as string, 10) : null,
        },
      });
    },
  };

  return rateLimit(config);
}

export function slackEventsRateLimitPerMinute(): number {
  const parsed = Number(process.env.SLACK_EVENTS_RATE_LIMIT_PER_MINUTE);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 300;
}

export interface KeyedRateLimiterOptions {
  prefix: string;
  // Per counting window: one minute unless `windowMs` says otherwise.
  maxRequestsPerMinute: number;
  windowMs?: number;
  message: string;
  countOnlyFailures?: boolean;
  // With `countOnlyFailures`: which responses count (default: any status of 400 or more).
  isFailure?: (req: Request, res: Response) => boolean;
  // For a limiter mounted before authentication: a token that verifies is counted for its owner, so bad tokens from an
  // address never lock out the people who share it.
  countVerifiedCaller?: boolean;
  // Narrows an anonymous caller's per-IP bucket, e.g. to the account it names.
  anonymousSubKey?: (req: Request) => string | undefined;
  // Writes the 429 body, for surfaces whose clients expect another shape than the REST error; returning `false` sends the REST body.
  respond?: (
    res: Response,
    message: string,
    retryAfter: number | null,
  ) => unknown;
  /** Error code sent on a 429, with `retryAfter` under `details`. Without it the historical body is kept. */
  code?: string;
  /** Count in the shared cache so the limit holds across replicas; falls back to in-process on error. */
  shared?: boolean;
}

/**
 * Per-user (fallback: per-IP) limiter. The store is in-process unless `shared`
 * is set — N replicas then admit N×max/min. `prefix` is the bucket identity, so
 * two limiters that must not share a count need different prefixes.
 */
export function createKeyedRateLimiter(
  logger: Logger,
  options: KeyedRateLimiterOptions,
): RequestHandler {
  const {
    prefix,
    maxRequestsPerMinute,
    windowMs = 60 * 1000,
    message,
    countOnlyFailures = false,
    isFailure,
    countVerifiedCaller = false,
    anonymousSubKey,
    respond,
    code,
    shared,
  } = options;

  const keyFor = (req: Request): string => {
    const authenticatedUserReq = req as AuthenticatedUserRequest;
    if (authenticatedUserReq.user?.userId) {
      return `${prefix}:user:${authenticatedUserReq.user.userId}`;
    }
    const caller = countVerifiedCaller ? verifiedCaller(req) : undefined;
    if (caller !== undefined) {
      return `${prefix}:user:${caller}`;
    }
    const ipKey = `${prefix}:ip:${getClientIpKey(req)}`;
    const subKey = anonymousSubKey?.(req);
    return subKey === undefined ? ipKey : `${ipKey}:${subKey}`;
  };

  const config: Partial<Options> = {
    windowMs,
    max: maxRequestsPerMinute,
    standardHeaders: true,
    legacyHeaders: false,
    skipSuccessfulRequests: countOnlyFailures,
    ...(isFailure
      ? {
          requestWasSuccessful: (req: Request, res: Response) =>
            !isFailure(req, res),
        }
      : {}),
    keyGenerator: keyFor,
    ...(shared ? { store: new SharedRateLimitStore(prefix, logger) } : {}),
    handler: (req: Request, res: Response): void => {
      const retryAfter = res.getHeader('Retry-After');
      logger.warn('Rate limit exceeded', {
        key: keyFor(req),
        path: pathForLog(req),
        method: req.method,
        ip: getClientIp(req),
        retryAfter,
      });
      const retrySeconds =
        retryAfter === undefined ? null : parseInt(String(retryAfter), 10);
      if (respond && respond(res, message, retrySeconds) !== false) return;
      const error = new TooManyRequestsError(message);
      res.status(429).json({
        error:
          code === undefined
            ? {
                code: error.code,
                message: error.message,
                retryAfter: retrySeconds,
              }
            : {
                code,
                message: error.message,
                details: { retryAfter: retrySeconds },
              },
      });
    },
  };

  return rateLimit(config);
}

/**
 * Rate limiter for OAuth client management endpoints
 * Stricter limits: 10 requests per minute per user/IP
 * Used for creating, updating, and deleting OAuth applications
 */
export function createOAuthClientRateLimiter(
  logger: Logger,
  maxRequestsPerMinute: number,
  respond?: KeyedRateLimiterOptions['respond'],
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'oauth-client',
    maxRequestsPerMinute,
    message: 'Too many OAuth client requests. Please try again later.',
    shared: true,
    respond,
  });
}

/**
 * Stricter limiter for skill package-import endpoints (npm/URL fetch + upload).
 * Default 10 req/min per user; the upload route must mount this BEFORE multer
 * so a throttled client never has a 25 MB archive buffered.
 */
export function createSkillsImportRateLimiter(
  logger: Logger,
  maxRequestsPerMinute = 10,
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'skills-import',
    maxRequestsPerMinute,
    message: 'Too many skill import requests. Please try again later.',
    shared: true,
  });
}

/**
 * Files added to a skill one at a time. Its own bucket: adding the files of a
 * skill is a burst of uploads, and must not use up the import allowance.
 */
export function createSkillFileUploadRateLimiter(
  logger: Logger,
  maxRequestsPerMinute = 60,
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'skills-file-upload',
    maxRequestsPerMinute,
    message: 'Too many skill file uploads. Please try again later.',
  });
}

/**
 * Skills created with their files in one request (`POST /skills/with-files`).
 * Its own bucket: one create carries up to 500 files, so it must not use up
 * the per-file upload allowance, nor the other way round.
 */
export function createSkillCreateWithFilesRateLimiter(
  logger: Logger,
  maxRequestsPerMinute = 10,
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'skills-create-files',
    maxRequestsPerMinute,
    message: 'Too many skills created with files. Please try again later.',
  });
}

// Per-IP auth buckets admit this many times the per-account auth limit, so
// several people signing in from one office or VPN address are not throttled.
const AUTH_PER_IP_MULTIPLIER = 6;

/**
 * The account a sign-in request targets. After /initAuth the session's email
 * is authoritative (the controller ignores body.email then), so it wins; a
 * client could otherwise rotate body.email to get a fresh bucket. Hashed so
 * addresses stay out of the 429 log line and an oversized value cannot bloat
 * the store.
 */
function signInAccountKey(req: Request): string | undefined {
  const sessionEmail = (req as { sessionInfo?: { email?: unknown } })
    .sessionInfo?.email;
  const body = req.body as { email?: unknown; username?: unknown } | undefined;
  const account = [sessionEmail, body?.email, body?.username].find(
    (value): value is string =>
      typeof value === 'string' && value.trim() !== '',
  );
  if (account === undefined) {
    return undefined;
  }
  const digest = createHash('sha256')
    .update(account.trim().toLowerCase())
    .digest('base64url');
  return `acct:${digest.slice(0, 22)}`;
}

/**
 * Login/OTP/password endpoints. The global limiter is sized for general API
 * traffic and is too loose to stop password guessing or OTP/email bombing.
 * Counted per signed-in user, else per client IP and the account the request
 * names, so people sharing one address do not use up each other's attempts.
 * Pair it with createAuthIpRateLimiter on anonymous routes: on its own it
 * would let one address try every account. Mount it after any middleware
 * that sets req.user or req.sessionInfo, or it falls back to the shared
 * per-IP key. Every replica counts in the shared cache (`SharedRateLimitStore`),
 * so N pods admit maxRequestsPerMinute, not N times it; while the cache cannot
 * answer, each counts in-process.
 */
export function createAuthRateLimiter(
  logger: Logger,
  maxRequestsPerMinute = 10,
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'auth',
    maxRequestsPerMinute,
    message: 'Too many authentication requests. Please try again later.',
    anonymousSubKey: signInAccountKey,
    shared: true,
  });
}

/**
 * Per-IP backstop for the anonymous auth routes, at a multiple of the
 * per-account limit: it caps one address spraying passwords or OTP/reset
 * emails across many accounts.
 */
export function createAuthIpRateLimiter(
  logger: Logger,
  maxAuthRequestsPerMinute = 10,
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'auth-ip',
    maxRequestsPerMinute: maxAuthRequestsPerMinute * AUTH_PER_IP_MULTIPLIER,
    message: 'Too many authentication requests. Please try again later.',
    shared: true,
  });
}

/**
 * /initAuth only. The sign-in page calls it on every load, before anyone types
 * a password, and it checks no credential, so it gets its own per-IP bucket:
 * page loads must not use up the attempts createAuthRateLimiter allows. Still
 * limited because every call stores a sign-in session.
 */
export function createInitAuthRateLimiter(
  logger: Logger,
  maxAuthRequestsPerMinute = 10,
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'auth-init',
    maxRequestsPerMinute: maxAuthRequestsPerMinute * AUTH_PER_IP_MULTIPLIER,
    message: 'Too many sign-in requests. Please try again later.',
    shared: true,
  });
}

/**
 * Public /slack/events entry. Slack deliveries are anonymous, so this keys on
 * the client IP. Mount it on the Express gateway only: the bot process behind
 * it sees every org's traffic from the gateway's address, so a limiter there
 * would be one bucket shared by all orgs.
 *
 * Only responses of 400 or above count. Every org's real deliveries arrive from
 * Slack's few egress addresses, so counting them would let one busy workspace
 * throttle all the others, and a 429 makes Slack redeliver and add more load.
 * Bad signatures (the bot's 401) still fill the bucket. It counts in-process: a
 * shared fixed window cannot give back the hit of a delivery that succeeded.
 */
export function createSlackEventsRateLimiter(
  logger: Logger,
  maxRequestsPerMinute = slackEventsRateLimitPerMinute(),
): RequestHandler {
  return createKeyedRateLimiter(logger, {
    prefix: 'slack-events',
    maxRequestsPerMinute,
    message: 'Too many Slack event deliveries.',
    countOnlyFailures: true,
  });
}
