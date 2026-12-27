import { i18n } from '@/lib/i18n';

/** Only http(s) sign-in URLs may be opened; a `javascript:` URL would run in this page's origin. */
export function isWebUrl(url: string): boolean {
  try {
    const { protocol } = new URL(url);
    return protocol === 'https:' || protocol === 'http:';
  } catch {
    return false;
  }
}

/** A sign-in URL the server answered with, for a window of this app's origin to go to. Throws for any other kind. */
export function webUrlOrThrow(url: string): string {
  if (!isWebUrl(url)) throw new Error(i18n.t('form.invalidSignInAddress'));
  return url;
}
