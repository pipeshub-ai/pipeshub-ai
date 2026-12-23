import i18next from 'i18next';

/**
 * The locale for dates and times: the language picked in the app. The browser's own while none is set, and
 * when both are English, so that somebody in Britain keeps their date order and 24-hour clock.
 */
export function appLocale(): string | undefined {
  const picked = canonical(i18next.language);
  if (!picked) return undefined;
  const own = typeof navigator === 'undefined' ? undefined : navigator.language;
  return picked.startsWith('en') && own?.startsWith('en') ? own : picked;
}

// A malformed tag ("it_IT") makes Intl throw, which would break every page that shows a date: treat it as unset.
function canonical(tag: string | undefined): string | undefined {
  if (!tag) return undefined;
  try {
    return Intl.getCanonicalLocales(tag)[0];
  } catch {
    return undefined;
  }
}
