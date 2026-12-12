import { createHash, createSecretKey, KeyObject } from 'node:crypto';
import { Request, Response, RequestHandler } from 'express';
import rateLimit, {
  MemoryStore,
  Options,
  RateLimitInfo,
  ipKeyGenerator,
} from 'express-rate-limit';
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

/** A path one of whose segments is exactly `internal`: where the service-to-service routes are mounted. */
const hasInternalSegment = (path: string): boolean =>
  path.split('/').includes('internal');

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
  if (!key || !hasInternalSegment(req.path)) return false;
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

/** The web app's content-hashed build files and its fonts: only express.static serves these paths. */
const WEB_APP_ASSET = /^\/(?:_next\/static|fonts)\//;
/** Paths the API owns, as the SPA fallback reads them: never a page of the web app. */
const API_PATH = /^\/(?:api|\.well-known|mcp)(?:\/|$)/i;
/** Sign-in (SAML included), password and OAuth token routes: always counted per address, whatever token a request carries. */
const SIGN_IN_PATH =
  /^\/api\/v1\/(?:userAccount|auth|oauth2|orgAuthConfig|saml)(?:\/|$)/i;

/**
 * The user of a request whose bearer token is a session token this app signed and that has not expired. Not an OAuth
 * access token (`tokenType: 'oauth'`): with HS256 the OAuth provider signs those with the session secret too, and one
 * names a `userId`, but an OAuth client is counted per address, never in its user's session bucket.
 */
function signedInUserId(
  req: Request,
  key: KeyObject | null,
  algorithms: jwt.Algorithm[],
): string | undefined {
  const header = req.headers.authorization;
  if (!key || typeof header !== 'string' || !header.startsWith('Bearer ')) {
    return undefined;
  }
  try {
    const claims = jwt.verify(
      stripTokenDisplayPrefix(header.slice('Bearer '.length).trim()),
      key,
      { algorithms },
    );
    if (
      typeof claims !== 'object' ||
      (claims as { tokenType?: unknown }).tokenType === 'oauth'
    ) {
      return undefined;
    }
    const userId: unknown = (claims as { userId?: unknown }).userId;
    return typeof userId === 'string' && userId !== '' ? userId : undefined;
  } catch {
    return undefined;
  }
}

/** A page the browser asked for (a navigation, which always sends Accept), which gets a page back rather than JSON. */
const wantsPage = (req: Request): boolean =>
  (req.method === 'GET' || req.method === 'HEAD') &&
  typeof req.headers.accept === 'string' &&
  req.accepts(['json', 'html']) === 'html';

const busyPage = (seconds: number): string =>
  `<!doctype html><html lang="en"><head><meta charset="utf-8">` +
  `<meta name="viewport" content="width=device-width, initial-scale=1">` +
  `<meta http-equiv="refresh" content="${String(seconds)}"><title>Too many requests</title></head>` +
  `<body><h1>Too many requests</h1><p>Your network sent too many requests in the last minute. ` +
  `This page tries again in ${String(seconds)} seconds.</p></body></html>`;

export type GlobalRateLimiter = RequestHandler & {
  /**
   * Mounted ahead of the web app's files and page shells: gives back the count of a request that reached them, so
   * pages and their files are never counted as API traffic. A request that matched an API route never gets here.
   */
  giveBack: RequestHandler;
};

/**
 * One limiter for every route. A signed-in API call is counted per user (its session token is verified here, as the
 * routes' own authentication runs later); any other call, and every sign-in, password and token route, per address.
 * The web app's build files and fonts are not counted, and its pages are given back (`giveBack`).
 */
export function createGlobalRateLimiter(
  logger: Logger,
  maxRequestsPerMinute: number,
  scopedJwtSecret?: string,
  jwtSecret?: string,
): GlobalRateLimiter {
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
  const userKey =
    jwtSecret !== undefined && jwtSecret !== ''
      ? toVerificationKey(jwtSecret)
      : null;
  const userAlgorithms = userKey ? algorithmsFor(userKey) : [];
  const store = new MemoryStore();
  // Its own property: a route's limiter writes `rateLimit` too, and `giveBack` must read this limiter's key.
  const counted = (req: Request): RateLimitInfo | undefined =>
    (req as Request & { globalRateLimit?: RateLimitInfo }).globalRateLimit;

  function getRateLimitKey(req: Request): string {
    const userId: unknown = SIGN_IN_PATH.test(req.path)
      ? undefined
      : ((req as AuthenticatedUserRequest).user?.userId ??
        signedInUserId(req, userKey, userAlgorithms));
    if (typeof userId === 'string' && userId !== '') {
      return `user:${userId}`;
    }
    const authenticatedServiceReq = req as AuthenticatedServiceRequest;
    if (authenticatedServiceReq.tokenPayload?.orgId) {
      return `org:${authenticatedServiceReq.tokenPayload.orgId}`;
    }
    return `ip:${getClientIpKey(req)}`;
  }

  const config: Partial<Options> = {
    windowMs: 60 * 1000,
    max: maxRequestsPerMinute,
    standardHeaders: true,
    legacyHeaders: false,
    store,
    requestPropertyName: 'globalRateLimit',
    keyGenerator: getRateLimitKey,

    skip: (req: Request): boolean => {
      if (
        (req.method === 'GET' || req.method === 'HEAD') &&
        WEB_APP_ASSET.test(req.path)
      ) {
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
      const rateLimitKey = counted(req)?.key;

      logger.warn('Rate limit exceeded', {
        key: rateLimitKey,
        path: pathForLog(req),
        method: req.method,
        ip: getClientIp(req),
        retryAfter,
      });

      if (wantsPage(req)) {
        const seconds = Number(retryAfter) > 0 ? Number(retryAfter) : 60;
        res.status(429).type('html').send(busyPage(seconds));
        return;
      }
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

  const giveBack: RequestHandler = (req, _res, next) => {
    const key = counted(req)?.key;
    if (key !== undefined && !API_PATH.test(req.path)) {
      void store.decrement(key);
    }
    next();
  };
  return Object.assign(rateLimit(config), { giveBack });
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
