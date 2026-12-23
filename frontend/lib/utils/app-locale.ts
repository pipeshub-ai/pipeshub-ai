import i18next from 'i18next';

/**
 * The locale for dates and times: the language picked in the app. The browser's own while none is set, and
 * when both are English, so that somebody in Britain keeps their date order and 24-hour clock.
 */
export function appLocale(): string | undefined {
  const picked = i18next.language;
  if (!picked) return undefined;
  const own = typeof navigator === 'undefined' ? undefined : navigator.language;
  return picked.startsWith('en') && own?.startsWith('en') ? own : picked;
}
