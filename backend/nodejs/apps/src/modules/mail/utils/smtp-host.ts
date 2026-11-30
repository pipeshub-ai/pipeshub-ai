import { isIP } from 'net';

// Schemes people paste in front of an SMTP host. SMTP has no URLs of its own,
// so none of them changes how PipesHub connects; the port decides TLS.
const PASTED_SCHEME = /^(?:https?|smtps?|submissions?):\/\//i;
const OTHER_SCHEME = /^[a-z][a-z0-9+.-]*:\/\//i;
// Underscores are not valid in a DNS hostname, but some internal resolvers
// serve them, and such a host saved before this check must still save again.
const HOSTNAME =
  /^(?=.{1,253}\.?$)[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*\.?$/i;

export const SMTP_HOST_INVALID_MESSAGE =
  "Enter only the SMTP server's hostname or IP address, for example smtp.gmail.com.";
export const SMTP_HOST_HAS_CREDENTIALS_MESSAGE =
  'Remove the username from the SMTP host and enter it in the Username field.';
export const smtpHostPortMismatchMessage = (
  hostPort: number,
  port: number,
): string =>
  `The SMTP host includes port ${String(hostPort)}, but the port is ${String(port)}. Remove the port from the host or make the two match.`;

export type SmtpHostResult = { host: string } | { error: string };

/**
 * Reduces what an admin typed as the SMTP host to the hostname or IP address
 * nodemailer connects to: drops surrounding spaces, a URL scheme
 * (`https://`, `smtp://`, …), a path, query or fragment, and a `:port` equal
 * to *port*. Returns an error for anything that is still not a host, and for
 * a `:port` that differs from *port*, since either one could be the one meant.
 */
export function normalizeSmtpHost(raw: string, port?: number): SmtpHostResult {
  const trimmed = raw.trim();
  if (isIP(trimmed) !== 0) {
    return { host: trimmed };
  }

  let rest = trimmed.replace(PASTED_SCHEME, '');
  // Only a scheme that still leads the value is refused; a URL later on,
  // e.g. in a query (`?next=https://…`), goes with the rest of the suffix.
  if (OTHER_SCHEME.test(rest)) {
    return { error: SMTP_HOST_INVALID_MESSAGE };
  }
  rest = rest.split(/[/?#]/, 1)[0] ?? '';
  if (rest.includes('@')) {
    return { error: SMTP_HOST_HAS_CREDENTIALS_MESSAGE };
  }
  if (isIP(rest) !== 0) {
    return { host: rest };
  }

  let host = rest;
  let hostPort: string | undefined;
  if (rest.startsWith('[')) {
    const end = rest.indexOf(']');
    if (end === -1) {
      return { error: SMTP_HOST_INVALID_MESSAGE };
    }
    host = rest.slice(1, end);
    if (isIP(host) !== 6) {
      return { error: SMTP_HOST_INVALID_MESSAGE };
    }
    const after = rest.slice(end + 1);
    if (after !== '') {
      if (!after.startsWith(':')) {
        return { error: SMTP_HOST_INVALID_MESSAGE };
      }
      hostPort = after.slice(1);
    }
  } else {
    const colon = rest.indexOf(':');
    if (colon !== -1) {
      if (rest.indexOf(':', colon + 1) !== -1) {
        return { error: SMTP_HOST_INVALID_MESSAGE };
      }
      host = rest.slice(0, colon);
      hostPort = rest.slice(colon + 1);
    }
  }

  if (hostPort !== undefined) {
    if (!/^\d{1,5}$/.test(hostPort)) {
      return { error: SMTP_HOST_INVALID_MESSAGE };
    }
    const typedPort = Number(hostPort);
    if (port !== undefined && typedPort !== port) {
      return { error: smtpHostPortMismatchMessage(typedPort, port) };
    }
  }

  if (isIP(host) !== 0) {
    return { host };
  }
  if (!HOSTNAME.test(host)) {
    return { error: SMTP_HOST_INVALID_MESSAGE };
  }
  return { host: host.toLowerCase() };
}

/**
 * The host to connect to for a stored config. Settings saved before the host
 * was checked can hold a URL; those still connect, and anything this cannot
 * clean up is passed on unchanged, as it always was.
 */
export function smtpHostForConnecting(raw: string, port?: number): string {
  const result = normalizeSmtpHost(raw, port);
  return 'host' in result ? result.host : raw;
}
