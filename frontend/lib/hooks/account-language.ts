'use client';

/**
 * The screen language saved on the account, so a person sees the same language on every device and browser.
 *
 * On sign-in the account's language wins over the one this browser keeps. An account with none saved takes this
 * browser's language once, unless it is still the app's default (nobody chose it), so nobody's language changes after
 * the upgrade. After that, every language the person picks is saved to the account.
 */

import { ProfileApi } from '@/app/(main)/workspace/profile/api';
import { SUPPORTED_LANGUAGES, type Language } from '@/lib/i18n/supported-languages';
import { useLanguageStore } from '@/lib/store/language-store';

const APP_DEFAULT: Language = 'en-US';

const isLanguage = (value: unknown): value is Language =>
  typeof value === 'string' && Object.prototype.hasOwnProperty.call(SUPPORTED_LANGUAGES, value);

/**
 * Applies the account's language for `userId` and keeps the account in step with later picks; returns the cleanup.
 * `account` is the language the account holds (null: none saved).
 */
export function followAccountLanguage(userId: string, account: string | null): () => void {
  let saved: Language | null = isLanguage(account) ? account : null;
  // One save at a time, in the order picked: an older pick must not reach the account after a newer one.
  let pending: Promise<void> | null = null;
  const send = (language: Language) =>
    ProfileApi.updateLanguage(userId, language).catch(() => {
      // A failed save keeps the language in this browser; the next pick tries again.
      if (saved === language) saved = null;
    });
  const save = (language: Language) => {
    saved = language;
    const run = pending ? pending.then(() => send(language)) : send(language);
    pending = run;
    void run.finally(() => {
      if (pending === run) pending = null;
    });
  };

  const current = useLanguageStore.getState().language;
  if (saved !== null) {
    if (saved !== current) useLanguageStore.getState().setLanguage(saved);
  } else if (current !== APP_DEFAULT) {
    save(current);
  }

  return useLanguageStore.subscribe((state, previous) => {
    if (state.language !== previous.language && state.language !== saved) save(state.language);
  });
}
