import { RequestHandler } from 'express';
import { BlockList, isIP } from 'node:net';
import { EDITION_INTERNAL_ROUTE_NAMESPACES } from '../../edition';
import { Logger } from '../services/logger.service';
import { pathForLog } from './access-log.middleware';

export type InternalRouteMode = 'log' | 'deny';

/**
 * `deny` (any case, surrounding spaces ignored) enforces and `log` observes. An unset, blank or
 * unknown value is `deny` on either security profile; only an explicit `log` lets public calls
 * through. An unknown value is also warned about.
 */
export const resolveInternalRouteMode = (
  raw: string | undefined,
  logger?: Logger,
): InternalRouteMode => {
  const mode = (raw ?? '').trim().toLowerCase();
  if (mode === 'deny') return 'deny';
  if (mode === 'log') return 'log';
  if (mode) {
    logger?.warn('Unknown INTERNAL_ROUTES_PUBLIC_ACCESS value; using deny', {
      value: raw,
    });
  }
  return 'deny';
};

/**
 * Where the service-only routes live: an `/internal` segment straight after one of these mounts (`:id` stands for one
 * segment). A public route whose id reads "internal" (a skill named so: /api/v1/skills/internal) is not one of them.
 * tests/libs/middlewares/internal-route-namespaces.test.ts fails on a router with an /internal route mounted elsewhere.
 */
export const INTERNAL_ROUTE_NAMESPACES: readonly string[] = [
  '/api/v1/agent-harness',
  '/api/v1/agents/:id/conversations',
  '/api/v1/configurationManager',
  '/api/v1/connectors',
  '/api/v1/control-plane',
  '/api/v1/conversations',
  '/api/v1/desktop',
  '/api/v1/document',
  '/api/v1/org',
  '/api/v1/projects',
  '/api/v1/userAccount',
  '/api/v1/users',
];

/** Express matches paths without regard to case, so this does too. */
export const internalPathPattern = (namespaces: readonly string[]): RegExp => {
  const escape = (seg: string): string =>
    seg.startsWith(':') ? '[^/]+' : seg.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const alternatives = namespaces.map((ns) =>
    ns.split('/').map(escape).join('/'),
  );
  return new RegExp(`^(?:${alternatives.join('|')})/internal(?:/|$)`, 'i');
};

const INTERNAL_PATH = internalPathPattern([
  ...INTERNAL_ROUTE_NAMESPACES,
  ...EDITION_INTERNAL_ROUTE_NAMESPACES,
]);

/**
 * Whether a request path is a service-only internal route (the guard's rule; the global rate limiter shares it).
 * Read as Express 4 routes it: a mount matches with an optional trailing slash and strips it with the prefix
 * (path-to-regexp 0.1 adds `\/?` to a non-strict path; router/index.js trim_prefix), so each mount boundary takes one
 * more slash and /api/v1/users//internal/x reaches the users router's /internal/x. Runs of slashes are read as one,
 * which covers any number of mount boundaries; case is ignored, as Express ignores it.
 */
export const isInternalRoutePath = (path: string): boolean =>
  INTERNAL_PATH.test(path.replace(/\/{2,}/g, '/'));

const loopback = new BlockList();
loopback.addSubnet('127.0.0.0', 8, 'ipv4');
loopback.addAddress('::1', 'ipv6');

/** IPv4-mapped IPv6 (::ffff:a.b.c.d or ::ffff:7f00:1) is checked as its IPv4 address. */
const normalize = (addr: string): string => {
  const dotted = /^::ffff:(\d+\.\d+\.\d+\.\d+)$/i.exec(addr);
  if (dotted?.[1]) return dotted[1];
  const hex = /^::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/i.exec(addr);
  if (!hex?.[1] || !hex[2]) return addr;
  const [hi, lo] = [parseInt(hex[1], 16), parseInt(hex[2], 16)];
  return `${hi >> 8}.${hi & 255}.${lo >> 8}.${lo & 255}`;
};

// A trusted entry must lie wholly inside private address space: RFC 1918, carrier-grade NAT, or unique-local IPv6.
// The allowed ranges are aligned, so an entry is inside one when its address is and its prefix is as long or longer.
const PRIVATE_RANGES: ReadonlyArray<
  readonly [string, number, 'ipv4' | 'ipv6']
> = [
  ['10.0.0.0', 8, 'ipv4'],
  ['172.16.0.0', 12, 'ipv4'],
  ['192.168.0.0', 16, 'ipv4'],
  ['100.64.0.0', 10, 'ipv4'],
  ['fc00::', 7, 'ipv6'],
];

const isWhollyPrivate = (
  addr: string,
  prefix: number,
  family: 4 | 6,
): boolean =>
  PRIVATE_RANGES.some(([net, bits, fam]) => {
    if (fam !== (family === 4 ? 'ipv4' : 'ipv6') || prefix < bits) return false;
    const one = new BlockList();
    one.addSubnet(net, bits, fam);
    return one.check(addr, fam);
  });

/** Parses a comma-separated CIDR list. Malformed entries are skipped with a warning and never widen access. */
export const parseTrustedCidrs = (
  raw: string | undefined,
  logger?: Logger,
): BlockList => {
  const list = new BlockList();
  for (const entry of (raw ?? '')
    .split(',')
    .map((e) => e.trim())
    .filter(Boolean)) {
    const [net, bits, ...extra] = entry.split('/');
    let addr = net ?? '';
    let prefix =
      bits !== undefined && /^\d{1,3}$/.test(bits) ? Number(bits) : -1;
    let family = addr ? isIP(addr) : 0;
    // An IPv4-mapped entry is stored as the IPv4 address with its prefix minus 96.
    const mapped = family === 6 ? normalize(addr) : addr;
    if (mapped !== addr) {
      addr = mapped;
      family = 4;
      prefix -= 96;
    }
    // A zero prefix (or a mapped one of 96 or less) would match every address.
    if (
      !family ||
      extra.length ||
      prefix < 1 ||
      prefix > (family === 4 ? 32 : 128)
    ) {
      logger?.warn('Ignored a malformed INTERNAL_ROUTES_TRUSTED_CIDRS entry', {
        entry,
      });
      continue;
    }
    if (!isWhollyPrivate(addr, prefix, family as 4 | 6)) {
      logger?.warn(
        'Ignored an INTERNAL_ROUTES_TRUSTED_CIDRS entry that is not wholly private address space',
        { entry },
      );
      continue;
    }
    list.addSubnet(addr, prefix, family === 4 ? 'ipv4' : 'ipv6');
  }
  return list;
};

/** An `/internal` segment anywhere in a trusted-path entry, the rule the Helm chart checks entries by too. */
const INTERNAL_SEGMENT = /\/internal(\/|$)/i;

/**
 * Parses a comma-separated list of internal paths a trusted (non-loopback) peer may reach. Each must start with "/"
 * and name an `/internal/` segment; one ending in "/" is a prefix, any other is that exact path. Anything else is skipped with a warning and never widens
 * access. Returns undefined only when the variable is unset (no restriction, earlier behaviour); a variable that is
 * set but empty or wholly malformed yields an empty list, which admits a trusted peer on no path at all.
 */
export const parseTrustedPaths = (
  raw: string | undefined,
  logger?: Logger,
): string[] | undefined => {
  if (raw === undefined) return undefined;
  const out: string[] = [];
  for (const entry of raw
    .split(',')
    .map((e) => e.trim())
    .filter(Boolean)) {
    if (
      !entry.startsWith('/') ||
      !INTERNAL_SEGMENT.test(entry) ||
      /(\.\.|%|\\|\/\/)/.test(entry)
    ) {
      logger?.warn('Ignored a malformed INTERNAL_ROUTES_TRUSTED_PATHS entry', {
        entry,
      });
      continue;
    }
    out.push(entry);
  }
  if (out.length === 0) {
    logger?.warn(
      'INTERNAL_ROUTES_TRUSTED_PATHS is set but lists no usable prefix; trusted peers reach no internal route',
    );
  }
  return out;
};

/** A path a list admits: it starts with a listed prefix (an entry ending in "/") or is a listed exact path, and cannot step out. */
const underPrefix = (path: string, entries: readonly string[]): boolean =>
  !/(\.\.|%|\\|\/\/)/.test(path) &&
  entries.some((p) => (p.endsWith('/') ? path.startsWith(p) : path === p));

/**
 * The route a request belongs to, for throttling its log line: the path up to and including the segment after
 * `/internal/`, with id-like segments (a digit or 16+ characters) collapsed to ':id', so one family logs once per interval
 * however many records it serves.
 */
const routeFamily = (path: string): string => {
  const at = path.toLowerCase().indexOf('/internal/');
  if (at < 0) return path.slice(0, 120);
  const head = path.slice(0, at + '/internal'.length);
  const rest = path
    .slice(at + '/internal/'.length)
    .split('/')
    .slice(0, 1)
    .map((seg) => (/\d/.test(seg) || seg.length >= 16 ? ':id' : seg));
  return [head, ...rest].join('/').slice(0, 200);
};

/** The peer's address family for the log throttle: an IPv4-mapped IPv6 peer counts as IPv4. */
const addressFamily = (addr: string | undefined): string => {
  const family = addr === undefined ? 0 : isIP(normalize(addr));
  return family === 4 ? 'ipv4' : family === 6 ? 'ipv6' : 'unknown';
};

const isInList = (list: BlockList, addr: string | undefined): boolean => {
  if (!addr) return false;
  const ip = normalize(addr);
  const family = isIP(ip);
  return family !== 0 && list.check(ip, family === 4 ? 'ipv4' : 'ipv6');
};

const LOG_INTERVAL_MS = 60_000;
const MAX_TRACKED_PATHS = 500;

/**
 * Keeps `/internal/` routes (service-to-service) off public traffic. A request is internal only
 * when its peer is loopback or inside `trusted` and it carries no forwarded header. Anything else
 * is public: `log` records it and continues, `deny` answers 404.
 *
 * A reverse proxy on loopback must set X-Forwarded-For (or Forwarded / X-Real-IP): one that strips
 * them makes every public request look like a loopback service call. A "no proxy in front" setting
 * would not help, because the services' own calls are loopback without those headers too.
 *
 * shortcut: a private peer outside loopback and the trusted list counts as public, because a client
 * through a Docker published port appears as the gateway address. Compose and Helm run Node and the
 * services that call it in one container or pod, so they call over loopback and need nothing; a
 * deployment where services call across a network must list their ranges in
 * INTERNAL_ROUTES_TRUSTED_CIDRS (or set `log` while it finds them).
 */
export const createInternalRouteGuard = (
  logger: Logger,
  mode: InternalRouteMode,
  trusted: BlockList = new BlockList(),
  trustedPaths?: readonly string[],
): RequestHandler => {
  const lastLogged = new Map<string, number>();

  // Keyed by route family and by who sent it (forwarded, trusted, address family), so trusted traffic (parsing pods)
  // never hides a public or forwarded request, nor an IPv4 peer an IPv6 one.
  const shouldLog = (path: string, source: string): boolean => {
    const key = `${routeFamily(path)}|${source}`;
    const now = Date.now();
    const last = lastLogged.get(key);
    if (last !== undefined && now - last < LOG_INTERVAL_MS) return false;
    if (lastLogged.size >= MAX_TRACKED_PATHS) {
      // Drop the oldest entry; a flood of distinct paths cannot grow the map.
      lastLogged.delete(lastLogged.keys().next().value as string);
    }
    lastLogged.set(key, now);
    return true;
  };

  return (req, res, next) => {
    if (!isInternalRoutePath(req.path)) {
      next();
      return;
    }

    const forwarded = Boolean(
      req.headers['forwarded'] ||
      req.headers['x-forwarded-for'] ||
      req.headers['x-real-ip'],
    );
    // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- a mocked or torn-down request may lack a socket
    const peer = req.socket?.remoteAddress;
    if (!forwarded && isInList(loopback, peer)) {
      next();
      return;
    }
    // A listed peer reaches only the listed path prefixes. Only an unset prefix list (undefined) leaves every internal
    // route open to it (earlier behaviour); a list that is set, even an empty one, admits it on exactly its prefixes.
    const trustedPeer = !forwarded && isInList(trusted, peer);
    if (
      trustedPeer &&
      (trustedPaths === undefined || underPrefix(req.path, trustedPaths))
    ) {
      next();
      return;
    }

    const reason = forwarded
      ? 'forwarded_header'
      : trustedPeer
        ? 'path_not_trusted'
        : 'untrusted_socket_address';
    if (
      shouldLog(
        req.path,
        `${forwarded ? 'forwarded' : 'direct'}|${trustedPeer ? 'trusted' : 'untrusted'}|${addressFamily(peer)}`,
      )
    ) {
      logger.warn(
        mode === 'deny'
          ? 'Refused public request to internal route'
          : 'Public request to internal route observed',
        {
          securityEvent:
            mode === 'deny'
              ? 'internal_route_public_refused'
              : 'internal_route_public_observed',
          // Before routing: non-id segments (an email in /users/internal/<email>) are logged as a marker, never as sent.
          path: pathForLog(req),
          reason,
        },
      );
    }
    if (mode === 'deny') {
      res
        .status(404)
        .json({ error: { code: 'NOT_FOUND', message: 'Not found' } });
      return;
    }
    next();
  };
};

/** The guard as configured by the environment (mode, trusted CIDRs, trusted paths); the one place that reads them. */
export const createInternalRouteGuardFromEnv = (
  logger: Logger,
  env: NodeJS.ProcessEnv,
): RequestHandler => {
  const trusted = parseTrustedCidrs(env.INTERNAL_ROUTES_TRUSTED_CIDRS, logger);
  const paths = parseTrustedPaths(env.INTERNAL_ROUTES_TRUSTED_PATHS, logger);
  if (trusted.rules.length > 0 && paths === undefined) {
    logger.warn(
      'INTERNAL_ROUTES_TRUSTED_CIDRS is set without INTERNAL_ROUTES_TRUSTED_PATHS: every peer in those ranges reaches every internal route; set the paths to the ones they need',
    );
  }
  return createInternalRouteGuard(
    logger,
    resolveInternalRouteMode(env.INTERNAL_ROUTES_PUBLIC_ACCESS, logger),
    trusted,
    paths,
  );
};
