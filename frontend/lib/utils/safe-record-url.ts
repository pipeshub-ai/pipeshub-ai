// A base on a reserved name: a relative link resolves onto it, and an absolute one keeps its own scheme.
const BASE = 'https://record-link.invalid/';

/**
 * A record's source link fit for an `href` or a new window: an http(s) URL or a path in this app, trimmed.
 * Anything else (`javascript:`, `data:`, `vbscript:`, `file:`, a URL with a user name or password) is undefined.
 */
export function safeRecordUrl(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  const link = value.trim();
  if (!link) return undefined;
  let url: URL;
  try {
    url = new URL(link, BASE);
  } catch {
    return undefined;
  }
  if (url.protocol !== 'https:' && url.protocol !== 'http:') return undefined;
  if (url.username || url.password) return undefined;
  return link;
}
