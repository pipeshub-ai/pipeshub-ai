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

export type TlsState = 'local' | 'tls' | 'disabled' | 'plaintext';

/**
 * How node-pg reaches the URL's server, and which host, or undefined for what is not a URL. The answer comes from node-pg's own
 * Client: it reads sslmode its own way (`prefer` and `allow` require TLS, no sslmode falls back to PGSSLMODE and then to plaintext),
 * takes `?host=` over the authority and PGHOST when neither is given, and keeps the last of a repeated parameter.
 */
function resolve(url: string): { state: TlsState; host: string } | undefined {
  let mode: string | undefined;
  let client: Client;
  try {
    mode = new URL(url).searchParams.getAll('sslmode').pop();
    client = new Client({ connectionString: url });
  } catch {
    return undefined;
  }
  const host = client.host.toLowerCase();
  if (host === '' || host.startsWith('/') || LOCAL_HOSTS.includes(host))
    return { state: 'local', host };
  if (client.ssl) return { state: 'tls', host };
  const disabled = (mode ?? process.env.PGSSLMODE) === 'disable';
  return { state: disabled ? 'disabled' : 'plaintext', host };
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
  return `PostgreSQL URL of ${label} may connect to a non-local server without TLS; a later release will refuse it. Add ?sslmode=verify-full (with sslrootcert=<CA file> when the server's CA is private), add ?sslmode=disable to keep this connection in plaintext on a private network, or set PG_ALLOW_PLAINTEXT=1 for every connection`;
}

/** Logs once per process when `url` may connect without TLS: a warning, or an info line for an explicit opt-out. */
export function notePlaintext(label: string, url: string): void {
  const r = resolve(url);
  if (r === undefined || (r.state !== 'disabled' && r.state !== 'plaintext'))
    return;
  const { state, host } = r;
  const allowed = ['1', 'true', 'yes'].includes(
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
