import { Client, Pool } from 'pg';
import { Logger } from '../services/logger.service';
import { PgPool } from './uow';

export interface PoolOptions {
  connectionString: string;
  /** Names the process in pg_stat_activity: `pipeshub-<service>/<version>`. */
  service: string;
  version: string;
  max?: number;
}

const LOCAL_HOSTS = ['localhost', '127.0.0.1', '[::1]', '::1'];
// Pools are created many times per process; each note is logged once per label|host|state.
const plaintextNoted = new Set<string>();

export type TlsState =
  'local' | 'tls' | 'disabled' | 'plaintext' | 'unknown' | 'system_ca';

const TLS_MODES = ['require', 'verify-ca', 'verify-full'];

/** Every environment variable this module reads; the tests clear exactly these. */
export const TLS_ENV_VARS = [
  'PGHOST',
  'PGSSLMODE',
  'PGSERVICE',
  'PG_ALLOW_PLAINTEXT',
] as const;

/**
 * The whitespace either runtime trims that is not a control character: what trim() removes, which is Python's
 * str.isspace() plus U+FEFF. `EDGE_SPACE` in tls.py is the same set.
 */
export const TLS_EDGE_SPACE =
  ' \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff';

const EDGE = new RegExp(`^[${TLS_EDGE_SPACE}]+|[${TLS_EDGE_SPACE}]+$`, 'gu');

interface UrlParts {
  /** The authority after its userinfo, split at the first "@". */
  hostspec: string;
  /** The query keys as written, in order. */
  keys: string[];
  /** The query, decoded. */
  query: URLSearchParams;
  /** A control character or edge whitespace, an "@" past the userinfo separator, or a fragment (libpq keeps "#"). */
  odd: boolean;
}

/** The one reading of a URL's parts that every check shares, or undefined for what is not a PostgreSQL URL. */
function tokens(url: string): UrlParts | undefined {
  // recognised without control characters and edge whitespace, which then make it odd: drivers strip them unevenly
  const core = url.replace(/\p{Cc}/gu, '').replace(EDGE, '');
  const m = /^postgres(ql)?:\/\//i.exec(core);
  if (!m) return undefined;
  const rest = core.slice(m[0].length);
  const hash = rest.indexOf('#');
  const beforeHash = hash < 0 ? rest : rest.slice(0, hash);
  const q = beforeHash.indexOf('?');
  const query = q < 0 ? '' : beforeHash.slice(q + 1);
  const netloc =
    (q < 0 ? beforeHash : beforeHash.slice(0, q)).split('/')[0] ?? '';
  const at = netloc.indexOf('@');
  return {
    hostspec: at < 0 ? netloc : netloc.slice(at + 1),
    keys:
      query !== '' ? query.split('&').map((p) => p.split('=')[0] ?? '') : [],
    query: new URLSearchParams(query),
    odd:
      core !== url || hash >= 0 || url.split('@').length - 1 > (at < 0 ? 0 : 1),
  };
}

/**
 * True when drivers (node-pg here, asyncpg, libpq or SQLAlchemy for the same URL in a Python service) may resolve the target
 * or sslmode differently, or a service entry may name anything: then no sslmode settles it.
 */
function hidden(t: UrlParts): boolean {
  return (
    t.odd ||
    t.hostspec.includes('%') ||
    t.keys.some((k) => k.includes('%')) ||
    new Set(t.keys).size < t.keys.length ||
    t.keys.includes('service') ||
    Boolean(process.env.PGSERVICE)
  );
}

/**
 * How node-pg reaches the URL's server, and which host, or undefined for what is not a PostgreSQL URL. What drivers read
 * differently (see `hidden`) is `unknown`. Otherwise the answer comes from node-pg's own Client: it reads sslmode its own way
 * (`prefer` and `allow` require TLS, no sslmode falls back to PGSSLMODE and then to plaintext) and takes `?host=` over the
 * authority and PGHOST when neither is given. A URL node-pg cannot read is `unknown` (a warning) unless its sslmode says TLS or
 * disable. `sslrootcert=system` is `system_ca`, a warning of its own.
 */
function resolve(url: string): { state: TlsState; host: string } | undefined {
  const t = tokens(url);
  if (t === undefined) return undefined;
  if (hidden(t)) return { state: 'unknown', host: '' };
  // node-pg reads sslrootcert as a file path whatever sslmode says, so "system" (libpq's CA store) fails at connect
  if (t.query.get('sslrootcert') === 'system')
    return { state: 'system_ca', host: '' };
  const mode = t.query.get('sslmode') ?? process.env.PGSSLMODE;
  let client: Client;
  try {
    client = new Client({ connectionString: url });
  } catch {
    if (mode === 'disable') return { state: 'disabled', host: '' };
    if (mode !== undefined && TLS_MODES.includes(mode))
      return { state: 'tls', host: '' };
    return { state: 'unknown', host: '' };
  }
  const host = client.host.toLowerCase();
  if (host === '' || host.startsWith('/') || LOCAL_HOSTS.includes(host))
    return { state: 'local', host };
  if (client.ssl) return { state: 'tls', host };
  return { state: mode === 'disable' ? 'disabled' : 'plaintext', host };
}

export function tlsState(url: string): TlsState | undefined {
  return resolve(url)?.state;
}

/** A warning (never the URL) when a non-local PostgreSQL URL may connect without TLS. */
export function plaintextRemoteWarning(
  label: string,
  url: string,
): string | undefined {
  if (tlsState(url) !== 'plaintext') return undefined;
  return `PostgreSQL URL of ${label} may connect to a non-local PostgreSQL server without TLS; a later release will refuse it. Set sslmode=verify-full and sslrootcert=<CA file> in the URL's query, once each (for a public CA, the image's bundle /etc/ssl/certs/ca-certificates.crt), or sslmode=disable to keep this connection in plaintext on a private network; or set PG_ALLOW_PLAINTEXT=1 for every connection`;
}

/** Logs once per process when `url` may connect without TLS: a warning, or an info line for an explicit opt-out. */
export function notePlaintext(label: string, url: string): void {
  const r = resolve(url);
  if (r === undefined || r.state === 'local' || r.state === 'tls') return;
  const { state, host } = r;
  // the plaintext opt-out does not hide a connection that cannot verify the server
  const allowed =
    state !== 'system_ca' &&
    ['1', 'true', 'yes'].includes(
      (process.env.PG_ALLOW_PLAINTEXT ?? '').trim().toLowerCase(),
    );
  const key = allowed ? 'allowed' : [label, host, state].join('|');
  if (plaintextNoted.has(key)) return;
  plaintextNoted.add(key);
  const log = Logger.getInstance({ service: 'PgPool' });
  if (allowed)
    log.info(
      'PG_ALLOW_PLAINTEXT=1: PostgreSQL connections without TLS are allowed for this process',
    );
  else if (state === 'disabled')
    log.info(
      `PostgreSQL URL of ${label} connects without TLS (sslmode=disable)`,
    );
  else if (state === 'system_ca')
    log.warn(
      `PostgreSQL URL of ${label}: sslrootcert=system is read only by libpq; asyncpg and node-pg read it as a file named system and cannot verify the server. Set sslrootcert to a CA file path (for a public CA, the image's bundle /etc/ssl/certs/ca-certificates.crt)`,
    );
  else if (state === 'unknown')
    log.warn(
      `PostgreSQL URL of ${label}: cannot tell whether this connection uses TLS; give the URL a plain host with no service and a single sslmode=require (or sslmode=disable for an in-network server), or set PG_ALLOW_PLAINTEXT=1 to accept the connection as it is`,
    );
  else log.warn(plaintextRemoteWarning(label, url) as string);
}

/**
 * The pool runs no reset query on release: the pooler in front resets server sessions, and a client-sent reset
 * would land on whichever server connection is free.
 */
export function createPgPool(o: PoolOptions): Pool & PgPool {
  notePlaintext(`service "${o.service}"`, o.connectionString);
  const pool = new Pool({
    connectionString: o.connectionString,
    max: o.max ?? 10,
    idleTimeoutMillis: 30_000,
    connectionTimeoutMillis: 5_000,
    application_name: `pipeshub-${o.service}/${o.version}`,
  });
  // An idle client that errors would otherwise crash the process.
  pool.on('error', (e) => {
    Logger.getInstance({ service: 'PgPool' }).warn('idle client error', {
      error: e.message,
    });
  });
  return pool;
}
