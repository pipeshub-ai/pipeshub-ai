// A base on a reserved name: a path in this app resolves onto it, so its origin tells a path from another site.
const BASE = new URL('https://record-link.invalid/');

function parse(link: string, base?: URL): URL | undefined {
  try {
    return new URL(link, base);
  } catch {
    return undefined;
  }
}

/**
 * A record's source link fit for an `href`, a new window or a copied link: an absolute http(s) URL with no user name
 * or password, or a path in this app (returned as its resolved path, query and hash). Anything else is undefined:
 * other schemes (`javascript:`, `data:`, `file:` …), and spellings the URL parser reads as another site, such as
 * `//host`, `/\host` or a tab inside the slashes, which code treating the text as an app path would get wrong.
 */
export function safeRecordUrl(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  const link = value.trim();
  if (!link) return undefined;
  // The URL parser drops tabs and newlines inside a link, so `ht\ttps:` would slip past the scheme check below.
  if (Array.from(link).some((c) => c < ' ' || c === '\u007f')) return undefined;
  const absolute = parse(link);
  if (absolute) {
    if (absolute.protocol !== 'https:' && absolute.protocol !== 'http:') return undefined;
    if (absolute.username || absolute.password) return undefined;
    return absolute.href;
  }
  // Text that names a scheme but is no valid URL (`https:`, `https:/`) is not a path either.
  if (/^[a-z][a-z0-9+.-]*:/i.test(link)) return undefined;
  const path = parse(link, BASE);
  if (!path || path.origin !== BASE.origin || path.pathname.startsWith('//')) return undefined;
  return `${path.pathname}${path.search}${path.hash}`;
}
