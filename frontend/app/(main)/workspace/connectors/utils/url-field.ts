/**
 * Shared helpers for connector schema fields with `fieldType === 'URL'`.
 * Normalization matches blur behavior so validation agrees with stored values.
 */

const HAS_HTTP_SCHEME = /^https?:\/\//i;

/**
 * A bare host with a port (`jira.example.com:8443`, `localhost:8080/path`). The URL parser reads the
 * text before the colon as a scheme, so this is checked before the scheme test below. Schemes that can
 * be followed by digits (`tel:12345`, `data:1`) are not hosts.
 */
const HOST_WITH_PORT =
  /^(?!(?:javascript|vbscript|data|blob|file|ftp|mailto|tel|sms|urn|about):)[a-z0-9.-]+:\d+(?:[/?#]|$)/i;

/** `ftp:`, `javascript:`, etc. — must not prepend `https://` on blur. */
function hasNonHttpAbsoluteScheme(s: string): boolean {
  return /^[a-z][a-z0-9.+-]*:/i.test(s) && !HOST_WITH_PORT.test(s);
}

/**
 * Trim; empty → ''.
 * If the string already starts with `http://` or `https://` (any case), return trimmed as-is.
 * If it starts with another URI scheme (`ftp:`, `javascript:`, …), return as-is (blur does not rewrite).
 * Otherwise prepend `https://` (bare host/path input, with or without a port).
 */
export function normalizeUrlInputOnBlur(raw: string): string {
  const trimmed = raw.trim();
  if (trimmed === '') return '';
  return normalizedUrlForValidation(trimmed);
}

function normalizedUrlForValidation(trimmed: string): string {
  if (HAS_HTTP_SCHEME.test(trimmed)) return trimmed;
  if (hasNonHttpAbsoluteScheme(trimmed)) return trimmed;
  return `https://${trimmed}`;
}

export type UrlValidationError = 'urlProtocol' | 'url';

/**
 * Returns an error code if the value is non-empty but not a valid http(s) URL after
 * the same normalization as blur. Empty/whitespace-only → null (required checks elsewhere).
 */
export function getUrlValidationError(raw: string): UrlValidationError | null {
  const trimmed = raw.trim();
  if (trimmed === '') return null;

  const normalized = normalizedUrlForValidation(trimmed);
  try {
    const u = new URL(normalized);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') {
      return 'urlProtocol';
    }
  } catch {
    return 'url';
  }
  return null;
}
