/**
 * Redirect URI rules mirror the API service (not only Zod on the route):
 * `OAuthAppService.validateRedirectUris` in
 * `backend/nodejs/apps/src/modules/oauth_provider/services/oauth.app.service.ts`
 *
 * Request bodies are first checked with `z.string().url()` in
 * `oauth.validators.ts`, then create/update runs the stricter redirect rules above.
 *
 * Keep `ALLOWED_CUSTOM_REDIRECT_URIS` in sync with:
 * `backend/nodejs/apps/src/modules/oauth_provider/constants/constants.ts`
 */
export const ALLOWED_CUSTOM_REDIRECT_URIS: readonly string[] = [
  'cursor://anysphere.cursor-mcp/oauth/callback',
];

const BLOCKED_REDIRECT_PROTOCOLS = new Set([
  'javascript:',
  'data:',
  'vbscript:',
]);

/** Optional homepage / privacy / terms: only http(s), matches prior UI and typical public URLs. */
export function isValidHttpUrl(s: string): boolean {
  const t = s.trim();
  if (!t) return false;
  try {
    const u = new URL(t);
    return u.protocol === 'http:' || u.protocol === 'https:';
  } catch {
    return false;
  }
}

type OAuthRedirectUriProblem = 'invalid' | 'insecure' | 'fragment';

/**
 * Same acceptance as `OAuthAppService.validateRedirectUris` (whitelist, then
 * https or localhost/127.0.0.1, no fragment, user name, space or `*`). Returns why a URI is refused,
 * or null when it is accepted.
 */
function oauthRedirectUriProblem(s: string): OAuthRedirectUriProblem | null {
  const t = s.trim();
  if (!t) return 'invalid';
  if (ALLOWED_CUSTOM_REDIRECT_URIS.includes(t)) {
    return null;
  }
  try {
    const parsed = new URL(t);
    const p = parsed.protocol.toLowerCase();
    if (BLOCKED_REDIRECT_PROTOCOLS.has(p)) return 'invalid';
    if (
      parsed.protocol !== 'https:' &&
      parsed.hostname !== 'localhost' &&
      parsed.hostname !== '127.0.0.1'
    ) {
      return 'insecure';
    }
    if (t.includes('#')) {
      return 'fragment';
    }
    if (parsed.username || parsed.password || /[\s*]/.test(t) || /^https?:(?!\/\/)/i.test(t)) {
      return 'invalid';
    }
    return null;
  } catch {
    return 'invalid';
  }
}

export function isValidOAuthRedirectUri(s: string): boolean {
  return oauthRedirectUriProblem(s) === null;
}

/** The message for the first refused URI, or undefined when all are accepted. */
export function redirectUriProblemMessage(
  uris: readonly string[],
  t: (key: string) => string
): string | undefined {
  for (const u of uris) {
    switch (oauthRedirectUriProblem(u)) {
      case 'insecure':
        return t('workspace.oauth2.create.errorRedirectInsecure');
      case 'fragment':
        return t('workspace.oauth2.create.errorRedirectFragment');
      case 'invalid':
        return t('workspace.oauth2.create.errorRedirectInvalid');
    }
  }
  return undefined;
}
