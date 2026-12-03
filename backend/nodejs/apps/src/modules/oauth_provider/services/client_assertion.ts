import { createHash, createPublicKey, KeyObject } from 'crypto';
import jwt from 'jsonwebtoken';
import { InvalidClientError } from '../../../libs/errors/oauth.errors';
import { ICacheService } from '../../../libs/services/cache/cacheService.interface';
import { withTimeout } from '../../../libs/services/cache/fail-fast-cache';
import {
  CLIENT_ASSERTION_ALGORITHMS,
  ClientMetadataDocument,
  fetchClientJwks,
} from './client_metadata_document';

/**
 * `private_key_jwt` client authentication (RFC 7523 section 2.2, OpenID Connect Core 9) for
 * metadata document clients: the client signs a short-lived JWT about itself with a key it
 * publishes, and sends it as `client_assertion` instead of a secret.
 */

export const CLIENT_ASSERTION_TYPE =
  'urn:ietf:params:oauth:client-assertion-type:jwt-bearer';

// Signers' and verifiers' clocks drift; a minute either way is the usual allowance.
const CLOCK_TOLERANCE_S = 60;
// An assertion is for one request: one that claims to live longer than this is refused.
const MAX_ASSERTION_LIFETIME_S = 60 * 60;
const JWKS_TTL_MS = 5 * 60 * 1000;
// A kid the cached set lacks refetches it (the client rotated), at most this often.
const JWKS_REFETCH_MIN_MS = 30 * 1000;
// Any caller can name a document with its own jwks_uri, so the cache forgets the oldest past this.
const MAX_CACHED_JWKS = 500;
// One client's assertions may not crowd out another's: each client has its own share of the
// replay cache, and the whole cache a backstop. A client at its share is refused, not forgotten.
const MAX_SEEN_PER_CLIENT = 5_000;
const MAX_SEEN_ASSERTIONS = 50_000;
// Expired ids of every client are swept at most this often; a client's own on each of its requests.
const SWEEP_INTERVAL_S = 60;

interface CachedJwks {
  keys: Record<string, unknown>[];
  fetchedAt: number;
}
const jwksCache = new Map<string, CachedJwks>();
// A fetch under way, by jwks_uri: requests that need the same key set at once share it.
const jwksInFlight = new Map<string, Promise<CachedJwks>>();

// Assertion ids already spent, by client, until they expire, in this process: a cheap first check,
// and the only one when no shared store is set.
const seenAssertions = new Map<string, Map<string, number>>();
let seenCount = 0;
let nextSweepS = 0;

// The store every replica records spent ids in (Redis, or PostgreSQL's cache table), so an assertion
// spent on one replica is refused on the others.
let sharedReplayStore: ICacheService | undefined;
const REPLAY_STORE_NAMESPACE = 'oauth:client-assertion';
// A hung store must not hold the token request for long.
const REPLAY_STORE_TIMEOUT_MS = 1_000;

/**
 * The shared replay store could not answer. Its answer is needed to accept the assertion, so the
 * request fails (503, the client retries) rather than skip the check and allow a replay.
 */
export class ClientAssertionReplayStoreError extends Error {}

/** Set once at boot, with the cache every replica shares. */
export function useClientAssertionReplayStore(
  store: ICacheService | undefined,
): void {
  sharedReplayStore = store;
}

/** Tests start each case from empty caches and no shared store. */
export function resetClientAssertionState(): void {
  jwksCache.clear();
  jwksInFlight.clear();
  seenAssertions.clear();
  seenCount = 0;
  nextSweepS = 0;
  sharedReplayStore = undefined;
}

/** The client a `client_assertion` names, read without verifying it, to find the client when the request carries no `client_id`. */
export function clientIdOfAssertion(assertion: unknown): string | undefined {
  if (typeof assertion !== 'string') return undefined;
  const payload = decodeAssertion(assertion)?.payload;
  return typeof payload === 'object' && typeof payload.sub === 'string'
    ? payload.sub
    : undefined;
}

/** The assertion's parts, unverified; null when it is not a JWT. A payload that is not JSON makes the decoder throw. */
function decodeAssertion(assertion: string): jwt.Jwt | null {
  try {
    return jwt.decode(assertion, { complete: true });
  } catch {
    return null;
  }
}

export interface ClientAssertionRequest {
  client_assertion_type?: unknown;
  client_assertion?: unknown;
}

/**
 * Checks the assertion a `private_key_jwt` client sent: its signature against the client's keys,
 * that the client issued it about itself (`iss` and `sub` are the client id) for this server
 * (`aud` is the token endpoint or the issuer), that it is current, and that it has not been used.
 */
export async function verifyClientAssertion(
  doc: ClientMetadataDocument,
  request: ClientAssertionRequest,
  audiences: [string, ...string[]],
  now: number = Date.now(),
): Promise<void> {
  if (request.client_assertion_type !== CLIENT_ASSERTION_TYPE) {
    throw new InvalidClientError(
      `client_assertion_type must be ${CLIENT_ASSERTION_TYPE} for this client`,
    );
  }
  const assertion = request.client_assertion;
  if (typeof assertion !== 'string' || assertion === '') {
    throw new InvalidClientError(
      'client_assertion is required for this client',
    );
  }
  const decoded = decodeAssertion(assertion);
  if (!decoded || typeof decoded.payload === 'string') {
    throw new InvalidClientError('client_assertion is not a JWT');
  }
  const { alg, kid } = decoded.header;
  const allowed =
    doc.token_endpoint_auth_signing_alg !== undefined
      ? [doc.token_endpoint_auth_signing_alg]
      : [...CLIENT_ASSERTION_ALGORITHMS];
  if (!allowed.includes(alg)) {
    throw new InvalidClientError(
      `client_assertion is signed with ${JSON.stringify(alg)}, which this client may not use`,
    );
  }

  const fetchStarted = Date.now();
  const key = await signingKey(doc, kid, now);
  // The checks below use the time after the key arrived: a slow jwks_uri must not let an assertion
  // that expired meanwhile pass, after its spent id was swept.
  const sampledAt = Date.now();
  const checkedAt = now + (sampledAt - fetchStarted);
  let payload: jwt.JwtPayload;
  try {
    payload = jwt.verify(assertion, key, {
      algorithms: [alg as jwt.Algorithm],
      issuer: doc.client_id,
      subject: doc.client_id,
      audience: audiences,
      clockTolerance: CLOCK_TOLERANCE_S,
      clockTimestamp: Math.floor(checkedAt / 1000),
    }) as jwt.JwtPayload;
  } catch (error) {
    throw new InvalidClientError(
      `client_assertion is not valid: ${(error as Error).message}`,
    );
  }

  const nowS = Math.floor(checkedAt / 1000);
  if (typeof payload.exp !== 'number') {
    throw new InvalidClientError('client_assertion must have an exp');
  }
  // iat is optional (RFC 7523 section 3), but one from the future is not an assertion made now.
  if (payload.iat !== undefined && typeof payload.iat !== 'number') {
    throw new InvalidClientError('client_assertion iat must be a number');
  }
  if (payload.iat !== undefined && payload.iat > nowS + CLOCK_TOLERANCE_S) {
    throw new InvalidClientError('client_assertion is issued in the future');
  }
  // Measured from now as well as from iat: a future iat must not stretch how long the id is kept.
  if (
    payload.exp - nowS > MAX_ASSERTION_LIFETIME_S ||
    payload.exp - (payload.iat ?? nowS) > MAX_ASSERTION_LIFETIME_S
  ) {
    throw new InvalidClientError('client_assertion lives too long');
  }
  if (typeof payload.jti !== 'string' || payload.jti === '') {
    throw new InvalidClientError('client_assertion must have a jti');
  }
  // jwt.verify refuses an assertion from exp + CLOCK_TOLERANCE_S on, so it is kept until then.
  const untilS = payload.exp + CLOCK_TOLERANCE_S;
  const { client_id: clientId } = doc;
  const store = sharedReplayStore;
  refuseIfSpentLocally(clientId, payload.jti, nowS);
  if (store === undefined) {
    // Recorded before anything is awaited, so a concurrent request with the same id sees it.
    recordSpentLocally(clientId, payload.jti, untilS);
    return;
  }
  // The shared store decides, atomically, also between requests in this process; the id is recorded
  // here only once it has, so a store failure (503) leaves the assertion usable on a retry.
  await spendShared(store, clientId, payload.jti, untilS - nowS);
  recordSpentLocally(clientId, payload.jti, untilS);
  // Everything since checkedAt was taken (verification, the checks, the write, which can take up to
  // its timeout) counts: an assertion that expired meanwhile is refused, as jwt.verify would now.
  if ((checkedAt + (Date.now() - sampledAt)) / 1000 >= untilS) {
    throw new InvalidClientError('client_assertion is not valid: jwt expired');
  }
}

/** Records the id in the shared store, atomically: of two replicas given the same assertion, one wins. */
async function spendShared(
  store: ICacheService,
  clientId: string,
  jti: string,
  ttlS: number,
): Promise<void> {
  // Hashed: a client id is a URL and a jti any string; the key needs neither's length or characters.
  const key = createHash('sha256').update(`${clientId}\n${jti}`).digest('hex');
  let saved: boolean;
  try {
    saved = await withTimeout(
      store.setIfAbsent(key, 1, {
        namespace: REPLAY_STORE_NAMESPACE,
        // Whole seconds (Redis SET EX takes an integer), rounded up so the id is never kept too briefly.
        ttl: Math.max(1, Math.ceil(ttlS)),
      }),
      REPLAY_STORE_TIMEOUT_MS,
    );
  } catch (error) {
    throw new ClientAssertionReplayStoreError(
      `Could not record the client_assertion id: ${(error as Error).message}`,
    );
  }
  if (!saved) {
    throw new InvalidClientError('client_assertion has already been used');
  }
}

/** Refuses an id this process has seen spent, or one more id from a client at its share or a full cache. */
function refuseIfSpentLocally(
  clientId: string,
  jti: string,
  nowS: number,
): void {
  if (nowS >= nextSweepS) {
    for (const [id, seen] of seenAssertions) forgetExpired(id, seen, nowS);
    nextSweepS = nowS + SWEEP_INTERVAL_S;
  }
  const seen = seenAssertions.get(clientId);
  if (seen !== undefined) forgetExpired(clientId, seen, nowS);
  if (seen?.has(jti)) {
    throw new InvalidClientError('client_assertion has already been used');
  }
  // Refusing beats forgetting: a forgotten id could be replayed.
  if (
    (seen?.size ?? 0) >= MAX_SEEN_PER_CLIENT ||
    seenCount >= MAX_SEEN_ASSERTIONS
  ) {
    throw new InvalidClientError(
      'Too many client assertions; try again shortly',
    );
  }
}

function recordSpentLocally(
  clientId: string,
  jti: string,
  untilS: number,
): void {
  let seen = seenAssertions.get(clientId);
  if (seen === undefined) {
    seen = new Map();
    seenAssertions.set(clientId, seen);
  }
  if (!seen.has(jti)) seenCount++;
  seen.set(jti, untilS);
}

function forgetExpired(
  clientId: string,
  seen: Map<string, number>,
  nowS: number,
): void {
  for (const [jti, until] of seen) {
    if (until < nowS) {
      seen.delete(jti);
      seenCount--;
    }
  }
  if (seen.size === 0) seenAssertions.delete(clientId);
}

// RFC 7518 section 6: any of these is private (or, for k, secret) key material, which a client must never publish.
const PRIVATE_JWK_MEMBERS = [
  'd',
  'p',
  'q',
  'dp',
  'dq',
  'qi',
  'oth',
  'k',
] as const;

/** Fetches a key set into the cache; one fetch per URI at a time, forgotten once it settles either way. */
function refreshJwks(uri: string, now: number): Promise<CachedJwks> {
  const pending = jwksInFlight.get(uri);
  if (pending !== undefined) return pending;
  const fetching = (async () => {
    const entry = { keys: (await fetchClientJwks(uri)).keys, fetchedAt: now };
    jwksCache.delete(uri);
    jwksCache.set(uri, entry);
    while (jwksCache.size > MAX_CACHED_JWKS) {
      const oldest = jwksCache.keys().next().value;
      if (oldest === undefined) break;
      jwksCache.delete(oldest);
    }
    return entry;
  })().finally(() => {
    jwksInFlight.delete(uri);
  });
  jwksInFlight.set(uri, fetching);
  return fetching;
}

async function signingKey(
  doc: ClientMetadataDocument,
  kid: string | undefined,
  now: number,
): Promise<KeyObject> {
  let keys: Record<string, unknown>[];
  if (doc.jwks !== undefined) {
    keys = doc.jwks.keys;
  } else if (doc.jwks_uri !== undefined) {
    const uri = doc.jwks_uri;
    let cached = jwksCache.get(uri);
    const stale = !cached || now - cached.fetchedAt > JWKS_TTL_MS;
    const rotated =
      cached !== undefined &&
      kid !== undefined &&
      !cached.keys.some((k) => k.kid === kid) &&
      now - cached.fetchedAt > JWKS_REFETCH_MIN_MS;
    if (cached === undefined || stale || rotated) {
      cached = await refreshJwks(uri, now);
    }
    keys = cached.keys;
  } else {
    throw new InvalidClientError('The client publishes no keys');
  }

  // Signing keys only; with no kid the set must leave no choice.
  const candidates = keys.filter(
    (k) =>
      (k.use === undefined || k.use === 'sig') &&
      (kid === undefined || k.kid === kid),
  );
  if (candidates.length !== 1) {
    throw new InvalidClientError(
      kid === undefined
        ? 'client_assertion names no kid and the client has more than one key'
        : `The client has no key ${JSON.stringify(kid)}`,
    );
  }
  const [jwk] = candidates as [Record<string, unknown>];
  if (PRIVATE_JWK_MEMBERS.some((member) => member in jwk)) {
    throw new InvalidClientError('The client published a private key');
  }
  try {
    return createPublicKey({ key: jwk, format: 'jwk' });
  } catch (error) {
    throw new InvalidClientError(
      `The client's key is not usable: ${(error as Error).message}`,
    );
  }
}
