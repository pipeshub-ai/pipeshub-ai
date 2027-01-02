import dns from 'dns';
import https from 'https';
import net from 'net';
import { InvalidClientError } from '../../../libs/errors/oauth.errors';
import { envProxyAgentOptions } from '../../../libs/http/proxy-agent';
import { isWebUrl } from '../../../libs/utils/zod-formats';

/**
 * OAuth Client ID Metadata Documents (draft-ietf-oauth-client-id-metadata-document): a client
 * whose `client_id` is an https URL publishes its metadata there, and the authorization server
 * fetches it instead of the client registering first.
 */

const MAX_DOCUMENT_BYTES = 16 * 1024;
const FETCH_TIMEOUT_MS = 5000;
// The stores accept client ids of at most 200 characters (`goodKey`).
const MAX_CLIENT_ID_LENGTH = 200;

export interface ClientMetadataDocument {
  client_id: string;
  redirect_uris: string[];
  client_name?: string;
  client_uri?: string;
  logo_uri?: string;
  policy_uri?: string;
  tos_uri?: string;
  grant_types?: string[];
  token_endpoint_auth_method: MetadataClientAuthMethod;
  /** For `private_key_jwt`: where the client publishes the keys it signs assertions with. */
  jwks_uri?: string;
  /** For `private_key_jwt`: the keys themselves, when the document carries them. */
  jwks?: { keys: Record<string, unknown>[] };
  /** For `private_key_jwt`: the one algorithm the client signs with, when it names one. */
  token_endpoint_auth_signing_alg?: string;
  scope?: string;
}

/**
 * How a metadata document client authenticates at the token endpoint. A document cannot hold a
 * secret, so the choice is none (a public client with PKCE) or a JWT signed with a key the client
 * publishes (RFC 7523 section 2.2), which is what ChatGPT's document declares.
 */
export type MetadataClientAuthMethod = 'none' | 'private_key_jwt';

/** Asymmetric algorithms only: a document client has no shared secret to key an HMAC with. */
export const CLIENT_ASSERTION_ALGORITHMS = [
  'RS256',
  'RS384',
  'RS512',
  'PS256',
  'PS384',
  'PS512',
  'ES256',
  'ES384',
  'ES512',
] as const;

export function cimdEnabled(): boolean {
  return process.env.PIPESHUB_ENABLE_CIMD !== 'false';
}

/** A client id that names a metadata document rather than a registered client. */
export function isClientIdMetadataUrl(clientId: unknown): clientId is string {
  return typeof clientId === 'string' && clientId.startsWith('https://');
}

/**
 * The URL rules of the draft: https, a path, no credentials, no fragment, no dot segments.
 * Requiring the canonical form (`href === clientId`) also rejects dot segments and any other
 * spelling the parser would rewrite, so the id compared later is the URL that was fetched.
 */
export function parseClientIdUrl(clientId: string): URL {
  if (clientId.length > MAX_CLIENT_ID_LENGTH) {
    throw new InvalidClientError('client_id URL is too long');
  }
  let url: URL;
  try {
    url = new URL(clientId);
  } catch {
    throw new InvalidClientError('client_id is not a valid URL');
  }
  if (
    url.protocol !== 'https:' ||
    url.username !== '' ||
    url.password !== '' ||
    url.hash !== '' ||
    url.pathname === '/' ||
    url.href !== clientId
  ) {
    throw new InvalidClientError(
      'client_id must be a canonical https URL with a path and no fragment or credentials',
    );
  }
  return url;
}

const blocked = new net.BlockList();
for (const [prefix, bits] of [
  ['0.0.0.0', 8],
  ['10.0.0.0', 8],
  ['100.64.0.0', 10],
  ['127.0.0.0', 8],
  ['169.254.0.0', 16],
  ['172.16.0.0', 12],
  ['192.0.0.0', 24],
  ['192.168.0.0', 16],
  ['198.18.0.0', 15],
  ['224.0.0.0', 4],
  ['240.0.0.0', 4],
] as const) {
  blocked.addSubnet(prefix, bits, 'ipv4');
}
for (const [prefix, bits] of [
  ['::', 128],
  ['::1', 128],
  ['64:ff9b::', 96],
  ['fc00::', 7],
  ['fe80::', 10],
  ['ff00::', 8],
] as const) {
  blocked.addSubnet(prefix, bits, 'ipv6');
}

/** Loopback, private, link-local and other non-public addresses, which the server must never fetch for a client. */
export function isBlockedAddress(address: string): boolean {
  const mapped = /^::ffff:(\d+\.\d+\.\d+\.\d+)$/i.exec(address)?.[1];
  if (mapped !== undefined) return blocked.check(mapped, 'ipv4');
  const family = net.isIP(address);
  if (family === 0) return true;
  return blocked.check(address, family === 4 ? 'ipv4' : 'ipv6');
}

type LookupCallback = (
  err: Error | null,
  address: string | dns.LookupAddress[],
  family?: number,
) => void;

// Checked when the socket connects, so a name that resolves differently on a second lookup cannot slip through.
const guardedLookup = ((
  hostname: string,
  options: dns.LookupOptions,
  callback: LookupCallback,
): void => {
  dns.lookup(hostname, { ...options, all: true }, (err, list) => {
    if (err) {
      callback(err, '');
      return;
    }
    const [first] = list;
    if (!first || list.some((a) => isBlockedAddress(a.address))) {
      callback(new Error(`${hostname} resolves to a non-public address`), '');
      return;
    }
    if (options.all === true) {
      callback(null, list);
    } else {
      callback(null, first.address, first.family);
    }
  });
}) as net.LookupFunction;

/**
 * The client's host could not answer for now (unreachable, timed out, overloaded): the client's
 * credentials were not checked, so the token endpoint answers 503 and the client retries, where
 * `invalid_client` could make it drop its refresh token.
 */
export class ClientMetadataUnavailableError extends InvalidClientError {}

// Socket errors that say the host is unreachable for now, not that it refused.
const TRANSIENT_NETWORK_CODES = new Set([
  'EAI_AGAIN',
  'ECONNREFUSED',
  'ECONNRESET',
  'EHOSTUNREACH',
  'ENETUNREACH',
  'EPIPE',
  'ETIMEDOUT',
]);
// Statuses a host answers when it is busy or broken, not when the document is gone.
const TRANSIENT_STATUS = /^HTTP (408|429|5\d\d)$/;

function isTransientFetchFailure(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  const code = (error as NodeJS.ErrnoException).code;
  return (
    (code !== undefined && TRANSIENT_NETWORK_CODES.has(code)) ||
    error.name === 'TimeoutError' ||
    error.name === 'AbortError' ||
    error.message === 'timed out' ||
    TRANSIENT_STATUS.test(error.message)
  );
}

/** A failed fetch of the client's document or keys: the host's outage, or the client's refusal. */
function fetchFailure(what: string, error: unknown): InvalidClientError {
  const message = `Could not fetch ${what}: ${(error as Error).message}`;
  return isTransientFetchFailure(error)
    ? new ClientMetadataUnavailableError(message)
    : new InvalidClientError(message);
}

type Getter = (url: URL) => Promise<string>;

// With a PIPESHUB_* proxy, never the global agent: through the proxy, `guardedLookup` would check the
// proxy's address and the proxy would resolve the client's host.
const directAgent = new https.Agent();

/** What one guarded fetch may take: the `accept` header it sends and the most bytes it reads. */
interface GuardedGetLimits {
  accept: string;
  maxBytes: number;
  /** The error a body over `maxBytes` fails with. */
  tooLarge: string;
}

/**
 * An https GET of a URL a client gave us: public addresses only (checked at connect), no redirects,
 * at most `maxBytes`, within `FETCH_TIMEOUT_MS`.
 */
const guardedHttpsGet = (url: URL, limits: GuardedGetLimits): Promise<Buffer> =>
  new Promise((resolve, reject) => {
    const host = url.hostname.replace(/^\[|\]$/g, '');
    // An address in the URL never reaches `lookup`, so it is checked here.
    if (net.isIP(host) !== 0 && isBlockedAddress(host)) {
      reject(new Error(`${host} is a non-public address`));
      return;
    }
    const req = https.get(
      url,
      {
        agent: envProxyAgentOptions().proxyEnv ? directAgent : undefined,
        lookup: guardedLookup,
        headers: { accept: limits.accept },
        // `timeout` is an idle timeout that every chunk resets; the signal caps the whole fetch.
        timeout: FETCH_TIMEOUT_MS,
        signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
      },
      (res) => {
        // Redirects are not followed: a document must live at the client id itself, and a logo at its logo_uri.
        if (res.statusCode !== 200) {
          res.resume();
          reject(new Error(`HTTP ${String(res.statusCode)}`));
          return;
        }
        const chunks: Buffer[] = [];
        let size = 0;
        res.on('data', (chunk: Buffer) => {
          size += chunk.length;
          if (size > limits.maxBytes) {
            req.destroy(new Error(limits.tooLarge));
            return;
          }
          chunks.push(chunk);
        });
        res.on('end', () => {
          resolve(Buffer.concat(chunks));
        });
        res.on('error', reject);
      },
    );
    req.on('timeout', () => {
      req.destroy(new Error('timed out'));
    });
    req.on('error', reject);
  });

const httpsGet: Getter = async (url) =>
  (
    await guardedHttpsGet(url, {
      accept: 'application/json',
      maxBytes: MAX_DOCUMENT_BYTES,
      tooLarge: 'document is too large',
    })
  ).toString('utf8');

/** The bytes of an image a client names (its `logo_uri`), under the same address rules as its document. */
export type ImageGetter = (url: URL, maxBytes: number) => Promise<Buffer>;

const httpsImageGet: ImageGetter = (url, maxBytes) =>
  guardedHttpsGet(url, {
    accept: 'image/png,image/jpeg,image/gif,image/webp',
    maxBytes,
    tooLarge: 'image is too large',
  });

let imageGetter: ImageGetter = httpsImageGet;

/** Fetches a client's image. Tests replace the network call with `setClientImageGetter`. */
export function getClientImage(url: URL, maxBytes: number): Promise<Buffer> {
  return imageGetter(url, maxBytes);
}

/** Tests replace the image fetch; `undefined` restores it. */
export function setClientImageGetter(fn?: ImageGetter): void {
  imageGetter = fn ?? httpsImageGet;
}

let getter: Getter = httpsGet;

/** Tests replace the network call; `undefined` restores it. */
export function setClientMetadataGetter(fn?: Getter): void {
  getter = fn ?? httpsGet;
}

const isStringList = (v: unknown): v is string[] =>
  Array.isArray(v) && v.every((x) => typeof x === 'string');

const optionalString = (v: unknown): string | undefined =>
  typeof v === 'string' && v.length > 0 ? v : undefined;

/** A link or logo shown on the consent page: anything but http(s) is dropped. */
const optionalWebUrl = (v: unknown): string | undefined =>
  typeof v === 'string' && isWebUrl(v) ? v : undefined;

/**
 * Fetches and checks the document a client id names. Every failure is an `InvalidClientError`;
 * a host that cannot answer for now is its `ClientMetadataUnavailableError`.
 */
export async function fetchClientMetadataDocument(
  clientId: string,
): Promise<ClientMetadataDocument> {
  const url = parseClientIdUrl(clientId);
  let body: string;
  try {
    body = await getter(url);
  } catch (error) {
    throw fetchFailure('the client metadata document', error);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    throw new InvalidClientError('The client metadata document is not JSON');
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new InvalidClientError(
      'The client metadata document is not a JSON object',
    );
  }
  const doc = parsed as Record<string, unknown>;
  if (doc.client_id !== clientId) {
    throw new InvalidClientError(
      'The client metadata document names a different client_id',
    );
  }
  if ('client_secret' in doc || 'client_secret_expires_at' in doc) {
    throw new InvalidClientError(
      'A client metadata document must not contain a client secret',
    );
  }
  const authMethod = doc.token_endpoint_auth_method ?? 'none';
  if (authMethod !== 'none' && authMethod !== 'private_key_jwt') {
    throw new InvalidClientError(
      `token_endpoint_auth_method ${JSON.stringify(authMethod)} is not supported for metadata document clients`,
    );
  }
  const keys = authMethod === 'private_key_jwt' ? signingKeysOf(doc) : {};
  const redirectUris = doc.redirect_uris;
  if (!isStringList(redirectUris) || redirectUris.length === 0) {
    throw new InvalidClientError(
      'The client metadata document must list redirect_uris',
    );
  }
  const grantTypes = doc.grant_types;
  if (grantTypes !== undefined && !isStringList(grantTypes)) {
    throw new InvalidClientError('grant_types must be a list of strings');
  }
  return {
    client_id: clientId,
    redirect_uris: redirectUris,
    client_name: optionalString(doc.client_name),
    client_uri: optionalWebUrl(doc.client_uri),
    logo_uri: optionalWebUrl(doc.logo_uri),
    policy_uri: optionalWebUrl(doc.policy_uri),
    tos_uri: optionalWebUrl(doc.tos_uri),
    grant_types: grantTypes,
    token_endpoint_auth_method: authMethod,
    ...keys,
    scope: optionalString(doc.scope),
  };
}

/** Where a `private_key_jwt` document client's keys are: a `jwks_uri` or inline `jwks`, not both. */
function signingKeysOf(
  doc: Record<string, unknown>,
): Pick<
  ClientMetadataDocument,
  'jwks_uri' | 'jwks' | 'token_endpoint_auth_signing_alg'
> {
  const alg = doc.token_endpoint_auth_signing_alg;
  if (
    alg !== undefined &&
    !(CLIENT_ASSERTION_ALGORITHMS as readonly unknown[]).includes(alg)
  ) {
    throw new InvalidClientError(
      `token_endpoint_auth_signing_alg ${JSON.stringify(alg)} is not supported`,
    );
  }
  const signingAlg = alg as string | undefined;
  const { jwks_uri: jwksUri, jwks } = doc;
  if ((jwksUri === undefined) === (jwks === undefined)) {
    throw new InvalidClientError(
      'A private_key_jwt client metadata document must give exactly one of jwks_uri and jwks',
    );
  }
  if (jwksUri !== undefined) {
    // The same URL rules as the client id: the server fetches it on the client's behalf.
    if (typeof jwksUri !== 'string') {
      throw new InvalidClientError('jwks_uri must be a string');
    }
    try {
      parseClientIdUrl(jwksUri);
    } catch {
      throw new InvalidClientError(
        'jwks_uri must be a canonical https URL with a path and no fragment or credentials',
      );
    }
    return { jwks_uri: jwksUri, token_endpoint_auth_signing_alg: signingAlg };
  }
  return {
    jwks: checkedJwks(jwks),
    token_endpoint_auth_signing_alg: signingAlg,
  };
}

function checkedJwks(value: unknown): { keys: Record<string, unknown>[] } {
  const keys = (value as { keys?: unknown } | null)?.keys;
  if (
    !Array.isArray(keys) ||
    keys.length === 0 ||
    !keys.every((k) => typeof k === 'object' && k !== null && !Array.isArray(k))
  ) {
    throw new InvalidClientError('jwks must be a JSON Web Key Set with keys');
  }
  return { keys: keys as Record<string, unknown>[] };
}

/** Fetches a client's JSON Web Key Set, with the same address and size limits as its document. */
export async function fetchClientJwks(
  jwksUri: string,
): Promise<{ keys: Record<string, unknown>[] }> {
  const url = parseClientIdUrl(jwksUri);
  let body: string;
  try {
    body = await getter(url);
  } catch (error) {
    throw fetchFailure("the client's jwks_uri", error);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    throw new InvalidClientError("The client's jwks_uri is not JSON");
  }
  return checkedJwks(parsed);
}
